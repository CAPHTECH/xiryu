"""`prove` (xiryu-tt): positive case and ill-typed / malformed proofs that must be REJECTED."""
import tempfile
import unittest
from pathlib import Path

from helpers import FIXTURES, requires_tt, result_line, run_cli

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
        proc = run_cli("prove", "examples/poc_theorem/add_zero.xrytt")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
        self.assertIn("QED [add_zero_right]", proc.stdout)

    def test_true_equation_control(self):
        """Control for the false-equation case: add 1 0 = 1 holds by Refl."""
        proc = run_cli("prove", str(FIXTURES / "tt_true_equation.xrytt"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
        self.assertIn("QED [one_plus_zero_is_one]", proc.stdout)

    def test_negative_fixtures_rejected(self):
        for name, reason in NEGATIVE.items():
            with self.subTest(fixture=name):
                proc = run_cli("prove", str(FIXTURES / name))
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
            proc = run_cli("prove", str(p))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "REJECTED")
        self.assertIn("QED [add]", proc.stdout)
        self.assertIn("REJECTED [two_plus_two]: Type mismatch:", proc.stdout)
        self.assertIn("(normalizes to: (Eq Nat 4 5))", proc.stdout)


if __name__ == "__main__":
    unittest.main()
