"""#504 Q4. Graph reuse must preserve both summaries and the complete delta."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from helpers import EXAMPLES, result_line, run_xiryu

SOURCE = EXAMPLES / "composition"


class Recheck(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for spec in ("stock.xry", "payment.xry"):
            shutil.copy(SOURCE / spec, self.root)

    def model(self, name, **updates):
        path = self.root / (name + ".json")
        doc = json.loads((SOURCE / "checkout.json").read_text())
        doc.update(updates)
        path.write_text(json.dumps(doc))
        return path

    def compare(self, old, new, verdict, code, *flags):
        def check(*paths):
            proc = run_xiryu("compose", "--json", *flags, *map(str, paths))
            doc = json.loads(proc.stdout)
            self.assertEqual(proc.returncode, doc["exit_code"])
            return doc

        result = check(old, new)
        self.assertEqual((result["schema"], result["result"], result["exit_code"]),
                         ("xiryu-compose/v1", verdict, code))
        self.assertEqual(result["old"], check(old)["model"])
        self.assertEqual(result["model"], check(new)["model"])
        self.assertFalse((self.root / ".xiryu-cache").exists())
        return result["delta"]

    def test_relabel_intermediate_steps_and_keep_declarations(self):
        old = self.model("old", external=["stock.reserve"])
        new = self.model("new", external=["payment.charge"], require=["payment.charge"],
                         forbid={"reserved": {"stock.reserved": True},
                                 "paid": {"payment.paid": True}})
        delta = self.compare(old, new, "CHANGED", 1)
        self.assertEqual(delta["changed_rules"], ["paid", "paid_without_stock", "reserved"])
        self.assertEqual(delta["removed_require"], ["payment.refund", "stock.release", "stock.reserve"])
        self.assertEqual(delta["regressions"], {"violations": {}, "blocked": []})
        self.assertEqual(delta["impact"]["external_actions"], [])
        self.assertIsNone(delta["added"])
        self.assertIsNone(delta["removed"])
        self.compare(new, old, "CHANGED", 1)
        self.assertIsNone(self.compare(new, new, "VIOLATION", 1))
        self.assertIsNone(self.compare(old, new, "INCOMPLETE", 3, "--max-tuples", "2"))
        self.assertIsNone(self.compare(old, new, "INCOMPLETE", 3, "--depth", "1"))

    def test_redundant_guard_and_real_regression(self):
        old = self.model("old")
        guards = json.loads(old.read_text())["guards"]
        guards["stock.release"]["stock.reserved"] = True
        redundant = self.model("redundant", guards=guards)
        self.assertIsNone(self.compare(old, redundant, "MATCH", 0))
        changed = self.model("changed", guards=guards, forbid={})
        delta = self.compare(old, changed, "CHANGED", 1)
        self.assertEqual(delta["impact"]["changed_guards"], ["stock.release"])
        self.assertEqual(delta["impact"]["affected_actions"], [])
        del guards["stock.release"]
        relaxed = self.model("relaxed", guards=guards, forbid={})
        delta = self.compare(old, relaxed, "CHANGED", 1)
        path = delta["regressions"]["violations"]["paid_without_stock"]
        self.assertEqual([s["actions"] for s in path],
                         [[], ["stock.reserve"], ["payment.charge"], ["stock.release"]])
        self.assertEqual(path[-1]["violations"], [])
        self.assertIsNotNone(delta["added"])

    def test_blocked_baseline_and_priorities(self):
        guards = {"payment.charge": {"payment.paid": True}}
        old = self.model("blocked", guards=guards)
        new = self.model("safe", guards=guards, require=["stock.reserve"])
        self.assertIsNone(self.compare(old, old, "BLOCKED", 1))
        self.compare(old, new, "CHANGED", 1)
        self.compare(new, old, "CHANGED", 1)
        plain = run_xiryu("compose", str(old), str(new))
        self.assertEqual((plain.returncode, result_line(plain.stdout)), (1, "CHANGED"))
        self.assertIn('Old: {"status":"Blocked"', plain.stdout)
        self.assertIn('Model: {"status":"Complete"', plain.stdout)
        invalid = self.model("invalid", forbid={"bad": {"stock.missing": True}})
        error = run_xiryu("compose", "--json", str(old), str(invalid))
        self.assertEqual((error.returncode, error.stdout), (2, ""))
        self.assertIn(str(invalid), error.stderr)
