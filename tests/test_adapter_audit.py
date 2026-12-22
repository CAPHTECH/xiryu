"""End-to-end draft-2 checks using real Plan results and controlled evidence edits."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helpers import REPO, requires_cadical, requires_kernel

sys.path.insert(0, str(REPO / "scripts"))
from api_audit.evidence import decide
from dsfl_audit import verify

HERE = REPO / "research/project-adapter"
PAYMENT = REPO / "examples/conformance/payment"
API = REPO / "examples/api"


def write(path, obj):
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf8")


@requires_kernel
@requires_cadical
class AdapterAudit(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.run_dir = Path(folder.name) / "trial"
        self.inventory = Path(folder.name) / "inventory.json"
        self.inventory.write_bytes((HERE / "payment.json").read_bytes())
        self.file = self.run_dir / "calls.json"

    def record(self):
        subprocess.run([sys.executable, "-B", HERE / "payment_demo.py", self.run_dir],
                       capture_output=True, check=True, timeout=60)
        return json.loads(self.file.read_bytes())

    def audit(self, *args, plan=True, run=True, error=False):
        cmd = [sys.executable, "-B", HERE / "audit.py", self.inventory, "--domain", "workflow",
               API / "payment_v2_design.dsl", API / "payment_diff_obs.toml", "--json", *args]
        if plan:
            cmd.extend(["--plan", PAYMENT / "plan.json"])
        if run:
            cmd.extend(["--run", self.run_dir])
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 2 if error else 0, p.stderr)
        if error:
            self.assertFalse(p.stdout)
            self.assertNotIn("Traceback", p.stderr)
            return
        return json.loads(p.stdout)

    def test_static_and_missing_evidence(self):
        doc = json.loads(self.inventory.read_bytes())
        modes = doc["apis"][0]["modes"]
        modes.extend([dict(id="none", when={}, actions=[]),
                      dict(id="bad", when={}, actions=["missing", "submit_payment"])])
        write(self.inventory, doc)
        for plan, expected in [(False, "no_plan"), (True, "unknown")]:
            report = self.audit(plan=plan, run=False)
            self.assertEqual([row["status"] for row in report["results"]],
                             [expected, expected, "absent" if plan else expected,
                              "unmapped", "unresolved", "excluded", "candidate"])
            self.assertEqual(report["totals"], dict(conditions=5, bound=3, reached=0))

    def test_rejected_step_and_missing_sidecar(self):
        self.record()
        report = self.audit()
        self.assertEqual(report["conformance"], dict(status="CONFORMANCE_VIOLATED", exit_code=1))
        self.assertEqual(report["checked_paths"]["evidence"], 5)
        hit, miss = report["results"][:2]
        self.assertEqual((hit["status"], miss["status"]), ("reached", "different"))
        self.assertEqual([(r["case"], r["step"], r["outcome"]) for r in hit["evidence"]],
                         [("second_retry", 3, "applied"), ("second_retry", 4, "rejected")])
        self.file.unlink()
        self.assertEqual(self.audit()["results"][0]["status"], "unknown")

    def test_replay_rejects_wrong_decisions(self):
        prefix = ("include_mode", "bind_action", "plan_action", "observe_step")
        full = (*prefix, "full_call", "close_records", "credit")
        self.assertEqual(verify("evidence.dsl", {full: "reached"}), 1)
        for events, state in ((full, "unknown"),
                              ((*prefix, "first_key_only", "second_key_only", "close_records", "credit"), "reached")):
            with self.subTest(state=state), self.assertRaises(ValueError):
                verify("evidence.dsl", {events: state})

    def test_repeated_calls_fit_one_replay(self):
        doc = self.record()
        write(self.file, dict(doc, calls=doc["calls"] + [doc["calls"][-1]] * 9000))
        report = self.audit()
        self.assertEqual(report["results"][0]["status"], "reached")
        self.assertGreater(len(report["results"][0]["evidence"]), 9000)

    def test_planned_case_that_never_ran_is_skipped(self):
        api = dict(id="a", origin="o", review="included")
        site = ("later", 1, "act")
        row = decide(api, dict(id="m", when={}, actions=["act"]), {"act"}, [site], {("first", 1, "act"): "applied"}, {}, None)
        self.assertEqual((row["status"], row["runtime"]), ("skipped", "skipped"))
        self.assertEqual(verify("evidence.dsl", {tuple(row["trace"]): "skipped"}), 1)

    def test_invalid_inventories(self):
        good = json.loads(self.inventory.read_bytes())
        excluded = next(i for i, a in enumerate(good["apis"]) if a["review"] == "excluded")
        for name, edit in (("duplicate", lambda a: a.append(a[0])), ("no modes", lambda a: a[0].update(modes=[])),
                           ("excluded modes", lambda a: a[excluded].update(modes=a[0]["modes"])),
                           ("no reason", lambda a: a[excluded].update(reason=" "))):
            doc = deepcopy(good)
            edit(doc["apis"])
            write(self.inventory, doc)
            with self.subTest(name=name):
                self.audit(plan=False, run=False, error=True)

    def test_output_is_utf8_for_any_console_encoding(self):
        doc = json.loads(self.inventory.read_bytes())
        doc["apis"][0]["id"] = "支払い"
        write(self.inventory, doc)
        for flag in ([], ["--json"]):
            p = subprocess.run([sys.executable, "-B", REPO / "scripts/dsfl_audit.py", self.inventory, "--domain", "workflow",
                                API / "payment_v2_design.dsl", API / "payment_diff_obs.toml", *flag],
                               capture_output=True, timeout=60, env=dict(os.environ, PYTHONIOENCODING="cp1252"))
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("支払い", p.stdout.decode("utf8"))

    def test_trial_and_step_conflicts(self):
        original = self.record()
        for key in ("run_id", "target", "inventory_sha256", "plan_sha256", "report_sha256"):
            write(self.file, dict(original, **{key: "f" * 64}))
            report = self.audit()
            self.assertEqual(report["hold"], key)
            self.assertEqual(report["results"][0]["status"], "held")
            self.assertEqual(report["totals"]["reached"], 0)
        for bad in (dict(case="reject_third_retry"), dict(action="submit_payment"), dict(step=3)):
            # Append after a full hit. A later conflict must cancel attribution.
            tail = dict(original["calls"][-1], **bad)
            write(self.file, dict(original, calls=original["calls"] + [tail]))
            self.assertEqual(self.audit()["results"][0]["status"], "held")

    def test_each_call_is_independent(self):
        doc = self.record()
        last = doc["calls"].pop()
        a = dict(last, facts={"operation": "retry_gateway_timeout"})
        b = dict(last, facts={"prior": "one"})
        for suffix, expected in [([a, b], "unknown"), ([b, a], "unknown"),
                                 ([last, a], "reached"), ([a, last, last], "reached")]:
            write(self.file, dict(doc, calls=doc["calls"] + suffix))
            result = self.audit()
            hit = result["results"][0]
            self.assertEqual(hit["status"], expected)
            self.assertEqual(len(hit["evidence"]), 1 + len(suffix))
            self.assertEqual(result["totals"]["reached"], int(expected == "reached"))

    def test_argument_projection(self):
        # Controlled classifications on a copy of the payment trace.
        doc = self.record()
        inv = json.loads(self.inventory.read_bytes())
        inv["apis"][0]["modes"] = [
            dict(id=key, actions=["retry_gateway_timeout"], when={key: value})
            for key, value in [("arg_form", "omitted"), ("arg_effective", "null")]]
        write(self.inventory, inv)
        doc["inventory_sha256"] = sha256(self.inventory.read_bytes()).hexdigest()
        args = ("--null-default", "payment.step", "arg")
        for form, status in [(None, "unknown"), ("omitted", "reached"), ("supplied", "different")]:
            for call in doc["calls"][2:]:
                call["facts"] = dict(arg_effective="null")
                if form:
                    call["facts"]["arg_form"] = form
            write(self.file, doc)
            report = self.audit(*args)
            self.assertEqual(report["checked_paths"]["arguments"], 4)
            self.assertEqual([r["status"] for r in report["results"][:2]], [status, "reached"])
        doc["calls"][-1]["facts"] = dict(arg_form="omitted", arg_effective="value")
        write(self.file, doc)
        self.audit(*args, error=True)

    def test_bad_input_and_unlisted(self):
        doc = self.record()
        altered = deepcopy(doc)
        altered["calls"][0]["api"] = "another.api"
        write(self.file, altered)
        self.assertEqual(self.audit()["unlisted"], ["another.api"])
        doc["calls"][0]["step"] = True
        write(self.file, doc)
        self.audit(error=True)
        self.inventory.write_text('{"schema":"a","schema":"b"}')
        self.audit(error=True)

    def test_successful_report_is_not_call_evidence(self):
        from native_cli import run_native
        import shlex
        self.run_dir.mkdir()
        cmd = shlex.join([sys.executable, "-B", str(PAYMENT / "payment.py"), "2"])
        result = run_native(["conformance", "--domain", "workflow", API / "payment_v2_design.dsl",
                             API / "payment_diff_obs.toml", "--cmd", cmd, "--plan", PAYMENT / "plan.json", "--json"])
        self.assertEqual(result.returncode, 0, result.stderr)
        (self.run_dir / "report.json").write_text(result.stdout)
        report = self.audit()
        self.assertEqual(report["conformance"]["status"], "CONFORMS")
        self.assertEqual(report["results"][0]["status"], "unknown")
        self.assertEqual(report["totals"]["reached"], 0)

    def test_wrong_inputs_or_inconsistent_failure(self):
        self.record()
        path = self.run_dir / "report.json"
        report = json.loads(path.read_bytes())
        changed = deepcopy(report)
        changed["plan"]["document"]["inputs"]["model"] = "0" * 64
        write(path, changed)
        self.assertEqual(self.audit()["hold"], "plan or inputs")
        report["violation"]["log"][1]["action"] = "other"
        write(path, report)
        self.audit(error=True)

    def test_combinations_against_contract(self):
        # One call may expose only one of two required facts. Compare every
        # subset of five observation classes at a single executed step.
        doc = self.record()
        inv = json.loads(self.inventory.read_bytes())
        modes, calls = [], []
        expected = []
        for mask in range(32):
            name = f"api{mask}"
            modes.append(dict(id=name, origin="controlled", review="included",
                              modes=[dict(id="pair", when={"a": "yes", "b": "yes"},
                                          actions=["submit_payment"])]))
            samples = [{"a": "yes", "b": "yes"}, {"a": "yes"}, {"b": "yes"}, {},
                       {"a": "no", "b": "yes"}]
            for i, values in enumerate(samples):
                if mask & (1 << i):
                    calls.append(dict(doc["calls"][0], api=name, facts=values))
            expected.append("reached" if mask & 1 else "different" if mask == 16 else "unknown")
        inv["apis"] = modes
        write(self.inventory, inv)
        write(self.file, dict(doc, calls=calls, inventory_sha256=sha256(self.inventory.read_bytes()).hexdigest()))
        report = self.audit()
        self.assertEqual([row["status"] for row in report["results"]], expected)
        self.assertEqual(report["totals"]["reached"], 16)
        self.assertEqual(report["checked_paths"]["evidence"], 31)  # Empty and missing share a trace.


@requires_kernel
@requires_cadical
class SelfAudit(unittest.TestCase):
    def test_reason_and_plan_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "study"
            subprocess.run([sys.executable, "-B", HERE / "selfcheck.py", root],
                           check=True, timeout=120, stdout=subprocess.PIPE)
            expected = {
                "baseline": ["reached", "reached", "unresolved"],
                "model": ["reached", "reached", "absent"],
                "full": ["reached"] * 3,
                "old_swap": ["reached", "different", "unresolved"],
                "new_swap": ["reached", "different", "absent"],
            }
            for name, statuses in expected.items():
                with self.subTest(name=name):
                    folder = root / name
                    audit = json.loads((folder / "audit.json").read_bytes())
                    self.assertEqual([r["status"] for r in audit["results"]], statuses)
                    self.assertGreater(audit["checked_paths"]["evidence"], 0)
                    outer = json.loads((folder / "report.json").read_bytes())
                    if name == "new_swap":
                        self.assertEqual((outer["status"], outer["exit_code"]), ("CONFORMANCE_VIOLATED", 1))
                        v = outer["violation"]
                        self.assertEqual((v["reason_code"], v["log"][-1]["action"]),
                                         ("EFFECT_MISMATCH", "run_one_retry"))
                    else:
                        self.assertEqual((outer["status"], outer["exit_code"]), ("CONFORMS", 0))
                    inner = json.loads((folder / "run_one_retry.json").read_bytes())
                    self.assertEqual([inner["stats"][k] for k in ("steps", "applied", "rejected")], [4, 3, 1])
                    self.assertEqual(inner["violation"]["reason_code"],
                                     "REJECTED_STATE_CHANGED" if name.endswith("_swap") else "ENABLED_REJECTED")

    def test_exit_three_reach_and_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "study"
            subprocess.run([sys.executable, "-B", HERE / "verdict_check.py", root],
                           check=True, timeout=120, stdout=subprocess.PIPE)
            for name, second in (("baseline", "unresolved"), ("model", "absent"),
                                 ("full", "reached"), ("collapse", "reached")):
                with self.subTest(name=name):
                    folder = root / name
                    audit = json.loads((folder / "audit.json").read_bytes())
                    self.assertEqual([r["status"] for r in audit["results"]], ["reached", second])
                    self.assertGreater(audit["checked_paths"]["evidence"], 0)
                    cases = [("empty", "VACUOUS", "sanity")]
                    if second == "reached":
                        cases.append(("cti", "INCONCLUSIVE", "inductive_step"))
                    for action, status, phase in cases:
                        result, = json.loads((folder / (action + ".json")).read_bytes())["results"]
                        self.assertEqual((result["status"], result["phase"], result["exit_code"]),
                                         (status, phase, 3))
                    outer = json.loads((folder / "report.json").read_bytes())
                    if name == "collapse":
                        self.assertEqual((outer["status"], outer["exit_code"]), ("CONFORMANCE_VIOLATED", 1))
                        v = outer["violation"]
                        self.assertEqual((v["reason_code"], v["log"][-1]["action"], v["observed"]["state"]),
                                         ("EFFECT_MISMATCH", "cti", "vacuous"))
                    else:
                        self.assertEqual((outer["status"], outer["exit_code"]), ("CONFORMS", 0))
