"""The outer success requires the inner CLI to report both success and failure correctly."""
import json
from pathlib import Path
import shlex
import sys
import tempfile
import unittest

from helpers import REPO
from native_cli import native_xiryu, run_native

ROOT = REPO / "selftest"
FLOW = ROOT / "conformance"


class SelfConformance(unittest.TestCase):
    def test_payment(self):
        spec = FLOW / "requirements.dsl"
        for args in (["check"], ["capability", "--capability", "run_normal",
                                "--capability", "run_one_retry"]):
            p = run_native([*args, "--domain", "workflow", spec])
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        with tempfile.TemporaryDirectory() as directory:
            cmd = shlex.join([sys.executable, "-B", str(FLOW / "driver.py"), "observe",
                              str(native_xiryu()), directory])
            p = run_native(["conformance", "--domain", "workflow", spec, FLOW / "observation.toml",
                            "--plan", FLOW / "plan.json", "--check-properties", "--cmd", cmd,
                            "--timeout", "40", "--json"])
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(json.loads(p.stdout)["status"], "CONFORMS")
            for name in ("run_normal", "run_one_retry"):
                report = json.loads((Path(directory) / (name + ".json")).read_bytes())
                events = (Path(directory) / (name + ".log")).read_text().splitlines()
                self.check_payment(name, report, events)
                with self.assertRaisesRegex(AssertionError, "operation order"):
                    self.check_payment(name, report, events + ["reset"])

    def check_payment(self, name, report, events):
        prefix = ["reset", "submit_payment", "dispatch_async_checks"] + ["retry_gateway_timeout"] * 2
        normal = name == "run_normal"
        self.assertEqual(events, prefix * 2 + ["retry_gateway_timeout"] if normal else prefix, "operation order")
        rows = report["plan"]["results"]
        self.assertEqual([r["id"] for r in rows], ["second_retry", "reject_third_retry"])
        self.assertEqual([r["status"] for r in rows], ["PASS", "PASS"] if normal
                         else ["CONFORMANCE_VIOLATED", "NOT_RUN"])
        self.assertEqual((report["status"], report["exit_code"]),
                         ("CONFORMS", 0) if normal else ("CONFORMANCE_VIOLATED", 1))
        self.assertEqual([report["stats"][k] for k in ("episodes", "steps", "applied", "rejected")],
                         [2, 9, 8, 1] if normal else [1, 4, 3, 1])
        if not normal:
            v = report["violation"]
            self.assertEqual((v["reason_code"], v["step"], v["log"][-1]["action"], v["observed"]["auth_retries"]),
                             ("ENABLED_REJECTED", 4, "retry_gateway_timeout", 1))


if __name__ == "__main__":
    unittest.main()
