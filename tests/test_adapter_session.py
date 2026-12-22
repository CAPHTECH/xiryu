"""Run the existing payment service through the serial adapter workflow models."""
import subprocess
import sys
import unittest

from helpers import REPO, requires_cadical, requires_kernel


class AdapterSession(unittest.TestCase):
    @requires_cadical
    @requires_kernel
    def test_payment_exchange_order(self):
        result = subprocess.run([sys.executable, "-B", REPO / "research/project-adapter/check.py"],
                                cwd=REPO, text=True, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(sum(" VERIFIED " in line for line in lines), 2)
        self.assertEqual(sum(line.startswith("SATISFIED ") for line in lines), 4)
        self.assertEqual(sum(line.endswith(" UNSATISFIED") for line in lines), 5)
        self.assertTrue(lines[-1].startswith("without_guard VIOLATION "))
        self.assertTrue(lines[-1].endswith("reject_required report_success"))

    @requires_cadical
    @requires_kernel
    def test_optional_contracts(self):
        result = subprocess.run([sys.executable, "-B", REPO / "research/project-adapter/review.py"],
                                cwd=REPO, text=True, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertIn("arguments.dsl VERIFIED declarative+tv+explore", lines)
        self.assertIn("evidence.dsl VERIFIED declarative+tv+explore", lines)
        self.assertIn("evidence.dsl coverage,determinism,scc PASS", lines)
        self.assertIn("evidence.dsl commutativity,idempotence PASS", lines)
        self.assertIn("narrow VERIFIED credit UNSATISFIED", lines)
        self.assertIn("arguments.dsl UNSATISFIED 6", lines)
        self.assertIn("evidence.dsl UNSATISFIED 11", lines)
        self.assertEqual(sum(line.startswith("VIOLATION ") for line in lines), 4)
