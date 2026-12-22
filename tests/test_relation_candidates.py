"""No external OSS is imported. Model checks require the native release CLI."""
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest

from helpers import REPO, requires_cadical, requires_kernel

HERE = REPO / "research/relations"
inspect_rows = runpy.run_path(str(HERE / "relations.py"))["inspect_rows"]


def inspect(*states):
    return inspect_rows([dict(path=[i], observations=s) for i, s in enumerate(states)])


class RelationCandidates(unittest.TestCase):
    def test_types_and_missing(self):
        report = inspect({"member": False, "readable": False},
                         {"member": True}, {"member": True, "readable": 1},
                         {"member": True, "readable": True})["correspondence"]
        self.assertEqual(report["status"], "PARTIAL")
        self.assertEqual((report["inactive"], report["missing"], report["checked"]), (1, 2, 1))
        self.assertEqual(inspect({"left": True, "right": 1})["agreement"]["conflicts"], 1)
        self.assertEqual(inspect({"aborted": False, "before": None, "after": 1})
                         ["preservation"]["status"], "UNCHECKED")
        self.assertEqual(inspect({"aborted": True, "before": None, "after": 1})
                         ["preservation"]["status"], "CONFLICT")

    def test_views_and_attribution(self):
        report = inspect({"forward": [[1, 2], [1, 2]], "inverse": [[2, 1]],
                          "keys": [1, 2], "values": [4, 3], "items": [[1, 3], [2, 4]], "count": 2})
        self.assertEqual(report["inverse"]["conflicts"], 1)
        self.assertEqual(report["order"]["conflicts"], 1)
        self.assertEqual(report["aggregate"]["status"], "AGREE_ON_CHECKED")
        failed = dict(eligible=True, failed=True)
        irrelevant = dict(eligible=False, failed=True)
        rows = inspect({"global_failure": True, "cases": [failed]},
                       {"global_failure": True, "cases": [failed, irrelevant]},
                       {"global_failure": False, "cases": [failed]},
                       {"global_failure": True, "cases": []})["attribution"]
        self.assertEqual(rows["conflicts"], 3)
        self.assertEqual(rows["first"]["path"], [1])

    def test_mapping_and_source(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "sample.py"
            source.write_text('raise RuntimeError()\noutput = dict(member=True)\n')
            request = Path(folder) / "input.json"
            data = dict(rows=[{"path": [], "observations": {"member": True}}],
                        source=source.name, bindings={"readable": "missing"})
            request.write_text(json.dumps(data))
            cmd = [sys.executable, "-B", HERE / "review.py", request, "--json"]
            result = json.loads(subprocess.check_output(cmd))["correspondence"]
            self.assertEqual(result["logs"]["status"], "UNCHECKED")
            self.assertEqual(result["source_lines"], {"member": [2]})
            data["bindings"]["readable"] = "member"
            request.write_text(json.dumps(data))
            self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)

    @requires_kernel
    @requires_cadical
    def test_model_and_log(self):
        cmd = [sys.executable, "-B", HERE / "review.py", HERE / "example.json", "--json"]
        result = json.loads(subprocess.check_output(cmd))
        self.assertEqual(result["agreement"]["model"]["path"], ["mark_delete", "abort", "reopen"])
        self.assertEqual(result["agreement"]["logs"]["status"], "CONFLICT")
        self.assertEqual(result["correspondence"]["model"]["status"], "UNMODELED")
        with tempfile.TemporaryDirectory() as folder:
            model = Path(folder) / "model.dsl"
            request = Path(folder) / "input.json"
            request.write_text(json.dumps(dict(rows=[], model=model.name)))
            cmd[-2] = request
            for effect, expected in [("next.readable", "INACTIVE"),
                                     ("next.member and next.readable", "VERIFIED"),
                                     ("next.member", "VIOLATION")]:
                model.write_text("mode induction\nsteps 3\nflags member, readable\n"
                                 "init not member and not readable\n"
                                 f"action a: not member => {effect}\ninvariant true\n")
                report = json.loads(subprocess.check_output(cmd))["correspondence"]
                self.assertEqual(report["model"]["status"], expected)
                self.assertEqual(report["logs"]["status"], "UNCHECKED")
            with model.open("a") as f:
                f.write("invariant not member\n")
            self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)

    def test_frozen_evaluation(self):
        from hashlib import sha256
        selected = (HERE / "networkx/selected.json").read_bytes()
        self.assertIn(sha256(selected).hexdigest(), (HERE / "protocol.md").read_text())
        results = json.loads((HERE / "networkx/results.json").read_text())
        self.assertEqual(set(results), {pair["fix"] for pair in json.loads(selected)})
        for key, pair in results.items():
            self.assertEqual(pair["common"], list(range(12)))
            self.assertEqual(pair["parent"]["regression_exit"], [1, 1])
            self.assertEqual(pair["fix"]["regression_exit"], [0, 0])
            self.assertEqual(pair["parent"]["base"], [])
            self.assertEqual(pair["fix"]["base"], [])
            self.assertEqual(len(pair["cleared"]), 17 if key.startswith("b17c43c") else 0)

    @requires_kernel
    @requires_cadical
    def test_inventory(self):
        raw = subprocess.check_output([sys.executable, "-B", HERE / "review.py",
                                       HERE / "example.json", "--inventory"])
        fields = json.loads(raw)
        self.assertTrue(fields["member"]["flag"])
        self.assertTrue(fields["member"]["logged"])
        self.assertTrue(fields["member"]["source_lines"])
        self.assertFalse(fields["readable"]["flag"])

    def test_networkx_question_from_saved_observations(self):
        cmd = [sys.executable, "-B", HERE / "review.py", HERE / "networkx/example.json"]
        raw = subprocess.check_output(cmd).decode("utf-8")
        self.assertIn("件数に含める対象", raw)
        self.assertNotIn("存在するなら", raw)
        reports = json.loads(subprocess.check_output(cmd + ["--json"]))
        first = reports["aggregate"]["logs"]["first"]
        self.assertEqual(first["path"][-1], "add opposite orientation")
        self.assertEqual(first["observations"]["count"], 5)
        self.assertEqual(len(first["observations"]["items"]), 4)
