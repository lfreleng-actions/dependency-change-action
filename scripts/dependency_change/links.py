# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Symbolic links resolved lexically to the files they lead to in one tree."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence

from dependency_change.common import Unresolved, display, log
from dependency_change.gitobjects import (
    LINK_MODE,
    SUBMODULE_MODE,
    TreeEntry,
    read_blob,
)

# What a symbolic link resolved in one tree leads to: each file's virtual
# path, beneath the link, and its real path, beneath the target. ``None``
# stands for a link that cannot be resolved there.
Destination = tuple[tuple[bytes, bytes], ...] | None


def at_or_beneath(path: bytes, directory: bytes) -> bool:
    """Whether ``path`` is ``directory`` or lies beneath it."""
    return path == directory or path.startswith(directory + b"/")


def guard_link_target_canonical(link: bytes, target: bytes) -> None:
    """Refuse a target that is not ``..`` segments followed by ordinary ones.

    An empty or absolute target is refused. A ``..`` after a directory
    name could step back out of a link, which a lexical reading would
    miss; ``.`` and empty segments are refused so that one target has one
    spelling. A trailing ``/`` is allowed. A NUL byte is refused: a
    checkout's link ends its target there, so the whole blob would name
    another path than the one the link leads to.
    """
    body = target[:-1] if target.endswith(b"/") else target
    descended = False
    for segment in body.split(b"/"):
        if (
            segment in (b"", b".")
            or (segment == b".." and descended)
            or b"\0" in segment
        ):
            raise Unresolved(
                f"symbolic link '{display(link)}' has a target that is not a canonical relative path"
            )
        descended = descended or segment != b".."


def link_destination(link: bytes, target: bytes) -> bytes:
    """Resolve ``target`` lexically against the directory holding ``link``.

    A target that climbs above the repository keeps its surplus leading
    ``..`` segments, so the result then starts with ``..``.
    """
    parts = link.split(b"/")[:-1]
    climbed: list[bytes] = []
    body = target[:-1] if target.endswith(b"/") else target
    for segment in body.split(b"/"):
        if segment in (b"", b"."):
            continue
        if segment != b"..":
            parts.append(segment)
        elif parts:
            parts.pop()
        else:
            climbed.append(segment)
    return b"/".join(climbed + parts)


def guard_link_target_inside_repository(link: bytes, destination: bytes) -> None:
    """Refuse a link whose target leaves the repository."""
    if destination == b".." or destination.startswith(b"../"):
        raise Unresolved(
            f"symbolic link '{display(link)}' points outside the repository"
        )


def guard_link_target_not_through_link(
    link: bytes, destination: bytes, index: Mapping[bytes, TreeEntry]
) -> None:
    """Refuse a target with a symbolic link or submodule component, itself included."""
    parts = destination.split(b"/")
    for depth in range(1, len(parts) + 1):
        entry = index.get(b"/".join(parts[:depth]))
        if entry is not None and entry.mode in (LINK_MODE, SUBMODULE_MODE):
            raise Unresolved(
                f"symbolic link '{display(link)}' points through {entry.kind} '{display(entry.path)}'"
            )


def guard_no_link_beneath_target(
    link: bytes, destination: bytes, tree: Sequence[TreeEntry]
) -> None:
    """Refuse a target holding a symbolic link or submodule, the link itself included.

    The repository's root, ``b""``, holds every entry.
    """
    for entry in tree:
        if entry.mode in (LINK_MODE, SUBMODULE_MODE) and (
            not destination or at_or_beneath(entry.path, destination)
        ):
            raise Unresolved(
                f"symbolic link '{display(link)}' points at or above {entry.kind} '{display(entry.path)}'"
            )


def resolve_link(
    link: TreeEntry, tree: Sequence[TreeEntry], index: Mapping[bytes, TreeEntry]
) -> Destination:
    """Resolve ``link`` within ``tree``, reading its target from the object store.

    Returns the files the link leads to, none for a target with a trailing
    ``/`` that names a file, or ``None`` when one of the guards refuses
    it; the link and submodule rule then applies as it would to any link
    the action cannot read.
    """
    target = read_blob(link.oid)
    try:
        guard_link_target_canonical(link.path, target)
        destination = link_destination(link.path, target)
        guard_link_target_inside_repository(link.path, destination)
        guard_link_target_not_through_link(link.path, destination, index)
        guard_no_link_beneath_target(link.path, destination, tree)
    except Unresolved as exc:
        log(f"not resolved: {exc}")
        return None
    entry = index.get(destination)
    if entry is not None:
        # A trailing '/' cannot name a file: on disk the link dangles.
        if target.endswith(b"/"):
            log(f"symbolic link names a file as a directory: '{display(link.path)}'")
            return ()
        return ((link.path, entry.path),)
    beneath = destination + b"/"
    return tuple(
        (link.path + entry.path[len(destination) :], entry.path)
        for entry in tree
        if entry.path.startswith(beneath)
    )


def resolve_links(
    tree: Sequence[TreeEntry], reachable: Iterable[TreeEntry]
) -> dict[bytes, Destination]:
    """Resolve, within ``tree``, each reachable entry that is a link there."""
    index = {entry.path: entry for entry in tree}
    resolved: dict[bytes, Destination] = {}
    for reached in reachable:
        entry = index.get(reached.path)
        if entry is not None and entry.mode == LINK_MODE:
            resolved[entry.path] = resolve_link(entry, tree, index)
    return resolved


def judge_links(
    reachable: Iterable[TreeEntry],
    trees: Sequence[Sequence[TreeEntry]],
    destinations: Sequence[Mapping[bytes, Destination]],
    counts: Callable[[bytes], bool],
) -> tuple[dict[bytes, list[tuple[bytes, bytes]]], set[bytes]]:
    """Sort the reachable links that resolve in every tree holding them.

    Returns, for each such link with a virtual path that ``counts``, the
    counting virtual and real paths, and the set of those with none,
    which cost nothing. Any other link, and every submodule, is in
    neither and keeps the rule for a link the action cannot read.
    """
    held_paths = [{entry.path for entry in tree} for tree in trees]
    leads_to: dict[bytes, list[tuple[bytes, bytes]]] = {}
    free: set[bytes] = set()
    for reached in reachable:
        path = reached.path
        held = [found[path] for found in destinations if path in found]
        if len(held) != sum(path in paths for paths in held_paths):
            continue
        counting: list[tuple[bytes, bytes]] = []
        for destination in held:
            if destination is None:
                break
            counting.extend(pair for pair in destination if counts(pair[0]))
        else:
            if counting:
                leads_to[path] = counting
            else:
                free.add(path)
                log(f"symbolic link leads to no dependency file: '{display(path)}'")
    return leads_to, free
