"""Regression check for the #381 multi-runtime v1->v2 contract gate evaluation harness."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel

EVAL_DIR = REPO / "research" / "contract-gate-v2"
RUN_EVAL = EVAL_DIR / "run_eval.py"
RESULTS = EVAL_DIR / "results.json"
XIRYU = REPO / "xiryu-forge-rs" / "target" / "release" / "xiryu"


class ContractGateEvalTest(unittest.TestCase):
    def test_recorded_artifacts_and_schema(self) -> None:
        for name in ("PROTOCOL.md", "README.md", "RESULTS.md", "results.json", "run_eval.py"):
            self.assertTrue((EVAL_DIR / name).is_file(), f"missing {name}")
        data = json.loads(RESULTS.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], "xiryu-contract-gate-eval/v1")
        self.assertEqual(
            [s["scenario"] for s in data["scenarios"]],
            [
                "C1_unauthorized_relaxation",
                "C2_asymmetric_code_only",
                "C3_asymmetric_spec_only",
                "C4_log_schema_drift",
                "C5_benign_refactor_noise",
            ],
        )

    @requires_cadical
    @requires_kernel
    def test_reproduces_arm_a_and_arm_b_verdicts(self) -> None:
        expected = json.loads(RESULTS.read_text(encoding="utf-8"))["scenarios"]
        proc = subprocess.run(
            [sys.executable, "-B", str(RUN_EVAL), "--xiryu", str(XIRYU), "--skip-codegraphen"],
            cwd=REPO,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        actual = json.loads(proc.stdout)["scenarios"]
        self.assertEqual(len(actual), len(expected))
        for exp, act in zip(expected, actual):
            with self.subTest(scenario=exp["scenario"]):
                self.assertEqual(act["scenario"], exp["scenario"])
                self.assertEqual(act["arm_a"]["exit_code"], exp["arm_a"]["exit_code"])
                self.assertEqual(act["arm_a"]["detected"], exp["arm_a"]["detected"])
                self.assertEqual(act["arm_b"]["exit_code"], exp["arm_b"]["exit_code"])
                self.assertEqual(act["arm_b"]["detected"], exp["arm_b"]["detected"])
                self.assertEqual(act["arm_b"]["result"], exp["arm_b"]["result"])
                self.assertEqual(act["arm_b"]["checks"], exp["arm_b"]["checks"])


if __name__ == "__main__":
    unittest.main()
