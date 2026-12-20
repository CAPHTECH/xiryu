"""Offline consistency checks for the historical experiment, not an upstream replay."""
import json
import runpy
import unittest

from helpers import REPO

ROOT = REPO/"research/oss-blind"
verify = runpy.run_path(str(ROOT/"compare.py"))["verify"]


class HistoricalEvidence(unittest.TestCase):
    def test_records(self):
        for folder in (ROOT, ROOT/"sorted"):
            with self.subTest(folder=folder.name):
                read = lambda file: json.loads((folder/file).read_bytes())
                data = read("results.json")
                self.assertIn("old", verify(folder, data))
                self.assertEqual(read("fixed.json")["cases"], read("selected.json")["cases"])
                self.assertNotEqual(read("fixed.json")["inputs"]["obs"], read("selected.json")["inputs"]["obs"])
                next(iter(data.values()))["parent"]["old"][1]["status"] = "different"
                with self.assertRaisesRegex(ValueError, "unstable"):
                    verify(folder, data)
                with self.assertRaisesRegex(ValueError, "cohort"):
                    verify(folder, {})
