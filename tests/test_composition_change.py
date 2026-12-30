"""Replay the editorial requirements and decision E1 in research/composition-change."""
import json
import shlex
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel, run_xiryu

ROOT = REPO / "research/composition-change"
OLD = ROOT / "original.json"
NEW = ROOT / "reopened.json"


@requires_cadical
@requires_kernel
class EditorialChange(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        for name in ("site.dsl", "draft.dsl"):
            shutil.copy(ROOT / name, self.path)
        self.data = json.loads(OLD.read_text(encoding="utf8"))

    def candidate(self):
        path = self.path / "candidate.json"
        path.write_text(json.dumps(self.data), encoding="utf8")
        return path

    def check(self, code, result, *paths):
        proc = run_xiryu("compose", "--json", *map(str, paths))
        self.assertEqual(proc.returncode, code, proc)
        doc = json.loads(proc.stdout)
        self.assertEqual((doc["result"], doc["exit_code"]), (result, code))
        return doc

    def test_connection_and_decision(self):
        # Local checks cannot express the published page's dependency on approval.
        for name, component in self.data["components"].items():
            with self.subTest(component=name):
                path = self.path / "local.json"
                local = {"components": {name: component},
                         "require": [a for a in self.data["require"] if a.startswith(name + ".")]}
                path.write_text(json.dumps(local), encoding="utf8")
                self.check(0, "SAFE", path)
        self.check(0, "SAFE", OLD)
        del self.data["guards"]["draft.reopen"]
        violation = self.check(1, "VIOLATION", self.candidate())["model"]["violations"]["live_draft"]
        self.assertEqual([s["actions"] for s in violation],
                         [[], ["draft.approve"], ["site.publish"], ["draft.reopen"]])
        self.assertEqual(violation[-1]["state"], {"draft.state": "editing", "site.state": "online"})

        # E1 permits exactly two edits. The CLI still reports the old obligation.
        del self.data["forbid"]["live_draft"]
        self.assertEqual(self.data, json.loads(NEW.read_text(encoding="utf8")))
        self.check(0, "SAFE", NEW)
        delta = self.check(1, "CHANGED", OLD, NEW)["delta"]
        self.assertEqual(delta["changed_rules"], ["live_draft"])
        self.assertEqual(delta["impact"]["changed_guards"], ["draft.reopen"])
        self.assertIsNone(delta["removed"])
        self.assertEqual(delta["regressions"]["blocked"], [])
        trace = delta["regressions"]["violations"]["live_draft"]
        self.assertEqual([(s["actions"], s["state"]) for s in trace],
                         [(s["actions"], s["state"]) for s in violation])
        self.assertEqual(trace[-1]["violations"], [])
        # The reverse change strengthens the restriction on reopening.
        reverse = self.check(1, "CHANGED", NEW, OLD)["delta"]
        self.assertEqual(reverse["removed"], trace)
        self.assertIsNone(reverse["added"])

    def test_withdrawal_not_waived(self):
        # Withdrawal needs an editing draft, but while online one cannot reopen.
        self.data["guards"]["site.withdraw"] = {"draft.state": "editing"}
        self.check(1, "BLOCKED", self.candidate())
        self.data["require"].remove("site.withdraw")
        candidate = self.candidate()
        self.check(0, "SAFE", candidate)
        delta = self.check(1, "CHANGED", OLD, candidate)["delta"]
        self.assertEqual(delta["removed_require"], ["site.withdraw"])
        self.assertEqual(delta["regressions"], {"blocked": ["site.withdraw"], "violations": {}})
        path = delta["impact"]["first_divergence"]["blocked"]["site.withdraw"]["old_path"]
        self.assertEqual([s["actions"] for s in path],
                         [[], ["draft.approve"], ["site.publish"], ["site.withdraw"]])

    def test_order_and_scope(self):
        self.data["require"].reverse()
        self.check(0, "MATCH", OLD, self.candidate())
        self.assertIsNone(self.check(3, "INCOMPLETE", "--depth", 1, OLD, NEW)["delta"])
        # Both are valid separately, but a renamed state is outside the old domain.
        site = self.path / "site.dsl"
        site.write_text(site.read_text(encoding="utf8").replace("online", "published"), encoding="utf8")
        self.data["forbid"]["live_draft"]["site.state"] = "published"
        path = self.candidate()
        self.check(0, "SAFE", path)
        proc = run_xiryu("compose", "--json", str(OLD), str(path))
        self.assertEqual(proc.returncode, 2, proc)
        self.assertFalse(proc.stdout)

    def test_fixed_plans(self):
        command = shlex.join([sys.executable, "-B", str(ROOT / "editor.py")])
        for manifest, cases, steps, rejects, expected in [
                (OLD, 12, 24, 8, "GUARD_FALSE"), (NEW, 16, 40, 9, "ENABLED_REJECTED")]:
            with self.subTest(plan=manifest.name):
                out = self.path / manifest.stem
                generated = run_xiryu("test", "plan", "generate", "--compose", str(manifest),
                                      "--out", str(out))
                self.assertEqual(generated.returncode, 0, generated)
                self.assertEqual(json.loads(generated.stdout)["cases"], cases)
                args = ["conformance", "--domain", "protocol", str(out / "model.dsl"),
                        str(out / "obs.toml"), "--plan", str(out / "plan.json"), "--json", "--cmd"]
                drivers = [command, command + " --reopen-live"]
                if manifest == NEW:
                    drivers.reverse()
                ok = run_xiryu(*args, drivers[0])
                self.assertEqual(ok.returncode, 0, ok)
                report = json.loads(ok.stdout)
                self.assertEqual(report["status"], "CONFORMS")
                stats = report["stats"]
                self.assertEqual((stats["episodes"], stats["steps"], stats["rejected"]),
                                 (cases, steps, rejects))
                bad = run_xiryu(*args, drivers[1])
                self.assertEqual(bad.returncode, 1, bad)
                report = json.loads(bad.stdout)
                self.assertEqual(report["status"], "CONFORMANCE_VIOLATED")
                v = report["violation"]
                self.assertEqual((v["reason_code"], v["step"]), (expected, 3))
                self.assertEqual([s["action"] for s in v["log"][1:]],
                                 ["draft_approve", "site_publish", "draft_reopen"])
                draft = "editing" if manifest == OLD else "approved"
                self.assertEqual(v["observed"], {"draft_state": draft, "site_state": "online"})


if __name__ == "__main__":
    unittest.main()
