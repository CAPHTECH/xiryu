"""Serial native verification must stop submitting CNFs at the first terminal result."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import make_python_exe, requires_cadical, requires_kernel


@requires_cadical
@requires_kernel
class LazyPhaseTest(unittest.TestCase):
    def run_counting(self, text):
        """Observe (variables, clauses) at the solver boundary, in order."""
        import runner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = root / "s.xry"
            p.write_text(text)
            log = root / "headers"
            wrapper = make_python_exe(root, "record", (
                "import subprocess\n"
                "with open(sys.argv[-2], 'rb') as cnf:\n"
                f"    with open({str(log)!r}, 'ab') as out: out.write(cnf.readline())\n"
                f"sys.exit(subprocess.run([{str(runner.find_cadical())!r}, *sys.argv[1:]]).returncode)\n"
            ))
            with mock.patch.dict(os.environ, {"XIRYU_CADICAL": str(wrapper), "XIRYU_FORGE_THREADS": "1"}):
                res = runner.run_pipeline(p)
            return res, [tuple(map(int, line.split()[2:])) for line in log.read_text().splitlines()]

    def test_initial_violation_builds_only_sanity_and_depth_zero(self):
        res, built = self.run_counting("mode bmc\nsteps 40\nvar a\ninit a\nforbid a\n")
        self.assertEqual(res.status, "VIOLATION")
        self.assertEqual(built, [(1, 1), (2, 3)])  # sanity, depth 0

    def test_violation_at_depth_two(self):
        res, built = self.run_counting(
            "mode induction\nsteps 30\nint n 0..2\ninit n==0\ntrans n==0 -> next.n==1\n"
            "trans n==1 -> next.n==2\ntrans n==2 -> next.n==2\nforbid n==2\n")
        self.assertEqual(res.status, "VIOLATION")
        self.assertEqual(len(res.trace), 3)
        self.assertEqual(built, [(3, 5), (4, 7), (7, 14), (10, 21)])  # no deeper base case, no inductive step

    def test_vacuous_builds_only_sanity(self):
        res, built = self.run_counting("mode bmc\nsteps 40\nvar a\ninit a\nrule not a\nforbid a\n")
        self.assertEqual(res.status, "VACUOUS")
        self.assertEqual(built, [(1, 2)])

    def test_ltl_builds_sanity_fair_run_and_one_lasso(self):
        res, built = self.run_counting("mode ltl\nsteps 3\nvar a\ninit not a\ntrans not next.a\neventually a\n")
        self.assertEqual(res.status, "VIOLATION")
        self.assertEqual(built, [(1, 1), (9, 20), (10, 25)])  # sanity, fair-run existence, property lasso

    def test_ltl_unsatisfiable_fairness_is_vacuous_not_verified(self):
        # `fair a and not a` excludes every run: before the fair-run phase this was
        # "INFINITE-STEP VERIFIED" (exit 0) although `eventually a` is false.
        for mode in ("ltl", "ltl_complete"):
            res, built = self.run_counting(
                f"mode {mode}\nsteps 2\nvar a\nvar b\ninit not a\ntrans not next.a\n"
                "fair b and not b\neventually a\n")
            self.assertEqual(res.status, "VACUOUS", mode)
            self.assertEqual(res.phase, "fair_run", mode)
            self.assertEqual(built, [(2, 1), (11, 23)], mode)  # no property phase is built

    def test_verified_builds_each_depth_once(self):
        res, built = self.run_counting("mode induction\nsteps 3\nvar a\ninit not a\ntrans next.a -> a\nforbid a\n")
        self.assertEqual(res.status, "VERIFIED")
        self.assertEqual(built, [(1, 1), (2, 3), (3, 4), (4, 5), (5, 6), (6, 10)])  # sanity, base 0..3, inductive step k=4


if __name__ == "__main__":
    unittest.main()
