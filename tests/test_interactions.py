"""Check #327 without git history, downloads or previous release binaries."""
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helpers import REPO, requires_cadical, requires_kernel

STUDY = REPO / "research/interactions"


class Interactions(unittest.TestCase):
    def test_search_boundary_and_order(self):
        study = runpy.run_path(str(STUDY / "search.py"))
        a, b = study["TRIGGERS"]
        start = {a: False, b: False}
        left = {a: True, b: False}
        right = {a: False, b: True}
        graph = {"initial": [start], "edges": [
            {"from": start, "actions": ["x.open"], "to": left},
            {"from": left, "actions": ["x.close"], "to": right}]}
        paths, cutoff = study["histories"](graph, 1)
        self.assertTrue(cutoff)
        self.assertEqual(study["overlaps"](paths, (a, b))[a, b], [])
        paths, cutoff = study["histories"](graph, 2)
        self.assertFalse(cutoff)
        self.assertEqual(study["overlaps"](paths, (a, b))[a, b], [])
        # Seeing both flags at different times is insufficient.
        graph["edges"][1]["to"] = {a: True, b: True}
        paths, _ = study["histories"](graph, 2)
        self.assertEqual(study["overlaps"](paths, (a, b))[a, b], [("open", "close")])

    @requires_kernel
    @requires_cadical
    def test_generated_attribution(self):
        out = subprocess.run([sys.executable, "-B", STUDY/"replay.py"], cwd=REPO,
                             text=True, capture_output=True, timeout=90)
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out.stdout)
        search = data["search"]
        self.assertEqual((search["histories"], search["hits"], search["cutoff"]), (27, 8, True))
        self.assertEqual(search["reduced"], search["shortest"])
        self.assertEqual(search["shortest"], ["submit_payment", "dispatch_async_checks",
                                              "retry_gateway_timeout", "pass_fraud_check"])
        self.assertEqual(data["interpretations"]["first_difference"], 5)
        cases = data["after"]
        self.assertEqual(cases["mixed"]["sdk"]["mixed"], "mixed CONFORMANCE_VIOLATED NEVER_APPLIED")
        self.assertEqual(cases["unrelated"]["rows"]["witness"], ["INCOMPLETE", "PATH_NOT_REACHED"])
        self.assertEqual(cases["resolved"]["rows"]["retry"], ["PASS", None])
        self.assertEqual(cases["reverse"]["events"], cases["env"]["events"])

    def test_tradeoff(self):
        study = runpy.run_path(str(STUDY/"delivery.py"))
        results = study["evaluate"]()
        self.assertEqual(len(list(study["candidates"]())), 11)
        for arm, row in results.items():
            self.assertEqual(row["reached"], 23)
            self.assertEqual(row["false_alarms"], 0)
            self.assertEqual(row["pair_histories"], 3 if arm == "pairs" else 1)
            self.assertEqual(row["detected"], ["late", "lost"] if arm == "pairs"
                             else ["late", "lost", "duplicate"])
        self.assertEqual(results["pairs"]["review"], [["after", 10], ["redelivery", 10]])

    def test_explicit_choice_allows_both_responses_but_no_extra_write(self):
        study = runpy.run_path(str(STUDY/"delivery.py"))
        service = study["Service"]
        original = service.deliver

        def alternate(self, key, interrupt=None):
            if key in self.ledger and self.now >= 10:
                if self.fault == "rewrite":
                    self.path.write_text(json.dumps(self.ledger))
                return "duplicate"
            return original(self, key, interrupt)

        with tempfile.TemporaryDirectory() as tmp:
            run = study["replay"]
            expired = run("after", 10, "ok", Path(tmp)/"a")
            with patch.object(service, "deliver", alternate):
                duplicate = run("after", 10, "ok", Path(tmp)/"b")
                extra = run("after", 10, "rewrite", Path(tmp)/"c")
            self.assertEqual([r["trace"][-1][0] for r in (expired, duplicate)], ["expired", "duplicate"])
            self.assertEqual([r["failures"] for r in (expired, duplicate, extra)], [[], [], ["writes"]])
