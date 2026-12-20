"""One command for the four research experiments and their interpretation controls."""
import json
from pathlib import Path
import tempfile
import unittest

import check_discovery
import discover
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
