"""Replay model selection and check scoring without running historical OSS."""
import hashlib
import json
import runpy
import subprocess
import sys
import unittest

from helpers import REPO, requires_cadical, requires_kernel

STUDY = REPO / "research/blind-interactions"


class BlindInteractions(unittest.TestCase):
    @requires_kernel
    @requires_cadical
    def test_frozen_arms(self):
        for target in ("cache", "retry"):
            raw = subprocess.check_output([sys.executable, "-B", STUDY / "plan.py", target],
                                          cwd=REPO, timeout=60)
            arms = json.loads(raw)
            self.assertEqual(arms, json.loads((STUDY / target / "plan.json").read_text()))
            self.assertEqual(set(arms), {"base", "extra", "pairs"})
            self.assertEqual(len({tuple(p) for arm in arms.values() for p in arm}), 12)
            for arm, paths in arms.items():
                for path in paths:
                    self.assertEqual(len(path), 4)
                    flags = (path[0] in ("seed_large", "force"), path[-1] in ("abort", "elapse"))
                    self.assertEqual(sum(flags), 2 if arm == "pairs" else 1)

    def test_inconsistent_or_missing_result_is_not_a_pass(self):
        failures = runpy.run_path(str(STUDY / "compare.py"))["failures"]
        good = {"exit": 0, "rows": [{"failures": []}] * 4}
        bad = {"exit": 0, "rows": [{"failures": ["state"]}] * 4}
        for incomplete in ([good], [good, bad], [good, {"exit": "timeout"}],
                           [{"exit": 0, "rows": []}] * 2):
            self.assertIsNone(failures(incomplete))
        self.assertEqual(failures([bad, bad]), [0, 1, 2, 3])

    def test_frozen_selection_and_persistent_alarms(self):
        protocol = (STUDY / "protocol.md").read_text()
        results = json.loads((STUDY / "results.json").read_text())
        compare = runpy.run_path(str(STUDY / "compare.py"))["compare"]
        self.assertEqual(len(results), 5)
        for target in ("cache", "retry"):
            sealed = (STUDY / target / "selected.json").read_bytes()
            self.assertIn(hashlib.sha256(sealed).hexdigest(), protocol)
            for pair in json.loads(sealed):
                key = pair["fix"]
                summary = compare(results[key])
                for arm in ("base", "extra", "pairs"):
                    row = summary[arm]
                    if key.startswith("a6caf68"):
                        self.assertIsNone(row["cleared"])
                    else:
                        self.assertEqual(row["cleared"], [])
                        expected = [0, 1, 2, 3] if target == "cache" and arm == "pairs" else []
                        self.assertEqual(row["parent"], expected)
                        self.assertEqual(row["fix"], expected)
