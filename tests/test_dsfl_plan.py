"""End-to-end serial plans. The same DSFL drives every available example target."""
import json
import os
import shlex
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel
from native_cli import native_xiryu, run_native

PAY = REPO / "examples/conformance/payment"
HOOK = REPO / "examples/conformance/webhook"
API = REPO / "examples/api"
SPEC = API / "payment_v2_design.dsl"
OBS = API / "payment_diff_obs.toml"
REQ = API / "payment_v2_capabilities.txt"
PYTHON = [sys.executable, "-B"]
TARGET = [*PYTHON, str(PAY / "payment.py")]
sys.path.insert(0, str(HOOK))
from fixture import server
from adapter import Adapter, Binding


def write(path, obj):
    path.write_text(json.dumps(obj), encoding="utf-8")
    return path


@requires_kernel
@requires_cadical
class PlanTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        self.plan = self.tmp / "plan.json"
        self.report = self.tmp / "report.json"

    def drive(self, code, plan, target=TARGET, *, spec=SPEC, obs=OBS, flags=()):
        p = run_native(["conformance", "--domain", "workflow", spec, obs, "--plan", plan,
                        "--cmd", shlex.join(target), "--json", *flags])
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        if code == 2:
            return p.stdout + p.stderr
        result = json.loads(p.stdout)
        self.assertEqual(result["exit_code"], code)
        return result

    def tool(self, *args, code=0):
        p = run_native(["test", "plan", *args])
        self.assertEqual(p.returncode, code, p.stderr)
        if code:
            self.assertFalse(p.stdout)
            return p.stderr
        return json.loads(p.stdout)

    def test_compare_retains_obligations_and_never_overwrites(self):
        original = json.loads((PAY/"plan.json").read_bytes())
        old = write(self.tmp/"old.json", dict(original, check_properties=True))
        revised = json.loads(old.read_bytes())
        revised["cases"][0]["purpose"] = "probe"
        revised["check_properties"] = False
        new = write(self.tmp/"new.json", revised)
        cli = ["test", "plan", "compare", "--domain", "workflow", old]
        args = [*cli, new, SPEC, OBS, "--retain", self.plan]
        proc = run_native(args)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["properties_removed"])
        self.assertEqual(report["lost"], original["cases"][:1])
        retained = self.plan.read_bytes()
        self.assertTrue(json.loads(retained)["check_properties"])
        self.assertEqual(run_native(args).returncode, 2)
        self.assertEqual(self.plan.read_bytes(), retained)
        self.assertEqual(run_native([*cli, self.plan, SPEC, OBS]).returncode, 0)
        self.drive(0, self.plan)
        revised["inputs"] = {}
        write(new, revised)
        self.assertEqual(run_native([*cli, new, SPEC, OBS]).returncode, 2)

    def test_compare_order_reset_and_duplicates(self):
        doc = json.loads((PAY/"plan.json").read_bytes())
        case = doc["cases"][0]
        old = write(self.tmp/"old.json", dict(doc, cases=[case, dict(case, id="again")]))
        new = write(self.tmp/"new.json", dict(doc, cases=[dict(case, id="renamed")]))
        args = ["test", "plan", "compare", "--domain", "workflow", old, new, SPEC, OBS]
        self.assertEqual([c["id"] for c in json.loads(run_native(args).stdout)["lost"]], ["again"])
        write(new, dict(doc, cases=[dict(case, steps=list(reversed(case["steps"])))]))
        self.assertEqual(len(json.loads(run_native(args).stdout)["lost"]), 2)

    def test_guide_preserves_base_and_checks_execution(self):
        base = PAY / "plan.json"
        report = self.drive(0, base, flags=["--check-properties"])
        write(self.report, report)
        original = json.loads(base.read_bytes())
        pool = self.tmp / "pool.json"
        def probe(label, *actions):
            return dict(id=label, purpose="strict_probe", steps=[dict(action=a) for a in actions])

        start = ("submit_payment", "dispatch_async_checks")
        risk = probe("risk", *start, "pass_fraud_check")
        webhook = probe("webhook", *start, "receive_auth_webhook")
        write(pool, dict(original, cases=[probe("long", *start, "retry_gateway_timeout", "pass_fraud_check"),
                                         risk, webhook]))
        args = ["test", "plan", "guide", "--domain", "workflow", base, SPEC, OBS, "--report", self.report,
                "--probes", pool, "--out", self.plan, "--max-steps"]
        for limit, reason in [(8, "base_over_budget"), (9, "no_capacity"), (11, "no_matching_probe_fits")]:
            p = run_native([*args, str(limit)])
            self.assertEqual(p.returncode, 3, p.stderr)
            self.assertEqual(json.loads(p.stdout)["reason"], reason)
            self.assertFalse(self.plan.exists())
        p = run_native([*args, "12"])
        self.assertEqual(p.returncode, 3, p.stderr)
        guide = json.loads(p.stdout)
        self.assertEqual(guide["selected"], ["risk"])
        self.assertEqual(guide["remaining_steps"], 0)
        self.assertEqual(guide["rejected_only"], [])
        self.assertIn("pass_fraud_check", guide["targets"])
        self.assertNotIn("pass_fraud_check", guide["untargeted"])
        saved = self.plan.read_bytes()
        self.assertEqual(json.loads(saved)["cases"], original["cases"] + [risk])
        self.assertTrue(json.loads(saved)["check_properties"])
        self.assertEqual(run_native([*args, "15"]).returncode, 2)
        self.assertEqual(self.plan.read_bytes(), saved)
        checked = self.drive(0, self.plan)
        self.assertEqual(checked["coverage"]["actions"]["pass_fraud_check"]["applied"], 1)
        self.assertEqual(run_native(["test", "plan", "compare", "--domain", "workflow",
                                     base, self.plan, SPEC, OBS]).returncode, 0)

    def test_guide_rejected_only_and_stale_report(self):
        doc = json.loads((PAY / "plan.json").read_bytes())
        doc["cases"] = [dict(id="early", purpose="probe", steps=[dict(action="pass_fraud_check")])]
        write(self.plan, doc)
        args = ["test", "plan", "guide", "--domain", "workflow", self.plan, SPEC, OBS, "--max-steps", "5"]
        static = run_native(args)
        self.assertEqual(static.returncode, 0, static.stderr)
        self.assertNotIn("pass_fraud_check", json.loads(static.stdout)["targets"])
        data = self.drive(0, self.plan)
        write(self.report, data)
        args.extend(["--report", self.report])
        actual = run_native(args)
        self.assertEqual(actual.returncode, 0, actual.stderr)
        self.assertEqual(json.loads(actual.stdout)["rejected_only"], ["pass_fraud_check"])
        self.assertIn("pass_fraud_check", json.loads(actual.stdout)["targets"])
        data["plan"]["results"][0]["observations"].pop()
        write(self.report, data)
        self.assertEqual(run_native(args).returncode, 2)
        write(self.report, self.drive(0, PAY / "plan.json"))
        self.assertEqual(run_native(args).returncode, 2)

    def test_guide_recomputes_gain_and_rejects_obligations(self):
        base = PAY / "plan.json"
        original = json.loads(base.read_bytes())
        pool = self.tmp / "pool.json"
        cases = [dict(id=str(i), purpose="strict_probe", steps=[dict(action=a)]) for i,a in enumerate(
            ["pass_fraud_check", "pass_fraud_check", "receive_auth_webhook"])]
        args = ["test", "plan", "guide", "--domain", "workflow", base, SPEC, OBS, "--max-steps", "11",
                "--probes", pool, "--out", self.plan]
        for bad in (dict(cases[0], purpose="witness"), dict(cases[0], id="second_retry"),
                    dict(cases[0], requirement="risk"), dict(cases[0], steps=[])):
            write(pool, dict(original, cases=[bad]))
            self.assertEqual(run_native(args).returncode, 2)
            self.assertFalse(self.plan.exists())
        write(pool, dict(original, cases=cases))
        self.assertEqual(json.loads(run_native(args).stdout)["selected"], ["0", "2"])

    def analysis_args(self, plan, spec=SPEC, obs=OBS):
        return ["test", "plan", "guide", "--domain", "workflow", "--max-steps", "12",
                "--report", self.report, plan, spec, obs]

    def test_analysis_payment_and_read_only_contract(self):
        plan = PAY / "plan.json"
        data = self.drive(0, plan, flags=["--check-properties"])
        write(self.report, data)
        folder = self.tmp / "analysis"
        args = self.analysis_args(plan)
        plain = run_native(args)
        p = run_native([*args, "--analysis-out", folder])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, plain.stdout)
        self.assertEqual(json.loads((folder/"run.json").read_bytes()), data)
        doc = json.loads((folder/"analysis.json").read_bytes())
        self.assertEqual(doc["schema"], "xiryu-adequacy/v1")
        self.assertEqual(doc["metrics"], {"states": [5, 23], "transitions": [4, 43], "ordered_pairs": [3, 108]})
        self.assertEqual(doc["scope"]["exploration"], "complete")
        self.assertEqual(doc["scope"]["formal_verification"], "not_evaluated")
        self.assertEqual(doc["model_settings"]["mode"], "induction")
        self.assertEqual(doc["model_settings"]["steps"], 6)
        self.assertEqual(doc["evidence"]["inputs"], data["plan"]["document"]["inputs"])
        self.assertEqual(len(doc["rejected_pairs"]), 1)
        self.assertEqual(doc["rejected_pairs"][0]["state"]["auth_retries"], 2)
        first = doc["gaps"][0]
        self.assertEqual(first["path_hint"], ["submit_payment", "dispatch_async_checks", "pass_fraud_check"])
        self.assertEqual(first["estimated_steps"], 3)
        self.assertEqual(first["fact"], "not_attempted")
        self.assertEqual(run_native([*args, "--analysis-out", folder]).returncode, 2)
        self.assertEqual(json.loads((folder/"analysis.json").read_bytes()), doc)
        for focus in ("gaps", "gap/G1"):
            read = run_native(["test", "source", "--read-review", folder, "--focus", focus, "--chars", "10000"])
            self.assertEqual(read.returncode, 0, read.stderr)
            if focus == "gap/G1":
                self.assertEqual(json.loads(read.stdout), first)
            else:
                self.assertIn("pass_fraud_check", read.stdout)

    def test_analysis_invalid_evidence_no_output(self):
        plan = PAY / "plan.json"
        original = self.drive(0, plan)
        folder = self.tmp / "bad"
        args = [*self.analysis_args(plan), "--analysis-out", folder]
        for change in (lambda d: d["settings"].update(check_init=False),
                       lambda d: d["plan"]["document"]["inputs"].update(obs="wrong"),
                       lambda d: d["plan"]["results"][0].update(status="NOT_RUN"),
                       lambda d: d["plan"]["results"][0]["observations"][0]["state"].update(risk_passed=0),
                       lambda d: d["plan"]["results"][0]["observations"][1].update(candidates=0),
                       lambda d: d["plan"]["results"][0]["observations"][1].update(op="reset"),
                       lambda d: d.update(status="INCOMPLETE")):
            doc = json.loads(json.dumps(original))
            change(doc)
            write(self.report, doc)
            p = run_native(args)
            self.assertEqual(p.returncode, 2, p.stderr)
            self.assertNotIn("Traceback", p.stderr)
            self.assertFalse(folder.exists())

    def test_analysis_limits_keep_observations(self):
        for reason, text in (("environment_actions", SPEC.read_text().replace(
                "transition settle_capture:", "#: x.conformance.role: env\ntransition settle_capture:")),
                ("assignment_limit", SPEC.read_text().replace("counter auth_retries 3", "counter auth_retries 50"))):
            spec = self.tmp / "payment.dsl"
            spec.write_text(text)
            plan = PAY / "plan.json"
            write(self.report, self.drive(0, plan, spec=spec))
            folder = self.tmp / reason
            p = run_native([*self.analysis_args(plan, spec), "--analysis-out", folder])
            self.assertEqual(p.returncode, 0, p.stderr)
            doc = json.loads((folder/"analysis.json").read_bytes())
            self.assertEqual(doc["scope"]["reason"], reason)
            self.assertEqual(doc["metrics"]["transitions"], [4, None])
            self.assertIsNone(doc["rates"]["transitions"])
            self.assertFalse(any("path_hint" in gap for gap in doc["gaps"]))

    def test_analysis_nondeterministic_orders_and_ambiguous_observations(self):
        spec = self.tmp / "hidden.dsl"
        spec.write_text("mode induction\nhorizon 2\nstates start, done\ninitial start\nroles user\n"
                        "flags flag\ntransition flip: start -> done by user havoc flag\n"
                        "transition stay: done -> done by user\nforbid state == start and flag\n")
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
        write(self.plan, dict(schema="xiryu-test-plan/v1", domain="workflow",
                              cases=[dict(id="one", purpose="strict_probe",
                                          steps=[dict(action="flip"), dict(action="stay")])]))
        write(self.report, self.drive(0, self.plan, [*PYTHON, str(driver)], spec=spec, obs=obs))
        folder = self.tmp / "analysis"
        p = run_native([*self.analysis_args(self.plan, spec, obs), "--analysis-out", folder])
        self.assertEqual(p.returncode, 0, p.stderr)
        doc = json.loads((folder/"analysis.json").read_bytes())
        self.assertEqual(doc["ambiguous_observations"], 2)
        self.assertEqual(doc["metrics"], {"states": [1, 3], "transitions": [0, 4], "ordered_pairs": [0, 3]})

    def test_analysis_true_guard_without_a_successor(self):
        spec = self.tmp / "blocked.dsl"
        spec.write_text("mode induction\nsteps 2\nflags a\ninit not a\n"
                        "action keep: true => (a <-> next.a)\n"
                        "action blocked: true => next.a and not next.a\ninvariant not a\n")
        obs = self.tmp / "obs.toml"
        obs.write_text('schema = "xiryu-obs/v1"\n[map]\na = "$.a"\n')
        shutil.copy(PAY / "stdio_driver.py", self.tmp)
        driver = self.tmp / "driver.py"
        driver.write_text('from stdio_driver import serve\n'
                          'serve(lambda: None, lambda action: ("applied", None), lambda: dict(a=False))\n')
        write(self.plan, dict(schema="xiryu-test-plan/v1", domain="protocol",
                              cases=[dict(id="one", purpose="strict_probe", steps=[dict(action="keep")] * 2)]))
        p = run_native(["conformance", "--domain", "protocol", spec, obs, "--plan", self.plan,
                        "--cmd", shlex.join([*PYTHON, str(driver)]), "--json"])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.report.write_text(p.stdout)
        folder = self.tmp / "analysis"
        p = run_native(["test", "plan", "guide", "--domain", "protocol", "--max-steps", "3",
                        "--report", self.report, "--analysis-out", folder, self.plan, spec, obs])
        self.assertEqual(p.returncode, 0, p.stderr)
        doc = json.loads((folder/"analysis.json").read_bytes())
        self.assertEqual(doc["metrics"], {"states": [1, 1], "transitions": [1, 1], "ordered_pairs": [1, 1]})
        self.assertEqual(doc["gaps"][0]["reachability"], "unreachable_in_model")
        self.assertNotIn("path_hint", doc["gaps"][0])

    def test_shared_targets(self):
        targets = [TARGET]
        if node := shutil.which("node"):
            targets.append([node, str(PAY / "payment.mjs")])
        rust = native_xiryu().parent / "examples" / ("payment_stdio.exe" if os.name == "nt" else "payment_stdio")
        if rust.exists():
            targets.append([str(rust)])
        for target in targets:
            with self.subTest(target=target):
                result = self.drive(0, PAY / "plan.json", target, flags=["--check-properties"])
                first, second = result["plan"]["results"]
                self.assertEqual([o["state"]["auth_retries"] for o in first["observations"]], [0, 0, 0, 1, 2])
                rows = second["observations"]
                self.assertEqual(rows[0]["op"], "reset")
                self.assertEqual(rows[0]["state"]["auth_retries"], 0)
                self.assertEqual(rows[-1]["outcome"], "rejected")
                self.assertEqual(rows[-2]["state"], rows[-1]["state"])
                bad = self.drive(1, PAY / "plan.json", [*target, "1"])
                self.assertEqual(bad["violation"]["reason_code"], "ENABLED_REJECTED")
                self.assertEqual(bad["violation"]["step"], 4)
                self.assertEqual(bad["plan"]["results"][1]["status"], "NOT_RUN")
                self.assertEqual(bad["stats"]["steps"], 4)

    def test_rejections_find_what_the_payment_plan_misses(self):
        faults = [("reject_early_retry", "retry_gateway_timeout", 's == "gateway_retry"', 's in ("fraud_screening", "gateway_retry")'),
                  ("reject_duplicate_submit", "submit_payment", 's == "received"', 's in ("received", "fraud_screening")')]
        source = (PAY / "payment.py").read_text(encoding="utf-8")
        shutil.copy(PAY / "stdio_driver.py", self.tmp)
        plans = PAY / "plan.json", PAY / "rejections.json"
        good = self.drive(0, plans[1], flags=["--check-properties"])
        self.assertEqual([r["status"] for r in good["plan"]["results"]], ["PASS", "PASS"])
        self.assertEqual([good["stats"][k] for k in ("episodes", "steps", "applied", "rejected")], [2, 4, 2, 2])
        for case, action, guard, wider in faults:
            with self.subTest(case):
                old = f'act == "{action}" and {guard}'
                self.assertEqual(source.count(old), 1)
                target = self.tmp / f"{case}.py"
                target.write_text(source.replace(old, f'act == "{action}" and {wider}'), encoding="utf-8")
                self.drive(0, plans[0], [*PYTHON, str(target)], flags=["--check-properties"])
                bad = self.drive(1, plans[1], [*PYTHON, str(target)])
                self.assertEqual((bad["violation"]["reason_code"], bad["violation"]["step"]), ("GUARD_FALSE", 2))
                self.assertEqual([r["id"] for r in bad["plan"]["results"] if r["status"] == "CONFORMANCE_VIOLATED"], [case])

    def test_requirements_and_boundaries(self):
        args = ["generate", "--domain", "workflow", "--req", REQ, "--boundaries", "retry_gateway_timeout"]
        plan = self.tool(*args, SPEC, OBS)
        self.assertEqual(len(plan["cases"]), 32)
        self.assertEqual(plan["cases"][0]["purpose"], "witness")
        self.assertEqual({c["before"]["auth_retries"] for c in plan["cases"] if c["purpose"] == "must_enable"}, {0, 1})
        result = self.drive(0, write(self.plan, plan))
        self.assertEqual(result["coverage"]["plan"]["unmet_cases"], [])
        self.assertGreater(result["coverage"]["plan"]["outcomes"]["retry_gateway_timeout"]["rejected"], 0)
        bad = self.drive(1, self.plan, [*TARGET, "1"])
        self.assertEqual(bad["plan"]["results"][0]["reason"], "PATH_NOT_REACHED")
        self.assertEqual(bad["violation"]["reason_code"], "ENABLED_REJECTED")
        self.assertEqual(bad["violation"]["observed"]["auth_retries"], 1)
        changed = self.tmp / "changed.dsl"
        changed.write_text(SPEC.read_text().replace("retries < 2", "retries < 1").replace("retries > 2", "retries > 1"))
        self.assertIn("inputs changed", self.drive(2, self.plan, spec=changed))
        self.assertIn("UNSATISFIED", self.tool(*args, changed, OBS, code=1))

    def test_incomplete_witness_does_not_mask_probe_failure(self):
        doc = json.loads((PAY / "plan.json").read_bytes())
        doc["cases"][0]["purpose"] = "witness"
        target = [*TARGET, "1", "reject_all"]
        result = self.drive(3, write(self.plan, {**doc, "cases": doc["cases"][:1]}), target)
        self.assertEqual(result["violation"]["reason_code"], "PATH_NOT_REACHED")
        result = self.drive(1, write(self.plan, doc), target)
        self.assertEqual(result["violation"]["reason_code"], "NEVER_APPLIED")
        self.assertEqual(result["plan"]["results"][0]["status"], "INCOMPLETE")

    def test_invalid_before_spawn(self):
        doc = json.loads((PAY / "plan.json").read_bytes())
        for edit in ({"schema": "v2"}, {"domain": "other"}, {"cases": []}, {"extra": 1},
                     {"cases": doc["cases"] * 2}):
            self.assertIn(str(self.plan.name), self.drive(2, write(self.plan, {**doc, **edit}), ["never-start"]))
        doc["cases"][1]["steps"][-1]["action"] = "missing"
        self.assertIn("cases[1].steps[4]", self.drive(2, write(self.plan, doc), ["never-start"]))
        for flags in (["--seed", "0"], ["--parallel-rate", "1"], ["--no-check-init"], ["--episodes", "2"]):
            self.assertIn("--plan", self.drive(2, PAY / "plan.json", ["never-start"], flags=flags))

    def test_obligation_cannot_pass_at_disabled_prestate(self):
        doc = json.loads((PAY / "plan.json").read_bytes())
        case = doc["cases"][1]
        case.update(purpose="must_enable", before=dict(state="gateway_retry", auth_retries=2,
                                                      gateway_authed=False, risk_passed=False))
        result = self.drive(3, write(self.plan, doc))
        self.assertEqual(result["violation"]["reason_code"], "PATH_NOT_REACHED")
        self.assertEqual(result["violation"]["detail"], "retry_gateway_timeout was not applied")
        case["before"]["auth_retries"] = 1
        result = self.drive(3, write(self.plan, doc))
        self.assertEqual(result["violation"]["detail"], "target pre-state was not reached")
        case["before"]["risk_passed"] = 0
        self.assertIn("before", self.drive(2, write(self.plan, doc)))

    def test_replay_and_minimize(self):
        plan = json.loads((PAY / "plan.json").read_bytes())
        # Repeated idempotent risk checks leave the same pre-state for the second retry.
        plan["cases"][0]["steps"][2:2] = [{"action": "pass_fraud_check"}] * 3
        target = [*TARGET, "1"]
        bad = self.drive(1, write(self.plan, plan), target, flags=["--check-properties"])
        write(self.report, bad)
        original = self.report.read_bytes()
        extracted = self.tool("extract", self.report)
        self.assertTrue(extracted["check_properties"])
        self.assertEqual(len(extracted["cases"]), 1)
        self.drive(1, write(self.plan, extracted), target)
        short = self.tool("minimize", self.report, SPEC, OBS, "--cmd", shlex.join(target))
        self.assertEqual(len(short["cases"][0]["steps"]), 5)
        replay = self.drive(1, write(self.plan, short), target)
        self.assertEqual(replay["violation"]["observed"], bad["violation"]["observed"])
        self.drive(0, self.plan)
        self.tool("minimize", self.report, SPEC, OBS, "--cmd", shlex.join(TARGET), code=2)
        self.assertEqual(self.report.read_bytes(), original)

    def test_properties_and_undriven(self):
        spec = self.tmp / "payment.dsl"
        spec.write_text(SPEC.read_text() + "\nforbid state == received\n")
        result = self.drive(1, PAY / "plan.json", spec=spec, flags=["--check-properties"])
        self.assertEqual(result["violation"]["reason_code"], "FORBID_REACHED")
        self.assertEqual(result["stats"]["steps"], 0)
        spec.write_text(SPEC.read_text().replace("transition retry_gateway_timeout:",
                        "#: x.conformance.role: env\ntransition retry_gateway_timeout:"))
        result = self.drive(3, PAY / "plan.json", spec=spec)
        self.assertEqual(result["violation"]["reason_code"], "UNDRIVEN_ENV")

    def test_loopback_and_deadline(self):
        with server() as api:
            worker = threading.Thread(target=api.serve_forever, args=(0.05,), daemon=True)
            worker.start()
            try:
                port = api.server_port
                target = [*PYTHON, str(HOOK / "adapter.py"), str(port), str(HOOK / "binding.json")]
                def run(code, path=HOOK / "plan.json"):
                    return self.drive(code, path, target, spec=HOOK / "webhook.dsl",
                                      obs=HOOK / "obs.toml", flags=["--check-properties"])
                self.assertEqual(run(0)["stats"]["steps"], 8)
                self.assertEqual(list(api.orders), ["/fixtures/1", "/fixtures/2"])
                self.assertEqual([o["charges"] for o in api.orders.values()], [1, 1])
                self.assertEqual([a for _, a in api.events],
                                 ["orders", "tick", "tick", "webhook", "webhook", "orders", "webhook", "webhook"])
                api.double_charge = True
                self.assertEqual(run(1)["violation"]["reason_code"], "REJECTED_STATE_CHANGED")
                doc = json.loads((HOOK / "plan.json").read_bytes())
                doc["cases"][0]["steps"][-1] = {"action": "tick"}
                result = run(1, write(self.plan, doc))
                self.assertEqual(result["violation"]["reason_code"], "FORBID_REACHED")
                self.assertEqual(result["plan"]["results"][0]["observations"][-1]["state"]["ticks"], 3)
                config = json.loads((HOOK / "binding.json").read_bytes())
                adapter = Adapter(port, config)
                adapter.handle({"op": "reset"})
                submit = {"op": "step", "action": "submit"}
                self.assertEqual(adapter.handle(submit)["outcome"], "applied")
                old = adapter.binding.values["order"]
                adapter.handle({"op": "reset"})
                self.assertNotIn("order", adapter.binding.values)
                body = config["actions"]["submit"]["body"]
                for actor, amount in [("other", 1), ("buyer", 101), ("buyer", 0)]:
                    body.update(actor=actor, amount=amount)
                    self.assertEqual(adapter.handle(submit)["outcome"], "rejected")
                body.update(actor="buyer", amount=1)
                self.assertEqual(adapter.handle(submit)["outcome"], "applied")
                self.assertNotEqual(adapter.binding.values["order"], old)
            finally:
                api.shutdown()
                worker.join()

    def test_bindings(self):
        binding = Binding({})
        operation = {"method": "POST", "path": "/orders/{id}", "body": {"target": {"ref": "id", "type": "id"}}}
        with self.assertRaises(KeyError):
            binding.request(operation)
        with self.assertRaises(ValueError):
            binding.capture({"save": {"id": "id"}}, {"id": 12})
        binding.capture({"save": {"id": "id"}}, {"id": "a/b"})
        self.assertEqual(binding.request(operation), ("POST", "/orders/a%2Fb", {"target": "a/b"}))
