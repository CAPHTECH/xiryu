"""Offline regression checks for the M29 evidence. No third-party checkout required."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from helpers import requires_kernel, requires_cadical

RECOVERY = Path(__file__).resolve().parents[1]/"research/recovery"


class RecoveryEvidence(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.blind = Path(folder.name)/"blind"
        shutil.copytree(RECOVERY/"blind", self.blind)

    def score(self, *options):
        return subprocess.run([sys.executable, "-B", *options, self.blind/"score.py"],
                              text=True, capture_output=True, timeout=15)

    def test_frozen_predictions(self):
        result = self.score()
        self.assertEqual(result.returncode, 0, result)
        self.assertIn("code detected 1/2 alarms 18/23", result.stdout)
        self.assertIn("guide detected 1/2 alarms 19/23", result.stdout)
        path = self.blind/"code2.json"
        calls = json.loads(path.read_text())
        calls[5]["expected"] = "0.0 googol"
        path.write_text(json.dumps(calls))
        self.assertNotEqual(self.score().returncode, 0)

    def test_consistent_but_incorrect_repetitions(self):
        path = self.blind/"raw.json"
        data = json.loads(path.read_text())
        fix = json.loads((self.blind/"key.json").read_text())["pairs"][1][1]
        for trial in data[1][fix]:
            trial["guide"][11]["value"] = "120 W"
        path.write_text(json.dumps(data))
        for options in [(), ("-O",)]:
            with self.subTest(options=options):
                self.assertNotEqual(self.score(*options).returncode, 0)

    def test_repeated_failure_cannot_replace_a_missing_id(self):
        path = self.blind/"raw.json"
        data = json.loads(path.read_text())
        parent = json.loads((self.blind/"key.json").read_text())["pairs"][1][2]
        for trial in data[1][parent]:
            lines = trial["R"]["detail"]
            lines[0] = lines[1]
        path.write_text(json.dumps(data))
        self.assertNotEqual(self.score().returncode, 0)

    def test_missing_d0_baseline(self):
        path = self.blind/"raw.json"
        data = json.loads(path.read_text())
        for trials in data[2].values():
            for trial in trials:
                trial["code0"][3] = {"exit": None, "detail": "no parent value"}
        path.write_text(json.dumps(data))
        self.assertNotEqual(self.score().returncode, 0)

    def test_shortening_both_files_cannot_change_the_denominator(self):
        for name in ("key", "raw"):
            path = self.blind/f"{name}.json"
            data = json.loads(path.read_text())
            (data["pairs"] if name == "key" else data).pop()
            path.write_text(json.dumps(data))
        result = self.score()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("candidate list changed", result.stderr)

    def test_failure_ids_are_distinct_even_if_error_messages_differ(self):
        path = self.blind/"raw.json"
        data = json.loads(path.read_text())
        parent = json.loads((self.blind/"key.json").read_text())["pairs"][1][2]
        for trial in data[1][parent]:
            lines = trial["R"]["detail"]
            lines[0] = lines[1].split(" - ")[0] + " - ValueError: another detail"
        path.write_text(json.dumps(data))
        self.assertNotEqual(self.score().returncode, 0)

    @requires_kernel
    @requires_cadical
    def test_editor_followup(self):
        result = subprocess.run([sys.executable, "-B", RECOVERY/"editor/followup.py"],
                                capture_output=True, text=True, timeout=90)
        self.assertEqual(result.returncode, 0, result)
        self.assertIn("M8 implementation: pair missed, extended and composed plans detected", result.stdout)

    @requires_kernel
    def test_mutation_reach_requires_inserted_write(self):
        result = subprocess.run([sys.executable, "-B", RECOVERY/"editor/experiment.py"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result)
        evidence = json.loads(result.stdout)["evidence"]
        self.assertEqual(evidence["M7"]["reached_by"], ["suf", "scf", "ssfg", "susgf", "ssgf"])
        self.assertTrue(evidence["M8"]["reached"])
