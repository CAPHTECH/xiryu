"""Replay public artifacts and independent driver events against the feedback contract."""
import json
from pathlib import Path
import shlex
import sys
import tempfile
import unittest

from helpers import REPO
from native_cli import run_native

sys.path.insert(0, str(REPO / "selftest"))
from model import ROOT, replay, state

OUTBOX = REPO / "research/observation/outbox"
API = REPO / "examples/api"


def snapshot(name, *, original_ok=False, detected=False, repeated=False, rechecked=False,
             exported=False, review_needed=False, credited=False, independent=False,
             disjoint=False, fixed_order=False):
    return state(name, original_ok=original_ok, detected=detected, repeated=repeated,
                 rechecked=rechecked, exported=exported, review_needed=review_needed,
                 credited=credited, independent=independent, disjoint=disjoint, fixed_order=fixed_order)


class Feedback(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def command(self, *args):
        proc = run_native(args)
        self.assertIn(proc.returncode, (0, 1, 3), proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, doc["exit_code"], "process and report disagree")
        return doc

    def exercise(self, role, budget):
        def driver(name):
            return shlex.join([sys.executable, "-B", str(ROOT/"feedback/record.py"), str(self.root), name])

        folder = self.root / "sample"
        report = self.command("conformance", "--domain", "workflow", API/"payment_v2_design.dsl",
                              API/"payment_diff_obs.toml", "--cmd", driver("target"), "--json",
                              "--pbt", folder, "--seed", "7", "--episodes", "3", "--depth", "12",
                              "--pbt-strategy", "mutation", "--mutation-action", "retry_gateway_timeout",
                              "--reference-cmd", driver(role), "--shrink-budget", str(budget))
        self.assertEqual(report, json.loads((folder/"report.json").read_bytes()))
        self.assertEqual((report["exit_code"], report["violation"]["reason_code"]), (1, "ENABLED_REJECTED"))
        calls = [list(map(json.loads, (self.root/f"call-{i}.jsonl").read_bytes().splitlines()))
                 for i in range(len(list(self.root.glob("call-*.jsonl"))))]
        self.assertEqual([row[0] for row in calls[:3]], ["target", role, "target"])
        self.assertEqual(calls[0], calls[2], "full plan confirmation")
        self.assertEqual(calls[0][-1], ["retry_gateway_timeout", "rejected"])
        self.assertEqual(calls[1][1:-1], calls[0][1:-1])
        self.assertEqual(calls[1][-1], ["retry_gateway_timeout", "applied"])
        mutation = report["pbt"]["mutation"]
        flags = dict(original_ok=json.loads((folder/"reference.json").read_bytes())["status"] == "CONFORMS")
        events = [("sample", snapshot("sampled")), ("reference", snapshot("checked", **flags))]
        confirmation = json.loads((folder/"confirmation.json").read_bytes())
        self.assertEqual(confirmation["violation"], report["violation"])
        flags["detected"] = mutation["status"] == "detected" and mutation["attempts"] > 0
        events.append(("confirm", snapshot("confirmed", **flags)))
        info = report["pbt"]["shrink"]
        regression = folder/"regression.json"
        exported = regression.exists()
        self.assertEqual(exported, (folder/"regression-suite.json").exists())
        if budget:
            self.assertEqual(len(calls), 4 + info["runs"], "missing reduced reference replay")
            self.assertLessEqual(info["runs"], budget)
            self.assertTrue(all(row[0] == "target" for row in calls[3:-1]))
            final = calls[-1]
            self.assertEqual(final[0], role)
            self.assertLess(len(final), len(calls[0]))
            self.assertEqual(final[1], "reset")
            witness = ["target", *final[1:-1], ["retry_gateway_timeout", "rejected"]]
            flags["repeated"] = any(a == b == witness for a, b in zip(calls[3:-1], calls[4:-1]))
            events.append(("repeat", snapshot("reduced", **flags)))
            flags["rechecked"] = final[-1] == ["retry_gateway_timeout", "applied"]
            if exported:
                case, = json.loads(regression.read_bytes())["cases"]
                self.assertEqual([s["action"] for s in case["steps"]], [a for a, _ in final[2:]])
                self.assertEqual(info["steps"], len(case["steps"]))
            action = "reject" if role == "unstable" else "publish"
        else:
            self.assertEqual(len(calls), 3)
            self.assertEqual(info["runs"], 0)
            action = "disable"
        end = {"reproduced": "published", "reference_failed": "withheld", "disabled": "disabled"}
        events.append((action, snapshot(end[info["status"]], exported=exported, **flags)))
        replay("feedback", snapshot("ready"), events)

    def test_publish(self):
        self.exercise("reference", 30)

    def test_withhold(self):
        self.exercise("unstable", 30)

    def test_disabled(self):
        self.exercise("reference", 0)

    def test_improvement(self):
        service = OUTBOX/"service.py"
        cmd = shlex.join([sys.executable, "-B", str(service)])
        spec, obs = OUTBOX/"model.dsl", OUTBOX/"obs.toml"
        original = obs.read_bytes()
        generated = self.command("conformance", "--domain", "protocol", spec, obs, "--json",
                                 "--cmd", cmd, "--pbt", self.root/"sample", "--seed", "7",
                                 "--episodes", "2", "--depth", "3")
        self.assertEqual(generated["status"], "CONFORMS")
        common = ["--domain", "protocol", "--req", OUTBOX/"required.txt", "--cmd", cmd,
                  "--variant", "message", cmd+" missing_message", "--variant", "both", cmd+" both"]
        before = self.command("test", "diagnose", *common, "--suggest-obs", "--out", self.root/"before",
                              spec, obs)
        self.assertEqual([v["finding"] for v in before["variants"]], ["OBSERVATION_GAP"]*2)
        events = [("diagnose", snapshot("diagnosed", review_needed=before["exit_code"] == 3,
                                        credited=before["detected"] > 0))]
        folder = self.root/"rank"
        rank = self.command("test", "rank", *common, "--source", service, "--pbt-plan",
                            self.root/"sample/plan.json", "--holdout", "receipt", cmd+" missing_receipt",
                            "--out", folder, spec, obs)
        first, second = rank["ranking"]
        held = rank["holdout"]
        self.assertEqual([first["field"], second["field"]], ["queued", "receipt"])
        self.assertEqual(first["additional"], ["both", "message"])
        self.assertEqual(second["detected"], ["both"])
        self.assertEqual(held["additional_detected"], ["receipt"])
        self.assertEqual(held["ranking"][0]["additional"], [])
        metrics = rank["priority"]
        flags = dict(independent=rank["comparable"] == 2 and held["comparable"] == 1
                     and metrics["queued"]["histories"] == 1 and rank["baseline_detected"] == [],
                     disjoint=second["additional"] == [] and metrics["receipt"]["additional_rate"] == 0
                     and metrics["receipt"]["score"] == 0,
                     fixed_order=held["order"] == "fixed" and
                     [r["field"] for r in held["ranking"]] == ["queued", "receipt"])
        events.append(("rank", snapshot("ranked", review_needed=rank["exit_code"] == 3, **flags)))
        # Only this fixture authorizes observing the outbox. Never edit the input projection.
        proposed = folder/rank["candidates"][first["field"]]["projection"]
        after = self.command("test", "diagnose", *common, "--out", self.root/"after", spec, proposed)
        self.assertEqual(obs.read_bytes(), original)
        self.assertEqual([v["finding"] for v in after["variants"]], ["DETECTED"]*2)
        events.append(("review", snapshot("reviewed", credited=after["detected"] == 2,
                                          review_needed=after["exit_code"] != 0, **flags)))
        replay("feedback", snapshot("ready"), events)
