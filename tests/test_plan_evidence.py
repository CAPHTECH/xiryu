"""`xiryu test plan` and `test triage` refuse evidence that does not belong together."""
import json
import shlex
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel
from native_cli import run_native

PAY = REPO / "examples/conformance/payment"
BASE = PAY / "plan.json"
SPEC = REPO / "examples/api/payment_v2_design.dsl"
OBS = REPO / "examples/api/payment_diff_obs.toml"
REACH = ["submit_payment", "dispatch_async_checks"]


def strict(name, *actions):
    return dict(id=name, purpose="strict_probe", steps=[dict(action=a) for a in actions])


@requires_kernel
@requires_cadical
class PlanEvidence(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        shutil.copy(PAY / "stdio_driver.py", self.tmp)
        shutil.copy(PAY / "payment.py", self.tmp)

    def write(self, name, doc):
        path = self.tmp / name
        path.write_text(json.dumps(doc), encoding="utf-8")
        return path

    def driver(self, name, setup, shown="snapshot"):
        """The payment service, changed by `setup`. `n` counts the processes started so far."""
        path = self.tmp / f"{name}.py"
        path.write_text(f"""from pathlib import Path
from payment import payment
from stdio_driver import serve
count = Path(__file__).with_suffix(".count")
n = int(count.read_text()) + 1 if count.exists() else 1
count.write_text(str(n))
limit = 2
{setup}
reset, step, snapshot = payment(limit)
serve(reset, step, {shown})
""", encoding="utf-8")
        return shlex.join([sys.executable, "-B", str(path)])

    def run_cli(self, code, *args):
        p = run_native(args)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p.stderr if code == 2 else json.loads(p.stdout)

    def refused(self, message, *args):
        self.assertIn(message, self.run_cli(2, *args))

    def conform(self, plan, *flags):
        cmd = shlex.join([sys.executable, "-B", str(PAY / "payment.py")])
        return self.run_cli(0, "conformance", "--domain", "workflow", SPEC, OBS, "--plan", plan, "--cmd", cmd, "--json", *flags)

    def guide(self, plan, report, *more):
        return ["test", "plan", "guide", "--domain", "workflow", "--max-steps", "99", "--report", report, *more, plan, SPEC, OBS]

    def test_changed_reports_are_refused(self):
        good = self.conform(BASE)
        steps = good["plan"]["results"][0]["observations"]
        stale, foreign, own = ("expected a successful conformance report", "report does not match the base cases",
                               "analysis needs a serial conformance run")

        def state(row, **change):
            return lambda d: d["plan"]["results"][0]["observations"][row]["state"].update(change)

        for message, change in (
            (stale, lambda d: d["plan"].update(sha256="0" * 64)),
            (foreign, lambda d: d["plan"]["results"][0]["observations"][3].update(action="receive_auth_webhook")),
            (own, lambda d: d["settings"].update(parallel_rate=0.5)),
            ("replay a fixed plan", lambda d: d.update(pbt={})),
            ("reset outside the model initial states", state(0, state="settled")),
            # The state exists, but nothing leads to it.
            ("outside the reachable graph", state(len(steps) - 1, state="received")),
        ):
            with self.subTest(message=message):
                doc = json.loads(json.dumps(good))
                change(doc)
                folder = self.tmp / "analysis"
                self.refused(message, *self.guide(BASE, self.write("report.json", doc), "--analysis-out", folder))
                self.assertFalse(folder.exists())

    def test_reports_with_repeated_or_missing_fields_are_refused(self):
        good = json.dumps(self.conform(BASE))
        report = self.tmp / "report.json"
        for before, after in (('"status": "CONFORMS"', '"status": "CONFORMS", "status": "CONFORMANCE_VIOLATED"'),
                              ('"risk_passed": false', '"state": "received"')):
            self.assertIn(before, good)
            report.write_text(good.replace(before, after, 1), encoding="utf-8")
            self.refused("duplicate JSON key", *self.guide(BASE, report))
            self.refused("duplicate JSON key", "test", "plan", "extract", report)
        for field in ("state", "candidates"):
            doc = json.loads(good)
            del doc["plan"]["results"][0]["observations"][1][field]
            self.refused(f"missing field {field}", *self.guide(BASE, self.write("report.json", doc)))

    def test_an_inline_value_may_contain_spaces(self):
        cmd = shlex.join([sys.executable, "-B", str(PAY / "payment.py")])
        failed = self.tmp / "a failure.json"
        self.assertEqual(run_native(["conformance", "--domain", "workflow", SPEC, OBS, "--plan", BASE, f"--cmd={cmd} 1",
                                     f"--json-out={failed}"]).returncode, 1)
        p = run_native(["test", "plan", "minimize", failed, SPEC, OBS, f"--cmd={cmd} 1"])
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_a_run_without_the_property_checks_of_its_plan_is_refused(self):
        plan = self.write("plan.json", dict(json.loads(BASE.read_bytes()), check_properties=True))
        doc = self.conform(plan)
        self.run_cli(0, *self.guide(plan, self.write("report.json", doc)))
        doc["settings"]["check_properties"] = False
        self.refused("incompatible property settings", *self.guide(plan, self.write("report.json", doc)))

    def test_bindings_of_another_plan_are_refused(self):
        run = self.conform(BASE)
        report = self.write("report.json", run)
        cases = [dict(id=c["id"], events=[]) for c in run["plan"]["document"]["cases"]]
        for digest, code in ((run["plan"]["sha256"], 0), ("0" * 64, 2)):
            aliases = self.write("aliases.json", dict(schema="xiryu-bindings/v1", plan_sha256=digest, cases=cases))
            out = self.run_cli(code, *self.guide(BASE, report, "--analysis-out", self.tmp / f"analysis{code}", "--bindings", aliases))
        self.assertIn("expected bindings for this plan", out)

    def test_a_refusal_separates_the_actions_around_it(self):
        plan = self.write("plan.json", dict(schema="xiryu-test-plan/v1", domain="workflow", cases=[
            strict("one", *REACH, "settle_capture", "pass_fraud_check", "receive_auth_webhook")]))
        self.run_cli(0, *self.guide(plan, self.write("report.json", self.conform(plan)), "--analysis-out", self.tmp / "out"))
        metrics = json.loads((self.tmp / "out/analysis.json").read_bytes())["metrics"]
        # submit then dispatch, and pass then receive. Not dispatch then pass.
        self.assertEqual((metrics["transitions"][0], metrics["ordered_pairs"][0]), (4, 2))

    def test_compare_holds_dropped_properties_and_keeps_requirement_sets_apart(self):
        base = json.loads(BASE.read_bytes())
        old = self.write("old.json", dict(base, check_properties=True))
        args = ["test", "plan", "compare", "--domain", "workflow"]
        doc = self.run_cli(3, *args, old, BASE, SPEC, OBS)
        self.assertEqual((doc["status"], doc["properties_removed"], doc["lost"]), ("hold", True, []))
        new = self.write("new.json", dict(base, requirements_sha256="0" * 64))
        self.refused("different requirement digests", *args, "--retain", self.tmp / "kept.json", old, new, SPEC, OBS)
        self.assertFalse((self.tmp / "kept.json").exists())

    def select(self, code, original, variant):
        pool = self.write("pool.json", dict(schema="xiryu-test-plan/v1", domain="workflow", cases=[
            strict("finish", *REACH, "pass_fraud_check", "receive_auth_webhook")]))
        report = self.write("report.json", self.conform(BASE))
        out = self.tmp / "next.json"
        shown = self.run_cli(code, *self.guide(BASE, report, "--strategy", "adequacy", "--probes", pool, "--out", out,
                                               "--cmd", original, "--variant", "limit", variant))
        self.assertEqual(out.exists(), code != 2)
        return shown

    def test_selection_needs_stable_replays(self):
        good, bad = self.driver("good", ""), self.driver("bad", "limit = 1")
        self.assertEqual(self.select(3, good, bad)["replayed"], ["limit"])
        (self.tmp / "next.json").unlink()
        unstable = "unstable replay or original failure"
        self.assertIn(unstable, self.select(2, good, self.driver("second", "limit = 1 if n == 2 else 2")))
        self.assertIn(unstable, self.select(2, self.driver("broken", "limit = 1"), bad))
        # Both replays of the base plan detect it, none after them does.
        self.assertIn("did not reproduce protected", self.select(2, good, self.driver("fading", "limit = 1 if n < 3 else 2")))

    def test_reduce_keeps_obligations_and_its_budget(self):
        base = json.loads(BASE.read_bytes())
        plan = self.write("plan.json", dict(base, cases=[*base["cases"], strict("a", *REACH), strict("b", REACH[0])]))
        args = ["test", "plan", "reduce", "--domain", "workflow", "--cmd", self.driver("good", ""),
                "--variant", "limit", self.driver("bad", "limit = 1"), "--out", self.tmp / "less.json"]
        files = [plan, SPEC, OBS]
        self.refused("name exploratory strict probes", *args, "--exploratory", "second_retry", *files)
        self.assertFalse((self.tmp / "less.json").exists())
        doc = self.run_cli(0, *args, "--exploratory", "a", "--exploratory", "b", "--budget", "1", *files)
        self.assertEqual((doc["trials"], doc["untried"]), ([dict(id="a", removed=True, detected=["limit"])], ["b"]))
        kept = json.loads((self.tmp / "less.json").read_bytes())["cases"]
        self.assertEqual([c["id"] for c in kept], ["second_retry", "reject_third_retry", "b"])

    def triage(self, code, cmd, spec):
        out = self.tmp / "triage"
        p = run_native(["test", "triage", "--domain", "workflow", spec, OBS, "--cmd", cmd, "--runs", "3", "--out", out])
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p.stderr if code == 2 else json.loads((out / "findings.json").read_bytes())

    def test_triage_stops_at_an_invalid_trace(self):
        doc = self.triage(5, self.driver("odd", "", 'lambda: dict(snapshot(), state="lost")'), SPEC)
        self.assertEqual((doc["requested"], [r["exit_code"] for r in doc["runs"]]), (3, [5]))

    def test_triage_refuses_inputs_that_change_between_runs(self):
        spec = self.tmp / "spec.dsl"
        shutil.copy(SPEC, spec)
        cmd = self.driver("editor", f'open({str(spec)!r}, "a").write("# edited\\n")')
        self.assertIn("PBT inputs changed between runs", self.triage(2, cmd, spec))
        self.assertFalse((self.tmp / "triage/findings.json").exists())

    def test_colliding_product_names_are_refused(self):
        parts = {"a": "b_c", "a_b": "c"}
        for name, var in parts.items():
            (self.tmp / f"{name}.dsl").write_text(f"mode induction\nsteps 1\nvar {var}\ninit not {var}\n"
                                                  f"action set: true => next.{var}\ninvariant {var} or not {var}\n", encoding="utf-8")
        model = self.write("system.json", dict(components={n: dict(domain="protocol", spec=f"{n}.dsl") for n in parts},
                                               guards={}, require=["a.set"], forbid={}))
        out = self.tmp / "product"
        self.refused("empty or colliding protocol names", "test", "plan", "generate", "--compose", model, "--out", out)
        self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
