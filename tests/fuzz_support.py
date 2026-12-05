# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Start-up shared by the fuzz harnesses in this directory.

Each harness imports its fuzzing engine in its own entry function and
hands the engine's functions here, so this module runs, and the replay
tests import it, without an engine installed.
"""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

Target = Callable[[bytes], None]


class ContractBreach(AssertionError):
    """An input made the code under test break its documented contract."""


def with_seeds(argv: Sequence[str], seeds: Sequence[bytes], name: str) -> list[str]:
    """Return ``argv`` with a directory of ``seeds`` appended.

    Nothing is appended when an argument names an existing file: the
    engine then runs those inputs once each and exits. Otherwise the
    seeds go to a fresh temporary directory after any directories given,
    so the engine writes the inputs it keeps to the first one named.
    """
    args = list(argv)
    if any(os.path.isfile(arg) for arg in args[1:]):
        return args
    directory = tempfile.mkdtemp(prefix=f"{name}-seeds-")
    for index, seed in enumerate(seeds):
        Path(directory, f"seed-{index:03d}").write_bytes(seed)
    args.append(directory)
    return args


def fuzz(
    setup: Callable[[list[str], Target], object],
    instrument_all: Callable[[], None],
    run: Callable[[], None],
    seeds: Sequence[bytes],
    target: Target,
    name: str,
) -> None:
    """Fuzz ``target`` from ``seeds`` with the arguments the process was given.

    ``setup``, ``instrument_all`` and ``run`` are the engine's own.
    """
    setup(with_seeds(sys.argv, seeds, name), target)
    instrument_all()
    run()
