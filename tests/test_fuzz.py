# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Replay the fuzz harnesses' seeds and show each oracle rejects a wrong answer.

None of this needs a fuzzing engine: the harnesses import theirs only
when run as scripts.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tracemalloc
import unittest
from pathlib import Path
from types import ModuleType
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import fuzz_inputs  # noqa: E402
import fuzz_links  # noqa: E402
import fuzz_patterns  # noqa: E402
from dependency_change.common import InputError  # noqa: E402
from dependency_change.inputs import OutputPathError, read_path_list  # noqa: E402
from dependency_change.patterns import compile_pattern  # noqa: E402
from fuzz_support import ContractBreach, with_seeds  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
HARNESSES: tuple[ModuleType, ...] = (fuzz_patterns, fuzz_links, fuzz_inputs)


class SeedReplayTest(unittest.TestCase):
    """Every seed holds under its harness's checks."""

    def test_seeds_hold(self) -> None:
        for harness in HARNESSES:
            for index, seed in enumerate(harness.SEEDS):
                with self.subTest(harness=harness.__name__, seed=index):
                    harness.fuzz_one(seed)


class HarnessContractTest(unittest.TestCase):
    """The harnesses meet the organisation's harness contract."""

    def test_only_harnesses_carry_the_discovery_marker(self) -> None:
        marker = "import " + "atheris"
        listed = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.py"],
            cwd=ROOT,
            capture_output=True,
            check=True,
        ).stdout.split(b"\0")
        found = {
            name.decode()
            for name in listed
            if name
            and any(
                marker in line
                for line in (ROOT / name.decode())
                .read_text(encoding="utf-8")
                .splitlines()
            )
        }
        expected = {f"tests/{harness.__name__}.py" for harness in HARNESSES}
        self.assertEqual(found, expected)

    def test_seed_directory_follows_the_arguments(self) -> None:
        args = with_seeds(["harness", "-runs=0", "corpus"], (b"a", b"bc"), "test")
        self.addCleanup(shutil.rmtree, args[-1])
        self.assertEqual(args[:3], ["harness", "-runs=0", "corpus"])
        seeds = sorted(path.read_bytes() for path in Path(args[-1]).iterdir())
        self.assertEqual(seeds, [b"a", b"bc"])
        named = ["harness", str(Path(__file__))]
        self.assertEqual(with_seeds(named, (b"a",), "test"), named)


class PatternOracleTest(unittest.TestCase):
    """Each pattern oracle rejects a deliberately wrong answer."""

    def test_validation_oracle(self) -> None:
        check = fuzz_patterns.check_validation
        cases: tuple[tuple[bytes, object], ...] = (
            (b"a/b/", ((b"a", b"b"), False)),
            (b"a/b", ((b"a",), False)),
            (b"a/b", ((b"b", b"a"), False)),
            (b"a", ((b"a",), 0)),
            (b"a", InputError("refused")),
            (b"**/a", ((b"**", b"a"), False)),
            (b"a/./b", ((b"a", b".", b"b"), False)),
        )
        for source, wrong in cases:
            with self.subTest(source=source), self.assertRaises(ContractBreach):
                check(source, cast("fuzz_patterns.Validated", wrong))

    def test_compilation_oracle(self) -> None:
        check = fuzz_patterns.check_compilation
        with self.assertRaises(ContractBreach):
            check(b"a/../b", compile_pattern(b"a", b""))
        with self.assertRaises(ContractBreach):
            check(b"a", InputError("refused"))
        with self.assertRaises(ContractBreach):
            check(b"a", compile_pattern(b"b", b""))

    def test_match_oracle(self) -> None:
        check = fuzz_patterns.check_match
        for source, prefix, path, wrong in (
            (b"package.json", b"proj", b"other/package.json", True),
            (b"package.json", b"a/b", b"a/x/package.json", True),
            (b"package.json", b"proj", b"proj/x/package.json", False),
            (b"package.json", b"a/b", b"a/package.json", False),
            (b"x/*.txt", b"", b"x/a/b.txt", True),
            (b"buildSrc/", b"", b"buildSrc", True),
            (b"buildSrc/", b"", b"buildSrc/a/b", False),
        ):
            with self.subTest(path=path), self.assertRaises(ContractBreach):
                check(source, prefix, path, wrong)

    def test_beneath_oracle(self) -> None:
        check = fuzz_patterns.check_beneath
        for source, prefix, path, wrong in (
            (b"a/b/c", b"", b"a", False),
            (b"package.json", b"proj/sub", b"proj", False),
            (b"package.json", b"proj", b"other", True),
            (b"a/b/c", b"proj", b"x", True),
            (b"buildSrc/", b"lib", b"buildSrc/deep", False),
        ):
            with self.subTest(path=path), self.assertRaises(ContractBreach):
                check(source, prefix, path, wrong)

    def test_newline_oracle(self) -> None:
        with self.assertRaises(ContractBreach):
            fuzz_patterns.check_newline(b"package.json", b"package.json", True)


class PatternWildcardTest(unittest.TestCase):
    """Matching and compiling stay fast for long, many-``*`` patterns."""

    def test_many_wildcards_do_not_backtrack(self) -> None:
        # Run apart, so a matcher that backtracks fails here, not hangs.
        script = (
            "from dependency_change.patterns import compile_pattern\n"
            "pattern = compile_pattern(b'*a' * 20 + b'b', b'')\n"
            "path = b'a' * 100\n"
            "print(pattern.matches(path), pattern.matches(path + b'b'),"
            " pattern.matches(b'a' * 19 + b'b'))\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT / "scripts",
            capture_output=True,
            check=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(done.stdout, "False True False\n")

    def test_long_pattern_under_deep_prefix_stays_small(self) -> None:
        # Repeating each leading run under each ancestor built 11 MB here.
        source = b"*a" * 1800 + b"b" + b"/a" * 23
        compiled = compile_pattern(source, b"/".join([b"p"] * 24))
        self.assertLess(len(compiled.beneath_re.pattern), 1_000_000)
        run = b"a" * 1800 + b"b" + b"/a" * 22
        self.assertTrue(compiled.could_match_beneath(b"p/p/" + run))
        self.assertFalse(compiled.could_match_beneath(b"p/q/" + run))

    def test_long_pattern_at_root_builds_no_leading_runs(self) -> None:
        # The root has no ancestors; building its leading runs anyway took
        # about 4 MB here for a beneath_re of '.*'.
        source = b"/".join([b"a"] * 2000)
        tracemalloc.start()
        try:
            compile_pattern(source, b"")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 1_000_000)


class LinkOracleTest(unittest.TestCase):
    """Each link oracle rejects a deliberately wrong answer."""

    def test_canonical_oracle(self) -> None:
        check = fuzz_links.check_canonical
        for target, wrong in (
            (b"a/../b", True),
            (b"./a", True),
            (b"a//b", True),
            (b"/etc", True),
            (b"", True),
            (b"a\0", True),
            (b"../a/", False),
            (b"...", False),
        ):
            with self.subTest(target=target), self.assertRaises(ContractBreach):
                check(target, wrong)

    def test_destination_oracle(self) -> None:
        check = fuzz_links.check_destination
        for link, target, wrong in (
            (b"a/b/l", b"../x", b"x"),
            (b"a/b/l", b"../x", b"a/b/x"),
            (b"l", b"../x", b"x"),
            (b"a/l", b"..", b"."),
            (b"a/l", b"x/", b"a/x/"),
        ):
            with self.subTest(target=target), self.assertRaises(ContractBreach):
                check(link, target, wrong)

    def test_inside_oracle(self) -> None:
        check = fuzz_links.check_inside
        for link, target, wrong in (
            (b"l", b"../x", True),
            (b"a/l", b"../../x", True),
            (b"a/l", b"../x", False),
            (b"a/l", b"..", False),
        ):
            with self.subTest(target=target), self.assertRaises(ContractBreach):
                check(link, target, wrong)

    def test_resolved_oracle(self) -> None:
        for destination in (b"a//b", b"a/./b", b"../a", b"a/"):
            with self.subTest(destination=destination):
                with self.assertRaises(ContractBreach):
                    fuzz_links.check_resolved(destination)


class InputsOracleTest(unittest.TestCase):
    """Each inputs oracle rejects a deliberately wrong answer."""

    def test_output_oracle(self) -> None:
        check = fuzz_inputs.check_output
        cwd = fuzz_inputs.CWD
        refused = OutputPathError("refused")
        for raw, wrong in (
            (b"../x", (b"../x", (b"..", b"x"))),
            (b"a/..", (b".", (b".",))),
            (b"/etc/passwd", (b"/etc/passwd", (b"etc", b"passwd"))),
            (b"//x", (b"/x", (b"x",))),
            (b"a/b", refused),
            (b"a/./b", (b"a/./b", (b"a", b".", b"b"))),
            (b"a/b", (b"a/b", (b"a",))),
            (cwd + b"/x", (b"x", (b"x",))),
            (cwd + b"/x", refused),
        ):
            with self.subTest(raw=raw), self.assertRaises(ContractBreach):
                check(raw, wrong)

    def test_path_list_oracle(self) -> None:
        check = fuzz_inputs.check_path_list
        cases: tuple[tuple[str, object], ...] = (
            ('["a", "b"]', [b"b", b"a"]),
            ('["a", "a"]', [b"a"]),
            ('["a"]', InputError("refused")),
            ('["a"]', ["a"]),
            ("[1]", []),
            ('[""]', [b""]),
            ('["\\ud800"]', [b"?"]),
            ("  ", [b""]),
            ("{}", []),
        )
        for text, wrong in cases:
            with self.subTest(text=text), self.assertRaises(ContractBreach):
                check(text, cast("list[bytes]", wrong))

    def test_display_oracle(self) -> None:
        check = fuzz_inputs.check_display
        for path, rendered in (
            (b"a\nb", "a\nb"),
            (b"a\x1bb", "a\x1bb"),
            (b"a\x7f", "a\x7f"),
            (b"##[x", "##[x"),
            (b"a\\nb", "a\\nb"),
            (b"a\xff", "a\udcff"),
            (b"a\xff", "a?"),
            (b"ab", "a"),
            (b"a\\", "a\\"),
        ):
            line = b"path '" + rendered.encode("utf-8", "replace") + b"'\n"
            with self.subTest(rendered=rendered), self.assertRaises(ContractBreach):
                check(path, rendered, line)
        with self.assertRaises(ContractBreach):
            check(b"a", "a", b"path 'a'\r\n")


class ReadPathListDepthTest(unittest.TestCase):
    """Nesting too deep for the JSON parser is refused as bad input."""

    @unittest.expectedFailure
    def test_deep_nesting_is_an_input_error(self) -> None:
        for opening in ("[", '{"a": '):
            env = {"INPUT_EXTRA_FILES": opening * 1_000_000}
            with self.subTest(opening=opening), self.assertRaises(InputError):
                read_path_list(env, "INPUT_EXTRA_FILES", "extra-files")


if __name__ == "__main__":
    unittest.main()
