"""The native `xiryu` binary still prints its goldens (tests/golden/, Issue #137 Phase 1a).

Each corpus runs every case through the native binary and compares exit code and output with the
stored golden at the level the golden was harvested at (see tests/golden/regen.py). A missing
native binary fails the test; it is never skipped. Regenerate with
`python3 tests/golden/regen.py --harvest` (it refuses while xiryu.py and the native binary disagree).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "golden"))
import regen  # noqa: E402


class GoldenTest(unittest.TestCase):
    def check(self, corpus: str) -> None:
        native = regen.find_native_xiryu()
        problems = regen.check_corpus(corpus, native)
        self.assertEqual(problems, [], f"{len(problems)} golden mismatches in {corpus}:\n" + "\n".join(problems[:20]))

    def test_messages(self) -> None:
        self.check("messages")

    def test_maps(self) -> None:
        self.check("maps")

    def test_quantifiers(self) -> None:
        self.check("quantifiers")

    def test_extract(self) -> None:
        self.check("extract")

    def test_examples(self) -> None:
        self.check("examples")

    def test_declarative(self) -> None:
        self.check("declarative")

    def test_every_corpus_has_a_test(self) -> None:
        helpers = {"every_corpus_has_a_test", "normalization"}
        tested = {n[len("test_"):] for n in dir(self) if n.startswith("test_")} - helpers
        self.assertEqual(tested, set(regen.CORPORA))

    def test_normalization(self) -> None:
        tmp = Path("/x/tmpdir")
        self.assertEqual(regen.normalize(f"{tmp}/a.xry:3 in 0.25s", tmp), "<TMP>/a.xry:3 in <T>s")
        self.assertEqual(regen.normalize(f"{regen.REPO}/examples/a.xry", None), "<REPO>/examples/a.xry")
        self.assertEqual(regen.tagged_lines("[xiryu] Result: VIOLATION\n  Step 0: a\n[xiryu] Scope: x\n"),
                         ["[xiryu] Result: VIOLATION", "[xiryu] Scope: x"])


if __name__ == "__main__":
    unittest.main()
