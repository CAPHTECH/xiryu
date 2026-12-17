"""Native declarative execution diff and replay through the existing trace checker."""
import json
import tempfile
import unittest
from pathlib import Path

from helpers import EXAMPLES, requires_cadical, requires_kernel, run_xiryu

API = EXAMPLES / "api"
PAYMENT = API / "payment_v2_design.dsl"
MODEL = """mode bmc
steps 3
var x
init not x
action go: not x => next.x
action alt: false => next.x
forbid false
"""


@requires_cadical
@requires_kernel
class DiffTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, name, text):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def compare(self, old, new, status, *opts, domain="protocol"):
        left = self.write("old.dsl", old)
        right = self.write("new.dsl", new)
        proc = run_xiryu("diff", "--domain", domain, "--json", *opts, left, right)
        code = {"MATCH": 0, "INCOMPLETE": 3, "ERROR": 2}.get(status, 1)
        self.assertEqual(proc.returncode, code, proc.stderr + proc.stdout)
        if code == 2:
            self.assertEqual(proc.stdout, "")
            self.assertIn("ERROR", proc.stderr)
            return proc.stderr
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["schema"], "xiryu-diff/v1")
        self.assertEqual(doc["status"], status)
        self.assertIn("finite", doc["scope"])
        self.assertIn("both sides", doc["evidence"])
        self.assertIn("no diff certificate", doc["evidence"])
        if code == 1:
            self.assertEqual(doc["step"], len(doc["old_trace"] or doc["new_trace"]) - 1)
        else:
            self.assertIsNone(doc["step"])
            self.assertIsNone(doc["old_trace"])
            self.assertIsNone(doc["new_trace"])
        return doc

    def test_replay_aliases_must_be_unambiguous(self):
        for kind, model, alias in [
            ("action", MODEL.replace("alt:", "act_go:"), "act_go"),
            ("variable", MODEL.replace("init not x", "var var_x\ninit not var_x\ninit not x"), "var_x"),
            ("enum value", MODEL.replace("init not x", "enum color = red | ev_red\ninit color == red\ninit not x"), "ev_red"),
        ]:
            with self.subTest(kind=kind):
                error = self.compare(model, model, "ERROR")
                self.assertIn(f"ambiguous {kind}", error)
                self.assertIn(alias, error)

    def test_zero_bmc_horizon_does_not_bound_diff(self):
        old = MODEL.replace("steps 3", "steps 0")
        new = old.replace("go: not x", "go: false")
        self.compare(old, new, "INCOMPLETE", "--depth", "0")
        self.assertEqual(self.compare(old, new, "REMOVED")["step"], 1)

    def test_payment_both_directions_and_limits(self):
        old = PAYMENT.read_text(encoding="utf-8")
        new = old.replace("auth_retries < 2", "auth_retries < 1")
        def diff(a, b, status, *flags):
            return self.compare(a, b, status, *flags, domain="workflow")
        self.assertIn("3 steps", diff(old, new, "INCOMPLETE", "--depth", "3")["detail"])
        diff(old, new, "INCOMPLETE", "--max-states=1")
        doc = diff(old, new, "REMOVED", "--depth=4")
        self.assertEqual(doc["changes"], [])
        self.assertIsNone(doc["new_trace"])
        self.assertEqual([s.get("action") for s in doc["old_trace"]],
                         [None, "submit_payment", "dispatch_async_checks", "retry_gateway_timeout",
                          "retry_gateway_timeout"])
        self.assertEqual(doc["old_trace"][-1]["state"]["auth_retries"], 2)
        reverse = diff(new, old, "ADDED")
        self.assertEqual(reverse["new_trace"], doc["old_trace"])
        self.assertIsNone(reverse["old_trace"])
        self.assertIn("complete exploration", diff(old, old, "MATCH")["detail"])
        diff(old, old.replace("forbid auth_retries > 2", ""), "MATCH")
        human = run_xiryu("diff", "--domain", "workflow", str(PAYMENT), self.write("guard.dsl", new))
        self.assertEqual(human.returncode, 1)
        self.assertIn("REMOVED", human.stdout)
        self.assertIn("old step 4", human.stdout)
        self.assertIn("retry_gateway_timeout", human.stdout)
        audit = run_xiryu("meta", "--domain", "workflow", "--check-properties", str(self.root / "guard.dsl"))
        self.assertEqual(audit.returncode, 0, audit.stderr)
        self.assertIn("vacuity risk): 'F1", audit.stdout)

    def test_simultaneous_change_survives_meta_and_refine_but_not_trace_replay(self):
        old = PAYMENT.read_text(encoding="utf-8")
        new = old.replace("auth_retries < 2", "auth_retries < 1").replace("auth_retries > 2", "auth_retries > 1")
        doc = self.compare(old, new, "REMOVED", domain="workflow")
        self.assertEqual(doc["changes"], ["requirements"])
        trace = self.write("steps.jsonl", "".join(json.dumps(s) + "\n" for s in doc["old_trace"]))
        for side, code, expected in [("old", 0, "CONFORMS"), ("new", 1, "GUARD_FALSE) at step 4")]:
            spec = str(self.root / (side + ".dsl"))
            audit = run_xiryu("meta", "--domain", "workflow", "--check-properties", "--strict",
                              "--depth", "10", "--verify-mutants-tv", spec)
            self.assertEqual(audit.returncode, 0, audit.stdout + audit.stderr)
            self.assertIn("total=4 caught=4", audit.stdout)
            self.assertEqual(audit.stdout.count("PASS (property non-trivial)"), 4)
            refined = run_xiryu("refine", "--design-domain", "workflow", "--req-domain", "state_machine",
                                spec, str(API / "payment_v1_req.dsl"), str(API / "payment_v1_v2_map.txt"))
            self.assertEqual(refined.returncode, 0, refined.stderr)
            self.assertIn("REFINES", refined.stdout)
            replay = run_xiryu("trace", "refine", "--domain", "workflow", "--jsonl", spec,
                               str(API / "payment_diff_obs.toml"), trace)
            self.assertEqual(replay.returncode, code, replay.stderr)
            self.assertIn(expected, replay.stdout)

    def test_names_successors_and_unreachable_local_changes(self):
        swapped = MODEL.replace("go: not x", "go: false").replace("alt: false", "alt: not x")
        doc = self.compare(MODEL, swapped, "ADDED")
        self.assertEqual(doc["new_trace"][1]["action"], "alt")
        changed = self.compare(MODEL, MODEL.replace("=> next.x", "=> not next.x"), "CHANGED")
        self.assertTrue(changed["old_trace"][1]["state"]["x"])
        self.assertFalse(changed["new_trace"][1]["state"]["x"])
        frozen = MODEL.replace("go: not x", "go: x")
        self.compare(frozen, frozen.replace("go: x", "go: false"), "MATCH")

    def test_initial_sets_and_unsupported_models(self):
        many = MODEL.replace("init not x", "init true")
        self.compare(many, many, "MATCH")
        self.compare(many, many, "INCOMPLETE", "--max-states", "1")
        doc = self.compare(many, MODEL, "REMOVED", "--depth", "0")
        self.assertEqual(doc["old_trace"], [{"state": {"x": True}}])
        self.assertIn("empty", self.compare(MODEL, MODEL.replace("init not x", "init false"), "ERROR"))
        self.assertIn("schema", self.compare(MODEL, MODEL.replace("alt:", "different:"), "ERROR"))
        self.assertIn("schema", self.compare(MODEL, MODEL.replace("var x", "var x\nvar y"), "ERROR"))
        nd = MODEL.replace("=> next.x", "=> (next.x or not next.x)")
        self.assertIn("nondeterministic", self.compare(nd, nd, "ERROR"))
        self.compare(MODEL, MODEL, "ERROR", "--max-states", "0")
        self.compare(MODEL, MODEL, "ERROR", "--depth", "-1")
        self.compare(MODEL, MODEL, "ERROR", domain="approval_flow")

    def test_declaration_changes_are_orthogonal(self):
        doc = self.compare(MODEL + "forbid x\n", MODEL, "MATCH")
        self.assertEqual(doc["changes"], ["requirements"])
        restricted = self.compare(MODEL, MODEL + "assume not x\n", "REMOVED")
        self.assertEqual(restricted["changes"], ["assumptions"])
        ltl = MODEL.replace("mode bmc", "mode ltl").replace("forbid false", "eventually x")
        doc = self.compare(ltl, ltl + "weak_fair go\n", "MATCH")
        self.assertEqual(doc["changes"], ["fairness"])
        doc = self.compare(MODEL, ltl.replace("steps 3", "steps 4"), "MATCH")
        self.assertEqual(doc["changes"], ["requirements", "mode", "horizon"])
