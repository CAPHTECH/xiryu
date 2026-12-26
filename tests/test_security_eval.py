"""Smoke test ensuring the reproducible security evaluation harness
(`research/security-eval/run_eval.py`) matches its recorded categories (Issue #406)."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel

XIRYU_BIN = REPO / "xiryu-forge-rs" / "target" / "release" / "xiryu"
HARNESS = REPO / "research" / "security-eval" / "run_eval.py"


@requires_cadical
@requires_kernel
class SecurityEvalTest(unittest.TestCase):
    def test_security_eval_harness_matches_expected_outcomes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "results.json"
            proc = subprocess.run(
                [sys.executable, "-B", str(HARNESS), "--xiryu", str(XIRYU_BIN), "--out", str(out)],
                cwd=str(REPO),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            doc = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(doc["schema"], "xiryu-security-eval/v1")
            s = doc["summary"]
            self.assertTrue(s["all_matched"])
            self.assertEqual((s["defects_detected"], s["defects_total"]), (9, 9))
            self.assertEqual((s["fail_closed_refused"], s["fail_closed_total"]), (2, 2))
            self.assertEqual((s["benign_false_alarms"], s["benign_total"]), (0, 4))
            self.assertEqual((s["blind_spots_missed_by_design"], s["blind_spots_total"]), (3, 3))


if __name__ == "__main__":
    unittest.main()
