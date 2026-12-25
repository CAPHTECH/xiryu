"""Offline checks for the frozen records, validator, and summarizer of requirement-blind."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from helpers import REPO

HERE = REPO / "research/requirement-blind"
sys.path.insert(0, str(HERE))
import summarize as rb_summarize  # noqa: E402
import validate as rb_validate  # noqa: E402


class RequirementBlind(unittest.TestCase):
    def test_frozen_hashes_match(self):
        for manifest in ("freeze-design.sha256", "freeze-targets.sha256", "freeze-proposals.sha256"):
            path = HERE / manifest
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertTrue(lines, manifest)
            for line in lines:
                digest, rel = line.split("  ", 1)
                self.assertEqual(sha256((HERE / rel).read_bytes()).hexdigest(), digest, f"{manifest}: {rel}")

    def test_stored_summary_matches_results_json(self):
        expected = json.loads((HERE / "results.json").read_text(encoding="utf-8"))
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(HERE / "summarize.py"),
                str(HERE / "targets"),
                str(HERE / "proposals"),
                str(HERE / "judgement.json"),
                str(HERE / "timing.json"),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        actual = json.loads(proc.stdout)
        self.assertEqual(actual, expected)
        self.assertEqual(actual["summary"]["planted_hits"]["P"], [25, 25, 23])
        self.assertEqual(actual["summary"]["planted_hits"]["D"], [23, 24, 24])
        self.assertEqual(actual["summary"]["planted_hits"]["reading"], "no difference established")

    def test_dominance_reading_rules(self):
        self.assertEqual(rb_summarize.dominance_reading([1, 2, 3], [4, 5, 6]), "increase observed")
        self.assertEqual(rb_summarize.dominance_reading([4, 5, 6], [1, 2, 3]), "decrease observed")
        self.assertEqual(rb_summarize.dominance_reading([1, 3, 5], [4, 5, 6]), "no difference established")
        self.assertEqual(rb_summarize.dominance_reading([3, 3, 3], [3, 4, 5]), "no difference established")

    def test_validator_accepts_all_proposals_and_rejects_bad_inputs(self):
        for arm in ("P1", "P2", "P3", "D1", "D2", "D3"):
            data = json.loads((HERE / "proposals" / arm / "findings.json").read_text(encoding="utf-8"))
            self.assertEqual(rb_validate.validate_data(data), [], arm)

        good_item = {
            "id": "A-01",
            "kind": "ambiguity",
            "sections": ["R1.1"],
            "scenario": "s",
            "outcomes_or_conflict": "o",
            "question": "q",
        }
        over_cap = {"spec_A": [{**good_item, "id": f"A-{i:02d}"} for i in range(19)], "spec_B": []}
        self.assertTrue(any("budget cap" in e for e in rb_validate.validate_data(over_cap)))

        bad_kind = {"spec_A": [{**good_item, "kind": "style"}], "spec_B": []}
        self.assertTrue(any("kind invalid" in e for e in rb_validate.validate_data(bad_kind)))

        with TemporaryDirectory() as tmp:
            bad_path = Path(tmp) / "bad.json"
            bad_path.write_text(json.dumps(bad_kind), encoding="utf-8")
            rc = subprocess.run(
                [sys.executable, "-B", str(HERE / "validate.py"), str(bad_path)],
                capture_output=True,
                text=True,
                check=False,
            ).returncode
            self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
