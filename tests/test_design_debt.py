"""Exercise the checkout's relational example without requiring HigherGraphen."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class DesignDebt(unittest.TestCase):
    def run_example(self, *cases):
        script = Path(__file__).resolve().parents[1] / "examples/design_debt/relational/test_relational.py"
        result = subprocess.run([sys.executable, "-B", str(script), *cases], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_frontend_contract(self):
        self.run_example("Relational.test_crlf", "Relational.test_swapped_roles",
                         "Relational.test_revoke_regression")

    def test_scenario_reports(self):
        script = Path(__file__).resolve().parents[1] / "examples/design_debt/scenarios/review.py"
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run([sys.executable, "-B", str(script), str(Path(tmp) / "reports")],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            folder = Path(tmp) / "reports"
            reports = json.loads((folder / "regret.json").read_text())
            base = reports["base"]
            self.assertEqual(base["worst"], dict(defer=18, roles_only=15, capture=8, staged=6,
                                                  audit_only=11, full=12))
            self.assertEqual(base["choices"], ["staged"])
            self.assertEqual(base["regrets"]["staged"]["unchanged"], 4)
            self.assertEqual(base["costs"]["full"]["external"]["removal"], 4)
            self.assertEqual(base["questions"]["need_roles"]["reduction"], 4)
            self.assertEqual(reports["cheap_migration"]["choices"], ["capture"])
            self.assertCountEqual(reports["little_history_value"]["choices"], ["roles_only", "staged"])
            strict = reports["mandatory_history"]
            self.assertEqual(strict["excluded"]["defer"], ["audit", "enterprise"])
            self.assertNotIn("defer", strict["worst"])
            self.assertEqual(strict["best"]["unchanged"], 0)

    def test_relational_suite(self):
        self.run_example()
