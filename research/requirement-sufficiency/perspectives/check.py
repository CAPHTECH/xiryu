"""Offline controls, no OSS checkout, historical execution, or model weights necessary."""
import unittest
from audit import load, summarize
from review import HERE, review
import refined


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.api = {}
        for row in load("diagnosis.json").values():
            method, line = row["source"].split(":")
            self.api[method.split(".")[1]] = (int(line), "stub")

    def test_diagnosis(self):
        report = review(load("cases.json"), self.api, HERE/"signal.dsl",
                        {"state":"$.state","count":"$.count"}, load("baseline.json"))
        self.assertEqual(report, load("diagnosis.json"))
        self.assertEqual(report["C"]["model"], "match")
        self.assertFalse(report["C"]["executed"])
        self.assertTrue(report["J"]["executed"])
        self.assertEqual(report["J"]["unobserved"], ["payload"])
        self.assertEqual(report["J"]["effect"], "unchecked")
        self.assertEqual(report["E"]["model"], "unmodeled")

    def test_unreachable_conflict_and_observed_error(self):
        cases = {
            "blocked": ["test","send","no first","another emit",{"count":1}],
            "wrong": ["test","send","two","attach emit",{"count":2}],
            "valid": ["test","send","one","attach emit",{"count":1}],
        }
        trace = [dict(steps=["attach","emit"], snapshot={"n":2})]
        results = review(cases, self.api, HERE/"signal.dsl", {"count":"$.n"}, trace)
        self.assertEqual(results["blocked"]["model"], "unreachable")
        self.assertEqual(results["wrong"]["model"], "conflict")
        self.assertEqual(results["wrong"]["effect"], "consistent")
        self.assertEqual(results["valid"]["effect"], "mismatch")
        trace[0]["snapshot"] = {}
        self.assertEqual(review(cases,self.api,HERE/"signal.dsl",{"count":"$.n"},trace)
                         ["valid"]["effect"], "unchecked")

    def test_frozen_comparison(self):
        result = summarize()
        self.assertEqual(len(load("results.json")["changes"]), 26)
        self.assertEqual(result["models"], {"match":4, "unmodeled":9, "missing_observation":3})
        self.assertEqual(result["changes"]["64423df"], {"M":["mismatch","pass"], "P":["mismatch","pass"]})
        self.assertEqual(result["changes"]["0068cb4"]["M"], ["pass","error:AssertionError"])
        for experiment in result["groups"].values():
            for arms in experiment.values():
                self.assertEqual(arms["C"], arms["X"])
                self.assertEqual(arms["X2"]["unchecked"],6)

    def test_posthoc(self):
        doc = load("followup.json")
        self.assertEqual([r[:2] for r in doc["changes"]], [r[:2] for r in load("results.json")["changes"]])
        rows = [refined.replay(self.api, row) for row in doc["outcomes"]]
        self.assertEqual(rows, load("refined.json"))
        self.assertEqual(rows[0]["other"], "mismatch")
        self.assertEqual(rows[0]["pair"], "mismatch")
        self.assertEqual(rows[-1]["other"], "unchecked")


if __name__ == "__main__":
    unittest.main()
