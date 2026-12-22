"""Exercise the diagnostic using xiryu's workflow, protocol and conformance surfaces."""
import json
import subprocess
import sys
import unittest

from helpers import REPO, requires_cadical, requires_kernel


class SelfRelations(unittest.TestCase):
    @requires_cadical
    @requires_kernel
    def test_mixed_report(self):
        proc = subprocess.run([sys.executable, "-B", REPO / "selftest/relations/check.py"],
                              cwd=REPO, capture_output=True, text=True, timeout=90)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["old_source"], "controlled")
        self.assertEqual(result["old_report"], ["observed", "CONFLICT", "VIOLATION"])
        self.assertEqual(result["current_report"], ["model", "AGREE_ON_CHECKED", "VIOLATION"])
        self.assertEqual(result["no_measurement"], ["coverage", "UNCHECKED", "VERIFIED"])
        self.assertEqual(result["constrained"], ["checked", "AGREE_ON_CHECKED", "VERIFIED"])
        self.assertEqual(result["no_model"], ["checked", "AGREE_ON_CHECKED", "UNMODELED"])
