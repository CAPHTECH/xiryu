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
        helpers = {"every_corpus_has_a_test", "normalization", "windows_normalization", "stable_level"}
        tested = {n[len("test_"):] for n in dir(self) if n.startswith("test_")} - helpers
        self.assertEqual(tested, set(regen.CORPORA))

    def test_normalization(self) -> None:
        tmp = Path("/x/tmpdir")
        self.assertEqual(regen.normalize(f"{tmp}/a.xry:3 in 0.25s", tmp), "<TMP>/a.xry:3 in <T>s")
        self.assertEqual(regen.normalize(f"{regen.REPO}/examples/a.xry", None), "<REPO>/examples/a.xry")
        self.assertEqual(regen.tagged_lines("[xiryu] Result: VIOLATION\n  Step 0: a\n[xiryu] Scope: x\n"),
                         ["[xiryu] Result: VIOLATION", "[xiryu] Scope: x"])

    def test_windows_normalization(self) -> None:
        # Lines the native binary printed on the Windows CI runner (run 49506825435), normalized with the
        # Windows rules on any OS: CRLF, the temporary directory (8.3 short name, JSON-escaped), a relative
        # path in a JSON string, and the OS error text.
        tmp = r"C:\Users\RUNNER~1\AppData\Local\Temp\xiryu-golden-yhcq0558"
        for got, want in (
            ('{"spec":"C:\\\\Users\\\\RUNNER~1\\\\AppData\\\\Local\\\\Temp\\\\xiryu-golden-yhcq0558\\\\v.xry"}\r\n',
             '{"spec":"<TMP>/v.xry"}\n'),
            ('{"spec":"examples\\\\declarative\\\\order_starvation.dsl","detail":"a\\nb"}',
             '{"spec":"examples/declarative/order_starvation.dsl","detail":"a\\nb"}'),
            (f"[xiryu] ERROR: cannot read {tmp}\\none.xry: The system cannot find the file specified.\r\n",
             "[xiryu] ERROR: cannot read <TMP>/none.xry: <OS-ERROR>\n"),
        ):
            self.assertEqual(regen.normalize(got, tmp, nt=True), want)
        # The same error as stored from Linux / macOS (with Rust's suffix or without).
        for text in ("cannot include 'm.xry': No such file or directory",
                     "cannot include 'm.xry': No such file or directory (os error 2)",
                     "cannot include 'm.xry': The system cannot find the file specified."):
            self.assertEqual(regen.normalize(text, None, nt=False), "cannot include 'm.xry': <OS-ERROR>")
        # Only after `: ` and at the end of the message: other text is left alone.
        self.assertEqual(regen.normalize("Permission denied by policy", None), "Permission denied by policy")

    def test_stable_level(self) -> None:
        run = lambda rc, out: {"rc": rc, "stdout": out, "stderr": "", "files": {}}  # noqa: E731
        a = run(1, "[xiryu] Result: VIOLATION\n  Step 0: x=1\n")
        same = run(1, "[xiryu] Result: VIOLATION\n  Step 0: x=1\n")
        other = run(1, "[xiryu] Result: VIOLATION\n  Step 0: x=2\n")
        self.assertEqual(regen.stable_level(a, [same, same, same], True), "exact")
        # One configuration of several printing another trace is enough to store the case below `exact`.
        self.assertEqual(regen.stable_level(a, [same, other, same], True), "tagged")
        self.assertIsNone(regen.stable_level(a, [same, run(3, "")], True))
        self.assertGreaterEqual(len(regen.PERTURBATIONS), 3)
        self.assertNotIn(regen.CHECK_PERTURBATION, regen.PERTURBATIONS)


if __name__ == "__main__":
    unittest.main()
