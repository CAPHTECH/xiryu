"""Seeded exploration, invariant checks and SDK-compatible replay on real stdio drivers."""
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from helpers import REPO, requires_cadical, requires_kernel
from native_cli import run_native

PAY = REPO / "examples/conformance/payment"
API = REPO / "examples/api"
SPEC = API / "payment_v2_design.dsl"
OBS = API / "payment_diff_obs.toml"
DRIVER = [sys.executable, "-B", str(PAY / "payment.py")]


@requires_kernel
@requires_cadical
class StatefulPBT(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def drive(self, code, *args, target=DRIVER, spec=SPEC, obs=OBS):
        p = run_native(["conformance", "--domain", "workflow", spec, obs, "--cmd",
                        shlex.join(target), "--json", *args])
        self.assertEqual(p.returncode, code, p.stdout[:800] + p.stderr)
        if code == 2:
            return p.stderr + p.stdout
        doc = json.loads(p.stdout)
        self.assertEqual(doc["exit_code"], code)
        return doc

    def sample(self, code, name, *args, **kwargs):
        dest = self.tmp / name
        doc = self.drive(code, "--pbt", dest, "--seed", "7", "--episodes", "12", "--depth", "12",
                         *args, **kwargs)
        self.assertEqual(doc, json.loads((dest / "report.json").read_bytes()))
        data = (dest / "plan.json").read_bytes()
        self.assertEqual(doc["plan"]["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(doc["plan"]["document"], json.loads(data))
        self.assertTrue(doc["settings"]["require_enabled"])
        self.assertTrue(doc["settings"]["check_properties"])
        self.assertNotIn(str(PAY), json.dumps(doc))
        return doc

    def triage(self, code, name, target, *args, spec=SPEC, obs=OBS):
        out = self.tmp / name
        p = run_native(["test", "triage", "--domain", "workflow", spec, obs, "--cmd",
                        shlex.join(target), "--out", out, "--runs", "3", "--seed", "5",
                        "--depth", "12", *args])
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        if code != 2:
            report = json.loads((out / "findings.json").read_bytes())
            self.assertEqual(report["exit_code"], code)
            return report

    def test_triage_continues_after_violation_and_replays_each_signature(self):
        driver = self.tmp / "two.py"
        driver.write_text(f"""import sys
sys.path.insert(0, {str(PAY)!r})
from payment import payment
from stdio_driver import serve
reset, step, state = payment()
def broken(action):
    if action in ('pass_fraud_check', 'receive_auth_webhook'):
        return 'rejected', 'broken'
    return step(action)
serve(reset, broken, state)
""", encoding="utf-8")
        target = [sys.executable, "-B", str(driver)]
        report = self.triage(1, "two", target, "--shrink-budget", "2")
        self.assertEqual([r["seed"] for r in report["runs"]], [5, 6, 7])
        self.assertEqual([r["finding"] for r in report["runs"]], ["F1", "F2", "F1"])
        self.assertEqual([f["seeds"] for f in report["findings"]], [[5, 7], [6]])
        self.assertEqual({f["key"][1] for f in report["findings"]},
                         {"pass_fraud_check", "receive_auth_webhook"})
        for finding in report["findings"]:
            path = self.tmp / "two" / finding["plan"]
            self.drive(0, "--plan", path)
            replay = self.drive(1, "--plan", path, target=target)
            self.assertEqual(replay["violation"]["log"][-1]["action"], finding["key"][1])
        self.triage(2, "two", DRIVER)
        self.assertEqual(report, json.loads((self.tmp / "two/findings.json").read_bytes()))

    def test_triage_disabled_replay_does_not_hide_or_confirm_failures(self):
        doc = self.triage(1, "unconfirmed", [*DRIVER, "1"], "--episodes", "12", "--shrink-budget", "0")
        self.assertEqual(doc["findings"], [])
        self.assertIn("disabled", [row["shrink"] for row in doc["runs"]])
        clean = self.triage(0, "clean", DRIVER)
        self.assertEqual(clean["findings"], [])
        self.assertEqual([r["status"] for r in clean["runs"]], ["CONFORMS"] * 3)
        self.triage(2, "error", [sys.executable, "-c", "exit(2)"])
        self.assertFalse((self.tmp / "error/findings.json").exists())

    def test_seed_replay_and_rejection(self):
        doc = self.sample(0, "a", "--require-action-coverage")
        again = self.sample(0, "b")
        self.assertEqual(doc["plan"]["document"], again["plan"]["document"])
        self.assertEqual(doc["settings"]["seed"], 7)
        self.assertEqual(doc["stats"]["episodes"], 12)
        self.assertEqual(doc["pbt"]["properties"], 4)
        self.assertGreater(doc["stats"]["rejected"], 0)
        self.assertTrue(json.loads((self.tmp / "a/suite.json").read_bytes())["require_action_coverage"])
        replay = self.drive(0, "--plan", self.tmp / "a/plan.json")
        self.assertEqual(replay["stats"], doc["stats"])
        self.assertEqual(replay["plan"]["results"], doc["plan"]["results"])
        self.assertFalse((self.tmp / "a/failure.json").exists())

    def test_shrink_and_sdk(self):
        bad = [*DRIVER, "1"]
        doc = self.sample(1, "bad", target=bad)
        folder = self.tmp / "bad"
        info = doc["pbt"]["shrink"]
        self.assertEqual(doc["violation"]["reason_code"], "ENABLED_REJECTED")
        self.assertEqual(info["status"], "reproduced")
        self.assertLess(info["steps"], info["original_steps"])
        self.assertLessEqual(info["runs"], 30)
        for file in ["failure.json", "regression.json"]:
            self.drive(0, "--plan", folder / file)
            r = self.drive(1, "--plan", folder / file, target=bad)
            self.assertEqual(r["violation"]["reason_code"], "ENABLED_REJECTED")
        for target, expected in [(bad, "CONFORMANCE_VIOLATED"), (DRIVER, "CONFORMS")]:
            p = subprocess.run([sys.executable, "-B", REPO / "sdk/bridge.py", "run",
                                folder / "regression-suite.json", *target],
                               capture_output=True, timeout=45)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(p.stdout)["status"], expected)

    def test_invariants_on_reset_and_step(self):
        for suffix, condition, step in [("init", "state == received", 0),
                                        ("step", "state == fraud_screening", 1)]:
            with self.subTest(condition=condition):
                spec = self.tmp / (suffix + ".dsl")
                spec.write_text(SPEC.read_text() + "\nforbid " + condition + "\n")
                doc = self.sample(1, suffix, spec=spec)
                self.assertEqual(doc["violation"]["reason_code"], "FORBID_REACHED")
                self.assertEqual(doc["violation"]["step"], step)
                path = self.tmp / suffix / "regression.json"
                r = self.drive(1, "--plan", path, spec=spec)
                self.assertEqual(r["violation"]["step"], step)
                self.assertEqual(r["violation"]["reason_code"], "FORBID_REACHED")
                self.assertIn("inputs changed", self.drive(2, "--plan", path))

    def test_uncertain_property_is_not_a_counterexample(self):
        spec = self.tmp / "hidden.dsl"
        spec.write_text("mode induction\nhorizon 2\nstates start, done\ninitial start\nroles user\n"
                        "flags flag\ntransition flip: start -> done by user havoc flag\nforbid flag\n")
        obs = self.tmp / "hidden.toml"
        obs.write_text('schema = "xiryu-obs/v1"\nhidden = ["flag"]\n[map]\nstate = "$.state"\n')
        shutil.copy(PAY / "stdio_driver.py", self.tmp)
        driver = self.tmp / "driver.py"
        driver.write_text("""from stdio_driver import serve
s = {}
def step(action):
    s.update(state="done")
    return "applied", None
serve(lambda: s.update(state="start"), step, s.copy)
""")
        doc = self.sample(3, "uncertain", target=[sys.executable, "-B", str(driver)], spec=spec, obs=obs)
        self.assertEqual(doc["violation"]["reason_code"], "PROPERTY_UNCERTAIN")
        self.assertFalse((self.tmp / "uncertain/regression.json").exists())

        index = self.triage(3, "unknown", [sys.executable, "-B", str(driver)], spec=spec, obs=obs)
        self.assertEqual(index["findings"], [])
        self.assertEqual([r["status"] for r in index["runs"]], ["INCOMPLETE"] * 3)

    def test_budget_and_coverage(self):
        for budget in [0, 2]:
            dest = f"budget{budget}"
            doc = self.sample(1, dest, "--shrink-budget", str(budget), target=[*DRIVER, "1"])
            self.assertEqual(doc["pbt"]["shrink"]["runs"], budget)
            self.assertTrue((self.tmp / dest / "failure.json").exists())
            self.assertEqual((self.tmp / dest / "regression.json").exists(), bool(budget))
        result = self.drive(3, "--pbt", self.tmp / "partial", "--episodes", "1", "--depth", "1",
                            "--require-action-coverage")
        self.assertEqual(result["status"], "COVERAGE_INSUFFICIENT")
        self.assertFalse((self.tmp / "partial/failure.json").exists())

    def test_reduction_keeps_the_same_failure(self):
        # The last request of a history cut too short fails for another reason: that is not the failure found.
        shutil.copy(PAY / "payment.py", self.tmp)
        shutil.copy(PAY / "stdio_driver.py", self.tmp)
        driver = self.tmp / "two_faults.py"
        driver.write_text("""from payment import payment
from stdio_driver import serve
reset, step, snapshot = payment()
count = [0]
def start():
    count[0] = 0
    reset()
def request(action):
    count[0] += 1
    if action == "retry_gateway_timeout" and snapshot()["state"] == "gateway_retry":
        return ("rejected" if count[0] > 4 else "error"), None
    return step(action)
serve(start, request, snapshot)
""")
        target = [sys.executable, "-B", str(driver)]
        doc = self.sample(1, "two", "--seed", "5", target=target)
        self.assertEqual(doc["violation"]["reason_code"], "ENABLED_REJECTED")
        self.assertEqual((doc["pbt"]["shrink"]["status"], doc["pbt"]["shrink"]["steps"]), ("reproduced", 5))
        again = self.drive(1, "--plan", self.tmp / "two/regression.json", target=target)
        self.assertEqual(again["violation"]["reason_code"], "ENABLED_REJECTED")

    def test_unstable_failure(self):
        shutil.copy(PAY / "payment.py", self.tmp)
        shutil.copy(PAY / "stdio_driver.py", self.tmp)
        driver = self.tmp / "unstable.py"
        driver.write_text("""from pathlib import Path
from payment import payment
from stdio_driver import serve
marker = Path(__file__).with_suffix(".ran")
limit = 2 if marker.exists() else 1
marker.touch()
serve(*payment(limit))
""")
        doc = self.sample(1, "flaky", target=[sys.executable, "-B", str(driver)])
        self.assertEqual(doc["pbt"]["shrink"]["status"], "unconfirmed")
        self.assertFalse((self.tmp / "flaky/regression.json").exists())

    def test_replay_error_preserves_original_evidence(self):
        shutil.copy(PAY / "payment.py", self.tmp)
        shutil.copy(PAY / "stdio_driver.py", self.tmp)
        driver = self.tmp / "once.py"
        driver.write_text("""from pathlib import Path
from payment import payment
from stdio_driver import serve
marker = Path(__file__).with_suffix(".ran")
if marker.exists():
    raise SystemExit(8)
marker.touch()
serve(*payment(1))
""")
        out = self.tmp / "error"
        self.drive(2, "--pbt", out, "--seed", "7", "--depth", "12", target=[sys.executable, "-B", str(driver)])
        report = json.loads((out / "report.json").read_bytes())
        self.assertEqual(report["violation"]["reason_code"], "ENABLED_REJECTED")
        self.assertEqual(report["pbt"]["shrink"]["status"], "replay_error")
        self.assertFalse((out / "regression.json").exists())

    def test_translation_reuse_is_local_and_skips_external_dependencies(self):
        import conformance as cf

        domain = self.tmp / "custom.toml"
        domain.write_text('[domain]\nname = "custom"\nextends = "workflow"\n')
        fragment = self.tmp / "fragment.dsl"
        fragment.write_text(SPEC.read_text())
        for name, schema, source, calls in [
            ("local", "workflow", SPEC.read_text(), 1),
            ("included", "workflow", "include fragment.dsl\n", 3),
            ("inherited", str(domain), SPEC.read_text(), 3),
        ]:
            with self.subTest(name=name):
                spec = self.tmp / (name + ".dsl")
                spec.write_text(source)
                out = self.tmp / name
                with mock.patch.object(cf.domain_tv, "validate_translation",
                                       wraps=cf.domain_tv.validate_translation) as validation, \
                        mock.patch.object(cf, "_emit"):
                    code = cf.run_conformance_cli(str(spec), str(OBS), domain=schema,
                                                  cmd=shlex.join([*DRIVER, "1"]),
                                                  pbt_dir=str(out), seed=7, depth=12, shrink_budget=2)
                self.assertEqual(code, 1)
                self.assertEqual(validation.call_count, calls)
                self.assertTrue((out / "regression.json").exists())

    def test_reduction_rejects_changed_inputs(self):
        shutil.copy(PAY / "payment.py", self.tmp)
        shutil.copy(PAY / "stdio_driver.py", self.tmp)
        spec = self.tmp / "payment.dsl"
        obs = self.tmp / "obs.toml"
        for name in ("spec", "obs", "include"):
            with self.subTest(name=name):
                shutil.copy(OBS, obs)
                shutil.copy(SPEC, spec)
                changed = spec if name == "spec" else obs
                extra = "\n# edited\n"
                if name == "include":
                    changed = self.tmp / "fragment.dsl"
                    shutil.copy(SPEC, changed)
                    spec.write_text("include fragment.dsl\n")
                    extra = "\nforbid state == received\n"
                driver = self.tmp / "edit.py"
                driver.write_text(f"""from payment import payment
from stdio_driver import serve
with open({str(changed)!r}, "a") as file:
    file.write({extra!r})
serve(*payment(1))
""")
                out = self.tmp / name
                error = self.drive(2, "--pbt", out, "--seed", "7", "--depth", "12",
                                   target=[sys.executable, "-B", str(driver)], spec=spec, obs=obs)
                self.assertIn("inputs changed", error)
                report = json.loads((out / "report.json").read_bytes())
                self.assertEqual(report["pbt"]["shrink"]["status"], "replay_error")
                self.assertFalse((out / "regression.json").exists())

    def test_coverage_guidance_and_replay(self):
        flags = ("--pbt-strategy", "coverage")
        first = self.sample(0, "guided", *flags)
        again = self.sample(0, "again", *flags)
        self.assertEqual(first["plan"], again["plan"])
        self.assertEqual(first["settings"]["pbt_strategy"], "coverage")
        guidance = first["coverage"]["guidance"]
        self.assertEqual(guidance["guided_requests"], first["stats"]["steps"])
        pairs = set()
        for result in first["plan"]["results"]:
            rows = result["observations"]
            for before, after in zip(rows, rows[1:]):
                pairs.add((json.dumps(before["state"], sort_keys=True), after["action"]))
        self.assertEqual(guidance["state_action_pairs"], len(pairs))
        self.assertEqual(guidance["source_states"], len({s for s, a in pairs}))
        replay = self.drive(0, "--plan", self.tmp / "guided/plan.json")
        self.assertEqual(replay["plan"]["results"], first["plan"]["results"])
        self.assertGreater(first["stats"]["rejected"], 0)

    def test_mutant_requires_clean_original_and_confirmation(self):
        flags = ("--pbt-strategy", "mutation", "--mutation-action", "retry_gateway_timeout",
                 "--reference-cmd", shlex.join(DRIVER))
        bad = [*DRIVER, "1"]
        doc = self.sample(1, "mutant", *flags, target=bad)
        self.assertEqual(doc["pbt"]["mutation"]["status"], "detected")
        self.assertGreater(doc["pbt"]["mutation"]["attempts"], 0)
        self.assertNotIn(str(PAY), json.dumps(doc))
        out = self.tmp / "mutant"
        self.assertEqual(json.loads((out / "reference.json").read_bytes())["status"], "CONFORMS")
        self.assertEqual(json.loads((out / "confirmation.json").read_bytes())["violation"], doc["violation"])
        self.drive(0, "--plan", out / "regression.json")
        self.drive(1, "--plan", out / "regression.json", target=bad)
        clean = self.sample(0, "clean", *flags)
        self.assertEqual(clean["pbt"]["mutation"]["status"], "survived")
        error = self.drive(2, "--pbt", self.tmp / "dirty", "--seed", "7", "--depth", "12",
                           *flags[:-1], shlex.join(bad), target=bad)
        self.assertIn("original failed", error)
        self.assertFalse((self.tmp / "dirty/regression.json").exists())

    def test_initial_violation_cannot_credit_an_untried_mutation_action(self):
        shutil.copy(PAY/"stdio_driver.py", self.tmp)
        driver = self.tmp/"bad_reset.py"
        driver.write_text((PAY/"payment.py").read_text().replace('"auth_retries": 0', '"auth_retries": 1'))
        doc = self.sample(1, "untouched", "--pbt-strategy", "mutation", "--mutation-action",
                          "retry_gateway_timeout", "--reference-cmd", shlex.join(DRIVER),
                          target=[sys.executable, "-B", str(driver)])
        self.assertEqual(doc["violation"]["reason_code"], "INIT_VIOLATED")
        self.assertEqual(doc["pbt"]["mutation"]["attempts"], 0)
        self.assertEqual(doc["pbt"]["mutation"]["status"], "not_attempted")
        self.assertFalse((self.tmp/"untouched/confirmation.json").exists())

    def test_mutation_across_resets_needs_whole_plan(self):
        shutil.copy(PAY / "stdio_driver.py", self.tmp)
        driver = self.tmp / "broken.py"
        src = (PAY / "payment.py").read_text()
        src = src.replace("st.clear()", 'old = st.get("auth_retries", 0)\n        st.clear()')
        driver.write_text(src.replace('"auth_retries": 0', '"auth_retries": old'))
        doc = self.sample(1, "reset", "--pbt-strategy", "mutation", "--mutation-action",
                          "retry_gateway_timeout", "--reference-cmd", shlex.join(DRIVER),
                          target=[sys.executable, "-B", str(driver)])
        self.assertEqual(doc["violation"]["reason_code"], "INIT_VIOLATED")
        self.assertEqual(doc["pbt"]["mutation"]["status"], "detected")
        self.assertEqual(doc["pbt"]["shrink"]["status"], "unconfirmed")
        self.assertFalse((self.tmp / "reset/regression.json").exists())

    def test_implementation_error_is_not_a_kill(self):
        shutil.copy(PAY / "stdio_driver.py", self.tmp)
        shutil.copy(PAY / "payment.py", self.tmp)
        driver = self.tmp / "error.py"
        driver.write_text("""from payment import payment
from stdio_driver import serve
reset, _, snapshot = payment()
serve(reset, lambda action: ("error", "unavailable"), snapshot)
""")
        out = self.sample(1, "impl_error", "--pbt-strategy", "coverage",
                          "--reference-cmd", shlex.join(DRIVER), target=[sys.executable, "-B", str(driver)])
        self.assertEqual(out["violation"]["reason_code"], "IMPLEMENTATION_ERROR")
        self.assertEqual(out["pbt"]["mutation"]["status"], "inconclusive")
        self.assertFalse((self.tmp / "impl_error/regression.json").exists())

        index = self.triage(1, "errors", [sys.executable, "-B", str(driver)], "--shrink-budget", "2")
        self.assertEqual(index["findings"], [])
        self.assertEqual([r["reason"] for r in index["runs"]], ["IMPLEMENTATION_ERROR"] * 3)

    def test_guidance_flags(self):
        for flags in [("--pbt-strategy", "mutation"), ("--mutation-action", "submit_payment"),
                      ("--pbt-strategy", "mutation", "--mutation-action", "missing",
                       "--reference-cmd", shlex.join(DRIVER))]:
            self.drive(2, "--pbt", self.tmp / str(len(flags)), *flags)
        error = self.drive(2, "--pbt", self.tmp / "quoting", "--reference-cmd", '"unfinished')
        self.assertIn("--reference-cmd", error)
        self.drive(2, "--pbt-strategy", "coverage")
        self.drive(2, "--reference-cmd", shlex.join(DRIVER))

    def test_long_history_reduction_is_bounded_and_keeps_the_trigger(self):
        from test_plan import reduce_steps
        history = ["start"] + ["noise"] * 32 + ["prepare", "trigger"]
        calls = []

        def reproduces(steps):
            calls.append(steps)
            return steps[0] == "start" and steps[-2:] == ["prepare", "trigger"]

        reduced, count, _ = reduce_steps(history, 30, reproduces)
        self.assertEqual(reduced, ["start", "prepare", "trigger"])
        self.assertEqual(count, len(calls))
        self.assertLessEqual(count, 30)
        self.assertGreaterEqual(calls.count(reduced), 2)
        self.assertTrue(all(c[-1] == "trigger" for c in calls))

    def test_invalid_combinations(self):
        for flags in [("--no-check-init",), ("--parallel-rate", "0.5"), ("--shrink-budget", "1"),
                      ("--plan", PAY / "plan.json"), ("--json-out", self.tmp / "out/plan.json")]:
            with self.subTest(flags=flags):
                self.drive(2, "--pbt", self.tmp / "out", *flags)
                self.assertFalse((self.tmp / "out").exists())
        self.drive(2, "--shrink-budget", "5")
        self.drive(2, "--pbt", self.tmp)
