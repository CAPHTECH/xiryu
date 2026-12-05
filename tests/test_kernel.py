"""xiryu-kernel (DRAT checker) called directly, plus the runner's handling of its verdict."""
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import KERNEL_BIN, requires_cadical, requires_kernel, speaks_protocol

# UNSAT, but the empty clause is NOT derivable by unit propagation alone.
UNSAT_CNF = "p cnf 2 4\n1 2 0\n1 -2 0\n-1 2 0\n-1 -2 0\n"
VALID_PROOF = "1 0\n0\n"
EMPTY_CLAUSE_ONLY = "0\n"
SAT_CNF = "p cnf 2 1\n1 2 0\n"


@requires_kernel
class KernelDirectTest(unittest.TestCase):
    def check(self, cnf: str, drat: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            c, d = Path(tmp) / "f.cnf", Path(tmp) / "p.drat"
            c.write_text(cnf)
            d.write_text(drat)
            return subprocess.run([str(KERNEL_BIN), str(c), str(d)], capture_output=True, text=True)

    def test_valid_proof_accepted(self):
        proc = self.check(UNSAT_CNF, VALID_PROOF)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "VERIFIED (UNSAT)")

    def test_bogus_empty_clause_only_rejected(self):
        proc = self.check(UNSAT_CNF, EMPTY_CLAUSE_ONLY)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("REJECTED", proc.stderr)
        self.assertNotIn("VERIFIED", proc.stdout)

    def test_sat_cnf_with_unsat_proof_rejected(self):
        for proof in (VALID_PROOF, EMPTY_CLAUSE_ONLY):
            with self.subTest(proof=proof):
                proc = self.check(SAT_CNF, proof)
                self.assertEqual(proc.returncode, 1)
                self.assertIn("REJECTED", proc.stderr)
                self.assertNotIn("VERIFIED", proc.stdout)


@requires_cadical
class RunnerTrustsOnlyKernelTest(unittest.TestCase):
    """If the kernel rejects the solver's certificate, the pipeline must report REJECTED."""

    def test_kernel_rejection_propagates(self):
        import runner

        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "fake-kernel"
            fake.write_text(speaks_protocol("#!/bin/sh\necho 'REJECTED: fake' >&2\nexit 1\n"))
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            spec = Path(tmp) / "s.xry"
            spec.write_text("mode bmc\nsteps 1\nvar a\ninit not a\ntrans next.a -> a\nforbid a\n")
            with mock.patch.object(runner, "KERNEL_BIN", fake):
                res = runner.run_pipeline(spec)
        self.assertEqual(res.status, "REJECTED")
        self.assertEqual(res.detail, "REJECTED: fake")


if __name__ == "__main__":
    unittest.main()
