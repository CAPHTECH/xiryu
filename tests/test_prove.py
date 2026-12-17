"""`prove` (xiryu-tt) through the native `xiryu` (Issue #137 P2b: no longer in xiryu-forge/delegate.py): positive case and ill-typed / malformed proofs that must be REJECTED."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import FIXTURES, REPO, requires_tt, result_line, run_xiryu
from native_cli import native_xiryu

# fixture -> substring the kernel's rejection reason must contain
NEGATIVE = {
    "tt_wrong_proof_term.xrytt": "REJECTED [add_zero_right_bad]: Type mismatch",
    "tt_false_equation.xrytt": "REJECTED [one_plus_zero_is_zero]: Type mismatch",
    "tt_unknown_identifier.xrytt": "Unbound var: mul",
    "tt_malformed.xrytt": "Parse error",
}


@requires_tt
class ProveTest(unittest.TestCase):
    def test_positive_example(self):
        proc = run_xiryu("prove", "examples/poc_theorem/add_zero.xrytt")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
        self.assertIn("QED [add_zero_right]", proc.stdout)

    def test_true_equation_control(self):
        """Control for the false-equation case: add 1 0 = 1 holds by Refl."""
        proc = run_xiryu("prove", str(FIXTURES / "tt_true_equation.xrytt"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
        self.assertIn("QED [one_plus_zero_is_one]", proc.stdout)

    def test_negative_fixtures_rejected(self):
        for name, reason in NEGATIVE.items():
            with self.subTest(fixture=name):
                proc = run_xiryu("prove", str(FIXTURES / name))
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "REJECTED")
                self.assertIn(reason, proc.stdout)
                self.assertNotIn("ALL THEOREMS QED", proc.stdout)

    def test_earlier_qed_lines_and_normalization_hint_shown_on_failure(self):
        proof = (
            "(def add (-> Nat Nat Nat)\n"
            "  (Lam ((x Nat) (y Nat)) (NatRec (Lam _ Nat Nat) y (Lam ((_ Nat) (ih Nat)) (Succ ih)) x)))\n"
            "(def two_plus_two (Eq Nat (App add 2 2) 5) (Refl Nat 5))\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad.xrytt"
            p.write_text(proof)
            proc = run_xiryu("prove", str(p))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "REJECTED")
        self.assertIn("QED [add]", proc.stdout)
        self.assertIn("REJECTED [two_plus_two]: Type mismatch:", proc.stdout)
        self.assertIn("(normalizes to: (Eq Nat 4 5))", proc.stdout)

    def test_proof_without_definitions_is_error_not_verified(self):
        """#74: an empty / whitespace-only / comment-only proof (or an empty stdin) checked no
        theorem, so `prove` stops with ERROR (exit 2) and no verdict, never VERIFIED."""
        msg = "[xiryu] ERROR: xiryu-tt stopped without a verdict (exit 2): ERROR: no definitions to check (no verdict)\n"
        with tempfile.TemporaryDirectory() as tmp:
            for label, src in (("empty", ""), ("whitespace", "  \n\t\n"), ("comment", "; no theorem\n;; (def a Nat Zero)\n")):
                with self.subTest(input=label):
                    p = Path(tmp) / f"{label}.xrytt"
                    p.write_text(src)
                    proc = run_xiryu("prove", str(p))
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertEqual(proc.stdout, "")
                    self.assertEqual(proc.stderr, msg)
            # near-miss twin: the same comment followed by one def is VERIFIED
            p = Path(tmp) / "one.xrytt"
            p.write_text("; no theorem\n(def a Nat Zero)\n")
            proc = run_xiryu("prove", str(p))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
        if sys.platform != "win32":
            proc = subprocess.run(
                [str(native_xiryu()), "prove", "/dev/stdin"],
                cwd=REPO, input="", capture_output=True, text=True, encoding="utf-8", timeout=120,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertEqual(proc.stdout, "")
            self.assertEqual(proc.stderr, msg)


if __name__ == "__main__":
    unittest.main()
