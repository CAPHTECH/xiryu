"""Offline generation, ranking controls and interpretation of historical results."""
from copy import deepcopy
from hashlib import sha256
import json
import unittest

from advise import advise, load, read_differences
from generate import HERE, CONFIG, compile_campaign, successors
from select_probes import assess, select


class Feedback(unittest.TestCase):
    def setUp(self):
        self.plans = load("plans.json")
        self.history = load("results.json")

    def test_frozen_and_reachable(self):
        for line in (HERE/"freeze.sha256").read_text().splitlines():
            digest, filename = line.split()
            self.assertEqual(sha256((HERE/filename).read_bytes()).hexdigest(),digest)
        for name, config in CONFIG.items():
            self.assertEqual(compile_campaign(name,config), self.plans[name])
        with self.assertRaisesRegex(ValueError,"same full model state"):
            compile_campaign("cache",dict(CONFIG["cache"],pairs=[["lease_a","put_a"]]))
        with self.assertRaisesRegex(ValueError,"ambiguous"):
            successors({"s":{"write":["s","t"]}},"s",["write"])

    def test_protocol_transfer(self):
        plan = self.plans["listener"]
        trial = self.history["listener"]
        self.assertEqual(trial["marks"], {"s0":"excess"})
        self.assertEqual(plan["candidates"]["c0"]["suffix"],["subscribe","notify"])
        report = advise(plan,trial,["c0"],[])
        self.assertEqual(report["evidence"][0]["status"],"effect_difference")
        self.assertEqual(report["follow_up"],{})
        for invalid in ({"error":"timeout"},{"effects":{"delivered":False}}):
            broken = deepcopy(trial)
            broken["failures"]["c0"][1] = invalid
            self.assertEqual(advise(plan,broken,["c0"],[])["evidence"][0]["status"],"unresolved")

    def test_no_false_signal(self):
        seed = self.plans["listener"]["seeds"]["s0"]
        ok = dict(effects=seed["expected"],slots=0)
        excess = dict(ok,slots=1)
        self.assertEqual(assess(seed,[excess,ok]),"excess")
        self.assertEqual(assess(seed,[excess,excess]),"unresolved")
        self.assertEqual(assess(seed,[{"error":"timeout"},ok]),"unknown")
        self.assertEqual(assess(seed,[dict(ok,slots=True),ok]),"unknown")
        self.assertEqual(assess(seed,[dict(excess,effects={"delivered":True}),ok]),"initial_mismatch")

    def test_selection_and_full_pool(self):
        plan = self.plans["cache"]
        self.assertEqual(len(plan["candidates"]),46)
        self.assertEqual(len(self.history["changes"]),42)
        trial, = self.history["trials"]
        self.assertFalse(trial["failures"])
        self.assertEqual(list(trial["marks"].values()).count("excess"),7)
        for seed in (7,19,31):
            chosen = select(plan,trial["initial"],seed,4)
            self.assertEqual(chosen,trial["selections"][str(seed)])
            for group in chosen.values():
                self.assertEqual(len(set(group)),4)
            for candidate in chosen["adaptive"]:
                self.assertEqual(trial["marks"][plan["candidates"][candidate]["seed"]],"excess")
            no_signal = {k:[pair[1],pair[1]] for k,pair in trial["initial"].items()}
            fallback = select(plan,no_signal,seed,4)
            self.assertEqual(fallback["model"],fallback["adaptive"])

    def test_posthoc_read_surfaces(self):
        data = load("alternate.json")
        changes = {r[:7]:(data["revisions"][p],data["revisions"][r])
                   for p,r,_,_ in self.history["changes"] if data["revisions"][p]!=data["revisions"][r]}
        self.assertEqual(changes,{"47a8530":(0,1),"daa966d":(1,2)})
        raw, member, bulk = data["observations"]
        self.assertTrue(raw["s0"][0]["in_a"])
        self.assertFalse(raw["s0"][0]["has_a"])
        self.assertFalse(member["s0"][0]["in_a"])
        self.assertIn("error",member["s5"][0]["many"])
        self.assertNotIn("error",member["s2"][0]["many"])
        self.assertEqual(bulk["s5"][0]["many"],{"a":"A"})
        trial, = self.history["trials"]
        report = advise(self.plans["cache"],trial,["c10"],["has","in","get_many"])
        self.assertEqual(set(report["follow_up"]),{"s2","s5"})
        replay = read_differences(report,data,self.history)
        self.assertEqual({r[:7] for r in replay},{"47a8530","daa966d"})
        self.assertTrue(all(row["seed"] in ("s2","s5") for rows in replay.values() for row in rows))


if __name__ == "__main__":
    unittest.main()
