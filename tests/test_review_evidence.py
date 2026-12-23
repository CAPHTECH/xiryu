"""`xiryu test diagnose` and `test rank` confirm what they report and refuse input that would weaken it."""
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
SPEC = REPO / "examples/api/payment_v2_design.dsl"
OBS = REPO / "examples/api/payment_diff_obs.toml"
BOX = REPO / "research/observation/outbox"
RETRY = "retry_gateway_timeout"


def command(*args):
    return shlex.join([sys.executable, "-B", *map(str, args)])


PAYMENT, SERVICE = command(PAY / "payment.py"), command(BOX / "service.py")


@requires_kernel
@requires_cadical
class ReviewEvidence(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        self.runs = 0

    def write(self, name, content):
        path = self.tmp / name
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return path

    def changing(self, name, program, *args):
        """`program` gets the next of `args` each time it starts, and the last one from then on."""
        path = self.write(name + ".py", f"""import pathlib, runpy, sys
count = pathlib.Path({str(self.tmp / name)!r})
n = int(count.read_text()) if count.exists() else 0
count.write_text(str(n + 1))
args = {[str(a) for a in args]!r}
sys.argv = [{str(program)!r}, args[min(n, len(args) - 1)]]
sys.path.insert(0, {str(program.parent)!r})
runpy.run_path(sys.argv[0], run_name="__main__")
""")
        return command(path)

    def run_tool(self, tool, code, *args):
        self.runs += 1
        out = self.tmp / f"out{self.runs}"
        proc = run_native(["test", tool, "--out", str(out), *map(str, args)])
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        if code == 2:
            self.assertFalse((out / "report.json").exists())
            return proc.stderr
        return json.loads(proc.stdout)

    def diagnose(self, code, *args, cmd=PAYMENT, obs=OBS):
        return self.run_tool("diagnose", code, "--domain", "workflow", "--req", PAY / "first_retry.txt", "--cmd", cmd,
                             *args, SPEC, obs)

    def sample(self, folder, domain, spec, obs, cmd):
        proc = run_native(["conformance", "--domain", domain, str(spec), str(obs), "--cmd", cmd, "--pbt", str(self.tmp / folder),
                           "--pbt-strategy", "coverage", "--episodes", "12", "--depth", "12", "--seed", "7"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return self.tmp / folder / "plan.json"

    def rank(self, code, variants, *args, obs="obs.toml", source=BOX / "service.py"):
        pbt = self.tmp / obs / "plan.json"
        if not pbt.exists():
            self.sample(obs, "protocol", BOX / "model.dsl", BOX / obs, SERVICE)
        named = [x for name, cmd in variants.items() for x in ("--variant", name, cmd)]
        return self.run_tool("rank", code, "--domain", "protocol", "--source", source, "--req", BOX / "required.txt",
                             "--cmd", SERVICE, "--pbt-plan", pbt, *named, *args, BOX / "model.dsl", BOX / obs)

    def test_failure_that_does_not_repeat_is_unconfirmed(self):
        # Runs of a variant: the requirements, the extended plan, then the isolated case twice.
        for runs, finding in (((2, 3, 3, 3), "MISSING_PATH"), ((2, 3, 3, 2), "UNCONFIRMED"), ((2, 3, 2, 2), "UNCONFIRMED")):
            with self.subTest(runs=runs):
                name = "v" + "".join(map(str, runs))
                report = self.diagnose(3, "--extend", RETRY, "--depth", 2, "--variant", "v",
                                       self.changing(name, PAY / "payment.py", *runs))
                self.assertEqual(report["variants"][0]["finding"], finding)
                self.assertEqual("candidate" in report["variants"][0]["attempts"][-1], finding == "MISSING_PATH")

    def test_whole_plan_must_fail_again(self):
        plan = self.sample("pbt", "workflow", SPEC, OBS, PAYMENT)
        # The failure is never in the first case, so the isolated case can pass and the whole plan is tried again.
        for runs, finding in (((2, 3, 2, 3), "FULL_PLAN_ONLY"), ((2, 3, 2, 2), "UNCONFIRMED")):
            with self.subTest(runs=runs):
                name = "p" + "".join(map(str, runs))
                report = self.diagnose(3, "--pbt-plan", plan, "--variant", "v", self.changing(name, PAY / "payment.py", *runs))
                self.assertEqual(report["variants"][0]["finding"], finding)

    def test_original_must_pass_what_the_variant_fails(self):
        # Runs of the original: the requirements, the extended plan, the isolated case, the proposed requirement.
        for runs, finding, proposed in (((2, 2, 2, 2), "ACCEPTANCE_GAP", True), ((2, 2, 1, 1), "UNCONFIRMED", False),
                                        ((2, 2, 2, 1), "ACCEPTANCE_GAP", False)):
            with self.subTest(runs=runs):
                name = "o" + "".join(map(str, runs))
                report = self.diagnose(3, "--extend", RETRY, "--depth", 2, "--variant", "one", PAYMENT + " 1",
                                       cmd=self.changing(name, PAY / "payment.py", *runs))
                self.assertEqual(report["variants"][0]["finding"], finding)
                self.assertEqual("proposal" in report["variants"][0]["attempts"][-1], proposed)

    def test_limits_of_diagnose(self):
        for args, message in ((("--extend", RETRY, "--extend", RETRY), "duplicate extension action"),
                              (("--timeout", 0), "timeout outside"), (("--timeout", 3601), "timeout outside"),
                              (("--depth", 0), "outside plan limits"), (("--depth", 1001), "outside plan limits"),
                              (("--budget", 0), "outside plan limits"), (("--budget", 10001), "outside plan limits")):
            with self.subTest(args=args):
                self.assertIn(message, self.diagnose(2, *args))

    def test_sample_must_be_strict_probes_with_property_checks(self):
        plan = json.loads(self.sample("pbt", "workflow", SPEC, OBS, PAYMENT).read_bytes())
        self.diagnose(0, "--pbt-plan", self.write("good.json", plan))
        labelled = json.loads(json.dumps(plan))
        labelled["cases"][-1]["requirement"] = "later"
        for name, doc in (("unchecked", dict(plan, check_properties=False)), ("labelled", labelled)):
            with self.subTest(name):
                self.assertIn("--pbt-plan requires strict probes", self.diagnose(2, "--pbt-plan", self.write(name, doc)))

    def test_audit_only_adds_hidden_variables(self):
        def contract(name, hidden, ignore, **changed):
            paths = {k: f"$.{k}" for k in ("state", "risk_passed", "gateway_authed", "auth_retries") if k not in hidden}
            rows = "".join(f'{k} = "{v}"\n' for k, v in {**paths, **changed}.items())
            return self.write(name + ".toml", f"schema = \"xiryu-obs/v1\"\nhidden = {json.dumps(hidden)}\n"
                                              f"ignore = {json.dumps(['$.' + k for k in ignore])}\n[map]\n{rows}")
        both, one = ["auth_retries", "risk_passed"], ["risk_passed"]
        base = contract("base", both, both)
        self.diagnose(0, "--audit-obs", contract("fits", one, one), obs=base)
        for name, hidden, ignore, changed in (
                ("nothing", both, both, {}),
                ("moved", one, one, dict(gateway_authed="$.risk_passed")),
                ("more", one, ["auth_retries", *one, "other"], {}),
                ("dropped_ignore", one, [], {}),
                ("dropped_hidden", [], one, dict(risk_passed="$.risk_passed"))):
            with self.subTest(name):
                audit = contract(name, hidden, ignore, **changed)
                if name == "dropped_hidden":  # hidden before, now neither hidden nor mapped
                    audit.write_text(audit.read_text().replace('risk_passed = "$.risk_passed"\n', ""))
                self.assertIn("must only map previously hidden", self.diagnose(2, "--audit-obs", audit, obs=base))

    def test_variant_unresolved_under_one_contract_leaves_the_comparison(self):
        # Runs of a variant: both plans, a failure under `queued` with two repeats, then one under `receipt` that does not repeat.
        steady = self.rank(3, {"v": self.changing("steady", BOX / "service.py", "normal", "normal", "both")})
        self.assertEqual((steady["excluded"], steady["comparable"], steady["additional_detected"]), ([], 1, ["v"]))
        report = self.rank(3, {"v": self.changing("changes", BOX / "service.py", "normal", "normal", *["both"] * 4, "normal")})
        outcomes = [c["variants"]["v"]["outcome"] for c in report["candidates"].values()]
        self.assertEqual(outcomes, ["detected", "unresolved"])
        self.assertEqual((report["excluded"], report["comparable"], report["additional_rate"]), (["v"], 0, None))
        self.assertEqual([r["detected"] for r in report["ranking"]], [[], []])

    def test_survivor_of_the_holdout_calls_for_review(self):
        found = {"saved": SERVICE + " unsaved"}
        self.assertEqual(self.rank(0, found, obs="reviewed.toml")["exit_code"], 0)
        report = self.rank(3, found, "--holdout", "same", SERVICE + " normal", obs="reviewed.toml")
        self.assertEqual(report["holdout"]["exit_code"], 3)

    def test_source_options_reach_the_review(self):
        plain = shutil.copy(BOX / "service.py", self.tmp / "service.txt")
        variants = {"saved": SERVICE + " unsaved"}
        self.rank(2, variants, source=plain)
        self.rank(3, variants, "--language", "python", source=plain)
        self.assertIn("nosuch", self.rank(2, variants, "--operation", "nosuch"))


if __name__ == "__main__":
    unittest.main()
