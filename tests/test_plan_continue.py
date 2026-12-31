"""Fixed-plan continuation (#518). Observe actual requests as well as verdicts."""
import json
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import requires_cadical, requires_kernel
from native_cli import run_native


FLAG = "--continue-on-violation"
FAILED = "CONFORMANCE_VIOLATED"
DRIVER = """
import json, sys
episode = 0
for line in sys.stdin:
    r = json.loads(line)
    op = r.get("action", r["op"])
    with open(sys.argv[1], "a") as log:
        print(op, file=log)
    if op == "handshake":
        reply = dict(protocol="xiryu-stdio/v1", env=[], parallel=False)
    elif op == "reset":
        episode += 1
        reply = dict(state=dict(a=sys.argv[2] == "bad_init" and episode == 1))
    else:
        out = "rejected" if op == "deny" else "applied"
        reply = dict(outcome=out, state=dict(a=False))
        if episode == 2:
            if sys.argv[2] in ("valid", "wrong_effect"):
                reply.update(outcome="applied", state=dict(a=sys.argv[2] == "wrong_effect"))
            if sys.argv[2] == "extra":
                reply["state"]["extra"] = True
            if sys.argv[2] in ("error", "bogus"):
                reply["outcome"] = sys.argv[2]
    print(json.dumps(reply), flush=True)
if sys.argv[2] == "crash":
    sys.exit(17)
"""


def case(name, *actions, purpose="strict_probe"):
    return dict(id=name, purpose=purpose, steps=[dict(action=a) for a in actions])


@requires_kernel
@requires_cadical
class PlanContinue(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        d = Path(folder.name)
        self.driver, self.log, self.plan = d/"driver.py", d/"log", d/"plan.json"
        self.driver.write_text(DRIVER)
        spec, obs = d/"s.dsl", d/"obs.toml"
        spec.write_text("mode induction\nsteps 2\nflags a\ninit not a\n"
                        "action deny: true => not next.a\naction ok: true => not next.a\n"
                        "action bad: a => not next.a\ninvariant not a\n")
        obs.write_text('schema = "xiryu-obs/v1"\n[map]\na = "$.a"\n')
        self.base = ["conformance", "--domain", "protocol", spec, obs]
        self.cases = [case("one", "deny", "ok"), case("two", "ok", "bad", "ok"), case("three", "ok")]

    def drive(self, code, cases, mode="normal", flags=(FLAG,), text=False):
        self.log.write_text("")
        self.plan.write_text(json.dumps(dict(schema="xiryu-test-plan/v1", domain="protocol", cases=cases)))
        cmd = shlex.join([sys.executable, "-B", str(self.driver), str(self.log), mode])
        p = run_native([*self.base, "--cmd", cmd, "--plan", self.plan, *flags, *([] if text else ["--json"])])
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        if code == 2:
            self.assertFalse(p.stdout)
            return p.stderr
        if text:
            return p.stdout
        report = json.loads(p.stdout)
        self.assertEqual(report["exit_code"], code)
        return report

    def test_default_stops_and_flag_requires_fixed_plan(self):
        r = self.drive(1, self.cases, flags=())
        self.assertEqual(self.log.read_text().splitlines(), ["handshake", "reset", "deny"])
        self.assertNotIn("continue_on_violation", r["settings"])
        self.assertNotIn("failure_step", r["plan"]["results"][0])
        self.assertEqual([c["status"] for c in r["plan"]["results"]], [FAILED, "NOT_RUN", "NOT_RUN"])
        for args in ([], ["--pbt", "unused"]):
            p = run_native([*self.base, "--cmd", "never-start", *args, FLAG])
            self.assertEqual(p.returncode, 2)
            self.assertIn("--plan", p.stderr)

    def test_two_failures_and_success_with_resets(self):
        r = self.drive(1, self.cases)
        self.assertEqual(self.log.read_text().splitlines(),
                         ["handshake", "reset", "deny", "reset", "ok", "bad", "reset", "ok"])
        self.assertTrue(r["settings"]["continue_on_violation"])
        self.assertEqual((r["stats"]["episodes"], r["stats"]["steps"]), (3, 4))
        self.assertEqual((r["status"], r["violation"]["episode"], r["violation"]["step"]), (FAILED, 0, 1))
        self.assertEqual(r["violation"]["reason_code"], "ENABLED_REJECTED")
        self.assertEqual(r["coverage"]["plan"]["unmet_cases"], ["one", "two"])
        self.assertNotIn("first violation", r["coverage"]["counted_over"])
        self.assertEqual([(c["status"], c.get("reason"), c.get("failure_step"), c.get("failure_action"))
                          for c in r["plan"]["results"]],
                         [(FAILED, "ENABLED_REJECTED", 1, "deny"), (FAILED, "GUARD_FALSE", 2, "bad"),
                          ("PASS", None, None, None)])
        lines = self.drive(1, self.cases, text=True)
        self.assertRegex(lines, r"Case two: CONFORMANCE_VIOLATED.*GUARD_FALSE.*step 2.*bad")

    def test_reset_failure_has_no_action(self):
        r = self.drive(1, [case("empty"), case("pass", "ok")], "bad_init")
        first, second = r["plan"]["results"]
        self.assertEqual((first["reason"], first["failure_step"]), ("INIT_VIOLATED", 0))
        self.assertNotIn("failure_action", first)
        self.assertEqual(second["status"], "PASS")

    def test_terminal_findings_and_protocol_errors_stop_after_prior_failure(self):
        for mode, code, reason in (("extra", 5, "UNMAPPED_FIELD"), ("error", 1, "IMPLEMENTATION_ERROR"),
                                   ("bogus", 2, None)):
            with self.subTest(mode=mode):
                r = self.drive(code, self.cases, mode)
                self.assertEqual(self.log.read_text().splitlines(), ["handshake", "reset", "deny", "reset", "ok"])
                if code == 2:
                    self.assertIn("outcome", r)
                else:
                    self.assertEqual((r["violation"]["episode"], r["violation"]["reason_code"]), (1, reason))
                    x, y, z = r["plan"]["results"]
                    self.assertEqual((x["reason"], y["reason"], z["status"]), ("ENABLED_REJECTED", reason, "NOT_RUN"))
                    if code == 5:
                        self.assertIn("earlier", r["scope"])

    def test_invalid_application_cannot_satisfy_an_earlier_probe(self):
        cases = [case("probe", "deny", purpose="probe"), case("apply", "deny")]
        r = self.drive(1, cases, "wrong_effect")
        self.assertEqual(r["stats"]["applied"], 1)  # the driver did claim an application
        self.assertEqual(r["violation"]["reason_code"], "EFFECT_MISMATCH")
        self.assertEqual([c.get("reason") for c in r["plan"]["results"]], ["NEVER_APPLIED", "EFFECT_MISMATCH"])
        self.assertEqual(r["coverage"]["plan"]["unmet_cases"], ["probe", "apply"])
        self.assertEqual(self.drive(0, cases, "valid")["coverage"]["plan"]["unmet_cases"], [])

    def test_unclean_exit_gives_no_verdict_after_two_failures(self):
        self.assertIn("exited with code 17", self.drive(2, self.cases, "crash"))
        self.assertEqual(self.log.read_text().splitlines().count("reset"), 3)

    def test_property_violation_skips_suffix_and_resets(self):
        spec = self.driver.parent / "s.dsl"
        spec.write_text(spec.read_text().replace("ok: true => not next.a", "ok: true => next.a"))
        cases = [case("empty"), case("forbidden", "ok", "deny"), case("again")]
        r = self.drive(1, cases, "wrong_effect", flags=(FLAG, "--check-properties"))
        self.assertEqual(self.log.read_text().splitlines(), ["handshake", "reset", "reset", "ok", "reset"])
        _, bad, last = r["plan"]["results"]
        self.assertEqual((bad["reason"], bad["failure_step"], last["status"]), ("FORBID_REACHED", 1, "PASS"))

    def test_never_applied_does_not_erase_direct_failures(self):
        cases = [case("both", "deny", "bad", purpose="probe"), case("only", "deny", purpose="probe")]
        r = self.drive(1, cases)
        self.assertEqual(r["violation"]["reason_code"], "GUARD_FALSE")
        self.assertEqual([c["reason"] for c in r["plan"]["results"]], ["GUARD_FALSE", "NEVER_APPLIED"])
        self.assertNotIn("failure_step", r["plan"]["results"][1])
        aggregate = self.drive(1, cases[1:])
        self.assertIsNone(aggregate["violation"]["episode"])
        self.assertEqual(aggregate["violation"]["reason_code"], "NEVER_APPLIED")

    def test_incomplete_and_coverage_do_not_mask_failure(self):
        partial = case("partial", "deny", purpose="witness")
        good = case("success", "ok")
        r = self.drive(1, [self.cases[0], partial, good], flags=(FLAG, "--require-action-coverage"))
        self.assertEqual([c["status"] for c in r["plan"]["results"]], [FAILED, "INCOMPLETE", "PASS"])
        self.assertEqual(r["violation"]["episode"], 0)
        self.assertEqual(self.drive(3, [partial, good])["status"], "INCOMPLETE")
        self.assertEqual(self.drive(0, [good])["status"], "CONFORMS")
        self.assertEqual(self.drive(3, [good], flags=(FLAG, "--require-action-coverage"))["status"],
                         "COVERAGE_INSUFFICIENT")
