# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Fuzz the pure symbolic-link guards in ``dependency_change.links``.

The contract, in the module's own words:

- ``guard_link_target_canonical``: "Refuse a target that is not ``..``
  segments followed by ordinary ones. An empty or absolute target is
  refused. [...] ``.`` and empty segments are refused so that one
  target has one spelling. A trailing ``/`` is allowed. A NUL byte is
  refused".
- ``link_destination``: "Resolve ``target`` lexically against the
  directory holding ``link``. A target that climbs above the repository
  keeps its surplus leading ``..`` segments, so the result then starts
  with ``..``."
- ``guard_link_target_inside_repository``: "Refuse a link whose target
  leaves the repository."

The guards refuse with ``Unresolved`` and nothing else. The harness
drives them in the order ``resolve_link`` does, and checks each answer
against ``posixpath`` and a count of the target's ``..`` segments,
neither of which the module uses.

An input is ``link NUL target``. The link is shaped as a path git could
list: empty, ``.`` and ``..`` segments are dropped, and an empty link
becomes ``link``. The target is the raw blob, NUL bytes included.

Run from the repository root, with Atheris installed::

    python tests/fuzz_links.py [libFuzzer options] [corpus dir ...]
    python tests/fuzz_links.py <input file> [<input file> ...]
"""

from __future__ import annotations

import posixpath
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from dependency_change.common import Unresolved  # noqa: E402
from dependency_change.links import (  # noqa: E402
    guard_link_target_canonical,
    guard_link_target_inside_repository,
    link_destination,
)
from fuzz_support import ContractBreach, fuzz  # noqa: E402

SEEDS: tuple[bytes, ...] = (
    b"a/b/link\0../x",
    b"a/b/link\0../../x/y/",
    b"a/link\0..",
    b"a/link\0../",
    b"link\0..",
    b"link\0../x",
    b"a/b/c/link\0../../../../x",
    b"link\0x/y/z",
    b"link\0x/",
    b"link\0...",
    b"link\0",
    b"link\0/",
    b"link\0/etc/passwd",
    b"link\0a/../b",
    b"link\0./a",
    b"link\0a/.",
    b"link\0a//b",
    b"link\0a//",
    b"link\0a\0b",
    b"link\0a/b\0",
    b"link\0../\0",
    b"link",
    # The longest seed sets the size of the inputs the engine generates.
    b"/".join([b"d"] * 700) + b"/link\0" + b"../" * 700 + b"/".join([b"t"] * 600),
)


def shape_link(raw: bytes) -> bytes:
    """Drop empty, ``.`` and ``..`` segments, as no path git lists has them."""
    shaped = b"/".join(
        segment for segment in raw.split(b"/") if segment not in (b"", b".", b"..")
    )
    return shaped or b"link"


def split_input(data: bytes) -> tuple[bytes, bytes]:
    """Split ``data`` into a link path and its target."""
    link, _, target = data.partition(b"\0")
    return shape_link(link), target


def expected_canonical(target: bytes) -> bool:
    """Derive whether ``target`` is ``..`` segments followed by ordinary ones."""
    if not target or b"\0" in target:
        return False
    body = target[:-1] if target.endswith(b"/") else target
    descended = False
    for segment in body.split(b"/"):
        if segment in (b"", b"."):
            return False
        if segment == b"..":
            if descended:
                return False
        else:
            descended = True
    return True


def expected_destination(link: bytes, target: bytes) -> bytes:
    """Resolve a canonical ``target`` with ``posixpath``; the root is ``b""``."""
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(link), target))
    return b"" if resolved == b"." else resolved


def expected_escape(link: bytes, target: bytes) -> bool:
    """Whether a canonical ``target`` climbs past the root from ``link``."""
    climbs = 0
    for segment in target.split(b"/"):
        if segment != b"..":
            break
        climbs += 1
    return climbs > link.count(b"/")


def check_canonical(target: bytes, accepted: bool) -> None:
    """Check the canonical guard's verdict on ``target``."""
    if accepted is not expected_canonical(target):
        verdict = "accepted" if accepted else "refused"
        raise ContractBreach(f"canonical guard {verdict} {target!r}")


def check_destination(link: bytes, target: bytes, destination: bytes) -> None:
    """Check ``link_destination`` for a canonical ``target``."""
    expected = expected_destination(link, target)
    if destination != expected:
        raise ContractBreach(
            f"{link!r} -> {target!r} resolved to {destination!r}, not {expected!r}"
        )


def check_inside(link: bytes, target: bytes, accepted: bool) -> None:
    """Check the inside-the-repository guard for a canonical ``target``."""
    if accepted is expected_escape(link, target):
        verdict = "accepted" if accepted else "refused"
        raise ContractBreach(f"inside guard {verdict} {link!r} -> {target!r}")


def check_resolved(destination: bytes) -> None:
    """Check a destination both guards passed names a path in the tree.

    That is the root, ``b""``, or ordinary segments only.
    """
    if not destination:
        return
    for segment in destination.split(b"/"):
        if segment in (b"", b".", b".."):
            raise ContractBreach(f"guards passed destination {destination!r}")


def fuzz_one(data: bytes) -> None:
    """Run one link through the guards in ``resolve_link``'s order."""
    link, target = split_input(data)
    try:
        guard_link_target_canonical(link, target)
        canonical = True
    except Unresolved:
        canonical = False
    check_canonical(target, canonical)
    if not canonical:
        return
    destination = link_destination(link, target)
    check_destination(link, target, destination)
    try:
        guard_link_target_inside_repository(link, destination)
        inside = True
    except Unresolved:
        inside = False
    check_inside(link, target, inside)
    if inside:
        check_resolved(destination)


def main() -> None:
    """Fuzz from the seeds and any corpus or inputs named on the command line."""
    import atheris  # pyright: ignore[reportMissingModuleSource]
    from atheris.instrument_bytecode import (  # pyright: ignore[reportMissingModuleSource]
        instrument_all,
    )

    fuzz(atheris.Setup, instrument_all, atheris.Fuzz, SEEDS, fuzz_one, "fuzz_links")


if __name__ == "__main__":
    main()
