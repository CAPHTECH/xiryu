"""`xiryu-proof/tt_difftest.py --model A.lean B.lean ...`: the model files are combined into one
Lean file. Lean accepts `import` only at the start of a file, so the header imports of every file
must be hoisted to the top (deduplicated) instead of ending up in the middle (issue #41, item 3).
Pure Python: the end-to-end run with `lean` is documented in xiryu-proof/TT_MODEL_GAP.md §3."""
import importlib.util
import unittest

from helpers import REPO

_SPEC = importlib.util.spec_from_file_location("tt_difftest", REPO / "xiryu-proof" / "tt_difftest.py")
tt_difftest = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tt_difftest)


def import_lines_after_header(text):
    """`import` commands that are not in the leading header (Lean rejects these)."""
    _imports, rest = tt_difftest.split_lean_header(text)
    _, after = tt_difftest.split_lean_header(rest)  # the hoisted imports are gone from `rest`
    return [ln for ln in after.splitlines() if ln.lstrip().startswith("import ")]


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


if __name__ == "__main__":
    unittest.main()
