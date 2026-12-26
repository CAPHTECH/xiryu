"""Explicit product and cross-version contract checks against checkout requirements."""
import json
import shlex
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import EXAMPLES, requires_cadical, requires_kernel, result_line, run_xiryu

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
        blocked = change["delta"]["impact"]["first_divergence"]["blocked"]["payment.refund"]
        self.assertEqual(blocked["divergence"]["failed_guards"], ["payment.refund"])
        self.assertEqual(blocked["old_path"][-1]["actions"], ["payment.refund"])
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

    @requires_cadical
    @requires_kernel
    def test_declarative_impact(self):
        system, revised = ROOT / "system.toml", ROOT / "revised.toml"
        graph = self.check(0, "SAFE", "--graph", system)["model"]["graph"]
        self.assertEqual(graph["initial"], [{"payment.state": "unpaid", "stock.units": 0}])
        self.assertEqual(len(graph["edges"]), 4)
        report = self.check(1, "CHANGED", system, revised)
        impact = report["delta"]["impact"]
        self.assertEqual(impact["changed_guards"], ["stock.release"])
        self.assertEqual(impact["affected_actions"], ["payment.refund", "stock.release", "stock.reserve"])
        divergence = impact["first_divergence"]["violations"]["paid_without_stock"]
        self.assertEqual((divergence["step"], divergence["reason"], divergence["failed_guards"]),
                         (3, "guard_false", ["stock.release"]))
        self.assertNotIn("graph", self.check(1, "VIOLATION", "--graph", revised)["model"])
        self.assertNotIn("graph", self.check(3, "INCOMPLETE", "--graph", "--depth=1", system)["model"])
        self.check(2, None, "--graph", system, revised)

    @requires_cadical
    @requires_kernel
    def test_local_safety_and_old_obligations(self):
        src = (ROOT / "inventory.dsl").read_text(encoding="utf8").replace("units > 1", "units == 1")
        self.data = {"components": {"stock": {"domain": "protocol", "spec": "stock.dsl"}},
                     "require": ["stock.reserve"]}
        spec = self.path / "stock.dsl"
        spec.write_text(src, encoding="utf8")
        bad = self.check(1, "VIOLATION", self.write())
        rule, = bad["model"]["violations"]
        self.assertEqual(bad["model"]["violations"][rule][-1]["state"], {"stock.units": 1})
        spec.write_text(src.replace("reserve: units == 0", "reserve: false"), encoding="utf8")
        old = self.write("old.json")
        self.data["components"]["stock"]["spec"] = "new.dsl"
        (self.path / "new.dsl").write_text(src.replace("forbid units == 1", "forbid false"), encoding="utf8")
        result = self.check(1, "CHANGED", old, self.write())
        self.assertIn(rule, result["delta"]["regressions"]["violations"])
        self.assertEqual(result["delta"]["impact"]["first_divergence"]["violations"][rule]["reason"],
                         "local_transition")
        self.data["forbid"] = {"impossible": {"stock.units": 9}}
        self.check(2, None, self.write())
        del self.data["forbid"]
        self.data["initial"] = {"stock.units": True}
        self.check(2, None, self.write())

    @requires_cadical
    @requires_kernel
    def test_domain_and_label_errors(self):
        self.data = {"components": {"pay": {"domain": "state_machine", "spec": "pay.dsl"}},
                     "require": ["pay.charge"]}
        spec = self.path / "pay.dsl"
        src = (ROOT / "payment.dsl").read_text(encoding="utf8")
        spec.write_text(src, encoding="utf8")
        self.data["initial"] = {"pay.state": "missing"}
        self.check(2, None, self.write())
        del self.data["initial"]
        self.check(0, "SAFE", self.write())
        spec.write_text(src.replace("mode induction", "mode ltl") + "eventually state == paid\n", encoding="utf8")
        self.check(2, None, self.write())
        self.data["components"]["pay"] = {"domain": "workflow", "spec": str(EXAMPLES / "api/payment_v2_design.dsl")}
        self.data["require"] = ["pay.settle_capture"]
        self.check(0, "SAFE", self.write())

    @requires_cadical
    @requires_kernel
    def test_generated_product_against_checkout(self):
        out = self.path / "suite"
        args = ["test", "plan", "generate", "--compose", str(ROOT / "system.toml"), "--out", str(out)]
        run = run_xiryu(*args)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout), {"cases": 12, "states": 3, "edges": 4})
        contents = {f.name: f.read_bytes() for f in out.iterdir()}
        self.assertEqual(run_xiryu(*args).returncode, 2)
        self.assertEqual(contents, {f.name: f.read_bytes() for f in out.iterdir()})
        cmd = shlex.join([sys.executable, "-B", str(ROOT / "checkout.py")])
        replay = ["conformance", "--domain", "protocol", str(out / "model.dsl"), str(out / "obs.toml"),
                  "--plan", str(out / "plan.json"), "--json", "--cmd"]
        good = run_xiryu(*replay, cmd)
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertEqual(json.loads(good.stdout)["stats"], dict(episodes=12, steps=24, applied=16, rejected=8, parallel=0))
        bad = run_xiryu(*replay, cmd + " --bug")
        self.assertEqual(bad.returncode, 1, bad.stderr)
        failure = json.loads(bad.stdout)["violation"]
        self.assertEqual((failure["reason_code"], failure["step"]), ("GUARD_FALSE", 3))
        self.assertEqual(failure["observed"], {"payment_state": "paid", "stock_units": 0})
        unsafe = self.path / "unsafe"
        refused = run_xiryu(*args[:4], str(ROOT / "revised.toml"), "--out", str(unsafe))
        self.assertEqual(refused.returncode, 1)
        self.assertFalse(unsafe.exists())

    @requires_cadical
    @requires_kernel
    def test_atomic_plan_and_refused_ambiguous_reset(self):
        self.data["guards"] = {}
        self.data["sync"] = [["stock.reserve", "payment.charge"], ["payment.refund", "stock.release"]]
        out = self.path / "atomic"
        args = ["test", "plan", "generate", "--compose", str(self.write()), "--out"]
        run = run_xiryu(*args, str(out))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout), {"states": 2, "edges": 2, "cases": 4})
        mapping = json.loads((out / "mapping.json").read_text(encoding="utf8"))
        self.assertEqual(mapping["actions"]["payment_charge_and_stock_reserve"],
                         ["payment.charge", "stock.reserve"])
        spec = self.path / "stock.xry"
        spec.write_text(spec.read_text(encoding="utf8").replace("init not reserved", "init true"),
                        encoding="utf8")
        refused = self.path / "refused"
        proc = run_xiryu(*args, str(refused))
        self.assertEqual(proc.returncode, 2, proc)
        self.assertIn("unique reset", proc.stderr)
        self.assertFalse(refused.exists())

    @requires_cadical
    @requires_kernel
    def test_integer_range_changes_are_incomparable(self):
        # Even when the reachable graph is unchanged, the old forbidden
        # valuation table cannot judge newly declared integers.
        src = (ROOT / "inventory.dsl").read_text(encoding="utf8")
        src = src.replace("units > 1", "units == 1")
        for limit in (1, 2):
            filename = f"stock{limit}.dsl"
            (self.path / filename).write_text(src.replace("0..1", f"0..{limit}"), encoding="utf8")
            self.data = {"components": {"stock": {"domain": "protocol", "spec": filename}},
                         "guards": {"stock.reserve": {"stock.units": 1}}}
            self.write(f"model{limit}.json")
        a, b = self.path / "model1.json", self.path / "model2.json"
        self.check(0, "MATCH", a, a)
        self.check(2, None, a, b)
        self.check(2, None, "--depth=0", b, a)

    @requires_cadical
    @requires_kernel
    def test_generated_observations_include_unreachable_values(self):
        for name in ("payment.dsl", "inventory.dsl"):
            shutil.copy(ROOT / name, self.path)
        self.data = {"components": {"payment": {"domain": "state_machine", "spec": "payment.dsl"},
                                    "stock": {"domain": "protocol", "spec": "inventory.dsl"}},
                     "forbid": {"invalid": {"payment.state": "paid", "stock.units": 0}}}
        for action, guard in (("payment.charge", {"payment.state": "paid"}),
                              ("stock.reserve", {"stock.units": 1})):
            with self.subTest(action=action):
                self.data["guards"] = {"payment.charge": {"stock.units": 1}, action: guard}
                out = self.path / action
                gen = run_xiryu("test", "plan", "generate", "--compose", str(self.write()), "--out", str(out))
                self.assertEqual(gen.returncode, 0, gen.stderr)
                cmd = shlex.join([sys.executable, "-B", str(ROOT / "checkout.py")])
                run = run_xiryu("conformance", "--domain", "protocol", str(out / "model.dsl"),
                                str(out / "obs.toml"), "--plan", str(out / "plan.json"), "--json", "--cmd", cmd)
                report = json.loads(run.stdout)
                self.assertEqual((run.returncode, report["status"], report["violation"]["reason_code"]),
                                 (1, "CONFORMANCE_VIOLATED", "GUARD_FALSE"))

    @requires_cadical
    @requires_kernel
    def test_sparse_product_keeps_full_domains(self):
        (self.path / "counter.dsl").write_text(
            "mode bmc\nsteps 1\nint count 0..63\ninit count == 0\n"
            "action go: count == 0 => next.count == 1\nforbid false\n", encoding="utf8")
        self.data = {"components": {k: {"domain": "protocol", "spec": "counter.dsl"} for k in "abc"},
                     "require": [f"{k}.go" for k in "abc"]}
        out = self.path / "suite"
        proc = run_xiryu("test", "plan", "generate", "--compose", str(self.write()), "--out", str(out))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), {"states": 8, "edges": 12, "cases": 24})
        self.assertEqual((out / "model.dsl").read_text(encoding="utf8").count("0..63"), 3)

    @requires_cadical
    @requires_kernel
    def test_plan_generation_honors_compose_limits(self):
        (self.path / "counter.dsl").write_text(
            "mode bmc\nsteps 2\nint i 0..34\ninit i == 0\n"
            "action bump: i < 34 => next.i == i + 1\nforbid false\n", encoding="utf8")
        self.data = {"components": {"c": {"domain": "protocol", "spec": "counter.dsl"}},
                     "require": ["c.bump"]}
        out = self.path / "suite"
        args = ["test", "plan", "generate", "--compose", str(self.write()), "--out", str(out)]
        for flags, status in [([], "DepthLimit"), (["--depth", "34", "--max-tuples", "34"], "TupleLimit")]:
            with self.subTest(status=status):
                run = run_xiryu(*args, *flags)
                self.assertEqual(run.returncode, 3, run.stderr)
                self.assertEqual(json.loads(run.stdout)["model"]["status"], status)
                self.assertFalse(out.exists())
        run = run_xiryu(*args, "--depth", "34", "--max-tuples", "35")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout), {"states": 35, "edges": 34, "cases": 35})
        cases = json.loads((out / "plan.json").read_text(encoding="utf8"))["cases"]
        self.assertEqual(len(cases[-1]["steps"]), 35)

    @requires_cadical
    @requires_kernel
    def test_generation_accounts_for_replayed_prefixes(self):
        # The joint step tries 40**3 assignments. All second-state probes
        # repeat it after reset, including those ending in a rejection.
        (self.path / "set.dsl").write_text(
            "mode bmc\nsteps 1\nint n 0..39\ninit n == 0\n"
            "action setmax: n == 0 => next.n == 39\nforbid false\n", encoding="utf8")
        idle = "".join(f"action idle{i}: false => true\n" for i in range(79))
        (self.path / "idle.xry").write_text(
            f"mode bmc\nsteps 1\nvar flag\ninit not flag\n{idle}forbid false\n", encoding="utf8")
        components = {k: {"domain": "protocol", "spec": "set.dsl"} for k in "abc"}
        self.data = {"components": {**components, "x": "idle.xry"},
                     "sync": [[f"{k}.setmax" for k in "abc"]], "require": ["a.setmax"]}
        out = self.path / "suite"
        proc = run_xiryu("test", "plan", "generate", "--compose", str(self.write()), "--out", str(out))
        self.assertEqual(proc.returncode, 2, proc)
        self.assertIn("replay", proc.stderr)
        self.assertIn("state checks", proc.stderr)
        self.assertFalse(out.exists())

    @requires_cadical
    @requires_kernel
    def test_editor_recovery(self):
        editor = EXAMPLES.parent / "research/recovery/editor"
        new = editor / "accepted.toml"
        self.check(0, "SAFE", new)
        self.check(1, "BLOCKED", editor / "blocked.toml")
        self.check(0, "SAFE", editor / "masked.toml")
        comparison = self.check(1, "CHANGED", new, editor / "original.toml")
        first = comparison["delta"]["impact"]["first_divergence"]["violations"]["stale"]
        self.assertEqual((first["step"], first["failed_guards"]), (3, ["job.finish"]))
        out = self.path / "suite"
        gen = run_xiryu("test", "plan", "generate", "--compose", str(new), "--out", str(out))
        self.assertEqual(gen.returncode, 0, gen)
        self.assertEqual(json.loads(gen.stdout)["cases"], 24)
        run = run_xiryu("conformance", "--domain", "protocol", str(out / "model.dsl"),
                        str(out / "obs.toml"), "--plan", str(out / "plan.json"),
                        "--cmd", shlex.join([sys.executable, "-B", str(editor / "driver.py")]))
        self.assertEqual(run.returncode, 0, run)
        self.assertIn("24 episode(s), 64 step(s)", run.stdout)

    @requires_cadical
    @requires_kernel
    def test_multi_vendor_containers_and_external_actions(self):
        mv = ROOT / "multi_vendor"
        safe = mv / "safe.toml"
        unsafe = mv / "unsafe.toml"
        doc_safe = self.check(0, "SAFE", "--graph", safe)
        self.assertEqual(doc_safe["model"]["external_actions"], ["idp.revoke_alice", "pay.charge_api"])
        doc_bad = self.check(1, "VIOLATION", unsafe)
        trace = doc_bad["model"]["violations"]["fail_open_timeout"]
        self.assertEqual(trace[-1]["state"]["pay.resp"], "timeout")
        self.assertTrue(trace[-1]["state"]["app.access"])
        diff = self.check(1, "CHANGED", safe, unsafe)
        self.assertIn("external_actions", diff["delta"]["impact"])
        self.assertIn("external", diff["delta"]["impact"]["first_divergence"]["violations"]["fail_open_timeout"])
        inc = self.check(3, "INCOMPLETE", "--depth", "1", safe)
        self.assertIsNone(inc["delta"])
