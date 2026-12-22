"""Exercise paired scoring without importing an upstream implementation."""
import runpy
import unittest

from helpers import REPO

HERE = REPO / "research/reach-blind"
score = runpy.run_path(str(HERE / "score.py"))
compare, metrics = score["compare"], score["metrics"]


class BlindReach(unittest.TestCase):
    def test_coverage_does_not_gate_detection(self):
        goal = dict(steps=[dict(call="query", args={}, before={"cost": 3})],
                    expect={"correct": True})
        def event(cost, value):
            return dict(call="query", args={}, before={"cost": cost}, after={"correct": value})
        bad = event(4, False)
        good = event(4, True)
        hit = event(3, True)
        warning = event(3, False)
        missing = dict(call="query", args={}, before={"cost": 3})
        parent = [bad, hit, warning, missing, good]
        fixed = [good, hit, warning, good, good]
        a = compare([goal] * 5, [parent, parent[:-1] + [bad]])
        b = compare([goal] * 5, [fixed, fixed])
        self.assertEqual(metrics(a, b), dict(reached=[1, 2, 3], candidate=[0],
                                             warning=[2], unknown=[3, 4]))
        with self.assertRaises(ValueError):
            compare([goal], [[good], []])

    def test_simple_path_oracle(self):
        module = runpy.run_path(str(HERE / "paths.py"))
        paths = module["paths"]
        edges = [[0, 1, 2], [1, 2, 0], [0, 2, 2], [2, 1, 0]]
        self.assertEqual(paths(edges, True, 0, 2), [(2, [0, 1, 2]), (2, [0, 2])])
        self.assertEqual(paths(edges, True, 2, 0), [])
        self.assertEqual(paths(edges, True, 0, 0), [(0, [0])])
        self.assertEqual(paths([[0, 1, 1]], False, 1, 0), [(1, [1, 0])])
        case = dict(method="dijkstra_path", directed=False, edges=[[0, 1, 1]])
        for change in (dict(directed=True), dict(edges=[[0, 1, 2], [1, 0, 2]]),
                       dict(edges=[[0, 1, -1]]), dict(edges=[[0, 6, 1]])):
            with self.assertRaises(ValueError):
                module["validate"]([case], [dict(case, **change)])

    def test_recorded_trial(self):
        from hashlib import sha256
        import json

        def read(name):
            return json.loads((HERE / (name + ".json")).read_text(encoding="utf8"))

        digest = sha256((HERE / "selected.json").read_text(encoding="utf8").encode()).hexdigest()
        self.assertIn(digest, (HERE / "protocol.md").read_text(encoding="utf8"))
        validate = runpy.run_path(str(HERE / "paths.py"))["validate"]
        initial = read("initial")
        self.assertEqual(len(initial), 16)
        for key in ("initial", "B", "R"):
            validate(initial, read(key))
        results = read("results")["results"]
        self.assertEqual(set(results), {pair["fix"] for pair in read("selected")})
        for row in results.values():
            self.assertEqual(row["parent"], [1, 1])
            self.assertEqual(row["fix"], [0, 0])
            self.assertEqual(row["initial"]["reached"], [12, 13])
            for key in ("B", "R"):
                self.assertEqual(row[key]["reached"], list(range(16)))
                self.assertEqual(row[key]["candidate"], [])
                self.assertEqual(row[key]["unknown"], [])
            self.assertEqual(row["B"]["warning"], [12])
            self.assertEqual(row["R"]["warning"], [])
            warning, = row["persistent"]
            self.assertEqual(warning["index"], 28)
            self.assertEqual(warning["event"]["after"]["observed"], [[0], [0]])
        check = read("duplicate")
        conflicts = [r["path"] for r in check["rows"]
                     if r["observations"]["left"] != r["observations"]["right"]]
        self.assertEqual(conflicts, [[0, 0], [2, 0]])
        self.assertEqual(check["report"]["agreement"]["conflicts"], len(conflicts))
