"""#489/#490. CLI conformance against the Q1-Q4 strategy boundary."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from helpers import EXAMPLES, requires_cadical, requires_kernel, result_line, run_xiryu

ROOT = EXAMPLES / "composition"
RINGS = ROOT / "channels" / "independent.json"


def compose(*args):
    return run_xiryu("compose", *map(str, args))


class CompositionStrategy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        shutil.copy(ROOT / "stock.xry", self.root)
        self.model = {"components": {name: "stock.xry" for name in "abc"},
                      "require": ["a.reserve"]}

    def write(self):
        path = self.root / "model.json"
        path.write_text(json.dumps(self.model), encoding="utf8")
        return path

    def full(self, code, verdict, *args):
        # Q3-Q4: keep actual witnesses, error text, graph and exit codes verbatim.
        original = compose("--json", *args)
        self.assertEqual(original.returncode, code, original)
        if code != 2:
            doc = json.loads(original.stdout)
            self.assertEqual((doc["schema"], doc["result"]), ("xiryu-compose/v1", verdict))
        for strategy in ("auto", "full"):
            actual = compose("--strategy", strategy, "--json", *args)
            self.assertEqual((actual.returncode, actual.stdout, actual.stderr),
                             (code, original.stdout, original.stderr))

    def reduced(self, path, strategy, states, count):
        # Q4: never report a projected sum as a full product state count.
        proc = compose("--strategy=auto", "--json", path)
        self.assertEqual(proc.returncode, 0, proc)
        self.assertEqual(json.loads(proc.stdout), {
            "schema": "xiryu-compose-reachability/v1", "strategy": strategy,
            "result": "SAFE", "exit_code": 0, "checked_states": states,
            "required_actions": count,
        })

    @requires_kernel
    @requires_cadical
    def test_six_independent_rings(self):
        # #482: 4 phases x 6 owners vs 4**6 states and 6*4**6 edges.
        self.reduced(RINGS, "local", 24, 24)
        for flags in [[], ["--strategy", "full"]]:
            proc = compose(*flags, "--json", RINGS)
            self.assertEqual(proc.returncode, 3, proc)
            self.assertEqual(json.loads(proc.stdout)["model"]["status"], "TupleLimit")
        text = compose("--strategy", "auto", RINGS)
        self.assertEqual((text.returncode, result_line(text.stdout)), (0, "SAFE"))
        self.assertIn("local", result_line(text.stdout, "[xiryu] Scope: "))

    def test_closed_contracts(self):
        # Q2: b must reserve before a, then either can release. All four
        # combinations are reachable. c remains outside the projection.
        self.model["guards"] = {"a.reserve": {"b.reserved": True}}
        self.reduced(self.write(), "contracts", 4, 1)
        self.model["sync"] = [["b.reserve", "c.reserve"]]
        self.full(0, "SAFE", self.write())
        self.model["sync"] = [["a.reserve", "b.reserve"]]
        self.full(1, "BLOCKED", self.write())

    def test_fallback(self):
        # Q1-Q4: a full product is necessary for these requests or outcomes.
        path = self.write()
        self.full(0, "SAFE", "--graph", path)
        self.full(0, "MATCH", path, path)
        self.full(1, "VIOLATION", ROOT / "relaxed.json")
        self.full(1, "CHANGED", ROOT / "checkout.json", ROOT / "relaxed.json")
        self.full(3, "INCOMPLETE", "--depth", 0, path)
        self.full(3, "INCOMPLETE", "--max-tuples", 1, path)
        self.model["external"] = ["a.reserve"]
        self.full(0, "SAFE", self.write())
        del self.model["external"]
        self.model["initial"] = {"c.reserved": True}
        self.full(2, None, self.write())
        del self.model["initial"]
        self.model["sync"] = [["c.reserve", "c.release"]]
        self.full(2, None, self.write())

    def test_strategy_options(self):
        path = self.write()
        for args in [("--strategy",), ("--strategy", "unknown", path)]:
            bad = compose(*args)
            self.assertEqual((bad.returncode, bad.stdout), (2, ""))
        help_text = compose("--help")
        self.assertEqual(help_text.returncode, 0)
        self.assertIn("--strategy", help_text.stdout)
        self.reduced(path, "local", 2, 1)
