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
