"""Offline checks for frozen records, acceptance evaluation, and summary of requirement-impl."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import unittest

from helpers import REPO

HERE = REPO / "research/requirement-impl"
sys.path.insert(0, str(HERE))
import summarize as ri_summarize  # noqa: E402
import validate_q as ri_validate  # noqa: E402


class RequirementImpl(unittest.TestCase):
    def test_frozen_hashes_match(self):
        for manifest in ("freeze-design.sha256", "freeze-targets.sha256", "freeze-v1.sha256", "freeze-v2.sha256"):
            lines = (HERE / manifest).read_text(encoding="utf-8").splitlines()
            self.assertTrue(lines, manifest)
            for line in lines:
                digest, rel = line.split("  ", 1)
                self.assertEqual(sha256((HERE / rel).read_bytes()).hexdigest(), digest, f"{manifest}: {rel}")

    def test_evaluate_and_summarize_match_stored_records(self):
        expected_grid = json.loads((HERE / "grid.json").read_text(encoding="utf-8"))
        proc_eval = subprocess.run(
            [sys.executable, "-B", str(HERE / "evaluate.py"), str(HERE / "targets"), str(HERE / "proposals")],
            capture_output=True,
            text=True,
            check=True,
        )
        actual_grid = json.loads(proc_eval.stdout)
        self.assertEqual(actual_grid, expected_grid)

        expected_res = json.loads((HERE / "results.json").read_text(encoding="utf-8"))
        proc_sum = subprocess.run(
            [
                sys.executable,
                "-B",
                str(HERE / "summarize.py"),
                str(HERE / "grid.json"),
                str(HERE / "qa_audit.json"),
                str(HERE / "timing.json"),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        actual_res = json.loads(proc_sum.stdout)
        self.assertEqual(actual_res, expected_res)
        self.assertEqual(actual_res["summary"]["total_passed"]["P"], [47, 47, 47])
        self.assertEqual(actual_res["summary"]["total_passed"]["D"], [47, 47, 47])
        self.assertEqual(actual_res["summary"]["total_passed"]["reading"], "no difference established")

    def test_validator_and_dominance_rules(self):
        for arm in ("P1", "P2", "P3", "D1", "D2", "D3"):
            q1 = json.loads((HERE / "proposals" / arm / "v1" / "questions.json").read_text(encoding="utf-8"))
            q2 = json.loads((HERE / "proposals" / arm / "v2" / "questions.json").read_text(encoding="utf-8"))
            self.assertEqual(ri_validate.validate_questions(q1, 12), [], f"{arm}/v1")
            self.assertEqual(ri_validate.validate_questions(q2, 8), [], f"{arm}/v2")

        over = {"questions": [{"id": f"Q{i}", "sections": ["R1"], "scenario": "s", "question": "q"} for i in range(9)]}
        self.assertTrue(any("too many" in e for e in ri_validate.validate_questions(over, 8)))
        self.assertEqual(ri_summarize.dominance_reading([40, 41, 42], [43, 44, 45]), "increase observed")
        self.assertEqual(ri_summarize.dominance_reading([43, 44, 45], [40, 41, 42]), "decrease observed")
        self.assertEqual(ri_summarize.dominance_reading([47, 47, 47], [47, 47, 47]), "no difference established")


if __name__ == "__main__":
    unittest.main()
