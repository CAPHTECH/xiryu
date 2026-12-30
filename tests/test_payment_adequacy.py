"""#470. A successful payment contract is conditional on the model, map and Plan."""
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

from native_cli import REPO, run_native


def event(action, outcome, state, retries=0):
    return (action, outcome, {"state": state, "auth_retries": retries,
                              "risk_passed": False, "gateway_authed": False})


# Independent transcript oracle from payment_v2_design.dsl and plan.json.
# In particular both rejection paths must preserve the preceding state.
RESET = event("reset", None, "received")
SUBMIT = event("submit_payment", "applied", "fraud_screening")
FIRST = [RESET, SUBMIT, event("dispatch_async_checks", "applied", "gateway_retry"),
         event("retry_gateway_timeout", "applied", "gateway_retry", 1)]
SECOND = FIRST + [event("retry_gateway_timeout", "applied", "gateway_retry", 2)]
NORMAL = SECOND + SECOND + [event("retry_gateway_timeout", "rejected", "gateway_retry", 2)]
EARLY_STOP = FIRST + [event("retry_gateway_timeout", "rejected", "gateway_retry", 1)]
DUPLICATE = NORMAL + [RESET, SUBMIT, SUBMIT]
RESTORED = NORMAL + [RESET, SUBMIT, event("submit_payment", "rejected", "fraud_screening")]


class PaymentAdequacy(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("api/payment_v2_design.dsl", "api/payment_diff_obs.toml",
                     "conformance/payment/plan.json", "conformance/payment/payment.py",
                     "conformance/payment/stdio_driver.py"):
            shutil.copyfile(REPO / "examples" / name, self.root / Path(name).name)
        # Observe the same driver replies that cross the stdio boundary, including
        # the failing step (not in the successful prefix of Plan observations).
        self.replace("stdio_driver.py", "        print(json.dumps(reply), flush=True)", '''
        with open("events.jsonl", "a", encoding="utf-8") as log:
            print(json.dumps([request, reply]), file=log)
        print(json.dumps(reply), flush=True)''')
        self.manifest = self.root / "xiryu-contract.toml"
        self.model = '''schema = "xiryu-contract/v1"
name = "payment"
[[contract]]
name = "retry"
spec = "payment_v2_design.dsl"
domain = "workflow"
'''
        self.manifest.write_text(self.model + f'''
[contract.conformance]
cmd = [{json.dumps(sys.executable, ensure_ascii=False)}, "-B", "payment.py"]
obs = "payment_diff_obs.toml"
plan = "plan.json"
''', encoding="utf-8")

    def replace(self, name, old, new):
        path = self.root / name
        source = path.read_text(encoding="utf-8")
        self.assertEqual(source.count(old), 1, name)
        path.write_text(source.replace(old, new), encoding="utf-8")

    def add_duplicate_probe(self):
        path = self.root / "plan.json"
        plan = json.loads(path.read_bytes())
        plan["cases"].append({"id": "duplicate_submit", "purpose": "probe",
                              "steps": [{"action": "submit_payment"}] * 2})
        path.write_text(json.dumps(plan), encoding="utf-8")

    def check_gate(self, expected, exit_code, reason=None):
        log = self.root / "events.jsonl"
        log.unlink(missing_ok=True)
        p = run_native(["contract", "check", "--allow-exec", "--json"], cwd=self.root)
        self.assertEqual(p.returncode, exit_code, p.stdout + p.stderr)
        doc = json.loads(p.stdout)
        status = {0: "PASS", 1: "FAIL", 2: "ERROR"}[exit_code]
        self.assertEqual((doc["result"], doc["exit_code"]), (status, exit_code))
        contract, = doc["contracts"]
        model, *checks = contract["checks"]
        self.assertEqual((model["check"], model["status"]), ("check", "VERIFIED"))
        # docs/evidence-bridge.en.md: only successful runtime checks count.
        grounding = "conformance" if expected and exit_code == 0 else "none"
        self.assertEqual(contract["grounding"]["runtime_grounding"], grounding)
        if expected is None:  # model only
            self.assertEqual(checks, [])
            self.assertFalse(log.exists())
            return
        check, = checks
        self.assertEqual((check["check"], check["status"]), ("conformance", status))
        if exit_code == 2:
            self.assertIn("auth_retries", check["detail"])
            self.assertFalse(log.exists())
            return
        report = check["report"]
        self.assertEqual(report["status"], "CONFORMANCE_VIOLATED" if reason else "CONFORMS")
        self.assertEqual((report["violation"] or {}).get("reason_code"), reason)
        handshake, *events = map(json.loads, log.read_text(encoding="utf-8").splitlines())
        self.assertEqual(handshake[0]["op"], "handshake")
        actual = [(req.get("action", req["op"]), reply.get("outcome"), reply["state"])
                  for req, reply in events]
        self.assertEqual(actual, expected)

    def test_retry_and_duplicate(self):
        path = self.root / "payment.py"
        original = path.read_bytes()
        self.check_gate(NORMAL, 0)
        # M2 and M8 from research/payment-mutation, one mutation at a time.
        self.replace("payment.py", 'st["auth_retries"] < limit', 'st["auth_retries"] < 1')
        self.check_gate(EARLY_STOP, 1, "ENABLED_REJECTED")
        self.add_duplicate_probe()
        self.check_gate(EARLY_STOP, 1, "ENABLED_REJECTED")
        path.write_bytes(original)
        self.check_gate(RESTORED, 0)

        shutil.copyfile(REPO / "examples/conformance/payment/plan.json", self.root / "plan.json")
        self.replace("payment.py", 's == "received"', 's in ("received", "fraud_screening")')
        self.check_gate(NORMAL, 0)
        self.add_duplicate_probe()
        self.check_gate(DUPLICATE, 1, "GUARD_FALSE")
        path.write_bytes(original)
        self.check_gate(RESTORED, 0)

    def test_requirement(self):
        self.add_duplicate_probe()
        self.replace("payment.py", 's == "received"', 's in ("received", "fraud_screening")')
        # Matched controls: same action form, change only the source-state guard.
        self.replace("payment_v2_design.dsl", "transition submit_payment: received -> fraud_screening by customer",
                     "action submit_payment: state == received => next.state == fraud_screening")
        self.check_gate(DUPLICATE, 1, "GUARD_FALSE")
        self.replace("payment_v2_design.dsl", "state == received =>",
                     "(state == received or state == fraud_screening) =>")
        self.check_gate(DUPLICATE, 0)

    def test_unmapped_and_not_requested(self):
        self.check_gate(NORMAL, 0)
        self.replace("payment_diff_obs.toml", 'auth_retries = "$.auth_retries"', "")
        self.check_gate([], 2)
        self.manifest.write_text(self.model, encoding="utf-8")
        self.check_gate(None, 0)


if __name__ == "__main__":
    unittest.main()
