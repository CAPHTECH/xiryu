"""#512 Q4. Compare once and issue matching, separately bound strict probes.

Only generate from complete safe products with deterministic transitions and
unique reset. No implementation runs during generation. No partial plans on
semantic failures. Preserve full-suite generation without --against.
"""
import json
from pathlib import Path
import shlex
import shutil
import sys
import tempfile
import unittest

from helpers import EXAMPLES, REPO, requires_cadical, requires_kernel, run_xiryu

ROOT = REPO / "research/composition-change"
OLD, NEW = ROOT / "original.json", ROOT / "reopened.json"
PLAN = ("test", "plan", "generate")


@requires_cadical
@requires_kernel
class WitnessPlan(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "out"

    def generate(self, old, model, *flags, code=0):
        proc = run_xiryu(*PLAN, "--compose", str(model), "--against", str(old),
                         "--out", str(self.out), *flags)
        self.assertEqual(proc.returncode, code, proc)
        if code:
            self.assertFalse(self.out.exists())
        if code == 2:
            return proc.stderr
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["schema"], "xiryu-compose-plan/v1")
        if code == 0:
            self.assertEqual(doc["result"], "GENERATED")
            for side in ["old", "model"]:
                folder = self.out / side
                cases = json.loads((folder / "plan.json").read_text())["cases"]
                self.assertEqual(len(cases), 1)
                self.assertEqual(cases[0]["purpose"], "strict_probe")
                mapping = json.loads((folder / "mapping.json").read_text())["actions"]
                self.assertEqual([mapping[s["action"]] for s in cases[0]["steps"]], doc["actions"])
        if code == 3:
            self.assertEqual(doc["result"], "INCOMPLETE")
        return doc

    def test_hidden_publish_replayed_in_both_directions(self):
        doc = self.generate(OLD, NEW, "--observe", "draft", "--refusals")
        self.assertEqual((doc["only_in"], doc["owners"]), ("old", ["draft"]))
        self.assertEqual([f["outcome"] for f in doc["witness"]], ["initial", "applied", "refused"])
        self.assertEqual(doc["actions"], [["draft.approve"], ["site.publish"], ["draft.reopen"]])
        cmd = shlex.join([sys.executable, "-B", str(ROOT / "editor.py")])
        for side, reason in [("old", "GUARD_FALSE"), ("model", "ENABLED_REJECTED")]:
            folder = self.out / side
            for version, driver in [("old", cmd), ("model", cmd + " --reopen-live")]:
                proc = run_xiryu("conformance", "--domain", "protocol", str(folder / "model.dsl"),
                                 str(folder / "obs.toml"), "--plan", str(folder / "plan.json"),
                                 "--json", "--cmd", driver)
                match = side == version
                self.assertEqual(proc.returncode, 0 if match else 1, proc)
                report = json.loads(proc.stdout)
                if match:
                    self.assertEqual(report["status"], "CONFORMS")
                    stats = report["stats"]
                    self.assertEqual((stats["episodes"], stats["steps"], stats["rejected"]),
                                     (1, 3, int(side == "old")))
                else:
                    self.assertEqual(report["status"], "CONFORMANCE_VIOLATED")
                    violation = report["violation"]
                    self.assertEqual((violation["step"], violation["reason_code"]), (3, reason))
        snapshot = {p: p.read_bytes() for p in self.out.rglob("*") if p.is_file()}
        again = run_xiryu(*PLAN, "--compose", str(NEW), "--against", str(OLD), "--observe=draft",
                          "--refusals", "--out", str(self.out))
        self.assertEqual(again.returncode, 2)
        self.assertEqual(snapshot, {p: p.read_bytes() for p in self.out.rglob("*") if p.is_file()})

    def test_suggested_and_explicit_observers(self):
        for flags in [("--suggest-observations",), ("--observe=site", "--observe=draft")]:
            self.out = self.root / flags[0].strip("-")
            doc = self.generate(OLD, NEW, "--observe=site", *flags)
            self.assertEqual((doc["only_in"], doc["owners"]), ("model", ["draft", "site"]))
            self.assertEqual(doc["actions"], [["draft.approve"], ["site.publish"], ["draft.reopen"]])

    def test_holds_and_errors_do_not_write(self):
        for flags, reason in [((), "NoDifference"), (("--max-tuples=1",), "ProductLimit")]:
            doc = self.generate(OLD, NEW, "--observe=draft", *flags, code=3)
            self.assertEqual(doc["reason"], reason)
        self.assertIn("--observe", self.generate(OLD, NEW, code=2))
        self.assertIn("unknown owner", self.generate(OLD, NEW, "--observe=absent", code=2))
        data = json.loads(NEW.read_text())
        data["forbid"] = json.loads(OLD.read_text())["forbid"]
        for file in ["site.dsl", "draft.dsl"]:
            shutil.copy(ROOT / file, self.root)
        unsafe = self.root / "unsafe.json"
        unsafe.write_text(json.dumps(data))
        self.assertEqual(self.generate(OLD, unsafe, "--observe=draft", code=1)["result"], "VIOLATION")
        self.assertIn("--against", run_xiryu("test", "plan", "generate", "--help").stdout)

    def test_no_common_request_for_a_new_operation(self):
        paths = []
        for name, extra in [("before", ""), ("after", "action extra: false => next.reserved\n")]:
            src = (EXAMPLES / "composition" / "stock.xry").read_text()
            (self.root / f"{name}.xry").write_text(src.replace("forbid false", extra + "forbid false"))
            paths.append(self.root / f"{name}.json")
            paths[-1].write_text(json.dumps({"components": {"v": f"{name}.xry"}, "require": ["v.reserve"]}))
        doc = self.generate(*paths, "--observe=v", "--refusals", code=3)
        self.assertEqual(doc["reason"], "NoCommonPath")

    def stock(self, name, source, **options):
        (self.root / f"{name}.xry").write_text(source)
        path = self.root / f"{name}.json"
        path.write_text(json.dumps({"components": {"v": f"{name}.xry"},
                                    "require": ["v.reserve"], **options}))
        return path

    def drive(self, side, script, code=0):
        folder = self.out / side
        adapter = EXAMPLES / "conformance/payment"
        driver = self.root / "driver.py"
        driver.write_text(f"import sys\nsys.path.insert(0, {str(adapter)!r})\n"
                          "from stdio_driver import serve\n" + script)
        cmd = shlex.join([sys.executable, "-B", str(driver)])
        proc = run_xiryu("conformance", "--domain", "protocol", str(folder / "model.dsl"),
                         str(folder / "obs.toml"), "--plan", str(folder / "plan.json"),
                         "--json", "--cmd", cmd)
        self.assertEqual(proc.returncode, code, proc)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "CONFORMS" if code == 0 else "CONFORMANCE_VIOLATED")
        return report

    def test_reset_only_is_checked_without_driving_actions(self):
        source = (EXAMPLES / "composition/stock.xry").read_text()
        old = self.stock("empty", source)
        new = self.stock("full", source.replace("init not reserved", "init reserved"))
        self.assertEqual(self.generate(old, new, "--observe=v")["actions"], [])
        for side, value in [("old", False), ("model", True)]:
            cmd = "serve(lambda: None, None, lambda: dict(v_reserved={}))"
            report = self.drive(side, cmd.format(value))
            self.assertEqual(report["stats"]["steps"], 0)
            self.assertEqual(report["plan"]["results"][0]["observations"],
                             [{"op": "reset", "state": {"v_reserved": value}, "candidates": 1}])
            self.drive(side, cmd.format(not value), code=1)

    def test_sync_order_and_hidden_partner(self):
        source = (EXAMPLES / "composition/stock.xry").read_text()
        args = dict(components={"v": "stock.xry", "h": "stock.xry"}, require=[],
                    forbid={"split": {"v.reserved": True, "h.reserved": False}})
        group = ["h.reserve", "v.reserve"]
        sync = [group, ["h.release", "v.release"]]
        old = self.stock("stock", source, **args, sync=sync)
        new = self.stock("blocked", source, **args, sync=[g[::-1] for g in sync],
                         guards={"h.reserve": {"h.reserved": True}})
        doc = self.generate(old, new, "--observe=v")
        self.assertEqual(doc["witness"][1]["actions"], ["v.reserve"])
        self.assertEqual(doc["actions"], [group])
        for side, outcome in [("old", "applied"), ("model", "rejected")]:
            report = self.drive(side, f"""
state = dict(v_reserved=False, h_reserved=False)
def step(action):
    assert action == 'h_reserve_and_v_reserve'
    state.update(v_reserved={side == 'old'}, h_reserved={side == 'old'})
    return '{outcome}', None
serve(lambda: None, step, lambda: state)
""")
            self.assertEqual(report["stats"][outcome], 1)

    def test_blocked_and_unsupported_side(self):
        source = (EXAMPLES / "composition/stock.xry").read_text()
        good = self.stock("good", source)
        blocked = self.stock("blocked", source, guards={"v.reserve": {"v.reserved": True}})
        doc = self.generate(good, blocked, "--observe=v", code=1)
        self.assertEqual((doc["result"], doc["reason"]), ("BLOCKED", "model"))
        many = self.stock("many", source.replace("init not reserved", "init true"))
        nd = self.stock("nd", source.replace("=> next.reserved", "=> havoc(reserved)"))
        self.assertIn("old: a fixed plan needs a unique reset", self.generate(many, good, "--observe=v", code=2))
        self.assertIn("model: a fixed plan needs deterministic", self.generate(good, nd, "--observe=v", code=2))
        impossible = self.stock("impossible", source, initial={"v.reserved": True})
        self.assertIn("old: no admissible initial state", self.generate(impossible, good, "--observe=v", code=2))
        self.assertIn("model: no admissible initial state", self.generate(good, impossible, "--observe=v", code=2))

    def test_shortest_common_looks_past_an_unshared_operation(self):
        # #514. The added operation wins the visible comparison, but the
        # original operation pair exposes an independently replayable change.
        source = (EXAMPLES / "composition/stock.xry").read_text()
        old = self.stock("old", source)
        changed = source.replace("release: reserved", "release: false").replace(
            "forbid false", "action extra: not reserved => next.reserved\nforbid false")
        model = self.stock("model", changed)
        default = self.generate(old, model, "--observe=v", code=3)
        self.assertEqual(default["reason"], "NoCommonPath")
        for a, b, side in [(old, model, "old"), (model, old, "model")]:
            self.out = self.root / ("out-" + side)
            doc = self.generate(a, b, "--observe=v", "--shortest-common")
            self.assertEqual(doc["only_in"], side)
            self.assertEqual(doc["actions"], [["v.reserve"], ["v.release"]])
            self.assertEqual([f["state"]["v.reserved"] for f in doc["witness"]], [False, True, False])
            for version in ("old", "model"):
                report = self.drive(version, f"""
state = dict(v_reserved=False)
def step(action):
    if action == "v_release" and {version != side}:
        return "rejected", None
    state["v_reserved"] = action == "v_reserve"
    return "applied", None
serve(lambda: None, step, lambda: state)
""")
                self.assertEqual(report["stats"]["rejected"], int(version != side))

    def test_common_refusal_and_suggested_owners(self):
        flags = ("--shortest-common", "--observe=draft")
        self.assertEqual(self.generate(OLD, NEW, *flags, code=3)["reason"], "NoCommonDifference")
        refused = self.generate(OLD, NEW, *flags, "--refusals")
        self.assertEqual(refused["witness"][-1]["outcome"], "refused")
        self.assertEqual(refused["only_in"], "old")
        self.assertEqual(refused["actions"], [["draft.approve"], ["site.publish"], ["draft.reopen"]])
        self.out = self.root / "suggested"
        extra = self.generate(OLD, NEW, *flags, "--suggest-observations")
        self.assertEqual((extra["owners"], extra["only_in"]), (["draft", "site"], "model"))
        self.assertEqual(extra["actions"], refused["actions"])
        self.assertIn("--shortest-common", run_xiryu(*PLAN, "--help").stdout)
        self.assertEqual(run_xiryu(*PLAN, "--compose", str(OLD), "--shortest-common",
                                   "--out", str(self.root / "wrong")).returncode, 2)

    def test_common_exhaustion_does_not_assert_equivalence(self):
        source = (EXAMPLES / "composition/stock.xry").read_text()
        a = self.stock("a", source)
        b = self.stock("b", source.replace("forbid false", "action extra: true => next.reserved\nforbid false"))
        for extra in [(), ("--refusals",)]:
            report = self.generate(a, b, "--observe=v", "--shortest-common", *extra, code=3)
            self.assertEqual(report["reason"], "NoCommonDifference")

    def test_common_search_cutoff_is_not_exhaustion(self):
        # A visible tick synchronizes hidden clocks of periods two and three.
        # Four tuples per graph suffice, the paired history has period six.
        (self.root / "v.xry").write_text(
            "mode bmc\nsteps 3\nvar on\ninit not on\naction tick: true => not next.on\nforbid false\n")
        paths = []
        for name, end in [("two", "x and not next.x and not next.y"),
                          ("three", "(x and not next.x and next.y) or (y and not next.x and not next.y)")]:
            clock = ("mode bmc\nsteps 3\nvar x\nvar y\ninit not x and not y\n"
                     f"action turn: true => (not x and not y and next.x and not next.y) or ({end})\nforbid false\n")
            paths.append(self.stock(name, clock, components={"v": "v.xry", "h": name + ".xry"},
                                    sync=[["v.tick", "h.turn"]], require=["v.tick"]))
        for cap, reason in [(1, "ProductLimit"), (5, "CommonLimit"), (6, "NoCommonDifference")]:
            result = self.generate(*paths, "--observe=v", "--shortest-common", f"--max-tuples={cap}", code=3)
            self.assertEqual(result["reason"], reason)

    def test_common_refusal_narrows_the_other_side_before_the_next_request(self):
        # Old starts with both requests disabled. Both versions can then
        # visit "only a" followed by "only b". On model, refusing a means
        # we must already be in "only b", so b cannot also be refused.
        (self.root / "v.xry").write_text(
            "mode bmc\nsteps 3\nvar on\ninit not on\naction a: true => not next.on\n"
            "action b: true => not next.on\nforbid false\n")
        paths = []
        for name, start in [("old", "not x"), ("model", "x")]:
            hidden = (f"mode bmc\nsteps 3\nvar x\nvar y\ninit {start} and not y\n"
                      "action advance: not y => (not x and next.x and not next.y) or "
                      "(x and not next.x and next.y)\nforbid false\n")
            paths.append(self.stock(name, hidden, components={"h": name + ".xry", "v": "v.xry"},
                                    guards={"v.a": {"h.x": True}, "v.b": {"h.y": True}},
                                    require=["v.a", "v.b"]))
        common = ("--shortest-common", "--observe=v")
        self.assertEqual(self.generate(*paths, *common, code=3)["reason"], "NoCommonDifference")
        doc = self.generate(*paths, *common, "--refusals")
        self.assertEqual((doc["only_in"], doc["actions"]), ("old", [["v.a"], ["v.b"]]))
        self.assertEqual([f["outcome"] for f in doc["witness"]], ["initial", "refused", "refused"])

        # Including h distinguishes the resets without sending a request.
        self.out = self.root / "initial"
        reset = self.generate(*paths, *common, "--observe=h")
        self.assertEqual(reset["actions"], [])
        self.assertEqual(len(reset["witness"]), 1)

    def suite(self, old, model, *flags, code=0):
        proc = run_xiryu(*PLAN, "--compose", str(model), "--against", str(old),
                         "--out", str(self.out), "--cover-differences", *flags)
        self.assertEqual(proc.returncode, code, proc)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["schema"], "xiryu-compose-suite/v1")
        if code:
            self.assertFalse(self.out.exists())
            self.assertNotIn("cases", doc)
            return doc
        self.assertEqual(doc["result"], "GENERATED")
        cases = doc["cases"]
        self.assertTrue(cases)
        self.assertEqual(doc["difference_count"], sum(len(c["differences"]) for c in cases))
        ids = [c["id"] for c in cases]
        self.assertEqual(len(ids), len(set(ids)))
        for side in ["old", "model"]:
            folder = self.out / side
            probes = json.loads((folder / "plan.json").read_text())["cases"]
            mapping = json.loads((folder / "mapping.json").read_text())["actions"]
            self.assertEqual([p["id"] for p in probes], ids)
            for probe, case in zip(probes, cases):
                self.assertEqual(probe["purpose"], "strict_probe")
                self.assertEqual([mapping[s["action"]] for s in probe["steps"]], case["actions"])
        return doc

    def test_suite_covers_both_changes_and_replays_each_from_reset(self):
        # #516. Two independent policy changes. Each sequence distinguishes
        # both ways when refusals are included but should only run once.
        source = (EXAMPLES / "composition/stock.xry").read_text()
        source = source.replace("forbid false", "action rush: false => next.reserved\nforbid false")
        old = self.stock("old", source)
        new = self.stock("model", source.replace("rush: false", "rush: not reserved")
                         .replace("release: reserved", "release: false"))
        doc = self.suite(old, new, "--observe=v", "--refusals")
        self.assertEqual(doc["owners"], ["v"])
        self.assertEqual(doc["difference_count"], 4)
        self.assertEqual([c["actions"] for c in doc["cases"]],
                         [[["v.rush"]], [["v.reserve"], ["v.release"]]])
        for case, expected in zip(doc["cases"], [{"old": "refused", "model": "applied"},
                                                {"old": "applied", "model": "refused"}]):
            self.assertEqual({d["only_in"]: d["witness"][-1]["outcome"] for d in case["differences"]}, expected)
        for side in ("old", "model"):
            driver = f"""
state = {{}}
def reset():
    state['v_reserved'] = False
def step(action):
    if action == 'v_reserve' or (action == 'v_rush' and {side == "model"}):
        state['v_reserved'] = True
    elif action == 'v_release' and {side == "old"}:
        state['v_reserved'] = False
    else:
        return 'rejected', None
    return 'applied', None
serve(reset, step, lambda: state)
"""
            report = self.drive(side, driver)
            stats = report["stats"]
            self.assertEqual((stats["episodes"], stats["steps"], stats["rejected"]), (2, 3, 1))
            self.assertEqual([r["status"] for r in report["plan"]["results"]], ["PASS", "PASS"])
            if side == "old":
                bad = self.drive(side, driver.replace("v_release", "missing"), code=1)
                self.assertEqual(bad["violation"]["reason_code"], "ENABLED_REJECTED")
                self.assertEqual(bad["plan"]["results"][0]["status"], "PASS")
        snapshot = {p: p.read_bytes() for p in self.out.rglob("*") if p.is_file()}
        again = run_xiryu(*PLAN, "--compose", str(new), "--against", str(old),
                          "--out", str(self.out), "--cover-differences", "--observe=v")
        self.assertEqual(again.returncode, 2)
        self.assertEqual(snapshot, {p: p.read_bytes() for p in self.out.rglob("*") if p.is_file()})
        self.out = self.root / "without-refusals"
        plain = self.suite(old, new, "--observe=v", "--shortest-common")
        self.assertEqual(plain["difference_count"], 2)
        self.assertEqual([c["differences"][0]["only_in"] for c in plain["cases"]], ["model", "old"])

    def test_suite_only_reset_and_no_difference(self):
        source = (EXAMPLES / "composition/stock.xry").read_text()
        old = self.stock("old", source)
        new = self.stock("model", source.replace("init not reserved", "init reserved"))
        self.assertEqual(self.suite(old, old, "--observe=v", code=3)["reason"], "NoCommonDifference")
        doc = self.suite(old, new, "--observe=v")
        self.assertEqual(doc["difference_count"], 2)
        case, = doc["cases"]
        self.assertEqual(case["actions"], [])
        self.assertEqual({d["only_in"] for d in case["differences"]}, {"old", "model"})
        self.assertIn("--cover-differences", run_xiryu(*PLAN, "--help").stdout)
        self.assertEqual(run_xiryu(*PLAN, "--compose", str(old), "--cover-differences",
                                   "--out", str(self.root / "wrong")).returncode, 2)

    def test_suite_suggestion_selects_one_view(self):
        doc = self.suite(OLD, NEW, "--observe=site", "--suggest-observations")
        self.assertEqual(doc["owners"], ["draft", "site"])
        self.assertIn([["draft.approve"], ["site.publish"], ["draft.reopen"]],
                      [case["actions"] for case in doc["cases"]])

    def test_suite_does_not_publish_partial_results_at_cutoff(self):
        # Two clocks give six pairs. The old model also differs on signal
        # at reset, so the single-witness mode can finish before the cutoff.
        paths = []
        for name, end, guard in [("two", "x and not next.x and not next.y", "true"),
                                 ("three", "(x and not next.x and next.y) or (y and not next.x and not next.y)", "false")]:
            (self.root / f"v-{name}.xry").write_text(
                "mode bmc\nsteps 3\nvar on\ninit not on\naction tick: true => not next.on\n"
                f"action signal: {guard} => not next.on\nforbid false\n")
            clock = ("mode bmc\nsteps 3\nvar x\nvar y\ninit not x and not y\n"
                     f"action turn: true => (not x and not y and next.x and not next.y) or ({end})\nforbid false\n")
            paths.append(self.stock(name, clock, components={"v": f"v-{name}.xry", "h": name + ".xry"},
                                    sync=[["v.tick", "h.turn"]], require=["v.tick"]))
        single = self.generate(*paths, "--observe=v", "--max-tuples=5", "--shortest-common")
        self.assertEqual(single["actions"], [["v.signal"]])
        self.out = self.root / "all"
        doc = self.suite(*paths, "--observe=v", "--max-tuples=5", code=3)
        self.assertEqual(doc["reason"], "CommonLimit")
        self.assertEqual(self.suite(*paths, "--observe=v", "--max-tuples=6")["difference_count"], 1)

    def test_suite_charges_hidden_prefix_across_cases_and_names_the_failing_case(self):
        # Each probe first synchronizes three 40-value assignments. 78
        # repetitions fit the 5,000,000 checks, the 79th exceeds them.
        (self.root / "set.dsl").write_text(
            "mode bmc\nsteps 1\nint n 0..39\ninit n == 0\n"
            "action setmax: n == 0 => next.n == 39\nforbid false\n")
        components = {k: {"domain": "protocol", "spec": "set.dsl"} for k in "abc"}
        options = dict(sync=[[f"{k}.setmax" for k in "abc"]], require=["a.setmax"],
                       guards={f"x.check{i}": {"a.n": 39} for i in range(79)})
        paths = []
        for name, guard in [("old", "true"), ("model", "false")]:
            actions = "".join(f"action check{i}: {guard} => true\n" for i in range(79))
            source = f"mode bmc\nsteps 1\nvar flag\ninit not flag\n{actions}forbid false\n"
            paths.append(self.stock(name, source, components={**components, "x": name + ".xry"}, **options))
        proc = run_xiryu(*PLAN, "--against", str(paths[0]), "--compose", str(paths[1]),
                         "--observe=x", "--cover-differences", "--out", str(self.out))
        self.assertEqual(proc.returncode, 2, proc)
        self.assertFalse(self.out.exists())
        self.assertIn("state checks", proc.stderr)
        self.assertIn("old: product/difference/79 step 1", proc.stderr)

        # Now old rejects each check. Its successor search fits exactly
        # 100 * 50,000 assignments, but replay also charges step_ok.
        for k, size in zip("abc", [25, 40, 50]):
            (self.root / f"{k}.dsl").write_text(
                f"mode bmc\nsteps 1\nint n 0..{size - 1}\ninit n == 0\n"
                f"action setmax: n == 0 => next.n == {size - 1}\nforbid false\n")
            components[k]["spec"] = f"{k}.dsl"
        options["guards"] = {f"x.check{i}": {"a.n": 24} for i in range(100)}
        for name, guard in [("old", "false"), ("model", "true")]:
            actions = "".join(f"action check{i}: {guard} => true\n" for i in range(100))
            source = f"mode bmc\nsteps 1\nvar flag\ninit not flag\n{actions}forbid false\n"
            self.stock(name, source, components={**components, "x": name + ".xry"}, **options)
        proc = run_xiryu(*PLAN, "--against", str(paths[0]), "--compose", str(paths[1]),
                         "--observe=x", "--cover-differences", "--out", str(self.out))
        self.assertEqual(proc.returncode, 2, proc)
        self.assertFalse(self.out.exists())
        self.assertIn("old: product/difference/100 step 1: plan replay", proc.stderr)
        self.assertIn("state checks", proc.stderr)
        self.assertNotIn("product/0/", proc.stderr)
