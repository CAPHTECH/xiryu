"""One command for the requirement experiments and their interpretation controls."""
import json
from pathlib import Path
import tempfile
import unittest

import check_discovery
import discover
import external_study
from blind import audit
import identity_study
import law_study
import probe


def load_tests(loader, tests, pattern):
    tests.addTests(loader.loadTestsFromModule(check_discovery))
    return tests


class Research(unittest.TestCase):
    def replay(self, module, evidence):
        with tempfile.TemporaryDirectory() as tmp:
            result = module.experiment(Path(tmp))
        self.assertEqual(result, json.loads((probe.HERE/evidence).read_bytes()))
        return result

    def test_model_derived_question_can_disappear_without_fixing_the_effect(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            results = external_study.experiment(folder)
            text = (folder/"accounting.dsl").read_text()
            original = law_study.DATA/"notify.txt"
            extra = folder/"both_orders.txt"
            extra.write_text(original.read_text() + "capability reverse: notify_b -> notify_a\n")
            before = law_study.mine(folder, "before", text, original)
            after = law_study.mine(folder, "after", text, extra)
            self.assertEqual([q["law"][0] for q in before["questions"]], ["balance"])
            self.assertEqual(after["questions"], [])
            self.assertEqual(results["accounting"][1]["actual"], [{"total": 1}])
            self.assertEqual(results["accounting"][1]["status"], "conflict")

    def test_external_effects_are_not_inferred_from_paths(self):
        result = self.replay(external_study, "external-results.json")
        self.assertEqual({k: [r["status"] for r in rows] for k, rows in result.items()}, {
            "orders": ["path_only", "match", "match", "missing_observation"],
            "accounting": ["path_only", "conflict", "conflict", "missing_observation"],
            "delayed": ["path_only", "match", "conflict", "missing_observation"],
            "aggregate": ["path_only", "alternative", "missing_observation", "missing_observation"],
            "normal": ["unreachable", "unreachable"],
            "overlap": ["path_only", "conflict"],
        })
        self.assertEqual(result["aggregate"][1]["actual"], [{"total": 1}, {"total": 2}])
        self.assertEqual(result["delayed"][2]["actual"], [{"sent_a": 2, "sent_b": 1, "total": 3}])
        self.assertEqual(result["orders"][3]["missing"], ["dispatch_log"])
        self.assertEqual(result["orders"][3]["actual"], [{}])
        for steps, expected in [(["unknown"], {}), (["notify_a"], {"total": True})]:
            with self.assertRaises(ValueError):
                external_study.compare((identity_study.DATA/"orders.dsl").read_text(),
                                       [dict(source="control", steps=steps, expect=expected)])

    def test_blind_evidence_is_separate_from_posthoc(self):
        report = audit.audit()
        self.assertEqual(report["revisions"], 39)
        self.assertEqual([arm["edges"] for arm in report["arms"].values()], [4, 11, 14])
        self.assertFalse(any(arm["any_failure"] for arm in report["arms"].values()))
        changes = report["posthoc"]
        self.assertEqual(changes["21c9ac8"]["dispatch"], changes["f970687"]["dispatch"][::-1])
        self.assertEqual(changes["f970687"]["dispatch"], [[False, "A", "B"], [False, "A", "C"]])
        self.assertEqual(changes["9aedd0a"]["queue"], ["A", "B"])

    def test_previous_experiments(self):
        self.replay(probe, "results.json")
        self.replay(discover, "discovery.json")

    def test_identity_controls(self):
        result = self.replay(identity_study, "identity/results.json")
        inference = result["inference"]
        self.assertIn(["payment_id"], inference["initial_keys"])
        self.assertNotIn(["payment_id"], inference["challenged_keys"])
        self.assertEqual(inference["missing_line"], [])
        self.assertEqual(inference["supplied_line"], [["order_id", "line"], ["tenant", "local_number", "line"]])
        self.assertEqual(inference["model_mismatches"]["order_id"], ["split_shipment"])
        for key in inference["supplied_line"]:
            self.assertEqual(inference["model_mismatches"]["+".join(key)], [])
        detected = {method: set(rows) for method, rows in result["detected"].items()}
        self.assertFalse(detected["aggregate"])
        self.assertEqual(detected["keyed_full"] - detected["keyed_total"], {"swap"})
        self.assertEqual(detected["keyed_full"] - detected["unit"], {"last_only"})
        self.assertEqual(detected["keyed_full"], detected["equal_inputs"])
        self.assertEqual(result["first_failures"]["last_only"]["keyed_full"]["word"], "aba")

    def test_law_controls(self):
        results = self.replay(law_study, "laws/results.json")
        laws = {row["model"]: {tuple(q["law"]) for q in row["questions"]} for row in results}
        self.assertEqual(laws["fulfillment"], {("exclusive", "approved", "cancelled")})
        self.assertFalse(laws["fulfillment_clarified"])
        self.assertFalse(laws["orders"])
        self.assertEqual(laws["overlap_clarified"], {("exclusive", "sent", "cancelled")})
        intended = {
            "overlap": ("exclusive", "sent", "cancelled"),
            "authorization": ("requires", "dispatch", "approved"),
            "forget": ("irreversible", "approved"),
            "accounting": ("balance", "total", "sent_a", "sent_b"),
            "interference": ("unchanged", "notify_a", "sent_b"),
            "replay": ("idempotent", "notify_a"),
        }
        for name, law in intended.items():
            self.assertIn(law, laws[name])
            control = "fulfillment" if name in ("overlap", "authorization", "forget") else "orders"
            self.assertNotIn(law, laws[control])

    def test_no_invented_key_or_role_for_names(self):
        # Only equalities matter. If fields alias, both are legitimate explanations.
        keys = identity_study.keys
        rows = [["repeat", [1, 2], 1], ["other", [3, 4], 2]]
        self.assertEqual(keys(["x", "y"], [1, 2], rows), [["x"], ["y"]])
        self.assertEqual(keys(["x", "y"], [1, 2], rows + [["split", [1, 2], 2]]), [])

    def test_no_law_claim_for_ambiguous_successors(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "deterministic actions"):
                law_study.mine(Path(tmp), "ambiguous", (identity_study.DATA/"aggregate.dsl").read_text(),
                               law_study.DATA/"notify.txt")


if __name__ == "__main__":
    unittest.main()
