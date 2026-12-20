"""Offline regression checks. Requires the native xiryu binary."""
from copy import deepcopy
from hashlib import sha256
import unittest

from compare import compare, same
from findings import HERE, candidates, load
from followup import cacheout
from plan import generate


class Relations(unittest.TestCase):
    def test_plan(self):
        manifest = (HERE / "freeze.sha256").read_bytes()
        self.assertEqual(sha256(manifest).hexdigest(),
                         "c2bc6107e4445dbaeeda9602f0af0714c071d1773810131e487635c96f99eb55")
        for line in manifest.decode().splitlines():
            digest, name = line.split()
            self.assertEqual(sha256((HERE / name).read_bytes()).hexdigest(), digest)
        cases = generate()
        self.assertEqual(len(cases), 80)
        self.assertTrue(same(cases, load("plan.json")))

    def test_observation(self):
        self.assertFalse(same([False], [0]))
        self.assertFalse(same([None], []))
        self.assertFalse(same([1, 2], [2, 1]))
        rules = load("relations.json")
        self.assertEqual(len({r[1] for r in rules}), 17)
        result = compare(rules, "regular", {}.__getitem__)
        self.assertNotIn("spelling", result)
        self.assertEqual(result["lookup"], dict(error="KeyError", endpoint="get"))
        self.assertIn("spelling", compare(rules, "insensitive", {}.__getitem__))

    def test_transitions(self):
        data = load("results.json")
        self.assertEqual(len(data["changes"]), 48)
        self.assertEqual(data["baseline"], [0, 0])
        clean, diff = data["trials"]
        self.assertEqual(clean, {})
        self.assertEqual(len(diff), 50)
        for row in diff.values():
            self.assertEqual(set(row), {"convert"})
            self.assertEqual(set(row["convert"]), {"left", "right"})
        changes = [(r[:7], a[0], b[0], data["units"][a[1]]["counts"]["passed"])
                   for p, r, a, b in data["changes"] if a[0] != b[0]]
        self.assertEqual(changes, [("389758e", 0, 1, 395), ("8b8e06b", 1, 0, 489)])
        self.assertEqual(sum(bool(data["units"][b[1]]["issues"])
                             for _, _, a, b in data["changes"]), 5)
        rows = list(candidates(data))
        self.assertEqual([(r["mode"], r["inputs"]) for r in rows],
                         [("regular", 25), ("insensitive", 25)])
        for r in rows:
            self.assertEqual(r["example"], [["a", None]])
            self.assertEqual(r["change"][:7], "8b8e06b")
        self.assertEqual(rows[1]["observed"]["left"], [[["a", None]], [], []])
        self.assertEqual(rows[1]["observed"]["right"], [[["a", None]], [None], [None]])

    def test_exclusions(self):
        data = load("results.json")
        for replacement in ({"convert": {"error": "TimeoutError"}}, {"base": {"error": "KeyError"}}):
            changed = deepcopy(data)
            changed["trials"][0] = dict.fromkeys(data["trials"][1], replacement)
            self.assertFalse(list(candidates(changed)))
        for row in data["trials"][1].values():
            row["convert"] = {"error": "KeyError"}
        self.assertFalse(list(candidates(data)))

    def test_controls(self):
        follow = load("followup.json")
        diff = list(load("results.json")["trials"][1])
        self.assertEqual(list(follow["converted"].values()), [[], diff, diff, []])
        self.assertEqual(follow["releases"]["v6.3.0"]["cases"], diff)
        self.assertEqual(follow["releases"]["v6.3.1"]["cases"], [])
        known = cacheout()
        self.assertEqual(known, follow["cacheout"])
        old, new = known["47a8530"]
        self.assertEqual(len(old), 7)
        self.assertEqual(known["daa966d"], [new, {}])
        self.assertEqual(len(new), 3)
        for row in new.values():
            self.assertEqual(row, {"bulk": {"error": "RuntimeError", "endpoint": "many"}})


if __name__ == "__main__":
    unittest.main()
