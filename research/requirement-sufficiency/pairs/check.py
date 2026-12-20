"""Offline replay of campaign construction and assertions about saved observations."""
from hashlib import sha256
import json
import unittest

from gaps import propose, summary
from plan import AXES, HERE, report, targets


def load(filename):
    return json.loads((HERE/filename).read_bytes())


class Pairs(unittest.TestCase):
    def test_frozen_plans(self):
        for line in (HERE/"freeze.sha256").read_text().splitlines():
            digest, filename = line.split()
            self.assertEqual(sha256((HERE/filename).read_bytes()).hexdigest(), digest)
        for name, data in load("plan.json").items():
            self.assertEqual(json.loads(json.dumps(report(name))), data)
        p = load("plan.json")["pyee"]
        self.assertEqual((len(p["feasible"]), len(p["excluded"]), p["pairs"]), (30,18,41))
        self.assertTrue(all(row[2] != "keep" and row[3] == "throwing" for row in p["excluded"]))

    def test_independent_values_leave_an_interaction(self):
        b = load("plan.json")["blinker"]
        tested = load("tested.json")
        axes = AXES["blinker"]
        self.assertEqual(targets(tested,1), targets(b["feasible"],1))
        gap = propose(axes,b["feasible"],tested + tested)
        self.assertEqual(gap["next"], ["temporary","abort"])
        self.assertTrue(gap["pairs"][0]["seen_separately"])
        self.assertIsNone(propose(axes,b["feasible"],b["feasible"]))
        with self.assertRaises(ValueError):
            propose(axes,b["feasible"],[["bogus","abort"]])
        before, after = load("results.json")["blinker"].values()
        failures = [path for path,row in zip(b["feasible"],before) if row["expected"] != row["calls"]]
        self.assertEqual(failures, [gap["next"]])
        self.assertTrue(all(r["propagated"] for r in before + after))
        self.assertTrue(all(r["expected"] == r["calls"] for r in after))

    def test_pair_coverage_and_detection(self):
        saved = load("results.json")
        self.assertEqual(len(saved["changes"]),18)
        campaign = load("plan.json")["pyee"]
        paths = campaign["feasible"]
        for row in saved["outcomes"]:
            self.assertEqual(len(row["cases"]),len(paths))
            self.assertTrue(all("execution_error" not in c for c in row["cases"]))
        summary_rows = summary()
        rev, = summary_rows["pyee_changes"]
        self.assertTrue(rev.startswith("41f2cb8"))
        change = summary_rows["pyee_changes"][rev]
        self.assertEqual(change["resolved_candidates"],
                         [i for i,p in enumerate(paths) if p[2] == "remove_event"])
        self.assertFalse(change["unit_before"]["failed"])
        self.assertEqual(change["unit_after"]["failed"], ["tests/test_sync.py::test_listener_removal"])
        for key,row in summary_rows["groups"].items():
            ids = campaign["groups"][key]["ids"]
            self.assertEqual(len(set(ids)),12)
            self.assertTrue(row["resolved"][rev])
            if key.endswith("-2"):
                self.assertEqual(row["covered"],40)
                missing = row["proposal"]
                self.assertEqual(missing["remaining"],1)
                self.assertTrue(missing["pairs"][0]["seen_separately"])
                self.assertEqual(len(targets([paths[i] for i in ids]+[missing["next"]],2)),41)

    def test_replacement_is_posthoc(self):
        before, after = load("replacement.json").values()
        for method in ("once", "on"):
            self.assertEqual(before["before_"+method], after["before_"+method])
            self.assertEqual(before["during_"+method][0], [True,[1],0])
            self.assertEqual(after["during_"+method][0], [True,[],1])
        self.assertEqual(after["during_once"][-1], [False,[2],0])
        self.assertEqual(after["during_on"][-1], [True,[2,3],1])


if __name__ == "__main__":
    unittest.main()
