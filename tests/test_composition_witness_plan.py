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
