"""`xiryu-proof/tt_difftest.py --model A.lean B.lean ...`: the model files are combined into one
Lean file. Lean accepts `import` only at the start of a file, so the header imports of every file
must be hoisted to the top (deduplicated) instead of ending up in the middle (issue #41, item 3).
Pure Python: the end-to-end run with `lean` is documented in xiryu-proof/TT_MODEL_GAP.md §3."""
import importlib.util
import subprocess
import unittest
from unittest import mock

from helpers import REPO

_SPEC = importlib.util.spec_from_file_location("tt_difftest", REPO / "xiryu-proof" / "tt_difftest.py")
tt_difftest = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tt_difftest)


def import_lines_after_header(text):
    """`import` commands that are not in the leading header (Lean rejects these)."""
    _imports, rest = tt_difftest.split_lean_header(text)
    _, after = tt_difftest.split_lean_header(rest)  # the hoisted imports are gone from `rest`
    return [ln for ln in after.splitlines() if ln.lstrip().startswith("import ")]


class BoundedProgramsTest(unittest.TestCase):
    def test_all_bounded_cli_cases_reach_the_lean_converter(self):
        programs, skipped = tt_difftest.extract_rust_tests(REPO / "xiryu-kernel/tests/tt_cli/bounded.rs")
        self.assertEqual(skipped, 0)
        self.assertEqual(len(programs), 12)  # distinct programs, including the negative cases
        for program in programs:
            with self.subTest(program=program):
                parsed = tt_difftest.parse_program(program)
                self.assertEqual(parsed[0], "ok")
                self.assertEqual(len(parsed[1]), 1)
                _, unbound, overflow = tt_difftest.convert(parsed[1])
                self.assertFalse(unbound)
                self.assertFalse(overflow)


class MergeModelSourcesTest(unittest.TestCase):
    A = "/- model A\n  /- nested -/ -/\n-- note\nimport Lean\n\nnamespace TT\ndef a := 1\nend TT\n"
    B = "/-! B -/\nimport Lean\nimport Std -- why\nnamespace TT\ndef b := a\nend TT\n"

    def test_imports_hoisted_and_deduplicated(self):
        merged = tt_difftest.merge_model_sources([self.A, self.B])
        self.assertTrue(merged.startswith("import Lean\nimport Std\n"), merged)
        self.assertEqual(merged.count("import Lean"), 1, merged)
        self.assertEqual(merged.count("import Std"), 1, merged)
        imports, rest = tt_difftest.split_lean_header(merged)
        self.assertEqual(imports, ["Lean", "Std"])
        self.assertNotIn("import ", rest)
        # bodies and comments are kept, in file order
        for frag in ("/- model A", "/- nested -/", "-- note", "def a := 1", "/-! B -/", "def b := a"):
            self.assertIn(frag, merged)
        self.assertLess(merged.index("def a := 1"), merged.index("def b := a"))

    def test_naive_concatenation_would_misplace_the_second_import(self):
        # what the script did before: plain concatenation
        naive = "".join(t.rstrip("\n") + "\n" for t in (self.A, self.B))
        self.assertEqual(import_lines_after_header(naive), ["import Lean", "import Std -- why"])
        self.assertEqual(import_lines_after_header(tt_difftest.merge_model_sources([self.A, self.B])), [])

    def test_single_file_unchanged_apart_from_header(self):
        merged = tt_difftest.merge_model_sources([self.A])
        self.assertEqual(tt_difftest.split_lean_header(merged)[0], ["Lean"])
        self.assertTrue(merged.rstrip("\n").endswith("end TT"))

    def test_shipped_model_and_an_extra_file(self):
        model = (REPO / "xiryu-proof" / "XiryuTTSoundness.lean").read_text(encoding="utf-8")
        extra = "import Lean\nnamespace TT\n#check checkProgramImpl\nend TT\n"
        merged = tt_difftest.merge_model_sources([model, extra])
        self.assertEqual(tt_difftest.split_lean_header(merged)[0], ["Lean"])
        self.assertEqual(import_lines_after_header(merged), [])
        self.assertTrue(merged.rstrip("\n").endswith("end TT"))

    def test_prelude_and_unterminated_comment_are_errors(self):
        with self.assertRaises(ValueError):
            tt_difftest.merge_model_sources([self.A, "prelude\nimport Init.Core\n"])
        with self.assertRaises(ValueError):
            tt_difftest.merge_model_sources(["/- open comment\nimport Lean\n"])


class ReviewRegression48Test(unittest.TestCase):
    """Independent review of PR #48."""

    def test_import_with_trailing_comments_and_several_modules(self):
        a = "import Lean /- why -/\nimport Std.Data Init -- two\nnamespace TT\ndef a := 1\nend TT\n"
        b = "import Lean/- glued -/\nnamespace TT\ndef b := a\nend TT\n"
        imports, rest = tt_difftest.split_lean_header(a)
        self.assertEqual(imports, ["Lean", "Std.Data", "Init"])
        self.assertIn("/- why -/", rest)
        merged = tt_difftest.merge_model_sources([a, b])
        self.assertEqual(tt_difftest.split_lean_header(merged)[0], ["Lean", "Std.Data", "Init"])
        self.assertEqual(import_lines_after_header(merged), [])

    def test_failing_lean_file_yields_no_results(self):
        fake = subprocess.CompletedProcess(["lean"], 1, stdout="R 0 false false\n", stderr="error: unknown identifier\n")
        with mock.patch.object(tt_difftest.subprocess, "run", return_value=fake), \
                mock.patch.object(tt_difftest.Path, "write_text", return_value=0):
            res, out = tt_difftest.run_lean_batch("", "", [(0, "[]")], "/nonexistent/x.lean", "/", 5)
        self.assertEqual(res, {})
        self.assertIn("LEAN EXIT 1", out)
        ok = subprocess.CompletedProcess(["lean"], 0, stdout="R 0 false false\n", stderr="")
        with mock.patch.object(tt_difftest.subprocess, "run", return_value=ok), \
                mock.patch.object(tt_difftest.Path, "write_text", return_value=0):
            res, _ = tt_difftest.run_lean_batch("", "", [(0, "[]")], "/nonexistent/x.lean", "/", 5)
        self.assertEqual(res, {0: (False, False)})

    def test_rust_without_verdict_is_never_agreement(self):
        f = tt_difftest.rust_no_verdict_kind
        self.assertIsNone(f("reject", False))
        self.assertIsNone(f("accept", True))
        for rust in ("crash(2)", "timeout", "crash(-11)", "crash(101)"):
            self.assertEqual(f(rust, False), "RUST-NO-VERDICT", rust)
        self.assertEqual(f("crash(-6)", False), "rust-abort (known: stack overflow)")
        self.assertEqual(f("crash(-6)", True), "RUST-NO-VERDICT")


if __name__ == "__main__":
    unittest.main()
