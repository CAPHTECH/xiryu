"""Check scoring and the stored records of the condition-list comparison offline."""
from collections import Counter
from hashlib import sha256
import json
import re
import runpy
import subprocess
import sys
import unittest

from helpers import REPO

HERE = REPO / "research/condition-detection"
sys.path.insert(0, str(REPO / "scripts"))
from api_audit.evidence import facts

CLI = REPO / "xiryu-forge-rs/target/release/xiryu"
summarize = runpy.run_path(str(HERE / "summarize.py"))["summarize"]
load = lambda name: json.loads((HERE / name).read_bytes())


def row(base, fixed=(), head=None):
    return dict(base=base, head=head, fixed_by=list(fixed), moved_by=[], broken_by=[], unstable=False)


class ConditionDetection(unittest.TestCase):
    def test_summary_separates_shared_other_and_overlapping_counts(self):
        bad = [1, ["text"]]
        grid = dict(candidates=["f1", "f2", "f3", "f4"], cases={
            "initial/i01": row(bad, ["f1"]),
            "B1/c01": row(bad, ["f1"]), "B1/c02": row(bad, ["f2"]), "B1/c21": row(bad, ["f2"]),
            "R1/c01": row(bad, ["f2"]), "R1/c21": row(bad, ["f3"]), "R1/c22": row(bad, ["feature"]),
            "R1/c23": row(bad, head=bad), "R1/c24": row("invalid")})
        got = summarize(grid)
        self.assertEqual(got["counts"], {"B": [1], "R": [2]})
        self.assertEqual((got["only_R"], got["only_B"], got["both"], got["missed_by_all"]), (["f3"], [], ["f2"], 1))
        self.assertEqual(got["verdict"], "increase observed")
        r = got["people"]["R1"]
        self.assertEqual((r["round1"], r["other"], r["still_on_head"], r["invalid"]), (["f2"], ["feature"], 1, 1))
        grid["cases"]["B2/c01"] = row(bad, ["f3"])
        grid["cases"]["B2/c02"] = row(bad, ["f4"])
        self.assertEqual(summarize(grid)["verdict"], "no difference established")

    def test_only_full_separation_counts_as_a_difference(self):
        bad = [1, ["text"]]
        fixes = ["f1", "f2", "f3"]

        def verdict(**counts):
            return summarize(dict(candidates=fixes, cases={f"{who}/c{i:02d}": row(bad, [fixes[i]] if i < n else [])
                                                           for who, n in counts.items() for i in range(3)}))["verdict"]
        self.assertEqual(verdict(B1=1, B2=2, R1=2, R2=3), "no difference established")
        self.assertEqual(verdict(B1=1, B2=1, R1=2, R2=3), "increase observed")
        self.assertEqual(verdict(B1=2, B2=3, R1=1, R2=1), "decrease observed")

    def test_stored_result_matches_grid_and_frozen_proposals(self):
        grid, results = load("grid.json"), load("results.json")
        self.assertEqual(summarize(grid), results["summary"])
        self.assertEqual(results["summary"]["counts"], {"B": [19, 22, 24], "R": [7, 21, 22]})
        self.assertEqual(results["summary"]["verdict"], "no difference established")
        self.assertEqual(sha256((HERE / "selected.json").read_bytes()).hexdigest(),
                         "d27313d1fbc9abd13261fe29319c83b48f99c432d4c744bf4d3f8973b68b4c3b")
        self.assertEqual([c["fix"] for c in load("selected.json")["candidates"]], grid["candidates"])
        for line in (HERE / "proposals.sha256").read_text().splitlines():
            digest, name = line.split()
            self.assertEqual(sha256((HERE / name).read_bytes()).hexdigest(), digest, name)
        for who in ("B1", "B2", "B3", "R1", "R2", "R3"):
            cases = load(f"proposals/{who}.json")
            self.assertEqual([c["id"] for c in cases], [f"c{i:02d}" for i in range(1, 41)])
            self.assertLessEqual(max(len(c["steps"]) for c in cases), 6)
        groups = load("persistent.json")
        listed = [c for g in groups.values() for c in g["cases"]]
        self.assertEqual(len(listed), len(set(listed)))
        self.assertEqual(len(listed), 94)
        self.assertEqual(Counter(g["kind"] for g in groups.values()),
                         {"defect": 19, "layout": 6, "arguable": 3, "deliberate": 2})
        for case in listed:
            self.assertIsInstance(grid["cases"][case]["head"], list, case)

    def test_agreement_model_covers_the_driver_vocabulary(self):
        source, model = (HERE / "engine.py").read_text(), (HERE / "agree.dsl").read_text()
        kinds = re.findall(r'"(\w+)"', re.search(r"^KINDS = (.*)$", source, re.M)[1])
        ops = "".join(re.findall(r'"([^"]*)"', re.search(r"^OPS = \((.*?)\)\.split", source, re.M | re.S)[1])).split()
        self.assertEqual(re.findall(r"^transition (\w+):", model, re.M), ops)
        self.assertEqual(re.search(r"^flags (.*)$", model, re.M)[1].split(", "), [k + "_diff" for k in kinds])
        proc = subprocess.run([CLI, "check", "--domain", "workflow", HERE / "agree.dsl", "--json"],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["results"][0]["status"], "VERIFIED")

    def test_reserved_fact_suffixes_are_named_in_the_error(self):
        facts({"key_shape": "dotted", "arg_form": "omitted", "arg_effective": "null"})
        for key in ("key_form", "key_effective"):
            with self.assertRaisesRegex(ValueError, key + ".*reserved"):
                facts({key: "dotted"})


if __name__ == "__main__":
    unittest.main()
