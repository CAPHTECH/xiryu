"""The default suite checks SDK contracts without installing any language SDK."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helpers import REPO, requires_cadical, requires_kernel
from native_cli import native_xiryu

SDK = REPO / "sdk"
sys.path.insert(0, str(SDK))
import bridge

CONFIG = SDK / "contracts/payment.json"
PAYMENT = REPO / "examples/conformance/payment/payment.py"


class BridgeContract(unittest.TestCase):
    def test_collection_and_ids(self):
        p = subprocess.run([sys.executable, "-B", SDK / "bridge.py", "list", CONFIG],
                           env=dict(os.environ, XIRYU_BIN="must-not-be-started"), capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout), ["second_retry", "reject_third_retry"])
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "suite.json"
            config = json.loads(CONFIG.read_bytes())
            config["plan"] = "cases.json"
            for ids in [[], ["dup", "dup"], [""], ["xiryu:action-coverage"]]:
                config["require_action_coverage"] = True
                path.write_text(json.dumps(config))
                (path.parent / "cases.json").write_text(json.dumps(dict(
                    schema="xiryu-test-plan/v1", domain="workflow", cases=[dict(id=i) for i in ids])))
                with self.assertRaises(ValueError):
                    bridge.load(path)
            path.write_text(json.dumps(dict(config, whole_plan=False)))
            with self.assertRaisesRegex(ValueError, "explicit whole_plan"):
                bridge.load(path)

    def test_conflicting_evidence_never_passes(self):
        ids = ["first", "second"]
        rows = [dict(id=i, status="PASS") for i in ids]
        base = dict(schema="xiryu-conformance/v1", status="CONFORMS", exit_code=0,
                    plan=dict(results=rows), violation=None)
        for fields in [dict(schema="xiryu-conformance/v999"), dict(exit_code=1),
                       dict(status="UNKNOWN"), dict(violation={"episode": 0})]:
            with self.assertRaises(ValueError):
                bridge.normalize(ids, 0, dict(base, **fields), [])
        for changed in [rows[:1], rows[::-1], rows[:1]*2,
                        [rows[0], dict(rows[1], status="NEW_STATUS")],
                        [rows[0], dict(rows[1], status="NOT_RUN")]]:
            with self.assertRaises(ValueError):
                bridge.normalize(ids, 0, dict(base, plan=dict(results=changed)), [])

    @requires_cadical
    @requires_kernel
    def test_plan_wide_acceptance_and_coverage(self):
        config, ids = bridge.load(CONFIG)
        # Both cases probe the same action. Only the second reaches a successful application.
        plan = json.loads(Path(config["plan"]).read_bytes())
        plan["cases"][0].update(purpose="probe", steps=plan["cases"][0]["steps"][:3])
        plan["cases"][1]["steps"] = plan["cases"][1]["steps"][:3]
        with tempfile.TemporaryDirectory(prefix="xiryu test ") as td:
            plan_path = Path(td) / "plan with spaces.json"
            plan_path.write_text(json.dumps(plan))
            driver = Path(td) / "driver with spaces.py"
            driver.write_text("""import sys
sys.path.insert(0, sys.argv[1])
from payment import payment
from stdio_driver import serve
reset, step, snapshot = payment()
episode = 0
def start():
    global episode
    episode += 1
    reset()
def request(name):
    if episode == 1 and name == 'retry_gateway_timeout':
        return 'rejected', None
    return step(name)
serve(start, request, snapshot)
""")
            target = [sys.executable, "-B", str(driver), str(PAYMENT.parent)]
            config["plan"] = str(plan_path)
            from unittest.mock import patch
            with patch.dict(os.environ, XIRYU_BIN=str(native_xiryu())):
                report = bridge.run(config, ids, target)
                self.assertEqual(report["status"], "CONFORMS")
                config["require_action_coverage"] = True
                report = bridge.run(config, ids, target)
                self.assertEqual([r["status"] for r in report["cases"].values()],
                                 ["PASS", "PASS", "COVERAGE_INSUFFICIENT"])
                plan["cases"].pop()
                plan_path.write_text(json.dumps(plan))
                report = bridge.run(config, ids[:1], target)
                self.assertIn("NEVER_APPLIED", report["cases"][ids[0]]["message"])

    @requires_cadical
    @requires_kernel
    def test_rejected_probe_before_undriven_step(self):
        from unittest.mock import patch
        config, ids = bridge.load(CONFIG)
        plan = json.loads(Path(config["plan"]).read_bytes())
        probe = plan["cases"][1]
        plan["cases"] = [probe]
        probe["steps"] = probe["steps"][:3] + [{"action": "pass_fraud_check"}]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XIRYU_BIN=str(native_xiryu())):
            spec = Path(config["spec"]).read_text().replace(
                "transition pass_fraud_check:", "#: x.conformance.role: env\ntransition pass_fraud_check:")
            config.update(spec=str(Path(tmp)/"env.dsl"), plan=str(Path(tmp)/"probe.json"))
            Path(config["spec"]).write_text(spec)
            Path(config["plan"]).write_text(json.dumps(plan))
            for args, status, reason in [(["1", "reject_all"], "CONFORMANCE_VIOLATED", "NEVER_APPLIED"),
                                         (["2"], "INCOMPLETE", "UNDRIVEN_ENV")]:
                report = bridge.run(config, ids[1:], [sys.executable, "-B", str(PAYMENT), *args])
                case = report["cases"][ids[1]]
                self.assertEqual((report["status"], case["status"]), (status, status))
                self.assertIn(reason, case["message"])

    def test_only_permitted_observations_are_displayed(self):
        row = dict(id="sample", status="CONFORMANCE_VIOLATED", reason="ENABLED_REJECTED")
        violation = dict(episode=0, reason_code=row["reason"], step=4,
                         log=[dict(action="retry", detail="secret")],
                         observed={"count": 1, "email": "secret"})
        report = dict(schema="xiryu-conformance/v1", exit_code=1, status=row["status"],
                      plan=dict(results=[row]), violation=violation, command=["secret"])
        output = bridge.normalize(["sample"], 1, report, ["count"])
        self.assertNotIn("secret", json.dumps(output))
        self.assertIn("step=4 retry count=1", output["cases"]["sample"]["message"])

    def test_sigterm_during_startup_terminates_child(self):
        import signal
        from unittest.mock import MagicMock, patch

        config, ids = bridge.load(CONFIG)
        prev = signal.getsignal(signal.SIGTERM)
        child = MagicMock()
        child.__enter__.return_value = child
        child.__exit__.return_value = False
        child.returncode = -signal.SIGTERM

        def fake_popen(*_args, **_kwargs):
            handler = signal.getsignal(signal.SIGTERM)
            self.assertIsNot(handler, prev)
            handler(signal.SIGTERM, None)
            return child

        with patch("bridge.subprocess.Popen", side_effect=fake_popen):
            with self.assertRaises(TimeoutError):
                bridge.run(config, ids, [sys.executable, "-B", str(PAYMENT)])
        child.terminate.assert_called_once()
        child.communicate.assert_not_called()
        self.assertIs(signal.getsignal(signal.SIGTERM), prev)
