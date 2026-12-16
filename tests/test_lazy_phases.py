"""The test-only Python CNF driver builds phases lazily: validate once, sanity first, then build / solve / discard one
depth at a time, stopping at the first terminal result. Deeper formulas must not be
constructed after an early VIOLATION, VACUOUS or REJECTED."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import requires_cadical, requires_kernel


@requires_cadical
@requires_kernel
class LazyPhaseTest(unittest.TestCase):
    def run_counting(self, text):
        """Run the pipeline and return (result, depths of every per-step CNF built)."""
        import bmc_compiler
        import runner
        from differential import cnf_runner

        built = []
        real = bmc_compiler._build_base_system

        def counting(steps, *args, **kwargs):
            built.append(steps)
            return real(steps, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "s.xry"
            p.write_text(text)
            with mock.patch.object(bmc_compiler, "_build_base_system", counting), \
                 mock.patch.object(runner, "verify_spec", cnf_runner.verify_spec):
                res = runner.run_pipeline(p)
        return res, built

    def test_initial_violation_builds_only_sanity_and_depth_zero(self):
        res, built = self.run_counting("mode bmc\nsteps 40\nvar a\ninit a\nforbid a\n")
        self.assertEqual(res.status, "VIOLATION")
        self.assertEqual(built, [0, 0])  # sanity, depth 0

    def test_violation_at_depth_two(self):
        res, built = self.run_counting(
            "mode induction\nsteps 30\nint n 0..2\ninit n==0\ntrans n==0 -> next.n==1\n"
            "trans n==1 -> next.n==2\ntrans n==2 -> next.n==2\nforbid n==2\n")
        self.assertEqual(res.status, "VIOLATION")
        self.assertEqual(len(res.trace), 3)
        self.assertEqual(built, [0, 0, 1, 2])  # no deeper base case, no inductive step

    def test_vacuous_builds_only_sanity(self):
        res, built = self.run_counting("mode bmc\nsteps 40\nvar a\ninit a\nrule not a\nforbid a\n")
        self.assertEqual(res.status, "VACUOUS")
        self.assertEqual(built, [0])

    def test_ltl_builds_sanity_fair_run_and_one_lasso(self):
        res, built = self.run_counting("mode ltl\nsteps 3\nvar a\ninit not a\ntrans not next.a\neventually a\n")
        self.assertEqual(res.status, "VIOLATION")
        self.assertEqual(built, [0, 3, 3])  # sanity, fair-run existence, property lasso

    def test_ltl_unsatisfiable_fairness_is_vacuous_not_verified(self):
        # `fair a and not a` excludes every run: before the fair-run phase this was
        # "INFINITE-STEP VERIFIED" (exit 0) although `eventually a` is false.
        for mode in ("ltl", "ltl_complete"):
            res, built = self.run_counting(
                f"mode {mode}\nsteps 2\nvar a\nvar b\ninit not a\ntrans not next.a\n"
                "fair b and not b\neventually a\n")
            self.assertEqual(res.status, "VACUOUS", mode)
            self.assertEqual(res.phase, "fair_run", mode)
            self.assertEqual(built, [0, 2], mode)  # no property phase is built

    def test_verified_builds_each_depth_once(self):
        res, built = self.run_counting("mode induction\nsteps 3\nvar a\ninit not a\ntrans next.a -> a\nforbid a\n")
        self.assertEqual(res.status, "VERIFIED")
        self.assertEqual(built, [0, 0, 1, 2, 3, 4])  # sanity, base 0..3, inductive step k=4


if __name__ == "__main__":
    unittest.main()
