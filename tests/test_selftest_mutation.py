"""Run the public mutation loop, then check its accounting against a separate workflow."""
import argparse
import json
import shlex
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from helpers import REPO
from native_cli import run_native

sys.path.insert(0, str(REPO/"selftest"))
sys.path.insert(0, str(REPO/"scripts"))
from model import replay, state
import dsfl_mutate as loop
import implementation_mutations as mutations

PAY = REPO/"examples/conformance/payment"
API = REPO/"examples/api"
OUTBOX = REPO/"research/observation/outbox"


class Mutation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def run_loop(self, project=PAY, source="payment.py", domain="workflow", req=PAY/"first_retry.txt",
                 spec=API/"payment_v2_design.dsl", obs=API/"payment_diff_obs.toml", extra=(), code=3, name="output"):
        out = self.root/name
        inputs = [project/source, req, spec, obs]
        before = [p.read_bytes() for p in inputs]
        proc = run_native(["test", "mutate", "--project", project, "--source", source, "--function", "step",
                           "--domain", domain, "--req", req, "--out", out, *extra, spec, obs], timeout=240)
        self.assertEqual(proc.returncode, code, proc.stderr)
        self.assertEqual([p.read_bytes() for p in inputs], before)
        if code == 2:
            self.assertFalse((out/"report.json").exists())
            self.assertNotIn("Traceback", proc.stderr)
            return proc.stderr
        doc = json.loads(proc.stdout)
        self.assertEqual(doc, json.loads((out/"report.json").read_bytes()))
        self.assertEqual((doc["schema"], doc["exit_code"]), ("xiryu-mutation/v1", code))
        return doc

    def test_a_review_without_variants_is_an_error(self):
        args = argparse.Namespace(boundaries=None, domain="workflow", req="r", cmd="c", timeout=1, spec="s", obs="o")
        for report, error in ((b'{"variants": []}', True), (b'{"variants": [{"name": "m1"}]}', False)):
            done = subprocess.CompletedProcess([], 3, report, b"")
            with mock.patch.object(loop.subprocess, "run", return_value=done):
                if error:
                    with self.assertRaisesRegex(ValueError, "original failed diagnostic probes"):
                        loop.diagnose(args, "out", [("m1", "c")], "probes", False)
                else:
                    self.assertEqual(loop.diagnose(args, "out", [("m1", "c")], "probes", False), json.loads(report))

    def test_payment(self):
        doc = self.run_loop(extra=["--unit", "unit.py"])
        baseline, review = doc["baseline"], doc["review"]
        names = ["m1", "m2", "m3", "m4", "m5"]
        self.assertEqual(baseline["detected"]["unit"], ["m4"])
        self.assertEqual(baseline["detected"]["fixed"], ["m4"])
        self.assertEqual(baseline["detected"]["pbt"], names)
        self.assertEqual(baseline["additional_to_unit"], ["m1", "m2", "m3", "m5"])
        self.assertEqual((baseline["gain_over_unit"], baseline["gain_over_fixed"]), (0.8, 0.8))
        first, second = review["rounds"]
        self.assertEqual(first["findings"]["m3"], "ACCEPTANCE_GAP")
        self.assertEqual(second["findings"]["m2"], "MISSING_PATH")
        self.assertEqual(review["detected"], names)
        out = self.root/"output"
        self.assertIn("must_enable", (out/review["selection"]["requirements"]).read_text())
        self.assertEqual(review["selection"]["boundaries"], "retry_gateway_timeout")
        self.assertTrue((out/review["selection"]["plan"]).is_file())
        for round_ in review["rounds"]:
            for trial in round_["candidates"]:
                flags = dict(clean=False, common=False, reference=False, retained=False, gain=False,
                             selected=False)
                start = state("initial", **flags)
                flags["clean"] = json.loads((out/"sample/report.json").read_bytes())["status"] == "CONFORMS"
                events = [("prepare", state("generated", **flags))]
                flags["common"] = baseline["comparable"] == names and not baseline["excluded"]
                events += [("measure", state("compared", **flags)), ("suggest", state("proposed", **flags))]
                selected = trial["status"] == "improved"
                if trial["unresolved"]:
                    events.append(("uncertain", state("rejected", **dict(flags, selected=selected))))
                else:
                    plan = out/round_["directory"]/trial["directory"]/"plan.json"
                    p = run_native(["conformance", "--domain", "workflow", API/"payment_v2_design.dsl",
                                    API/"payment_diff_obs.toml", "--plan", plan, "--check-properties",
                                    "--cmd", shlex.join([sys.executable, "-B", str(PAY/"payment.py")])])
                    after = {k for k, result in trial["results"].items() if result["outcome"] == "killed"}
                    before = set(round_["before"])
                    flags.update(reference=p.returncode == 0, retained=before <= after,
                                 gain=bool(after-before))
                    self.assertEqual(set(round_["after"]), after)
                    events.append(("verify", state("checked", **flags)))
                    events.append(("choose", state("improved", **dict(flags, selected=selected))))
                replay("mutation", start, events)

    def test_observation_only(self):
        project = self.root/"app"
        project.mkdir()
        shutil.copy(PAY/"stdio_driver.py", project)
        (project/"driver.py").write_text("""from stdio_driver import serve
s = {}
def reset():
    s.update(saved=False, receipt=False, queued=False)
def step(action):
    if s['saved']:
        return 'rejected', None
    s['saved'] = True
    s['receipt'] = True
    s['queued'] = True
    return 'applied', None
serve(reset, step, s.copy)
""")
        doc = self.run_loop(project, "driver.py", "protocol", OUTBOX/"required.txt", OUTBOX/"model.dsl",
                            OUTBOX/"obs.toml", ["--suggest-obs", "--episodes", "1", "--depth", "2"])
        self.assertEqual(doc["baseline"]["detected"]["fixed"], ["m1"])
        self.assertEqual(doc["review"]["added"], ["m2", "m3"])
        self.assertEqual(len(doc["review"]["rounds"]), 2)
        self.assertEqual(doc["review"]["rounds"][0]["findings"]["m2"], "OBSERVATION_GAP")

        complete = self.run_loop(project, "driver.py", "protocol", OUTBOX/"required.txt",
                                 OUTBOX/"model.dsl", OUTBOX/"reviewed.toml",
                                 ["--episodes", "1", "--depth", "2"], code=0, name="complete")
        self.assertEqual(complete["baseline"]["scores"]["fixed"], 1)
        self.assertEqual(complete["review"]["rounds"], [])

        # Learning to observe receipt cannot help with a lost queue write.
        separate = self.run_loop(project, "driver.py", "protocol", OUTBOX/"required.txt",
                                 OUTBOX/"model.dsl", OUTBOX/"obs.toml",
                                 ["--suggest-obs", "--episodes", "1", "--depth", "2",
                                  "--holdout-lines", "10"], name="separate")
        self.assertEqual(separate["review"]["added"], ["m2"])
        self.assertEqual(separate["holdout"]["comparable"], ["m3"])
        self.assertEqual(separate["holdout"]["net_gain"], 0)
        self.assertEqual(separate["holdout"]["detected"]["selected"], [])

    def test_holdout(self):
        project = self.root/"delivery"
        project.mkdir()
        data = REPO/"research/mutation-holdout"
        for path in (data/"delivery.py", data/"unit.py", PAY/"stdio_driver.py"):
            shutil.copy(path, project)
        adapter = project/"unit.py"
        adapter.write_text(f"""from pathlib import Path
decision = Path({str(self.root/"output"/"selection.json")!r})
if decision.exists() != (Path.cwd().name in ("m1", "m4", "m5", "m6")):
    raise RuntimeError("evaluation ran before selection or development ran after selection")
""" + adapter.read_text())
        doc = self.run_loop(project, "delivery.py", "workflow", data/"required.txt",
                            data/"delivery.dsl", data/"obs.toml",
                            ["--unit", "unit.py", "--holdout-lines", "11,15,17,19"])
        h = doc["holdout"]
        out = self.root/"output"
        self.assertEqual(h["frozen"], json.loads((out/"selection.json").read_bytes()))
        self.assertEqual(h["frozen"]["selection"], doc["review"]["selection"])
        self.assertEqual(h["frozen"]["sha256"]["selected_plan"],
                         mutations.sha((out/doc["review"]["selection"]["plan"]).read_bytes()))
        self.assertEqual(doc["baseline"]["comparable"], ["m2", "m3"])
        for rnd in doc["review"]["rounds"]:
            self.assertLessEqual(set(rnd["findings"]), {"m2", "m3"})
        self.assertEqual(h["comparable"], ["m1", "m4", "m5", "m6"])
        self.assertEqual(h["detected"]["unit"], ["m1", "m4"])
        self.assertEqual(h["detected"]["fixed"], ["m1"])
        self.assertEqual(h["added"], ["m4", "m5", "m6"])
        self.assertEqual(h["lost"], [])
        self.assertEqual(h["selected_additional_to_unit"], ["m5", "m6"])
        self.assertEqual((h["net_gain"], h["net_gain_with_unit"]), (0.75, 0.5))

    def test_holdout_limits(self):
        for lines in ("23,25,26,29", "24"):
            self.run_loop(extra=["--holdout-lines", lines], code=2)
        rows = [dict(line=i, sha256="same") for i in (1, 2)]
        with self.assertRaises(ValueError):
            loop.partition(rows, [1])
        self.assertEqual(loop.partition(rows, None), (rows, []))
        doc = self.run_loop(extra=["--rounds", "0", "--holdout-lines", "23,25,29"])
        self.assertEqual(doc["baseline"]["scores"]["fixed"], 1)
        self.assertEqual(doc["holdout"]["net_gain"], 0)
        self.assertEqual(doc["holdout"]["scores"]["selected"], 0)

    def test_paired_losses(self):
        kill, live = dict(outcome="killed"), dict(outcome="survived")
        rows = [dict(id="a", fixed=kill, selected=live, pbt=live, unit=live),
                dict(id="b", fixed=live, selected=kill, pbt=live, unit=kill),
                dict(id="c", fixed=kill, selected=dict(outcome="timeout"), pbt=live, unit=live)]
        h = loop.paired(rows, True)
        self.assertEqual((h["excluded"], h["added"], h["lost"]), (["c"], ["b"], ["a"]))
        self.assertEqual((h["net_gain"], h["net_gain_with_unit"]), (0, -0.5))
        self.assertIsNone(loop.paired(rows[2:], False)["net_gain"])

    def test_budget_and_no_credit(self):
        doc = self.run_loop(extra=["--limit", "1", "--rounds", "0", "--episodes", "1"])
        self.assertTrue(doc["truncated"])
        self.assertNotIn("holdout", doc)
        self.assertEqual(doc["review"]["rounds"], [])
        self.assertIsNone(doc["baseline"]["additional_to_unit"])
        self.assertIsNone(doc["baseline"]["gain_over_unit"])
        rows = [dict(id="bad", build="invalid"), dict(id="err", fixed=dict(outcome="error")),
                dict(id="timeout", fixed=dict(outcome="timeout"))]
        result = loop.score(rows, ["fixed", "pbt"])
        self.assertFalse(result["comparable"])
        self.assertIsNone(result["scores"]["fixed"])
        self.assertIsNone(result["gain_over_fixed"])

    def test_reject_tradeoff(self):
        trials = dict(new=dict(outcome="killed"), another=dict(outcome="killed"),
                      old=dict(outcome="survived"))
        score = loop.assess({"old"}, trials)
        self.assertEqual((score["status"], score["lost"]), ("no_gain", ["old"]))
        trials["old"] = dict(outcome="error")
        score = loop.assess({"old"}, trials)
        self.assertEqual((score["status"], score["lost"]), ("unresolved", []))

    def test_scope_and_invalid_adapter(self):
        path = self.root/"test.py"
        path.write_text("def step():\n    def inner():\n        flag = True\n    x = False\n")
        changes, truncated = mutations.manifest(path, "step", 1)
        self.assertFalse(truncated)
        self.assertEqual(changes[0]["line"], 4)
        args = argparse.Namespace(unit=Path("test.py"), timeout=5)
        path.write_text("raise SystemExit(1)")
        self.assertEqual(loop.measure(lambda: loop.unit(args, self.root))["outcome"], "error")

    def test_invalid_original(self):
        self.assertIn("function", self.run_loop(extra=["--function", "absent"], code=2))

    def test_changed_failure(self):
        results = iter([dict(outcome="killed", test="a"), dict(outcome="killed", test="b")])
        self.assertEqual(loop.measure(lambda: next(results))["outcome"], "unconfirmed")

    def test_reducer_budget(self):
        path = self.root/"reducer.py"
        path.write_text("""def reduce_steps(steps, budget, reproduces):
    calls = 0
    if budget < 2:
        return steps, calls
    for _ in range(2):
        calls += 1
        reproduces(steps)
    return steps, calls
""")
        original = path.read_bytes()
        edits, _ = mutations.manifest(path, "reduce_steps", 100)
        edit, = [row for row in edits if row["before"] == "<" and row["after"] == "<="
                 and original[:row["offset"]].endswith(b"budget ")]
        args = argparse.Namespace(project=path.parent, source=Path(path.name), driver=None,
                                       original=mutations.sha(original))
        def calls(source):
            reduce_steps = runpy.run_path(str(source))["reduce_steps"]
            return reduce_steps(["trigger"], 2, lambda steps: True)[1]
        self.assertEqual(calls(path), 2)
        mutations.prepare(args, self.root/"copy", edit)
        self.assertEqual(calls(self.root/"copy"/path.name), 0)
        self.assertEqual(calls(path), 2)
        self.assertEqual(path.read_bytes(), original)
