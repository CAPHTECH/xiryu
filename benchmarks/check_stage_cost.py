"""Linux CI smoke. Check semantics and accounting, never timing thresholds."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

import stage_cost as cost


def run_rows(*args):
    data = subprocess.check_output(
        [sys.executable, "-B", Path(cost.__file__), "--debug-worker", *args], text=True)
    return [json.loads(line) for line in data.splitlines()]


class StageCostTest(unittest.TestCase):
    def test_sizes_depths_and_parallel_calls(self):
        rows = run_rows("--sizes", "2", "4", "--depths", "0", "1", "2", "--jobs", "2")
        self.assertEqual(len(rows), 12)
        for row in rows:
            self.assertEqual(row["result"], "OK", row)
            stages = row["stages"]
            bad = row["case"] == "unsafe" and row["depth"] == 2
            for name in ("bmc", "explore"):
                self.assertEqual(stages[name]["status"], "VIOLATION" if bad else "VERIFIED")
                self.assertEqual(stages[name]["depth"], 2 if bad else None)
            self.assertGreater(stages["explore"]["states"], 0)
            self.assertEqual(stages["tv"]["status"], "PASS")
            self.assertTrue(stages["tv"]["obligations"])
            for name in ("tv", "bmc"):
                stage = stages[name]
                for key in ("proof_calls", "sat_calls", "cnf_bytes"):
                    self.assertGreater(stage[key], 0)
                self.assertGreaterEqual(stage["drat_bytes"], 0)
                for key in ("elapsed_ns", "proof_ns", "sat_ns"):
                    self.assertIsInstance(stage[key], int)

    def test_limits_and_repetition(self):
        rows = run_rows("--max-states", "1", "--trials", "2")
        self.assertEqual([r["result"] for r in rows], ["LIMIT"] * 4)
        self.assertEqual(rows[0]["model_sha256"], rows[3]["model_sha256"])
        self.assertNotEqual(rows[0]["model_sha256"], rows[1]["model_sha256"])
        for row in rows:
            self.assertIsNone(row["stages"]["explore"]["states"])

    def test_partial_and_mismatched_results(self):
        stages = cost.summarize('{"begin":"tv"}\n{"tool":"sat","ns":5,"bytes":10}')
        self.assertEqual(stages["tv"]["cnf_bytes"], 10)
        self.assertIsNone(stages["tv"]["elapsed_ns"])
        self.assertEqual(stages["tv"]["proof_calls"], 0)
        self.assertIsNone(stages["tv"]["proof_ns"])
        self.assertIsNone(stages["tv"]["drat_bytes"])
        expected = ("VIOLATION", 2)
        self.assertEqual(cost.classify(stages, expected, -9, True), "TIMEOUT")
        self.assertEqual(cost.classify(stages, expected, 1, False), "ERROR")
        stages = {"tv": {"status": "PASS"}, "bmc": {"status": "VIOLATION", "depth": 1},
                  "explore": {"status": "LIMIT"}}
        self.assertEqual(cost.classify(stages, expected, 0, False), "MISMATCH")


if __name__ == "__main__":
    unittest.main()
