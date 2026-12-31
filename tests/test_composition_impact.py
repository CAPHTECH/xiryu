"""#500. Impact checks use the current model and leave full outputs intact."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from helpers import EXAMPLES, result_line, run_xiryu

MODE = "--strategy=impact"
ROOT = EXAMPLES / "composition"


class CompositionImpact(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "model.json"
        self.cache = self.root / ".xiryu-cache/model.json.impact.json"
        for f in ["payment.xry", "stock.xry"]:
            shutil.copy(ROOT / f, self.root)
        self.doc = json.loads((ROOT / "checkout.json").read_text())
        self.doc["components"]["log"] = "stock.xry"
        self.doc["require"].append("log.reserve")

    def cli(self, *args):
        self.path.write_text(json.dumps(self.doc), encoding="utf8")
        return run_xiryu("compose", "--json", *map(str, args), str(self.path))

    def safe(self, checked, reused, *args):
        proc = self.cli(MODE, *args)
        self.assertEqual(proc.returncode, 0, proc)
        doc = json.loads(proc.stdout)
        self.assertEqual((doc["schema"], doc["result"], doc["exit_code"]),
                         ("xiryu-compose-impact/v1", "SAFE", 0))
        self.assertEqual((doc["checked_states"], doc["validated_states"]), (checked, reused))
        for key, count in [("checked", checked), ("reused", reused)]:
            self.assertEqual(sum(scope["states"] for scope in doc[key]), count)
        return doc

    def fallback(self, code, *args):
        full = self.cli(*args)
        actual = self.cli(MODE, *args)
        self.assertEqual(full.returncode, code, full)
        self.assertEqual((actual.returncode, actual.stdout, actual.stderr),
                         (code, full.stdout, full.stderr))
        return json.loads(full.stdout) if code != 2 else None

    def test_changes_are_local_but_a_guard_regression_still_replays(self):
        # Q1-Q2. The two checkout guards close over both owners. The log is independent.
        self.assertEqual(json.loads(self.cli().stdout)["model"]["states"], 6)
        first = self.safe(5, 0)
        log, shop = first["checked"]
        self.assertEqual(log, {"owners": ["log"], "required": ["log.reserve"],
                               "rules": [], "states": 2})
        self.assertEqual(shop["owners"], ["payment", "stock"])
        self.assertEqual(shop["rules"], ["paid_without_stock"])
        self.assertEqual(sorted(shop["required"]), sorted(self.doc["require"][:-1]))
        self.assertEqual(self.safe(0, 5)["reused"], [log, shop])
        self.doc["require"].append("log.release")
        changed = self.safe(2, 3)
        self.assertEqual(changed["reused"], [shop])
        self.assertEqual(changed["checked"][0]["owners"], ["log"])
        self.doc["guards"]["stock.release"]["stock.reserved"] = True
        self.assertEqual(self.safe(3, 2)["checked"][0]["owners"], shop["owners"])
        saved = self.cache.read_bytes()
        del self.doc["guards"]["stock.release"]
        witness = self.fallback(1)["model"]["violations"]["paid_without_stock"]
        self.assertEqual([s["actions"] for s in witness],
                         [[], ["stock.reserve"], ["payment.charge"], ["stock.release"]])
        self.assertEqual(self.cache.read_bytes(), saved)

    def test_cache_damage_and_limits(self):
        # Q2-Q3. Full needs >5 tuples, but each of the two projections fits.
        self.assertEqual(self.cli("--max-tuples", 5).returncode, 3)
        self.safe(5, 0, "--max-tuples", 5)
        self.safe(0, 5, "--max-tuples", 5)
        self.safe(5, 0)
        doc = json.loads(self.cache.read_text())
        self.assertEqual(doc["schema"], "xiryu-compose-impact-cache/v1")
        key = next(k for k, rows in doc["entries"].items() if len(rows) == 3)
        doc["entries"][key].pop()
        self.cache.write_text(json.dumps(doc))
        self.safe(3, 2)
        for invalid in ["{", "null", '{"schema":"xiryu-compose-impact-cache/v2"}']:
            self.cache.write_text(invalid)
            self.safe(5, 0)

    def test_preserve_full_and_snapshot(self):
        self.safe(5, 0)
        saved = self.cache.read_bytes()
        for edits, flags, code in [
            ({"external": ["log.reserve"]}, [], 0), ({"forbid": {}}, [], 0),
            ({"forbid": {"bad": {}}}, [], 1),
            ({"initial": {"log.reserved": True}, "require": ["stock.reserve"]}, [], 2),
            ({"guards": {**self.doc["guards"], "log.reserve": {"log.reserved": True}}}, [], 1),
            ({"sync": [["stock.reserve", "log.reserve"]]}, [], 0),
            ({}, ["--graph"], 0), ({}, [self.path], 0),
            ({}, ["--max-tuples", 1], 3), ({}, ["--depth", 1], 3),
        ]:
            with self.subTest(edits=edits, flags=flags):
                old = self.doc
                self.doc = {**old, **edits}
                self.fallback(code, *flags)
                self.assertEqual(self.cache.read_bytes(), saved)
                self.doc = old
        for args in ([], ["--strategy=auto"], ["--strategy=refine"],
                     ["--strategy=refine-cached"], ["--incremental"]):
            self.assertEqual(self.cli(*args).returncode, 0)
            self.assertEqual(self.cache.read_bytes(), saved)

    def test_auto_tries_fresh_scopes_only_after_refinement_misses(self):
        # Q5. Five candidates cover checkout (one start and four edges).
        # Both concrete and abstract products need more with the extra log.
        budget = ("--max-tuples", 5)
        full = self.cli(*budget)
        self.assertEqual(full.returncode, 3)
        self.assertEqual(json.loads(full.stdout)["model"]["status"], "TupleLimit")
        self.assertEqual(self.cli("--strategy=refine", *budget).stdout, full.stdout)
        auto = self.cli("--strategy=auto", *budget)
        self.assertEqual(auto.returncode, 0, auto)
        self.assertFalse(self.cache.parent.exists())
        expected = self.safe(5, 0, *budget)
        self.assertEqual(json.loads(auto.stdout), expected)
        # A valid warm cache would instead return zero fresh states.
        saved = self.cache.read_bytes()
        self.assertEqual(self.cli("--strategy=auto", *budget).stdout, auto.stdout)
        plain = run_xiryu("compose", "--strategy", "auto", "--max-tuples", "5", str(self.path))
        self.assertEqual((plain.returncode, result_line(plain.stdout)), (0, "SAFE"))
        self.assertIn("impact", result_line(plain.stdout, "[xiryu] Scope: "))
        self.assertEqual(self.cache.read_bytes(), saved)

    def test_auto_keeps_priorities_limits_and_partial_witnesses(self):
        # Q5. Explicit impact can also finish at 12 tuples or depth 3.
        # A completed refinement wins, and a depth cutoff alone never retries.
        refine = self.cli("--strategy=refine", "--max-tuples", 12)
        self.assertEqual(json.loads(refine.stdout)["schema"], "xiryu-compose-refinement/v1")
        self.assertEqual(self.cli("--strategy=auto", "--max-tuples", 12).stdout, refine.stdout)
        for flags in [("--max-tuples", 4), ("--depth", 3), ("--max-tuples", 5, "--graph"),
                      ("--max-tuples", 5, self.path), ("--max-tuples", 5, "--incremental")]:
            with self.subTest(flags=flags):
                full = self.cli(*flags)
                self.assertEqual(full.returncode, 3, full)
                actual = self.cli("--strategy=auto", *flags)
                self.assertEqual((actual.returncode, actual.stdout), (3, full.stdout))
        del self.doc["guards"]["stock.release"]
        full = self.cli("--max-tuples", 14)
        self.assertIn("paid_without_stock", json.loads(full.stdout)["model"]["violations"])
        actual = self.cli("--strategy=auto", "--max-tuples", 14)
        self.assertEqual((actual.returncode, actual.stdout), (3, full.stdout))
        self.assertFalse(self.cache.parent.exists())

    def test_options_plain_and_write_failure(self):
        self.assertIn("impact", run_xiryu("compose", "--help").stdout)
        for flags in [(MODE, "--incremental"), ("--incremental", MODE, "--strategy=auto")]:
            self.assertEqual(self.cli(*flags).returncode, 2)
        self.assertFalse(self.cache.parent.exists())
        self.cache.parent.write_text("unwritable")
        proc = self.cli(MODE)
        self.assertEqual((proc.returncode, json.loads(proc.stdout)["result"]), (0, "SAFE"))
        self.assertIn("[xiryu] WARNING", proc.stderr)
        self.cache.parent.unlink()
        self.safe(5, 0)
        plain = run_xiryu("compose", "--strategy", "impact", str(self.path))
        self.assertEqual((plain.returncode, result_line(plain.stdout)), (0, "SAFE"))
        self.assertIn("impact", result_line(plain.stdout, "[xiryu] Scope: "))
        self.assertIn("paid_without_stock", plain.stdout)
