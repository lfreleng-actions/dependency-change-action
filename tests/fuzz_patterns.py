# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Fuzz the pattern dialect: ``validate_pattern``, ``compile_pattern``, ``Pattern``.

The contract, in ``dependency_change.patterns``' own words:

- ``validate_pattern``: "Split a pattern into segments, rejecting
  anything outside the dialect." It refuses with ``InputError``.
- ``Pattern``: "A pattern without ``/`` matches a file name; one with
  ``/`` matches a path relative to the directory it is anchored at; one
  ending in ``/`` matches everything beneath that directory. ``*``
  matches within one segment and is the only metacharacter. Inside
  ``path-prefix`` a pattern is anchored at every directory, so it
  matches at any depth. Above the prefix it is anchored only at the
  prefix's ancestors, so a sibling project never matches."
- ``Pattern.could_match_beneath``: "Return whether the pattern matches
  ``path`` or something under it."
- ``compile_pattern``: "'package.json\\n' is a different file from
  'package.json'."

Each answer is checked against a segment-wise reference written here,
which shares no code with the module under test.

An input is ``pattern NUL prefix NUL path``. The prefix and the path are
shaped the way the action sees them: empty, ``.`` and ``..`` segments
are dropped, so the prefix is a normalised relative path (``b""`` for
the root) and the path is one git could list; an empty path becomes
``package.json``. The pattern and the prefix are cut to their first
``MAX_SEGMENTS`` segments: the regex ``compile_pattern`` builds grows with
the square of the prefix's depth plus the pattern's length times its
segments, and a 2,000-segment pattern under a 1,000-deep prefix does not
compile within the harness's time limit. Real patterns and prefixes are a
few segments deep.

Run from the repository root, with Atheris installed::

    python tests/fuzz_patterns.py [libFuzzer options] [corpus dir ...]
    python tests/fuzz_patterns.py <input file> [<input file> ...]
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from dependency_change.common import InputError  # noqa: E402
from dependency_change.patterns import (  # noqa: E402
    Pattern,
    compile_pattern,
    validate_pattern,
)
from fuzz_support import ContractBreach, fuzz  # noqa: E402

Validated = tuple[tuple[bytes, ...], bool]
FORBIDDEN = (b"**", b"?", b"[", b"]", b"\\")
MAX_SEGMENTS = 24

SEEDS: tuple[bytes, ...] = (
    b"package.json\0\0package.json",
    b"package.json\0\0deep/down/package.json",
    b"package.json\0proj\0proj/sub/package.json",
    b"package.json\0proj\0other/package.json",
    b"package.json\0a/b/c\0a/package.json",
    b"package.json\0\0package.json\n",
    b"package.json\n\0\0package.json\n",
    b"requirements*.txt\0svc\0svc/requirements-dev.txt",
    b"requirements/*.txt\0a/b\0a/requirements/dev.txt",
    b"gradle/*.versions.toml\0app\0gradle/libs.versions.toml",
    b"gradle/dependency-locks/\0app\0app/gradle/dependency-locks/x.lockfile",
    b"buildSrc/\0\0buildSrc",
    b"buildSrc/\0lib/core\0lib",
    b"a/b/c\0\0a/b",
    b"a/b/c\0x/y\0x",
    b"*a*b*\0\0dir/xaxbx",
    b"*\0\0anything",
    b".mvn/extensions.xml\0m\0m/.mvn/extensions.xml",
    b"**/package.json\0\0package.json",
    b"a?\0\0ab",
    b"a[b]\0\0ab",
    b"a\\b\0\0ab",
    b"/package.json\0\0package.json",
    b"./package.json\0\0package.json",
    b"a/../b\0\0b",
    b"a//b\0\0a/b",
    b"\0\0x",
    b"/\0\0x",
    # Many '*' once backtracked through every split of the segment.
    b"*a" * 20 + b"b\0\0" + b"a" * 100,
    b"*a" * 20 + b"b\0\0" + b"a" * 100 + b"b",
    # Every leading run of a long pattern once repeated under each ancestor.
    b"*a" * 1800 + b"b" + b"/a" * 23 + b"\0" + b"/".join([b"p"] * 24) + b"\0x",
    # The longest seed sets the size of the inputs the engine generates.
    b"/".join([b"d*"] * MAX_SEGMENTS)
    + b"\0"
    + b"/".join([b"p"] * MAX_SEGMENTS)
    + b"\0"
    + b"/".join([b"p"] * MAX_SEGMENTS + [b"d1"] * 1300),
)


def shape_path(raw: bytes) -> bytes:
    """Drop empty, ``.`` and ``..`` segments, giving a normalised relative path."""
    return b"/".join(
        segment for segment in raw.split(b"/") if segment not in (b"", b".", b"..")
    )


def split_input(data: bytes) -> tuple[bytes, bytes, bytes]:
    """Split ``data`` into a pattern, a prefix and a path."""
    fields = data.split(b"\0", 2)
    fields += [b""] * (3 - len(fields))
    source, prefix, path = fields
    source = b"/".join(source.split(b"/")[: MAX_SEGMENTS + 1])
    prefix = b"/".join(segments_of(shape_path(prefix))[:MAX_SEGMENTS])
    return source, prefix, shape_path(path) or b"package.json"


def segments_of(path: bytes) -> list[bytes]:
    """Split a normalised relative path; the root has no segments."""
    return path.split(b"/") if path else []


def expected_validation(source: bytes) -> Validated | None:
    """Derive the dialect's answer for ``source``; ``None`` for a refusal."""
    if not source or source.startswith(b"/"):
        return None
    if any(forbidden in source for forbidden in FORBIDDEN):
        return None
    is_directory = source.endswith(b"/")
    segments = tuple((source[:-1] if is_directory else source).split(b"/"))
    if any(segment in (b"", b".", b"..") for segment in segments):
        return None
    return segments, is_directory


def glob_segment(pattern: bytes, segment: bytes) -> bool:
    """Match one segment, ``*`` standing for any run of bytes."""
    parts = pattern.split(b"*")
    if len(parts) == 1:
        return pattern == segment
    head, tail = parts[0], parts[-1]
    if len(head) + len(tail) > len(segment):
        return False
    if not (segment.startswith(head) and segment.endswith(tail)):
        return False
    position, end = len(head), len(segment) - len(tail)
    for part in parts[1:-1]:
        found = segment.find(part, position, end)
        if found < 0:
            return False
        position = found + len(part)
    return True


def glob_run(patterns: Sequence[bytes], segments: Sequence[bytes]) -> bool:
    """Match a run of segments one for one."""
    return len(patterns) == len(segments) and all(
        glob_segment(pattern, segment)
        for pattern, segment in zip(patterns, segments, strict=True)
    )


def common_length(left: Sequence[bytes], right: Sequence[bytes]) -> int:
    """Count the leading segments ``left`` and ``right`` share."""
    count = 0
    for a, b in zip(left, right, strict=False):
        if a != b:
            break
        count += 1
    return count


def anchors(path: Sequence[bytes], prefix: Sequence[bytes]) -> range:
    """Return the depths in ``path`` a pattern may start at.

    Inside the prefix that is every depth; above it, only the depth of
    an ancestor of the prefix that ``path`` itself passes through.
    """
    common = common_length(path, prefix)
    if common == len(prefix):
        return range(len(path) + 1)
    return range(common + 1)


def expected_match(source: bytes, prefix: bytes, path: bytes) -> bool:
    """Derive whether the in-dialect ``source`` matches ``path``."""
    validated = expected_validation(source)
    if validated is None:
        raise ContractBreach(f"no reference for a refused pattern {source!r}")
    pattern, is_directory = validated
    segments = segments_of(path)
    width = len(pattern)
    for start in anchors(segments, segments_of(prefix)):
        end = start + width
        if is_directory and end < len(segments):
            if glob_run(pattern, segments[start:end]):
                return True
        elif not is_directory and end == len(segments):
            return glob_run(pattern, segments[start:end])
    return False


def expected_beneath(source: bytes, prefix: bytes, path: bytes) -> bool:
    """Derive whether ``source`` matches ``path`` or a path under it.

    Below ``path`` any segments can follow, so the question is whether
    ``path`` can be the start of a match: a path the prefix and ``path``
    agree on leaves room for the prefix and the pattern below it, and
    otherwise ``path`` has to end inside the pattern, or past the
    directory a directory pattern names.
    """
    if expected_match(source, prefix, path):
        return True
    validated = expected_validation(source)
    if validated is None:
        raise ContractBreach(f"no reference for a refused pattern {source!r}")
    pattern, is_directory = validated
    segments, base = segments_of(path), segments_of(prefix)
    common = common_length(segments, base)
    if common == min(len(segments), len(base)):
        return True
    for start in range(common + 1):
        rest = segments[start:]
        if len(rest) < len(pattern) or is_directory:
            reach = min(len(rest), len(pattern))
            if glob_run(pattern[:reach], rest[:reach]):
                return True
    return False


def check_validation(source: bytes, outcome: Validated | InputError) -> None:
    """Check what ``validate_pattern`` returned or raised for ``source``."""
    expected = expected_validation(source)
    if expected is None:
        if not isinstance(outcome, InputError):
            raise ContractBreach(f"accepted {source!r}, outside the dialect")
        return
    if isinstance(outcome, InputError):
        raise ContractBreach(f"refused {source!r}, inside the dialect: {outcome}")
    segments, is_directory = outcome
    if type(is_directory) is not bool or (segments, is_directory) != expected:
        raise ContractBreach(f"split {source!r} as {outcome!r}, not {expected!r}")
    rejoined = b"/".join(segments) + (b"/" if is_directory else b"")
    if rejoined != source:
        raise ContractBreach(f"segments of {source!r} rejoin as {rejoined!r}")


def check_compilation(source: bytes, outcome: Pattern | InputError) -> None:
    """Check that ``compile_pattern`` refuses exactly what the dialect refuses."""
    refused = expected_validation(source) is None
    if refused != isinstance(outcome, InputError):
        raise ContractBreach(f"compiling {source!r} gave {outcome!r}")
    if isinstance(outcome, Pattern) and outcome.source != source:
        raise ContractBreach(f"compiled {source!r} as {outcome.source!r}")


def check_match(source: bytes, prefix: bytes, path: bytes, matched: bool) -> None:
    """Check ``Pattern.matches`` against the reference."""
    expected = expected_match(source, prefix, path)
    if matched is not expected:
        raise ContractBreach(
            f"{source!r} under prefix {prefix!r} gave {matched!r} for {path!r}"
        )


def check_beneath(source: bytes, prefix: bytes, path: bytes, reached: bool) -> None:
    """Check ``Pattern.could_match_beneath`` against the reference."""
    expected = expected_beneath(source, prefix, path)
    if reached is not expected:
        raise ContractBreach(
            f"{source!r} under prefix {prefix!r} could match beneath {path!r}: "
            f"gave {reached!r}"
        )


def check_newline(source: bytes, path: bytes, matched: bool) -> None:
    """Check that ``path`` with a final newline is another file.

    Only a final segment without ``*`` pins the last byte of the path,
    and a directory pattern lets anything follow.
    """
    last = source.rsplit(b"/", 1)[-1]
    if source.endswith((b"/", b"\n")) or b"*" in last:
        return
    if matched:
        raise ContractBreach(f"{source!r} matched {path!r} plus a newline")


def fuzz_one(data: bytes) -> None:
    """Run one input through the dialect and check every answer."""
    source, prefix, path = split_input(data)
    validated: Validated | InputError
    try:
        validated = validate_pattern(source)
    except InputError as exc:
        validated = exc
    check_validation(source, validated)
    compiled: Pattern | InputError
    try:
        compiled = compile_pattern(source, prefix)
    except InputError as exc:
        compiled = exc
    check_compilation(source, compiled)
    if isinstance(compiled, InputError):
        return
    for candidate in (path, path + b"\n"):
        matched = compiled.matches(candidate)
        reached = compiled.could_match_beneath(candidate)
        check_match(source, prefix, candidate, matched)
        check_beneath(source, prefix, candidate, reached)
        if matched and not reached:
            raise ContractBreach(f"{source!r} matched {candidate!r} but not beneath")
    check_newline(source, path, compiled.matches(path + b"\n"))


def main() -> None:
    """Fuzz from the seeds and any corpus or inputs named on the command line."""
    import atheris  # pyright: ignore[reportMissingModuleSource]
    from atheris.instrument_bytecode import (  # pyright: ignore[reportMissingModuleSource]
        instrument_all,
    )

    fuzz(atheris.Setup, instrument_all, atheris.Fuzz, SEEDS, fuzz_one, "fuzz_patterns")


if __name__ == "__main__":
    main()
