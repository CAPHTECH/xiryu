"""Evidence from application drivers must not silently become a business requirement."""
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

from native_cli import native_xiryu
from helpers import REPO, requires_cadical, requires_kernel


PAY = REPO / "examples/conformance/payment"
API = REPO / "examples/api"
SCRIPT = REPO / "scripts/dsfl_diagnose.py"
SPEC = API / "payment_v2_design.dsl"
OBS = API / "payment_diff_obs.toml"
FIRST = PAY / "first_retry.txt"
ACTION = "retry_gateway_timeout"
CMD = shlex.join([sys.executable, "-B", str(PAY / "payment.py")])


@requires_kernel
@requires_cadical
class Diagnosis(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def diagnose(self, name, rc, *args, req=FIRST, obs=OBS, cmd=CMD):
        folder = self.tmp / name
        proc = subprocess.run([native_xiryu(), "test", "diagnose", "--domain", "workflow",
                               "--req", req, "--cmd", cmd, "--out", folder, *args, SPEC, obs],
                              cwd=REPO, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, rc, proc.stdout + proc.stderr)
        if not proc.stdout:
            self.assertNotEqual(rc, 0)
            self.assertFalse((folder / "report.json").exists())
            return proc.stderr
        report = json.loads(proc.stdout)
        self.assertEqual(report, json.loads((folder / "report.json").read_bytes()))
        self.assertEqual(report["exit_code"], rc)
        self.assertNotIn(str(PAY / "payment.py"), proc.stdout)
        return report

    def pbt(self, name, obs=OBS, depth=12, episodes=12):
        path = self.tmp / name
        proc = subprocess.run([sys.executable, "-B", REPO/"xiryu-forge/delegate.py", "conformance",
                               "--domain", "workflow", SPEC, obs, "--cmd", CMD, "--pbt", path,
                               "--depth", str(depth), "--episodes", str(episodes), "--seed", "7",
                               "--pbt-strategy", "mutation", "--mutation-action", ACTION, "--reference-cmd", CMD],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return path/"plan.json"

    def test_pbt_evidence_is_replayed_and_never_counts_as_initial_detection(self):
        sample = self.pbt("generated")
        report = self.diagnose("pbt", 3, "--pbt-plan", sample, "--variant", "one", CMD+" 1",
                               "--variant", "three", CMD+" 3", "--variant", "same", CMD)
        self.assertEqual(report["detected"], 0)
        one, three, same = report["variants"]
        self.assertEqual(one["finding"], "ACCEPTANCE_GAP")
        self.assertIn("auth_retries == 1", one["attempts"][-1]["proposal"]["rule"])
        self.assertEqual(three["finding"], "MISSING_PATH")
        self.assertEqual(three["attempts"][-1]["reason"], "GUARD_FALSE")
        self.assertEqual(same["finding"], "SURVIVED")
        self.assertIn("strict probes", self.diagnose("fixed", 2, "--pbt-plan", PAY/"plan.json"))
        changed = json.loads(sample.read_bytes())
        changed["inputs"]["model"] = "changed"
        sample.write_text(json.dumps(changed))
        self.assertIn("matching model", self.diagnose("stale", 2, "--pbt-plan", sample))

    def test_pbt_replays_history_when_reset_leaks_state(self):
        sample = self.pbt("generated")
        shutil.copy(PAY/"stdio_driver.py", self.tmp)
        mutant = self.tmp/"carry.py"
        mutant.write_text((PAY/"payment.py").read_text().replace(
            "st.clear()", 'old = st.get("auth_retries", 0)\n        st.clear()').replace(
            '"auth_retries": 0', '"auth_retries": old'))
        cmd = shlex.join([sys.executable, "-B", str(mutant)])
        report = self.diagnose("history", 3, "--pbt-plan", sample, "--variant", "carry", cmd)
        item = report["variants"][0]
        self.assertEqual(item["finding"], "FULL_PLAN_ONLY")
        self.assertEqual(item["attempts"][-1]["replay"], "pbt.json")

    def test_pbt_observation_gap(self):
        hidden = self.tmp/"hidden.toml"
        hidden.write_text(OBS.read_text().replace("[map]", 'hidden = ["auth_retries"]\n'
                                                 'ignore = ["$.auth_retries"]\n[map]')
                          .replace('auth_retries = "$.auth_retries"', ""))
        sample = self.pbt("generated", obs=hidden, episodes=1, depth=6)
        shutil.copy(PAY/"stdio_driver.py", self.tmp)
        mutant = self.tmp/"missing.py"
        mutant.write_text((PAY/"payment.py").read_text().replace('+= 1', '+= int(st["auth_retries"] == 0)'))
        cmd = shlex.join([sys.executable, "-B", str(mutant)])
        report = self.diagnose("audit", 3, "--pbt-plan", sample, "--audit-obs", OBS,
                               "--variant", "missing", cmd, obs=hidden)
        item = report["variants"][0]
        self.assertEqual(item["finding"], "OBSERVATION_GAP")
        self.assertEqual(item["attempts"][-1]["stage"], "pbt_observation")

        auto = self.diagnose("auto", 3, "--pbt-plan", sample, "--suggest-obs",
                             "--variant", "missing", cmd, obs=hidden)
        attempt = auto["variants"][0]["attempts"][-1]
        self.assertEqual(attempt["stage"], "pbt_observation")
        self.assertEqual(attempt["proposal"]["mapping"], {"auth_retries": "$.auth_retries"})
        self.assertEqual(auto["detected"], 0)

    def test_return_and_outbox_are_isolated_and_reviewed(self):
        example = REPO/"research/observation/outbox"
        driver = shlex.join([sys.executable, "-B", str(example/"service.py")])

        def run(name, obs, expected, *options):
            proc = subprocess.run([sys.executable, "-B", SCRIPT, "--domain", "protocol",
                                   "--req", example/"required.txt", "--cmd", driver,
                                   "--variant", "message", driver+" missing_message",
                                   "--variant", "receipt", driver+" missing_receipt",
                                   "--variant", "same", driver, "--out", self.tmp/name,
                                   example/"model.dsl", example/obs, *options],
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
            return json.loads(proc.stdout)

        report = run("suggest", "obs.toml", 3, "--suggest-obs")
        self.assertEqual(report["detected"], 0)
        message, receipt, same = report["variants"]
        self.assertEqual(same["finding"], "SURVIVED")
        for variant, key in [(message, "queued"), (receipt, "receipt")]:
            self.assertEqual(variant["finding"], "OBSERVATION_GAP")
            attempt = variant["attempts"][-1]
            self.assertEqual(attempt["proposal"]["mapping"], {key: "$." + key})
            self.assertEqual(attempt["actions"], ["submit"])
            projection = self.tmp/"suggest"/attempt["proposal"]["observation"]
            self.assertTrue(projection.is_file())
            self.assertEqual(report["observation_candidates"][projection.name], [key])
        self.assertEqual(receipt["attempts"][1]["finding"], "SURVIVED")
        reviewed = run("reviewed", "reviewed.toml", 3)
        self.assertEqual(reviewed["detected"], 2)
        self.assertEqual([v["finding"] for v in reviewed["variants"]],
                         ["DETECTED", "DETECTED", "SURVIVED"])

    def test_no_observation_guesses_without_matching_ignore(self):
        self.assertIn("matching ignored", self.diagnose("none", 2, "--suggest-obs"))
        self.assertIn("not allowed", self.diagnose("conflict", 2, "--suggest-obs", "--audit-obs", OBS))

    def test_review_then_recheck(self):
        original = FIRST.read_bytes()
        variants = ["--variant", "one", CMD+" 1", "--variant", "three", CMD+" 3"]
        report = self.diagnose("discover", 3, *variants, "--extend", ACTION, "--depth", "2")
        self.assertEqual(report["detected"], 0)
        one, three = report["variants"]
        self.assertEqual(one["finding"], "ACCEPTANCE_GAP")
        self.assertEqual(three["finding"], "MISSING_PATH")
        self.assertEqual(three["attempts"][-1]["candidate"]["violation"]["reason"], "GUARD_FALSE")
        proposal = one["attempts"][-1]["proposal"]
        self.assertIn("auth_retries == 1", proposal["rule"])
        self.assertEqual(proposal["violation"]["step"], 4)
        req = self.tmp/"discover"/proposal["requirements"]
        self.assertEqual(FIRST.read_bytes(), original)
        reviewed = self.diagnose("reviewed", 0, *variants, "--boundaries", ACTION, req=req)
        self.assertEqual(reviewed["detected"], 2)
        a, b = reviewed["variants"]
        self.assertEqual(a["attempts"][0]["requirement"], "review_enable_1")
        self.assertEqual(b["attempts"][0]["step"], 5)

    def test_witness_refusal_is_incomplete_until_strengthened(self):
        prior = self.tmp/"reviewed.txt"
        prior.write_text(FIRST.read_text().replace("first_retry", "review_enable_1"))
        report = self.diagnose("refused", 3, "--variant", "zero", CMD+" 0", req=prior)
        attempt = report["variants"][0]["attempts"][0]
        self.assertEqual(report["detected"], 0)
        self.assertEqual(attempt["status"], "INCOMPLETE")
        self.assertEqual(attempt["finding"], "ACCEPTANCE_GAP")
        self.assertEqual(attempt["proposal"]["violation"]["reason"], "ENABLED_REJECTED")
        self.assertEqual(attempt["proposal"]["violation"]["requirement"], "review_enable_2")

    def test_no_variant_and_output_is_new(self):
        report = self.diagnose("once", 0)
        self.assertEqual(report["checks"]["requirements"]["status"], "CONFORMS")
        saved = self.tmp/"once"/"report.json"
        again = subprocess.run([sys.executable, "-B", SCRIPT, "--domain", "workflow",
                                "--req", FIRST, "--cmd", CMD, "--out", saved.parent, SPEC, OBS],
                               capture_output=True, timeout=30)
        self.assertEqual(again.returncode, 2)
        self.assertEqual(json.loads(saved.read_bytes()), report)

    def test_observation(self):
        shallow = self.tmp/"hidden.toml"
        shallow.write_text(OBS.read_text().replace("[map]", 'hidden = ["auth_retries"]\n'
                                                'ignore = ["$.auth_retries"]\n[map]')
                           .replace('auth_retries = "$.auth_retries"', ""))
        shutil.copy(PAY/"stdio_driver.py", self.tmp)
        mutant = self.tmp/"miss.py"
        mutant.write_text((PAY/"payment.py").read_text().replace("+= 1", "+= 0"))
        variant = shlex.join([sys.executable, "-B", str(mutant)])
        report = self.diagnose("observe", 3, "--audit-obs", OBS, "--variant", "miss", variant, obs=shallow)
        self.assertEqual(report["additional_observations"], ["auth_retries"])
        variant = report["variants"][0]
        self.assertEqual(variant["finding"], "OBSERVATION_GAP")
        self.assertEqual(variant["attempts"][-1]["reason"], "EFFECT_MISMATCH")
        self.assertIn("previously hidden", self.diagnose("weaker", 2, "--audit-obs", shallow))

    def test_original_guard_conflict_stops_before_variants(self):
        report = self.diagnose("guard", 1, "--extend", ACTION, "--depth", "2",
                               "--variant", "never", "no-such-driver", cmd=CMD+" 3")
        self.assertEqual(report["variants"], [])
        check = report["checks"]["explore"]
        self.assertEqual(check["reason"], "GUARD_FALSE")
        self.assertEqual(check["proposed_requirement"].count(ACTION), 3)

    def test_survival_limit_and_errors(self):
        report = self.diagnose("same", 3, "--variant", "same", CMD, "--extend", ACTION, "--budget", "1")
        self.assertTrue(report["exploration"]["truncated"])
        self.assertEqual(report["variants"][0]["finding"], "SURVIVED")
        self.assertIn("conformance failed", self.diagnose("bad", 2, "--variant", "broken", "no-such-driver"))
        bad = self.tmp/"bad.txt"
        bad.write_text("capability bad: submit_payment -> submit_payment\n")
        self.assertIn("UNSATISFIED", self.diagnose("bad-model", 1, req=bad, cmd="no-such-driver"))

    def test_unstable_or_reported_error_is_not_a_detection(self):
        shutil.copy(PAY/"stdio_driver.py", self.tmp)
        shutil.copy(PAY/"payment.py", self.tmp)
        driver = self.tmp/"unstable.py"
        driver.write_text("""from pathlib import Path
from payment import payment
from stdio_driver import serve
marker = Path(__file__).with_suffix('.ran')
limit = 2 if marker.exists() else 1
marker.touch()
serve(*payment(limit))
""")
        error = self.tmp/"error.py"
        error.write_text("""from payment import payment
from stdio_driver import serve
reset, _, snapshot = payment()
serve(reset, lambda act: ("error", "not a test failure"), snapshot)
""")
        report = self.diagnose("unstable", 3, "--variant", "unstable", shlex.join([sys.executable, "-B", str(driver)]),
                               "--variant", "error", shlex.join([sys.executable, "-B", str(error)]),
                               req=API/"payment_v2_capabilities.txt")
        self.assertEqual(report["detected"], 0)
        self.assertEqual([v["finding"] for v in report["variants"]], ["UNCONFIRMED", "UNRESOLVED"])
        self.assertFalse(list((self.tmp/"unstable").glob("candidate-*.json")))
