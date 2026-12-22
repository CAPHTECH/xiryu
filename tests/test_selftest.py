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
sys.path.insert(0, str(ROOT))
from model import replay, state


class SelfConformance(unittest.TestCase):
    def test_mixed_probe(self):
        # A witness, a probe and an independent undriven action share one plan.
        api = REPO / "examples/api"
        payment = REPO / "examples/conformance/payment"
        doc = json.loads((payment / "plan.json").read_bytes())
        witness, probe = doc["cases"]
        witness["purpose"] = "witness"
        env = {"action": "pass_fraud_check"}
        probe["steps"] = probe["steps"][:3] + [env]
        doc["cases"].append(dict(id="other", purpose="probe", steps=[env]))
        initial = state("ready", witness_unreached=False, witness_passed=False,
                        probe_violation=False, probe_undriven=False,
                        other_undriven=False, global_never=False, exit_one=False, exit_three=False)
        with tempfile.TemporaryDirectory() as tmp:
            spec, plan = Path(tmp)/"mixed.dsl", Path(tmp)/"plan.json"
            spec.write_text((api/"payment_v2_design.dsl").read_text().replace(
                "transition pass_fraud_check:", "#: x.conformance.role: env\ntransition pass_fraud_check:"))
            plan.write_text(json.dumps(doc))
            for action, args in [("reject", ["1", "reject_all"]), ("accept", ["2"])]:
                with self.subTest(action=action):
                    driver = shlex.join([sys.executable, "-B", str(payment/"payment.py"), *args])
                    p = run_native(["conformance", "--domain", "workflow", spec,
                                    api/"payment_diff_obs.toml", "--plan", plan, "--cmd", driver, "--json"])
                    report = json.loads(p.stdout)
                    self.assertEqual(p.returncode, report["exit_code"])
                    rows = [(r["status"], r.get("reason")) for r in report["plan"]["results"]]
                    violation = ("CONFORMANCE_VIOLATED", "NEVER_APPLIED")
                    undriven = ("INCOMPLETE", "UNDRIVEN_ENV")
                    observed = state(report["status"].removeprefix("CONFORMANCE_").lower(),
                                     witness_unreached=rows[0] == ("INCOMPLETE", "PATH_NOT_REACHED"),
                                     witness_passed=rows[0][0] == "PASS",
                                     probe_violation=rows[1] == violation, probe_undriven=rows[1] == undriven,
                                     other_undriven=rows[2] == undriven,
                                     global_never=report["violation"]["reason_code"] == "NEVER_APPLIED",
                                     exit_one=p.returncode == 1, exit_three=p.returncode == 3)
                    replay("attribution", initial, [(action, observed)])

    def test_payment(self):
        spec = FLOW / "requirements.dsl"
        for args in (["check"], ["capability", "--capability", "run_normal",
                                "--capability", "run_one_retry", "--capability", "run_changed_rejection"]):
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
            for name in ("run_normal", "run_one_retry", "run_changed_rejection"):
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
            changed = name == "run_changed_rejection"
            self.assertEqual(v["observed"]["state"], "received" if changed else "gateway_retry")
            self.assertEqual((v["reason_code"], v["step"], v["log"][-1]["action"], v["observed"]["auth_retries"]),
                             ("REJECTED_STATE_CHANGED" if changed else "ENABLED_REJECTED",
                              4, "retry_gateway_timeout", 0 if changed else 1))


if __name__ == "__main__":
    unittest.main()
