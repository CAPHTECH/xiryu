"""Offline checks. Rebuild the schedule and inspect the recorded observations."""
from hashlib import sha256
import json
import unittest

from plan import HERE, compile_plan
from questions import questions
from score import BASE, END


def load(name):
    return json.loads((HERE/name).read_bytes())


class Insertion(unittest.TestCase):
    def test_plan(self):
        for line in (HERE/"freeze.sha256").read_text().splitlines():
            digest, name = line.split()
            self.assertEqual(sha256((HERE/name).read_bytes()).hexdigest(), digest)
        saved = load("plan.json")
        self.assertEqual(json.loads(json.dumps(compile_plan())), saved)
        self.assertEqual(len(saved["cases"]),39)
        self.assertEqual(len(saved["rejected"]),6)
        self.assertTrue(all("_interrupt_" in key and "during" not in key for key in saved["rejected"]))
        for phase, expected in [
            ("before", ["+nested","-nested","+outer","-outer"]),
            ("during", ["+outer","+nested","-nested","-outer"]),
            ("after", ["+outer","-outer","+nested","-nested"]),
        ]:
            row = saved["cases"]["twice_repeat_"+phase]["expected"]
            self.assertEqual(row["log"], expected)
            self.assertEqual(row["registered"], [0,0,0])

    def test_controls(self):
        history = load("results.json")
        self.assertEqual(len(history["changes"]), 24)
        for item in history["outcomes"]:
            self.assertGreater(item["unit"],0)
            self.assertEqual(set(item["deviations"]), {"twice_repeat_during","twice_interrupt_during"})
            self.assertEqual(item["deviations"]["twice_repeat_during"]["registered"], [1,1,1])
        plan = load("plan.json")
        diff = history["outcomes"][history["baseline"]]["deviations"]
        repeat, interrupt = questions(plan, diff)
        self.assertEqual(repeat["next"]["depth"], 2)
        self.assertEqual(repeat["differing"], ["registered"])
        self.assertNotIn("next",interrupt)
        diff["twice_repeat_before"] = {"execution_error":"TypeError"}
        self.assertNotIn("next",questions(plan,diff)[0])

    def test_depth(self):
        result = load("followup.json")
        self.assertEqual(set(result["revisions"]), {BASE, END} |
                         {ref for row in load("results.json")["changes"] for ref in row[:2]})
        self.assertEqual(set(result["revisions"].values()),{0})
        matrix, = result["matrices"]
        self.assertEqual(len(matrix),20)
        self.assertEqual(matrix["1/4"]["calls"], [0])
        for ttl in (2,3,4):
            self.assertEqual(matrix[f"{ttl}/{ttl-1}"]["calls"], list(range(ttl)))
            self.assertEqual(matrix[f"{ttl}/{ttl}"]["calls"], list(range(ttl+1)))
        self.assertEqual(set(result["conformance"]),{BASE,END})
        for row in result["conformance"].values():
            self.assertEqual(row["sequential"],dict(status="CONFORMS",steps=3))
            self.assertEqual(row["one"]["status"],"CONFORMS")
            self.assertEqual(row["two"],dict(status="CONFORMANCE_VIOLATED",step=1,
                                              observed=dict(state="ready",calls=3)))

    def test_downstream_registration(self):
        records = load("capacity.json")
        self.assertEqual(set(records),{BASE,END})
        for row in records.values():
            self.assertTrue(all(value["returned_function"] for value in row.values()))
            self.assertTrue(row["sequential"]["installed"])
            self.assertEqual(row["sequential"]["calls"], [1,2,3])
            self.assertFalse(row["nested"]["installed"])
            self.assertEqual(row["nested"]["calls"], [1,2])
            self.assertFalse(row["other_event"]["installed"])

    def test_pyee(self):
        old, new = load("pyee.json").values()
        for method in ("once","on"):
            for phase in ("before","after"):
                self.assertEqual(old[phase+"_"+method], new[phase+"_"+method])
            self.assertEqual(old["during_"+method][0], [True,[1],0])
            self.assertEqual(new["during_"+method][0], [True,[],1])


if __name__ == "__main__":
    unittest.main()
