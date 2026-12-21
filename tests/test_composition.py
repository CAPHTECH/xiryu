"""Explicit product and cross-version contract checks against checkout requirements."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from helpers import EXAMPLES, result_line, run_xiryu

ROOT = EXAMPLES / "composition"
BASE = ROOT / "checkout.json"
LOOSE = ROOT / "relaxed.json"


class Composition(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        for source in ROOT.glob("*.xry"):
            shutil.copy(source, self.path)
        self.data = json.loads(BASE.read_text(encoding="utf8"))

    def write(self, name="model.json"):
        path = self.path / name
        path.write_text(json.dumps(self.data), encoding="utf8")
        return path

    def check(self, code, result, *args):
        proc = run_xiryu("compose", "--json", *map(str, args))
        self.assertEqual(proc.returncode, code, proc)
        if code == 2:
            self.assertFalse(proc.stdout)
            self.assertIn("ERROR", proc.stderr)
            return
        doc = json.loads(proc.stdout)
        self.assertEqual((doc["schema"], doc["exit_code"], doc["result"]),
                         ("xiryu-compose/v1", code, result))
        return doc

    def test_checkout(self):
        safe = self.check(0, "SAFE", BASE)["model"]
        self.assertEqual((safe["safe"], safe["states"]), (True, 3))
        bad = self.check(1, "VIOLATION", LOOSE)["model"]
        self.assertEqual((bad["safe"], bad["states"]), (False, 4))
        trace = bad["violations"]["paid_without_stock"]
        self.assertEqual([s["actions"] for s in trace],
                         [[], ["stock.reserve"], ["payment.charge"], ["stock.release"]])
        self.assertEqual(trace[-1]["state"], {"payment.paid": True, "stock.reserved": False})
        forward = self.check(1, "CHANGED", BASE, LOOSE)
        self.assertEqual((forward["old"], forward["model"]), (safe, bad))
        self.assertEqual(forward["delta"]["added"], trace)
        self.assertIsNone(forward["delta"]["removed"])
        self.assertEqual(self.check(1, "CHANGED", LOOSE, BASE)["delta"]["removed"], trace)
        self.check(1, "VIOLATION", LOOSE, LOOSE)

    def test_obligations_without_behavior_changes(self):
        self.data["require"].remove("payment.refund")
        self.data["forbid"] = {}
        delta = self.check(1, "CHANGED", BASE, self.write())["delta"]
        self.assertEqual(delta["changed_rules"], ["paid_without_stock"])
        self.assertEqual(delta["removed_require"], ["payment.refund"])
        self.assertIsNone(delta["added"])
        self.assertIsNone(delta["removed"])

    def test_weakened_contract_cannot_mask_regression(self):
        del self.data["guards"]["stock.release"]
        self.data["forbid"] = {}
        self.data["require"].remove("payment.refund")
        self.data["guards"]["payment.refund"] = {"payment.paid": False}
        candidate = self.write()
        self.check(0, "SAFE", candidate)
        change = self.check(1, "CHANGED", BASE, candidate)
        lost = change["delta"]["regressions"]
        self.assertEqual(lost["blocked"], ["payment.refund"])
        trace = lost["violations"]["paid_without_stock"]
        self.assertEqual(trace[-1]["actions"], ["stock.release"])
        self.assertEqual(trace[-1]["violations"], [])
        reverse = self.check(1, "CHANGED", candidate, BASE)
        self.assertEqual(reverse["delta"]["regressions"], {"blocked": [], "violations": {}})

    def test_sync_and_order(self):
        self.data["guards"] = {}
        self.data["sync"] = [["payment.charge", "stock.reserve"], ["stock.release", "payment.refund"]]
        version = self.write("a.json")
        self.assertEqual(self.check(0, "SAFE", version)["model"]["states"], 2)
        self.data["sync"][0].reverse()
        self.data["components"] = dict(reversed(list(self.data["components"].items())))
        self.check(0, "MATCH", version, self.write())
        self.data["guards"] = {"payment.charge": {"stock.reserved": True}}
        blocked = self.check(1, "BLOCKED", self.write())
        self.assertEqual(blocked["model"]["blocked"], sorted(self.data["require"]))

    def test_cutoff_preserves_violations(self):
        for flag in ("--depth=1", "--max-tuples=1"):
            doc = self.check(3, "INCOMPLETE", flag, BASE, BASE)
            self.assertIsNone(doc["delta"])
            self.assertFalse(doc["model"]["safe"])
        self.data["forbid"] = {"initial": {"payment.paid": False}}
        partial = self.check(3, "INCOMPLETE", "--depth", 0, self.write())
        self.assertEqual(len(partial["model"]["violations"]["initial"]), 1)

    def test_invalid(self):
        for key, value in [("initial", {"payment.paid": True}), ("guards", {"missing": {}}),
                           ("require", ["stock.bad"]), ("sync", [["stock.reserve", "stock.release"]]),
                           ("forbid", {"bad": {"payment.paid": 1}}), ("guard", {})]:
            with self.subTest(key=key):
                path = self.write()
                path.write_text(json.dumps({**self.data, key: value}), encoding="utf8")
                self.check(2, None, path)
        path.write_text('{"components": {}, "components": {}}', encoding="utf8")
        self.check(2, None, path)

    def test_component_revision_and_incomparable_columns(self):
        path = self.path / "payment.xry"
        src = path.read_text(encoding="utf8")
        path.write_text(src.replace("action refund: paid", "action refund: false"), encoding="utf8")
        change = self.check(1, "CHANGED", BASE, self.write())
        self.assertEqual(change["model"]["blocked"], ["payment.refund"])
        self.assertEqual(change["delta"]["removed"][-1]["actions"], ["payment.refund"])
        path.write_text(src.replace("var paid", "var paid\nvar extra"), encoding="utf8")
        self.check(2, None, BASE, self.write())
        path.write_text(src.replace("forbid false", "forbid paid"), encoding="utf8")
        self.check(2, None, self.write())

    def test_against_independent_checkout_graphs(self):
        # Each bit optionally requires the partner's state at one operation.
        # Enumerate the four concrete (reserved, paid) pairs independently.
        guards = [
            ("stock.reserve", "payment.paid", True),
            ("stock.release", "payment.paid", False),
            ("payment.charge", "stock.reserved", True),
            ("payment.refund", "stock.reserved", False),
        ]
        versions = []
        for mask in range(16):
            self.data["guards"] = {op: {name: value} for i, (op, name, value) in enumerate(guards)
                                   if mask & (1 << i)}
            states = [(False, False)]
            edges = set()
            for reserved, paid in states:
                choices = [
                    (not reserved and (not mask & 1 or paid), (True, paid)),
                    (reserved and (not mask & 2 or not paid), (False, paid)),
                    (not paid and (not mask & 4 or reserved), (reserved, True)),
                    (paid and (not mask & 8 or not reserved), (reserved, False)),
                ]
                for index, (enabled, target) in enumerate(choices):
                    if enabled:
                        edges.add(((reserved, paid), guards[index][0], target))
                        if target not in states:
                            states.append(target)
            blocked = set(self.data["require"]) - {op for _, op, _ in edges}
            unsafe = (False, True) in states
            verdict = "BLOCKED" if blocked else "VIOLATION" if unsafe else "MATCH"
            versions.append((self.write(f"{mask}.json"), edges, blocked, unsafe, verdict))

        def last_edge(trace):
            def state(step):
                return step["state"]["stock.reserved"], step["state"]["payment.paid"]
            return state(trace[-2]), trace[-1]["actions"][0], state(trace[-1])

        for a, old, old_blocked, old_bad, _ in versions:
            for b, new, blocked, bad, verdict in versions:
                with self.subTest(old=a.name, new=b.name):
                    result = "CHANGED" if old != new else verdict
                    doc = self.check(int(result != "MATCH"), result, a, b)
                    self.assertEqual(doc["model"]["blocked"], sorted(blocked))
                    self.assertEqual(bool(doc["model"]["violations"]), bad)
                    delta = doc["delta"]
                    if old == new:
                        self.assertIsNone(delta)
                        continue
                    for direction, expected in (("removed", old - new), ("added", new - old)):
                        if expected:
                            self.assertIn(last_edge(delta[direction]), expected)
                        else:
                            self.assertIsNone(delta[direction])
                    lost = delta["regressions"]
                    self.assertEqual(lost["blocked"], sorted(blocked - old_blocked))
                    self.assertEqual(bool(lost["violations"]), bad and not old_bad)

    def test_initial_and_nondeterministic_edges(self):
        path = self.path / "stock.xry"
        source = path.read_text(encoding="utf8")
        path.write_text(source.replace("init not reserved", "init true"), encoding="utf8")
        initial = self.check(1, "CHANGED", BASE, self.write())["delta"]
        self.assertIsNone(initial["removed"])
        self.assertEqual(len(initial["added"]), 1)
        self.assertTrue(initial["added"][0]["state"]["stock.reserved"])
        # Same states, same operation names, one new outcome (a self loop).
        path.write_text(source.replace("=> next.reserved", "=> havoc(reserved)"), encoding="utf8")
        change = self.check(1, "CHANGED", BASE, self.write())
        self.assertTrue(change["model"]["safe"])
        self.assertEqual(change["old"]["states"], change["model"]["states"])
        start, end = change["delta"]["added"]
        self.assertEqual(end["actions"], ["stock.reserve"])
        self.assertEqual(start["state"], end["state"])
        self.assertIsNone(change["delta"]["removed"])

    def test_plain_result_matches_cli_contract(self):
        self.data["guards"]["payment.charge"] = {"payment.paid": True}
        for args, expected, code in [
            ([BASE], "SAFE", 0), ([BASE, BASE], "MATCH", 0),
            ([self.write()], "BLOCKED", 1), ([LOOSE], "VIOLATION", 1), ([BASE, LOOSE], "CHANGED", 1),
            (["--depth", 0, BASE], "INCOMPLETE", 3),
        ]:
            with self.subTest(result=expected):
                proc = run_xiryu("compose", *map(str, args))
                self.assertEqual((proc.returncode, result_line(proc.stdout)), (code, expected))
                self.assertIn("[xiryu] Scope: explicit product exploration", proc.stdout.splitlines())

    def test_incomparable_columns_precede_search_limits(self):
        path = self.path / "payment.xry"
        path.write_text(path.read_text(encoding="utf8").replace("var paid", "var paid\nvar extra"),
                        encoding="utf8")
        changed = self.write()
        for limit in ("--depth=0", "--max-tuples=1"):
            for a, b in ((BASE, changed), (changed, BASE)):
                with self.subTest(limit=limit, baseline=a.name):
                    proc = run_xiryu("compose", "--json", limit, str(a), str(b))
                    self.assertEqual((proc.returncode, proc.stdout), (2, ""))
                    self.assertIn("incomparable component state columns", proc.stderr)
                    self.assertIn("payment.extra", proc.stderr)
