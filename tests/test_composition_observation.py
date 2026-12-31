"""#506 Q4. Observed histories supplement the complete comparison."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from helpers import EXAMPLES, REPO, requires_cadical, requires_kernel, result_line, run_xiryu

SOURCE = EXAMPLES / "composition"
EDITORIAL = REPO / "research/composition-change"


class ObservationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def compare(self, old, model, owners, expected, code, *flags):
        def run(args):
            proc = run_xiryu("compose", "--json", *args, *flags, str(old), str(model))
            self.assertEqual(proc.returncode, code, proc)
            return json.loads(proc.stdout)

        full = run([])
        report = run([f"--observe={name}" for name in owners])
        self.assertEqual(report["schema"], "xiryu-compose-observation/v1")
        self.assertEqual(report["full_result"], full["result"])
        for key in ("result", "exit_code", "old", "model", "delta"):
            self.assertEqual(report[key], full[key])
        obs = report["observation"]
        self.assertEqual(obs["owners"], sorted(set(owners)))
        self.assertEqual(obs["result"], expected)
        if expected != "DIFFERENT":
            self.assertIsNone(obs["only_in"])
            self.assertIsNone(obs["witness"])
        if expected != "INCOMPLETE":
            self.assertIsNone(obs["reason"])
        self.assertFalse((self.root / ".xiryu-cache").exists())
        return report

    @requires_cadical
    @requires_kernel
    def test_editorial_projection_and_joint_witness(self):
        old = EDITORIAL / "original.json"
        new = EDITORIAL / "reopened.json"
        for owner in ("site", "draft"):
            doc = self.compare(old, new, [owner], "EQUIVALENT", 1)
            self.assertEqual(doc["result"], "CHANGED")
            self.assertIn("live_draft", doc["delta"]["regressions"]["violations"])
        joint = ["site", "draft", "site"]
        obs = self.compare(old, new, joint, "DIFFERENT", 1)["observation"]
        self.assertEqual(obs["only_in"], "model")
        self.assertEqual(obs["witness"], [
            {"actions": ops, "state": {"draft.state": draft, "site.state": site}}
            for ops, draft, site in [
                ([], "editing", "offline"),
                (["draft.approve"], "approved", "offline"),
                (["site.publish"], "approved", "online"),
                (["draft.reopen"], "editing", "online"),
            ]
        ])
        reverse = self.compare(new, old, joint, "DIFFERENT", 1)["observation"]
        self.assertEqual(reverse["only_in"], "old")
        self.assertEqual(reverse["witness"], obs["witness"])

    def test_hidden_changes_do_not_mask_safety_or_requirements(self):
        old = SOURCE / "checkout.json"
        new = SOURCE / "relaxed.json"
        doc = self.compare(old, new, ["stock"], "EQUIVALENT", 1)
        self.assertFalse(doc["model"]["safe"])
        self.assertIn("paid_without_stock", doc["model"]["violations"])
        self.assertEqual(self.compare(new, new, ["stock"], "EQUIVALENT", 1)["result"], "VIOLATION")
        self.compare(old, old, ["payment"], "EQUIVALENT", 0)
        for flags in [("--max-tuples", "1"), ("--depth", "1")]:
            cut = self.compare(old, new, ["payment"], "INCOMPLETE", 3, *flags)
            self.assertEqual(cut["observation"]["reason"], "ProductLimit")
        plain = run_xiryu("compose", "--observe", "stock", str(old), str(new))
        self.assertEqual((plain.returncode, result_line(plain.stdout)), (1, "CHANGED"))
        self.assertIn("EQUIVALENT", plain.stdout)
        self.assertIn("paid_without_stock", plain.stdout)

    def test_sync_projects_as_one_step(self):
        for f in ["stock.xry", "payment.xry"]:
            shutil.copy(SOURCE / f, self.root)
        old = self.root / "joint.json"
        new = self.root / "disabled.json"
        doc = json.loads((SOURCE / "checkout.json").read_text())
        doc["sync"] = [["payment.charge", "stock.reserve"]]
        del doc["guards"]["payment.charge"]
        old.write_text(json.dumps(doc))
        doc["guards"]["payment.charge"] = {"stock.reserved": True}
        new.write_text(json.dumps(doc))
        for owners, actions in [(["payment"], ["payment.charge"]),
                                (["payment", "stock"], doc["sync"][0])]:
            out = self.compare(old, new, owners, "DIFFERENT", 1, "--strategy=auto")
            self.assertEqual(out["model"]["status"], "Blocked")
            obs = out["observation"]
            self.assertEqual(obs["only_in"], "old")
            self.assertEqual([f["actions"] for f in obs["witness"]], [[], actions])
            self.assertEqual(len(obs["witness"][1]["state"]), len(owners))

    def test_pair_limit_after_both_products_finish(self):
        # Q3-Q4. The hidden clocks have periods 2 and 3. Each concrete graph
        # costs <=4 tuples but the visible tick repeats after six state pairs.
        (self.root / "v.xry").write_text(
            "mode bmc\nsteps 3\nvar on\ninit not on\naction tick: true => not next.on\nforbid false\n")
        paths = []
        for period, rest in [
            (2, "(x and not next.x and not next.y)"),
            (3, "(x and not next.x and next.y) or (y and not next.x and not next.y)"),
        ]:
            clock = f"h{period}.xry"
            (self.root / clock).write_text(
                "mode bmc\nsteps 3\nvar x\nvar y\ninit not x and not y\n"
                f"action turn: true => (not x and not y and next.x and not next.y) or {rest}\n"
                "forbid false\n")
            path = self.root / f"m{period}.json"
            path.write_text(json.dumps({"components": {"v": "v.xry", "h": clock},
                                        "sync": [["h.turn", "v.tick"]], "require": ["v.tick"]}))
            paths.append(path)
        self.compare(*paths, ["v"], "EQUIVALENT", 1, "--max-tuples", "6")
        proc = run_xiryu("compose", "--json", "--observe", "v", "--max-tuples", "5",
                         *map(str, paths))
        self.assertEqual(proc.returncode, 3, proc)
        doc = json.loads(proc.stdout)
        self.assertEqual((doc["result"], doc["exit_code"], doc["full_result"]),
                         ("INCOMPLETE", 3, "CHANGED"))
        self.assertIsNotNone(doc["delta"])
        self.assertEqual(doc["observation"], {"owners": ["v"], "result": "INCOMPLETE",
                                              "reason": "PairLimit", "only_in": None, "witness": None})

    def test_reject_invalid_scope(self):
        path = str(SOURCE / "checkout.json")
        for args in [("stock", path), ("unknown", path, path), ("stock.reserved", path, path),
                     ("stock", "--graph", path, path)]:
            proc = run_xiryu("compose", "--json", "--observe", *args)
            self.assertEqual((proc.returncode, proc.stdout), (2, ""))
            self.assertIn("ERROR", proc.stderr)
        self.assertIn("--observe", run_xiryu("compose", "--help").stdout)
