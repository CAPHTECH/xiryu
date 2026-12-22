"""Check the proposed condition independently of its example drivers."""
import json
import runpy
import subprocess
import sys
import unittest

from helpers import REPO, requires_cadical, requires_kernel

HERE = REPO / "research/reach"
assess = runpy.run_path(str(HERE / "feedback.py"))["assess"]


def read(name):
    return json.loads((HERE / name).read_text())


class Reach(unittest.TestCase):
    def test_recorded_pairs(self):
        goals = read("goals.json")
        results = read("results.json")
        self.assertEqual(set(results), {"move", "glob", "update"})
        for name, pair in results.items():
            for side, status in (("parent", "MISMATCH"), ("fix", "MATCH")):
                events = pair[side]["events"]
                report = assess(goals[name], events)
                self.assertEqual(report, pair[side]["feedback"])
                self.assertEqual(report["status"], status)
                self.assertEqual(report["matched"], len(goals[name]["steps"]))
        self.assertEqual(set(results["update"]["parent"]["feedback"]["differences"]),
                         {"registered", "tag", "keys"})

    def test_prefix_order_and_null(self):
        goal = read("goals.json")["update"]
        events = read("results.json")["update"]["fix"]["events"]
        self.assertEqual(assess(goal, events[:1])["matched"], 1)
        self.assertEqual(assess(goal, events[::-1])["step"], 1)
        events[1]["args"]["changes"].reverse()
        result = assess(goal, events)
        self.assertEqual((result["status"], result["step"], result["field"]), ("DIVERGED", 2, "args"))
        del events[1]["args"]
        self.assertEqual(assess(goal, events)["status"], "UNKNOWN")

    def test_unobserved_and_types(self):
        goal = read("expiry.json")
        event = dict(goal["steps"][0], after=dict(ledger=False))
        report = assess(goal, [event])
        self.assertEqual(report["missing"], ["reply"])
        self.assertEqual(report["status"], "MISMATCH")
        goal["expect"] = {"flag": True}
        event["after"] = {"flag": 1}
        self.assertEqual(assess(goal, [event])["status"], "MISMATCH")
        for bad in (dict(goal, steps=[]), dict(goal, expect={}), dict(goal, typo=True)):
            with self.assertRaises(ValueError):
                assess(bad, [event])

    def test_boundary(self):
        goal = read("expiry.json")
        for now, reply in [(9, "committed"), (10, "expired"), (11, "expired")]:
            events = json.loads(subprocess.check_output(
                [sys.executable, "-B", HERE / "deliver.py", str(now)], timeout=15))
            self.assertEqual(events[0]["after"]["reply"], reply)
            result = assess(goal, events)
            self.assertEqual(result["status"], "MATCH" if now == 10 else "DIVERGED")
            if now != 10:
                self.assertEqual(result["field"], "before.now")
                self.assertEqual(result["needed"], 10)

    @requires_kernel
    @requires_cadical
    def test_self_check(self):
        summary = json.loads(subprocess.check_output(
            [sys.executable, "-B", REPO / "selftest/reach/check.py"], timeout=100))
        self.assertEqual(len(summary), 8)
        self.assertEqual(summary["expired"], "MATCH")
        self.assertEqual(summary["late"], "MISMATCH")
