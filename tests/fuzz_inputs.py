# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Fuzz the action's path inputs and the escaping of paths in log lines.

The contract, in the code's own words:

- ``inputs.normalise_output``: "Normalise ``output`` lexically and split
  it under the working directory. [...] An absolute path is accepted
  only when, after normalisation, it lies under the working directory
  as ``os.getcwd()`` names it". It refuses with ``OutputPathError``.
- ``inputs.read_path_list``: "Read a JSON array of non-empty strings;
  empty input, or ``[]``, is none. Each entry is encoded as UTF-8. JSON
  cannot carry a byte sequence that is not UTF-8, so a lone surrogate is
  refused rather than escaped." It refuses with ``InputError``.
- ``common.display``: "Render a path for a log line so it stays on that
  one line. Newlines, carriage returns, other control bytes and
  undecodable bytes are escaped. [...] The runner's legacy parser
  recognises ``##[`` anywhere in a line, so that marker is escaped
  wherever it appears."

Every input goes through all three. For ``normalise_output`` it is the
raw ``output`` value, and again appended to the working directory read
once at start-up; for ``read_path_list`` it is the environment value,
decoded as ``os.environ`` decodes it; for ``display`` it is the path. A
rendered path is written through ``log`` to a strict UTF-8 stream, as
the step log receives it, and must decode back to the original bytes,
which proves that distinct paths render differently.

Run from the repository root, with Atheris installed::

    python tests/fuzz_inputs.py [libFuzzer options] [corpus dir ...]
    python tests/fuzz_inputs.py <input file> [<input file> ...]
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import posixpath
import sys
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from dependency_change.common import InputError, display, log  # noqa: E402
from dependency_change.inputs import (  # noqa: E402
    OutputPathError,
    normalise_output,
    read_path_list,
)
from fuzz_support import ContractBreach, fuzz  # noqa: E402

CWD = os.getcwdb()
VARIABLE = "INPUT_EXTRA_FILES"
HEX_DIGITS = "0123456789abcdef"
ESCAPES = {"\\": b"\\", "n": b"\n", "r": b"\r"}

Output = tuple[bytes, tuple[bytes, ...]]

SEEDS: tuple[bytes, ...] = (
    b"dependency-change.json",
    b"out/./sub//dependency-change.json",
    b"a/../b.json",
    b"a/..",
    b"../escape.json",
    b"a/../../escape.json",
    b".",
    b"",
    b"/",
    b"/etc/passwd",
    b"//etc/passwd",
    b"///etc/passwd",
    b'["package.json", "sub/go.mod"]',
    b"[]",
    b"   \n\t ",
    b'["a", "a", "b"]',
    b'[""]',
    b"[1]",
    b'"package.json"',
    b'{"a": "b"}',
    b'["\\ud800"]',
    b'["\\udc80"]',
    b'["\\u00e9\\u2028\\u0085"]',
    b'["a\\u0000b"]',
    b"[",
    # Nesting too deep for the JSON parser of CPython 3.11 to 3.13. As
    # the longest seed, it sets the size of the inputs the engine generates.
    b"[" * 20_000,
    b"package\xff.json",
    b"line\nbreak\rreturn\x1b[31m\x7f",
    b"##[warning]forged",
    b"#\\#[x",
    b"::error::forged",
    b"\\x5b\\n",
    b"\xc2\x85\xe2\x80\xa8\xe2\x80\xa9",
    b"\xed\xa0\x80",
    b"["
    + b", ".join([b'"dir/sub/requirements-%03d.txt"' % i for i in range(130)])
    + b"]",
)


def resolve(path: bytes) -> list[bytes] | None:
    """Resolve ``.``, ``..`` and repeated ``/`` segment by segment.

    ``..`` at the root of an absolute path stays there; a relative path
    that climbs above its start gives ``None``.
    """
    absolute = path.startswith(b"/")
    stack: list[bytes] = []
    for segment in path.split(b"/"):
        if segment in (b"", b"."):
            continue
        if segment != b"..":
            stack.append(segment)
        elif stack:
            stack.pop()
        elif not absolute:
            return None
    return stack


def expected_output(raw: bytes) -> Output | None:
    """Derive ``normalise_output``'s answer; ``None`` for a refusal.

    POSIX leaves a path starting with exactly two slashes to the
    implementation, and lexical normalisation keeps them, so such a path
    does not lie under the working directory.
    """
    resolved = resolve(raw)
    if not raw.startswith(b"/"):
        if not resolved:
            return None
        return b"/".join(resolved), tuple(resolved)
    if raw.startswith(b"//") and not raw.startswith(b"///"):
        return None
    base = resolve(CWD) or []
    if resolved is None or len(resolved) <= len(base):
        return None
    if resolved[: len(base)] != base:
        return None
    return b"/" + b"/".join(resolved), tuple(resolved[len(base) :])


def expected_path_list(text: str) -> list[bytes] | None:
    """Derive ``read_path_list``'s answer; ``None`` for a refusal."""
    if not text.strip():
        return []
    try:
        value: object = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, list):
        return None
    entries: list[bytes] = []
    for item in cast("list[object]", value):
        if not isinstance(item, str) or not item:
            return None
        if any(0xD800 <= ord(char) <= 0xDFFF for char in item):
            return None
        entries.append(item.encode("utf-8"))
    return entries


def unescape(rendered: str) -> bytes:
    """Decode a rendered path back to the bytes it came from."""
    out = bytearray()
    index = 0
    while index < len(rendered):
        char = rendered[index]
        if char != "\\":
            if 0xD800 <= ord(char) <= 0xDFFF:
                raise ContractBreach(f"rendered {rendered!r} carries a surrogate")
            out += char.encode("utf-8")
            index += 1
            continue
        code = rendered[index + 1 : index + 2]
        if code in ESCAPES:
            out += ESCAPES[code]
            index += 2
            continue
        digits = rendered[index + 2 : index + 4]
        if code != "x" or len(digits) != 2 or not all(d in HEX_DIGITS for d in digits):
            raise ContractBreach(f"rendered {rendered!r} has a bare '\\' at {index}")
        out.append(int(digits, 16))
        index += 4
    return bytes(out)


def render(path: bytes) -> tuple[str, bytes]:
    """Render ``path`` and log it as the step does, on a strict UTF-8 stream."""
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict", newline="\n")
    with contextlib.redirect_stdout(stream):
        rendered = display(path)
        log(f"path '{rendered}'")
    stream.flush()
    emitted = buffer.getvalue()
    stream.detach()
    return rendered, emitted


def check_output(raw: bytes, outcome: Output | OutputPathError) -> None:
    """Check what ``normalise_output`` returned or raised for ``raw``."""
    expected = expected_output(raw)
    if expected is None:
        if not isinstance(outcome, OutputPathError):
            raise ContractBreach(f"output {raw!r} accepted as {outcome!r}")
        return
    if isinstance(outcome, OutputPathError):
        raise ContractBreach(f"output {raw!r} refused: {outcome}")
    if outcome != expected:
        raise ContractBreach(f"output {raw!r} gave {outcome!r}, not {expected!r}")
    joined = posixpath.normpath(posixpath.join(CWD, *outcome[1]))
    if not joined.startswith(CWD.rstrip(b"/") + b"/"):
        raise ContractBreach(f"output {raw!r} leads to {joined!r}")


def check_path_list(text: str, outcome: list[bytes] | InputError) -> None:
    """Check what ``read_path_list`` returned or raised for ``text``."""
    expected = expected_path_list(text)
    if expected is None:
        if not isinstance(outcome, InputError):
            raise ContractBreach(f"list {text!r} accepted as {outcome!r}")
        return
    if isinstance(outcome, InputError):
        raise ContractBreach(f"list {text!r} refused: {outcome}")
    if outcome != expected or not all(type(entry) is bytes for entry in outcome):
        raise ContractBreach(f"list {text!r} gave {outcome!r}, not {expected!r}")


def check_display(path: bytes, rendered: str, emitted: bytes) -> None:
    """Check a rendered path stays on its line and decodes back to ``path``."""
    for char in rendered:
        if ord(char) < 0x20 or ord(char) == 0x7F:
            raise ContractBreach(f"{path!r} rendered with control {char!r}")
    if "##[" in rendered:
        raise ContractBreach(f"{path!r} rendered with '##['")
    if unescape(rendered) != path:
        raise ContractBreach(f"{path!r} rendered as {rendered!r}, which reads back")
    line = b"path '" + rendered.encode("utf-8") + b"'\n"
    if emitted != line:
        raise ContractBreach(f"{path!r} logged as {emitted!r}, not {line!r}")


def fuzz_one(data: bytes) -> None:
    """Run one input through the output path, the path list and the log line."""
    for raw in (data, CWD + b"/" + data):
        output: Output | OutputPathError
        try:
            output = normalise_output(raw)
        except OutputPathError as exc:
            output = exc
        check_output(raw, output)
    text = data.decode("utf-8", "surrogateescape")
    entries: list[bytes] | InputError
    try:
        entries = read_path_list({VARIABLE: text}, VARIABLE, "extra-files")
    except InputError as exc:
        entries = exc
    check_path_list(text, entries)
    check_display(data, *render(data))


def main() -> None:
    """Fuzz from the seeds and any corpus or inputs named on the command line."""
    import atheris  # pyright: ignore[reportMissingModuleSource]
    from atheris.instrument_bytecode import (  # pyright: ignore[reportMissingModuleSource]
        instrument_all,
    )

    fuzz(atheris.Setup, instrument_all, atheris.Fuzz, SEEDS, fuzz_one, "fuzz_inputs")


if __name__ == "__main__":
    main()
