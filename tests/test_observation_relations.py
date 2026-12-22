"""Check saved observations and measurement boundaries without upstream imports."""
import hashlib
import json
import runpy
import subprocess
import sys
import unittest

from helpers import REPO, requires_cadical, requires_kernel

STUDY = REPO / "research/observation-relations"


class ObservationRelations(unittest.TestCase):
    @requires_kernel
    @requires_cadical
    def test_contract_and_boundary(self):
        out = subprocess.check_output([sys.executable, "-B", STUDY / "check.py"], timeout=60)
        report = json.loads(out)
        self.assertEqual(report["path"], ["mark_delete", "abort", "reopen"])
        self.assertEqual(report["violating_lengths"], [32768, 32769])
        self.assertEqual(report["checked"], 6)
        for row in json.loads((STUDY / "observations.json").read_text())["rows"]:
            external = row["length"] >= 32768
            self.assertEqual(row["external"], external)
            self.assertEqual(row["events"], (["removed"] if external else []) +
                             ["ROLLBACK" if row["abort"] else "COMMIT"])
            self.assertEqual(row["member"], row["abort"])
            self.assertEqual(row["readable"], row["abort"] and not external)

    def test_positional_check_is_separate(self):
        study = runpy.run_path(str(STUDY / "summarize.py"))
        trace = {"held_keys": ["a", "b"], "held_values": [2, 1],
                 "forward": [["a", 1], ["b", 2]]}
        row = {"base": [], "extra": [], "trace": [trace] * 3}
        sample = {"exit": 0, "rows": [row] * 12}
        report = study["summarize"]([sample, sample])
        self.assertEqual(report["combined"], [])
        self.assertEqual(report["posthoc_first_step"], dict.fromkeys(range(12), 1))
        with self.assertRaises(ValueError):
            study["summarize"]([sample, {"exit": "timeout"}])

    def test_blind_selection(self):
        frozen = (STUDY / "transfer/selected.json").read_bytes()
        self.assertIn(hashlib.sha256(frozen).hexdigest(), (STUDY / "protocol.md").read_text())
        self.assertEqual(len(json.loads(frozen)), 3)
        plans = json.loads((STUDY / "transfer/plan.json").read_text())
        self.assertEqual(len(plans), 12)
        self.assertTrue(all(len(p["steps"]) == 3 for p in plans))

    def test_frozen_and_posthoc_results_remain_distinct(self):
        for side, count in (("parent", 6), ("fix", 0)):
            result = subprocess.check_output([sys.executable, "-B", STUDY / "review.py", side])
            review = json.loads(result)
            self.assertEqual(review["conflicts"], count)
            if count:
                self.assertEqual(review["steps"], [["f", "forceput", ["b", 4]]])
                self.assertEqual(review["values"], [1, 3, 4])
        summary = json.loads((STUDY / "transfer/upstream.json").read_text())
        self.assertEqual(summary["mode"], "upstream")
        self.assertEqual(len(summary["pairs"]), 3)
        for pair in summary["pairs"].values():
            for side, code in (("parent", 1), ("fix", 0)):
                self.assertEqual(pair[side]["regression_exit"], [code, code])
                self.assertEqual(pair[side]["base"], [])
                self.assertEqual(pair[side]["combined"], [])
