"""Check the experimental command independently of the upstream probes."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helpers import REPO, requires_cadical, requires_kernel

HERE = REPO / "research/auto-relations"


def inspect(doc, *args):
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / "input.json"
        file.write_text(json.dumps(doc))
        cmd = [sys.executable, "-B", HERE / "prototype.py", "test", "relations", file, "--json", *args]
        return json.loads(subprocess.check_output(cmd, timeout=60))


class AutoRelations(unittest.TestCase):
    def test_names_and_missing(self):
        data = inspect({"rows": [{"path": ["reverse"], "observations":
                                  {"numberOfEdges": 5, "edges": [1, 2, 3, 4]}}]})
        candidate, = data["candidates"]
        self.assertEqual(candidate["kind"], "aggregate")
        self.assertEqual(candidate["priority"], "observed")
        self.assertEqual(candidate["logs"]["first"]["path"], ["reverse"])
        rows = [{"path": [], "observations": {"entryCount": 1, "entries": [1]}},
                {"path": [], "observations": {"entries": []}}]
        self.assertEqual(inspect({"rows": rows})["candidates"][0]["priority"], "coverage")

    def test_evidence_threshold_and_order(self):
        data = [{"path": [i], "observations": {"alpha": x, "beta": y}}
                for i, (x, y) in enumerate([(None, 0), (1, 1), (2, 2), (2, 2)])]
        self.assertEqual(inspect({"rows": data[:3]})["candidates"], [])
        forward = inspect({"rows": data})["candidates"]
        self.assertEqual(forward, inspect({"rows": data[::-1]})["candidates"])
        self.assertEqual(forward[0]["logs"]["conflicts"], 1)

    @requires_kernel
    @requires_cadical
    def test_ranking(self):
        data = {"rows": [{"path": [], "observations": dict(case_failure=True, global_failure=True,
                present=True, readable=False, entries=[1], entryCount=1)}]}
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.py"
            source.write_text("raise RuntimeError()\nreturn_value = dict(before=1, after=1, aborted=True)")
            result = inspect(data, "--model", REPO / "research/interactions/alternatives.dsl",
                             "--source", source)
        self.assertEqual([r["priority"] for r in result["candidates"]],
                         ["observed", "model", "coverage", "checked"])

    def test_frozen_selection(self):
        protocol = (HERE / "protocol.md").read_text()
        for name in ("anytree", "treelib"):
            self.assertIn(sha256((HERE / "trees" / (name + ".json")).read_text(encoding="utf-8").encode()).hexdigest(), protocol)
