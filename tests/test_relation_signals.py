"""Report adapters preserve evidence without inferring correctness or eligibility."""
import json
import runpy
import shlex
import sys
import tempfile
import unittest

from helpers import REPO, requires_cadical, requires_kernel
from native_cli import run_native

extract = runpy.run_path(str(REPO / "research/auto-relations/signals.py"))["extract"]


class RelationSignals(unittest.TestCase):
    @requires_kernel
    @requires_cadical
    def test_native_payment(self):
        payment = REPO / "examples/conformance/payment"
        api = REPO / "examples/api"
        command = shlex.join([sys.executable, "-B", str(payment / "payment.py")])

        def drive(target, code, *args):
            proc = run_native(["conformance", "--domain", "workflow", api / "payment_v2_design.dsl",
                               api / "payment_diff_obs.toml", "--cmd", target, "--json", *args])
            self.assertEqual(proc.returncode, code, proc.stderr)
            result = extract(json.loads(proc.stdout))
            self.assertEqual(result["rows"], [dict(path=["plan", "results"], observations=dict(
                global_failure=code == 1, case_failure=code == 1))])
            return result["evidence"][0]

        plan = payment / "plan.json"
        self.assertEqual(drive(command, 0, "--plan", plan)["status"], "CONFORMS")
        failure = drive(command + " 1", 1, "--plan", plan)
        self.assertEqual(failure["results"][0]["reason"], "ENABLED_REJECTED")
        self.assertEqual(failure["results"][1]["status"], "NOT_RUN")
        self.assertEqual(failure["violation"]["step"], 4)
        with tempfile.TemporaryDirectory() as folder:
            pbt = drive(command + " 1", 1, "--pbt", folder + "/sample",
                        "--seed", "7", "--episodes", "12", "--depth", "12")
            self.assertEqual(pbt["pbt"]["shrink"]["status"], "reproduced")
            self.assertEqual(pbt["seed"], 7)

    def test_observed_outcomes_are_independent(self):
        doc = dict(schema="xiryu-conformance/v1", status="CONFORMANCE_VIOLATED")
        self.assertEqual(extract(doc)["rows"], [])
        doc["plan"] = dict(results=[dict(id="a", status="PASS")])
        self.assertEqual(extract(doc)["rows"][0]["observations"],
                         dict(global_failure=True, case_failure=False))
        for status in ("INCOMPLETE", "INVALID_TRACE", "COVERAGE_INSUFFICIENT"):
            self.assertEqual(extract(dict(doc, status=status))["rows"], [])
        for case in ({}, dict(status="NOT_RUN")):
            self.assertEqual(extract(dict(doc, plan=dict(results=[case])))["rows"], [])

    def test_mutation_does_not_score_missing_or_uncertain_results(self):
        result = extract(dict(schema="xiryu-mutation/v1", variants=[
            dict(id="m1", line=4, fixed=dict(outcome="survived"), pbt=dict(outcome="killed",
                 reason="EFFECT_MISMATCH", step=2), unit=dict(outcome="timeout")),
            dict(id="m2", line=5, build="failed")]))
        self.assertEqual(result["rows"], [dict(path=["variants", "m1"],
                                               observations=dict(fixed_killed=False, pbt_killed=True))])
        self.assertEqual(result["evidence"][1]["pbt"]["reason"], "EFFECT_MISMATCH")
        self.assertEqual(result["evidence"][2]["line"], 5)

    def test_structure_is_evidence_only(self):
        audit = dict(result="FAIL", summary=["[structure] coverage: HOLE"])
        doc = dict(schema="xiryu-source-review/v1", structure=audit)
        self.assertEqual(extract(doc), dict(rows=[], evidence=[doc]))
        for unsupported in (None, {}, dict(schema=doc["schema"]), dict(schema="xiryu-mutation/v2")):
            with self.assertRaises(ValueError):
                extract(unsupported)


if __name__ == "__main__":
    unittest.main()
