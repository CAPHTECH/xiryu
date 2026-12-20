"""Detection gains require a clean baseline, repeated failure and a common comparison set."""
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

from native_cli import native_xiryu
from helpers import REPO, requires_cadical, requires_kernel

EX = REPO/"research/observation/outbox"
SERVICE = EX/"service.py"
DRIVER = shlex.join([sys.executable, "-B", str(SERVICE)])


@requires_kernel
@requires_cadical
class Ranking(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def generate(self, model="model.dsl", obs="obs.toml"):
        folder = self.root/"sample"
        p = subprocess.run([sys.executable, "-B", REPO/"xiryu-forge/delegate.py", "conformance",
                            "--domain", "protocol", EX/model, EX/obs, "--cmd", DRIVER,
                            "--pbt", folder, "--pbt-strategy", "coverage",
                            "--episodes", "3", "--depth", "4", "--seed", "7"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stdout+p.stderr)
        return folder/"plan.json"

    def rank(self, path, variants, *, code=3, cmd=DRIVER, folder="rank", options=(),
             model="model.dsl", obs="obs.toml"):
        args = [native_xiryu(), "test", "rank", "--domain", "protocol", "--source", SERVICE,
                "--req", EX/"required.txt", "--cmd", cmd, "--pbt-plan", path,
                "--out", self.root/folder, EX/model, EX/obs, *options]
        for name, variant in variants.items():
            args.extend(["--variant", name, variant])
        p = subprocess.run(args, capture_output=True, text=True, timeout=90)
        self.assertEqual(p.returncode, code, p.stdout+p.stderr)
        result = self.root/folder/"report.json"
        if code == 2:
            self.assertFalse(result.exists())
            return p.stderr
        self.assertNotIn(DRIVER, p.stdout)
        report = json.loads(p.stdout)
        self.assertEqual(report, json.loads(result.read_bytes()))
        self.assertEqual(report["exit_code"], code)
        return report

    def test_changed_intermediate_observation_prevents_credit(self):
        from copy import deepcopy
        from types import SimpleNamespace
        from unittest.mock import patch
        with patch.object(sys, "path", [str(REPO/"scripts"), *sys.path]):
            import dsfl_diagnose as diagnosis
            from observation_priority import history

        plan = {"cases": [{"id": "x", "steps": [{"action": "a"}, {"action": "b"}]}]}
        doc = dict(status="CONFORMANCE_VIOLATED",
                   violation=dict(episode=0, step=2, reason_code="GUARD_FALSE", observed={"x": 3},
                                  prev_belief_sample=[{"x": 2}], log=[dict(op="reset"),
                                  dict(op="step", action="a"), dict(op="step", action="b")]),
                   plan=dict(document=plan, hidden=[], results=[dict(observations=[
                       dict(state={"x": 0}), dict(state={"x": 1})])]))
        changed = deepcopy(doc)
        changed["plan"]["results"][0]["observations"][1]["state"]["x"] = 9
        args = SimpleNamespace(out=self.root, cmd=DRIVER)
        with patch.object(diagnosis, "drive", side_effect=[dict(status="CONFORMS"), doc, changed]):
            self.assertIsNone(diagnosis.verified_case(args, 1, "variant", None, plan, doc,
                                                      history_key=history))
        self.assertFalse((self.root/"candidate-1.json").exists())

    def test_replay_coverage_and_overlap(self):
        variants = dict(saved="unsaved", message="missing_message", receipt="missing_receipt",
                        both="both", retry="lost_on_retry")
        report = self.rank(self.generate(), {k: DRIVER+" "+v for k,v in variants.items()})
        self.assertEqual(report["schema"], "xiryu-ranking/v1")
        self.assertEqual(report["baseline_detected"], ["saved"])
        self.assertEqual(report["additional_detected"], ["both", "message", "receipt", "retry"])
        self.assertEqual(report["comparable"], 5)
        self.assertEqual(report["baseline_rate"], 0.2)
        self.assertEqual(report["additional_rate"], 0.8)
        self.assertEqual(report["priority"]["queued"]["histories"], 2)
        self.assertEqual(report["priority"]["receipt"]["histories"], 1)
        self.assertEqual(report["priority"]["receipt"]["additional_histories"], 1)
        self.assertGreater(report["baseline"]["elapsed_ms"], 0)
        first, second = report["ranking"]
        self.assertEqual(first["field"], "queued")
        self.assertEqual(first["additional"], ["both", "message", "retry"])
        self.assertEqual(second["detected"], ["both", "receipt"])
        self.assertEqual(second["additional"], ["receipt"])
        for field, candidate in report["candidates"].items():
            self.assertNotIn("saved", candidate["variants"])
            folder = self.root/"rank"/candidate["directory"]
            for stage in ["requirements.json", "pbt.json"]:
                old = json.loads((self.root/"rank/baseline"/stage).read_bytes())
                new = json.loads((folder/stage).read_bytes())
                self.assertNotEqual(old["inputs"]["obs"], new["inputs"]["obs"])
                new["inputs"]["obs"] = old["inputs"]["obs"]
                self.assertEqual(old, new)
            if field == "queued":
                row = candidate["variants"]["retry"]
                self.assertEqual(row["stage"], "pbt")
                self.assertEqual(row["witness"]["violation"]["actions"], ["submit", "submit"])
                self.assertTrue((folder/row["witness"]["plan"]).is_file())

    def test_weighted_fixed_order(self):
        sample = self.generate()
        options = ["--holdout", "retry", DRIVER+" lost_on_retry",
                   "--importance", "receipt", "3", "--cost", "receipt", "2"]
        result = self.rank(sample, {"both": DRIVER+" both", "message": DRIVER+" missing_message",
                                    "receipt": DRIVER+" missing_receipt"}, options=options)
        self.assertEqual(result["priority"]["receipt"]["score"], 1.5)
        self.assertEqual(result["comparable"], 3)
        self.assertEqual(result["ranking"][0]["field"], "receipt")
        held = result["holdout"]
        self.assertEqual(held["order"], "fixed")
        self.assertEqual(held["ranking"][0]["field"], "receipt")
        self.assertEqual(held["priority"]["receipt"]["detection_rate"], 0)
        self.assertEqual(held["priority"]["queued"]["additional_rate"], 1)
        self.assertEqual(held["priority"]["queued"]["unseen_histories"], 1)
        self.assertEqual(held["additional_detected"], ["retry"])
        self.assertEqual(held["comparable"], 1)
        self.assertTrue((self.root/"rank/holdout/baseline/pbt.json").exists())

    def test_duplicate_failures_do_not_outvote_distinct_histories(self):
        variants = {"one": DRIVER+" missing_message", "two": DRIVER+" lost_on_retry"}
        # Three names with the same outcome stress the ranking, not the raw rate.
        variants.update({str(i): DRIVER+" missing_receipt" for i in range(3)})
        result = self.rank(self.generate(), variants)
        self.assertEqual(result["ranking"][0]["field"], "queued")
        self.assertEqual(result["priority"]["queued"]["score"], 2)
        self.assertEqual(result["priority"]["receipt"]["score"], 1)
        self.assertEqual(len(result["ranking"][1]["detected"]), 3)

    def test_invalid_weights_and_leakage(self):
        sample = self.generate()
        for options in (["--cost", "receipt", "0"], ["--importance", "absent", "1"],
                        ["--importance", "queued", "2"]*2,
                        ["--holdout", "same", DRIVER+"  missing_message"],
                        ["--holdout", "dev", DRIVER+" both"]):
            self.rank(sample, {"dev": DRIVER+" missing_message"}, code=2, options=options)

    def test_unmodeled_and_control(self):
        sample = self.generate("initial.dsl", "initial.toml")
        r = self.rank(sample, {"control": DRIVER}, model="initial.dsl", obs="initial.toml")
        self.assertEqual(r["deferred"][0]["field"], "queued")
        self.assertEqual(r["deferred"][0]["reason"], "declare_state")
        self.assertEqual(list(r["candidates"]), ["receipt"])
        self.assertEqual(r["additional_detected"], [])
        self.assertEqual(r["ranking"][0]["detected"], [])

    def test_invalid_inputs_and_reference_failure(self):
        sample = self.generate()
        variants = {"one": DRIVER}
        self.rank(sample, variants, cmd=DRIVER+" unsaved", code=1)
        self.rank(sample, {"bad": "driver-does-not-exist"}, code=2, folder="bad")
        self.rank(sample, variants, code=2, folder="stale", obs="reviewed.toml")

    def test_driver_error_does_not_score(self):
        f = self.root/"error.py"
        f.write_text(SERVICE.read_text().replace("Path(__file__)", "Path("+repr(str(SERVICE))+")")
                     .replace('return "applied", None', 'return "error", "driver failure"'))
        r = self.rank(self.generate(), {"error": shlex.join([sys.executable, "-B", str(f)])})
        self.assertEqual(r["excluded"], ["error"])
        self.assertEqual(r["comparable"], 0)
        self.assertIsNone(r["baseline_rate"])
        self.assertIsNone(r["additional_rate"])
        self.assertFalse(r["ranking"])
        self.assertFalse(r["baseline_detected"])
