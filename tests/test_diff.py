"""Native declarative execution diff, declared allowances, DRAT certification, and trace replay."""
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, KERNEL_BIN, requires_cadical, requires_kernel, run_xiryu  # noqa: E402

API = EXAMPLES / "api"
PAYMENT = API / "payment_v2_design.dsl"
PAYMENT_ALLOW = API / "payment_diff_allow.toml"
MODEL = """mode bmc
steps 3
var x
init not x
action go: not x => next.x
action alt: false => next.x
forbid false
"""


def _write_fake_kernel(directory: Path, name: str, py_body: str) -> Path:
    """Create a cross-platform executable fake xiryu-kernel speaking protocol 2."""
    script = directory / f"{name}.py"
    script.write_text(
        "import os, subprocess, sys\n"
        "if len(sys.argv) == 2 and sys.argv[1] == '--protocol':\n"
        "    print('xiryu-kernel protocol 2')\n"
        "    sys.exit(0)\n"
        + py_body,
        encoding="utf-8",
    )
    if os.name == "nt":
        wrapper = directory / f"{name}.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        return wrapper
    wrapper = directory / f"{name}.sh"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return wrapper


@requires_cadical
@requires_kernel
class DiffTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, name, text):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def compare(self, old, new, status, *opts, domain="protocol", env=None):
        left = self.write("old.dsl", old)
        right = self.write("new.dsl", new)
        proc = run_xiryu("diff", "--domain", domain, "--json", *opts, left, right, env=env)
        code = {"MATCH": 0, "ALLOWED": 0, "INCOMPLETE": 3, "ERROR": 2, "REJECTED": 4}.get(status, 1)
        self.assertEqual(proc.returncode, code, proc.stderr + proc.stdout)
        if code == 2:
            self.assertEqual(proc.stdout, "")
            self.assertIn("ERROR", proc.stderr)
            return proc.stderr
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["schema"], "xiryu-diff/v1")
        self.assertEqual(doc["status"], status)
        if code != 4:
            self.assertIn("finite", doc["scope"])
            self.assertIn("both sides", doc["evidence"])
        if "--allow" not in opts and not any(o.startswith("--allow=") for o in opts) and code != 4:
            self.assertIn("no diff certificate", doc["evidence"])
        if code == 1:
            self.assertEqual(doc["step"], len(doc["old_trace"] or doc["new_trace"]) - 1)
        else:
            self.assertIsNone(doc["step"])
            self.assertIsNone(doc["old_trace"])
            self.assertIsNone(doc["new_trace"])
        return doc

    def test_replay_aliases_must_be_unambiguous(self):
        for kind, model, alias in [
            ("action", MODEL.replace("alt:", "act_go:"), "act_go"),
            ("variable", MODEL.replace("init not x", "var var_x\ninit not var_x\ninit not x"), "var_x"),
            ("enum value", MODEL.replace("init not x", "enum color = red | ev_red\ninit color == red\ninit not x"), "ev_red"),
        ]:
            with self.subTest(kind=kind):
                error = self.compare(model, model, "ERROR")
                self.assertIn(f"ambiguous {kind}", error)
                self.assertIn(alias, error)

    def test_zero_bmc_horizon_does_not_bound_diff(self):
        old = MODEL.replace("steps 3", "steps 0")
        new = old.replace("go: not x", "go: false")
        self.compare(old, new, "INCOMPLETE", "--depth", "0")
        self.assertEqual(self.compare(old, new, "REMOVED")["step"], 1)

    def test_payment_both_directions_and_limits(self):
        old = PAYMENT.read_text(encoding="utf-8")
        new = old.replace("auth_retries < 2", "auth_retries < 1")
        def diff(a, b, status, *flags):
            return self.compare(a, b, status, *flags, domain="workflow")
        self.assertIn("3 steps", diff(old, new, "INCOMPLETE", "--depth", "3")["detail"])
        diff(old, new, "INCOMPLETE", "--max-states=1")
        doc = diff(old, new, "REMOVED", "--depth=4")
        self.assertEqual(doc["changes"], [])
        self.assertIsNone(doc["new_trace"])
        self.assertEqual([s.get("action") for s in doc["old_trace"]],
                         [None, "submit_payment", "dispatch_async_checks", "retry_gateway_timeout",
                          "retry_gateway_timeout"])
        self.assertEqual(doc["old_trace"][-1]["state"]["auth_retries"], 2)
        reverse = diff(new, old, "ADDED")
        self.assertEqual(reverse["new_trace"], doc["old_trace"])
        self.assertIsNone(reverse["old_trace"])
        self.assertIn("complete exploration", diff(old, old, "MATCH")["detail"])
        diff(old, old.replace("forbid auth_retries > 2", ""), "MATCH")
        human = run_xiryu("diff", "--domain", "workflow", str(PAYMENT), self.write("guard.dsl", new))
        self.assertEqual(human.returncode, 1)
        self.assertIn("REMOVED", human.stdout)
        self.assertIn("old step 4", human.stdout)
        self.assertIn("retry_gateway_timeout", human.stdout)
        audit = run_xiryu("meta", "--domain", "workflow", "--check-properties", str(self.root / "guard.dsl"))
        self.assertEqual(audit.returncode, 0, audit.stderr)
        self.assertIn("vacuity risk): 'F1", audit.stdout)

    def test_simultaneous_change_survives_meta_and_refine_but_not_trace_replay(self):
        old = PAYMENT.read_text(encoding="utf-8")
        new = old.replace("auth_retries < 2", "auth_retries < 1").replace("auth_retries > 2", "auth_retries > 1")
        doc = self.compare(old, new, "REMOVED", domain="workflow")
        self.assertEqual(doc["changes"], ["requirements"])
        trace = self.write("steps.jsonl", "".join(json.dumps(s) + "\n" for s in doc["old_trace"]))
        for side, code, expected in [("old", 0, "CONFORMS"), ("new", 1, "GUARD_FALSE) at step 4")]:
            spec = str(self.root / (side + ".dsl"))
            audit = run_xiryu("meta", "--domain", "workflow", "--check-properties", "--strict",
                              "--depth", "10", "--verify-mutants-tv", spec)
            self.assertEqual(audit.returncode, 0, audit.stdout + audit.stderr)
            self.assertIn("total=4 caught=4", audit.stdout)
            self.assertEqual(audit.stdout.count("PASS (property non-trivial)"), 4)
            refined = run_xiryu("refine", "--design-domain", "workflow", "--req-domain", "state_machine",
                                spec, str(API / "payment_v1_req.dsl"), str(API / "payment_v1_v2_map.txt"))
            self.assertEqual(refined.returncode, 0, refined.stderr)
            self.assertIn("REFINES", refined.stdout)
            replay = run_xiryu("trace", "refine", "--domain", "workflow", "--jsonl", spec,
                               str(API / "payment_diff_obs.toml"), trace)
            self.assertEqual(replay.returncode, code, replay.stderr)
            self.assertIn(expected, replay.stdout)

    def test_names_successors_and_unreachable_local_changes(self):
        swapped = MODEL.replace("go: not x", "go: false").replace("alt: false", "alt: not x")
        doc = self.compare(MODEL, swapped, "ADDED")
        self.assertEqual(doc["new_trace"][1]["action"], "alt")
        changed = self.compare(MODEL, MODEL.replace("=> next.x", "=> not next.x"), "CHANGED")
        self.assertTrue(changed["old_trace"][1]["state"]["x"])
        self.assertFalse(changed["new_trace"][1]["state"]["x"])
        frozen = MODEL.replace("go: not x", "go: x")
        self.compare(frozen, frozen.replace("go: x", "go: false"), "MATCH")

    def test_initial_sets_and_unsupported_models(self):
        many = MODEL.replace("init not x", "init true")
        self.compare(many, many, "MATCH")
        self.compare(many, many, "INCOMPLETE", "--max-states", "1")
        doc = self.compare(many, MODEL, "REMOVED", "--depth", "0")
        self.assertEqual(doc["old_trace"], [{"state": {"x": True}}])
        self.assertIn("empty", self.compare(MODEL, MODEL.replace("init not x", "init false"), "ERROR"))
        self.assertIn("schema", self.compare(MODEL, MODEL.replace("alt:", "different:"), "ERROR"))
        self.assertIn("schema", self.compare(MODEL, MODEL.replace("var x", "var x\nvar y"), "ERROR"))
        nd = MODEL.replace("=> next.x", "=> (next.x or not next.x)")
        self.assertIn("nondeterministic", self.compare(nd, nd, "ERROR"))
        self.compare(MODEL, MODEL, "ERROR", "--max-states", "0")
        self.compare(MODEL, MODEL, "ERROR", "--depth", "-1")
        self.compare(MODEL, MODEL, "ERROR", domain="approval_flow")

    def test_declaration_changes_are_orthogonal(self):
        doc = self.compare(MODEL + "forbid x\n", MODEL, "MATCH")
        self.assertEqual(doc["changes"], ["requirements"])
        restricted = self.compare(MODEL, MODEL + "assume not x\n", "REMOVED")
        self.assertEqual(restricted["changes"], ["assumptions"])
        ltl = MODEL.replace("mode bmc", "mode ltl").replace("forbid false", "eventually x")
        doc = self.compare(ltl, ltl + "weak_fair go\n", "MATCH")
        self.assertEqual(doc["changes"], ["fairness"])
        doc = self.compare(MODEL, ltl.replace("steps 3", "steps 4"), "MATCH")
        self.assertEqual(doc["changes"], ["requirements", "mode", "horizon"])

    # --- Issue #161: declared allowances, scope, DRAT certification ---

    def test_allow_payment_only_allowed_change_is_drat_certified(self):
        old = PAYMENT.read_text(encoding="utf-8")
        both = old.replace("auth_retries < 2", "auth_retries < 1").replace("auth_retries > 2", "auth_retries > 1")
        # Without allowance, still catches REMOVED (AC 5 / AC 6).
        self.compare(old, both, "REMOVED", domain="workflow")

        # With declared allowance for dropping the 2nd retry: ALLOWED + DRAT-certified inductive closure.
        doc = self.compare(old, both, "ALLOWED", "--allow", str(PAYMENT_ALLOW), domain="workflow")
        self.assertTrue(doc["bounds"]["complete"])
        self.assertIsNone(doc["bounds"]["cutoff"])
        self.assertGreater(doc["bounds"]["explored_states"], 0)
        self.assertEqual(doc["kernel_proof"]["status"], "ACCEPTED")
        self.assertEqual(doc["kernel_proof"]["kind"], "inductive_closure")
        self.assertEqual(doc["kernel_proof"]["obligations"], 4)
        self.assertIn("xiryu-kernel accepted", doc["evidence"])
        self.assertIn("continuations after an allowed divergence are unchecked", doc["scope"])
        self.assertEqual(doc["unused_allowances"], [])
        self.assertEqual(len(doc["allowances"]), 1)
        self.assertEqual(doc["allowances"][0]["direction"], "removed")
        self.assertEqual(doc["allowances"][0]["pre_version"], "common")
        self.assertEqual(doc["allowances"][0]["post_version"], "old")
        self.assertEqual(doc["allowances"][0]["matched"], 4)
        self.assertEqual(doc["changes"], ["requirements"])

        # Human output reports bounds, assumptions, kernel proof, allowances, and unapproved changes.
        human = run_xiryu("diff", "--domain", "workflow", "--allow", str(PAYMENT_ALLOW),
                          str(PAYMENT), self.write("both.dsl", both))
        self.assertEqual(human.returncode, 0, human.stderr + human.stdout)
        self.assertIn("[xiryu] Result: ALLOWED", human.stdout)
        self.assertIn("[xiryu] Kernel proof: ACCEPTED (inductive_closure, 4 obligation(s))", human.stdout)
        self.assertIn("[xiryu] Bounds: complete closure", human.stdout)
        self.assertIn("[xiryu] Assumptions: old=0 new=0 (unchanged)", human.stdout)
        self.assertIn("post@old", human.stdout)
        self.assertIn("not approved by --allow: [\"requirements\"]", human.stdout)

        # Reverse direction using alias `new-only` evaluates post on `new`.
        add_allow = self.write(
            "add_retry.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\n'
            'id = "restore-second-retry"\n'
            'direction = "new-only"\n'
            'action = "retry_gateway_timeout"\n'
            'pre = "state == gateway_retry and auth_retries == 1"\n'
            'post = "state == gateway_retry and auth_retries == 2"\n',
        )
        rev = self.compare(both, old, "ALLOWED", "--allow", add_allow, domain="workflow")
        self.assertEqual(rev["kernel_proof"]["status"], "ACCEPTED")
        self.assertEqual(rev["allowances"][0]["direction"], "added")
        self.assertEqual(rev["allowances"][0]["post_version"], "new")
        self.assertEqual(rev["allowances"][0]["matched"], 4)

    def test_allow_continues_searching_and_catches_unrelated_and_first_retry_loss(self):
        old = PAYMENT.read_text(encoding="utf-8")
        # Mix allowed 2nd-retry removal (step 4) with a later unrelated change (removing settle_capture at step 7):
        # search must match the allowed divergence at step 4 and keep searching to catch step 7.
        later_mixed = (
            old.replace("auth_retries < 2", "auth_retries < 1")
            .replace("transition settle_capture: settlement_queued -> settled by gateway_webhook",
                     "transition settle_capture: settlement_queued -> settled by gateway_webhook when false")
        )
        later = self.compare(old, later_mixed, "REMOVED", "--allow", str(PAYMENT_ALLOW), domain="workflow")
        self.assertGreater(later["allowances"][0]["matched"], 0)
        self.assertIn("allowed divergence(s) matched on other paths", later["detail"])
        self.assertEqual(later["old_trace"][-1]["action"], "settle_capture")
        self.assertEqual(later["step"], 7)

        # Mix allowed 2nd-retry removal with weakened approval guard (`and gateway_authed` dropped).
        mixed = (
            old.replace("auth_retries < 2", "auth_retries < 1")
            .replace("when risk_passed and gateway_authed", "when risk_passed")
        )
        doc = self.compare(old, mixed, "ADDED", "--allow", str(PAYMENT_ALLOW), domain="workflow")
        self.assertEqual(doc["new_trace"][-1]["action"], "complete_authorization")
        self.assertFalse(doc["new_trace"][-1]["state"]["gateway_authed"])
        self.assertTrue(doc["new_trace"][-1]["state"]["risk_passed"])

        # Removing the 1st retry too (`auth_retries < 0`): not exempted by 2nd-retry allowance.
        no_retries = old.replace("auth_retries < 2", "auth_retries < 0")
        lost_first = self.compare(old, no_retries, "REMOVED", "--allow", str(PAYMENT_ALLOW), domain="workflow")
        self.assertEqual(lost_first["step"], 3)
        self.assertEqual(lost_first["old_trace"][-1]["action"], "retry_gateway_timeout")
        self.assertEqual(lost_first["old_trace"][-1]["state"]["auth_retries"], 1)

        # Wrong post-state condition on `old` does NOT match.
        both = old.replace("auth_retries < 2", "auth_retries < 1")
        bad_post = self.write(
            "bad_post.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\n'
            'id = "wrong-post"\n'
            'direction = "removed"\n'
            'action = "retry_gateway_timeout"\n'
            'pre = "state == gateway_retry and auth_retries == 1"\n'
            'post = "state == gateway_retry and auth_retries == 1"\n',
        )
        self.compare(old, both, "REMOVED", "--allow", bad_post, domain="workflow")

        # Allowance on a different action does NOT exempt retry_gateway_timeout.
        other_action = self.write(
            "other_action.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\n'
            'id = "wrong-action"\n'
            'direction = "removed"\n'
            'action = "pass_fraud_check"\n'
            'pre = "true"\n'
            'post = "true"\n',
        )
        self.compare(old, both, "REMOVED", "--allow", other_action, domain="workflow")

    def test_allow_wrong_direction_and_changed_not_exempted(self):
        old = PAYMENT.read_text(encoding="utf-8")
        new = old.replace("auth_retries < 2", "auth_retries < 1")
        wrong_dir = self.write(
            "wrong_dir.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\n'
            'id = "wrong-dir"\n'
            'direction = "added"\n'
            'action = "retry_gateway_timeout"\n'
            'pre = "state == gateway_retry and auth_retries == 1"\n'
            'post = "state == gateway_retry and auth_retries == 2"\n',
        )
        doc = self.compare(old, new, "REMOVED", "--allow", wrong_dir, domain="workflow")
        self.assertEqual(doc["unused_allowances"], ["wrong-dir"])
        # Opposite: ADDED difference with `old-only` allowance is still caught.
        old_only = self.write(
            "old_only.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\n'
            'id = "only-removed"\n'
            'direction = "old-only"\n'
            'action = "retry_gateway_timeout"\n'
            'pre = "state == gateway_retry and auth_retries == 1"\n'
            'post = "state == gateway_retry and auth_retries == 2"\n',
        )
        self.compare(new, old, "ADDED", "--allow", old_only, domain="workflow")

        # CHANGED step is never exempted even if both `removed` and `added` rules match each side.
        m_old = "mode bmc\nsteps 2\nint x 0..2\ninit x == 0\naction go: x == 0 => next.x == 1\nforbid false\n"
        m_new = "mode bmc\nsteps 2\nint x 0..2\ninit x == 0\naction go: x == 0 => next.x == 2\nforbid false\n"
        both_dirs = self.write(
            "both_dirs.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\n'
            'id = "rem-go"\n'
            'direction = "removed"\n'
            'action = "go"\n'
            'pre = "x == 0"\n'
            'post = "x == 1"\n'
            '[[allow]]\n'
            'id = "add-go"\n'
            'direction = "added"\n'
            'action = "go"\n'
            'pre = "x == 0"\n'
            'post = "x == 2"\n',
        )
        chg = self.compare(m_old, m_new, "CHANGED", "--allow", both_dirs)
        self.assertEqual(chg["old_trace"][1]["state"]["x"], 1)
        self.assertEqual(chg["new_trace"][1]["state"]["x"], 2)

    def test_allow_post_divergence_only_difference_states_unchecked_scope(self):
        # Difference in step2 occurs ONLY from x == 1, which is unreachable along any common prefix
        # once step1 is removed (Case A) or added (Case B).
        base = (
            "mode bmc\nsteps 3\nint x 0..2\nvar flag\n"
            "init x == 0 and not flag\n"
            "action step1: x == 0 => next.x == 1\n"
            "action alt: false => next.x == 1\n"
            "action step2: x == 1 => next.x == 2\n"
            "forbid false\n"
        )
        rem_new = (
            base.replace("action step1: x == 0 => next.x == 1",
                         "action step1: false => next.x == 1")
            .replace("action step2: x == 1 => next.x == 2",
                     "action step2: x == 1 => next.x == 2 and next.flag")
        )
        allow_rem = self.write(
            "allow_step1_rem.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\n'
            'id = "drop-step1"\n'
            'direction = "removed"\n'
            'action = "step1"\n'
            'pre = "x == 0 and not flag"\n'
            'post = "x == 1 and not flag"\n',
        )
        doc_rem = self.compare(base, rem_new, "ALLOWED", "--allow", allow_rem)
        self.assertIn("continuations after an allowed divergence are unchecked", doc_rem["scope"])
        self.assertEqual(doc_rem["kernel_proof"]["status"], "ACCEPTED")

        # Mirror (added): step1 added in new, and step2 differs at x == 1 (only reachable after step1).
        add_old = base.replace("action step1: x == 0 => next.x == 1",
                               "action step1: false => next.x == 1")
        add_new = base.replace("action step2: x == 1 => next.x == 2",
                               "action step2: x == 1 => next.x == 2 and next.flag")
        allow_add = self.write(
            "allow_step1_add.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\n'
            'id = "add-step1"\n'
            'direction = "added"\n'
            'action = "step1"\n'
            'pre = "x == 0 and not flag"\n'
            'post = "x == 1 and not flag"\n',
        )
        doc_add = self.compare(add_old, add_new, "ALLOWED", "--allow", allow_add)
        self.assertIn("continuations after an allowed divergence are unchecked", doc_add["scope"])
        self.assertEqual(doc_add["kernel_proof"]["status"], "ACCEPTED")

        # Control: if `alt` ALSO reaches x == 1 via a common prefix, step2's difference IS caught!
        with_common_alt_old = base.replace("action alt: false => next.x == 1",
                                           "action alt: x == 0 => next.x == 1")
        with_common_alt_new = rem_new.replace("action alt: false => next.x == 1",
                                              "action alt: x == 0 => next.x == 1")
        caught = self.compare(with_common_alt_old, with_common_alt_new, "CHANGED", "--allow", allow_rem)
        self.assertEqual([s.get("action") for s in caught["old_trace"]], [None, "alt", "step2"])
        self.assertFalse(caught["old_trace"][-1]["state"]["flag"])
        self.assertTrue(caught["new_trace"][-1]["state"]["flag"])

    def test_allow_distinguishes_unused_cutoff_and_proof_rejection(self):
        old = PAYMENT.read_text(encoding="utf-8")
        both = old.replace("auth_retries < 2", "auth_retries < 1").replace("auth_retries > 2", "auth_retries > 1")

        # 1. Unused allowance (identical models -> MATCH, unused_allowances non-empty).
        unused_doc = self.compare(old, old, "MATCH", "--allow", str(PAYMENT_ALLOW), domain="workflow")
        self.assertEqual(unused_doc["unused_allowances"], ["drop-second-retry"])
        self.assertEqual(unused_doc["allowances"][0]["matched"], 0)
        self.assertEqual(unused_doc["kernel_proof"]["status"], "ACCEPTED")
        human_unused = run_xiryu("diff", "--domain", "workflow", "--allow", str(PAYMENT_ALLOW),
                                 str(PAYMENT), str(PAYMENT))
        self.assertEqual(human_unused.returncode, 0, human_unused.stderr)
        self.assertIn("Unused allowances (never matched): [\"drop-second-retry\"]", human_unused.stdout)

        # 2. Partial unused allowance alongside a matched one (repeatable --allow).
        extra = self.write(
            "extra.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\n'
            'id = "never-matched"\n'
            'direction = "added"\n'
            'action = "submit_payment"\n'
            'pre = "state == settled"\n'
            'post = "state == settled"\n',
        )
        partial = self.compare(old, both, "ALLOWED", "--allow", str(PAYMENT_ALLOW), "--allow", extra, domain="workflow")
        self.assertEqual(partial["unused_allowances"], ["never-matched"])

        # 3. Depth cutoff (--depth 3): INCOMPLETE (exit 3), bounded_bmc kernel proof ACCEPTED for 0..=3.
        cutoff = self.compare(old, both, "INCOMPLETE", "--allow", str(PAYMENT_ALLOW), "--depth", "3", domain="workflow")
        self.assertFalse(cutoff["bounds"]["complete"])
        self.assertEqual(cutoff["bounds"]["cutoff"], "depth_limit")
        self.assertEqual(cutoff["bounds"]["checked_steps"], 3)
        self.assertEqual(cutoff["kernel_proof"]["status"], "ACCEPTED")
        self.assertEqual(cutoff["kernel_proof"]["kind"], "bounded_bmc")
        self.assertEqual(cutoff["kernel_proof"]["checked_steps"], 3)
        self.assertEqual(cutoff["kernel_proof"]["obligations"], 4)
        self.assertEqual(cutoff["unused_allowances"], ["drop-second-retry"])

        # 4. State budget cutoff (--max-states 2): INCOMPLETE (exit 3), kernel_proof NOT_RUN.
        budget = self.compare(old, both, "INCOMPLETE", "--allow", str(PAYMENT_ALLOW), "--max-states", "2", domain="workflow")
        self.assertEqual(budget["bounds"]["cutoff"], "state_budget")
        self.assertEqual(budget["kernel_proof"]["status"], "NOT_RUN")

        # 5a. Global proof rejection by xiryu-kernel -> REJECTED (exit 4).
        reject_all = _write_fake_kernel(
            self.root,
            "reject_all",
            "sys.stderr.write('REJECTED: fake kernel\\n')\nsys.exit(1)\n",
        )
        env_all = {**os.environ, "XIRYU_KERNEL": str(reject_all)}
        rej_tv = self.compare(old, both, "REJECTED", "--allow", str(PAYMENT_ALLOW), domain="workflow", env=env_all)
        self.assertEqual(rej_tv["kernel_proof"]["status"], "REJECTED")
        self.assertEqual(rej_tv["kernel_proof"]["kind"], "translation_validation")

        # 5b. Selective proof rejection: accept 1-step TV proofs, reject the out-of-scope DRAT proof!
        # For MODEL (1 var, 2 actions), 1-step TV has 5 obligations per side = 10 calls total;
        # the 11th call is `InitDiff` / `ClosureInit` / `ClosureStep` / `OutOfScopeDiff`.
        small_old = MODEL
        small_new = MODEL.replace("go: not x", "go: false")
        small_allow = self.write(
            "small_allow.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\n'
            'id = "drop-go"\n'
            'direction = "removed"\n'
            'action = "go"\n'
            'pre = "not x"\n'
            'post = "x"\n',
        )
        counter_file = self.root / "kernel_calls.txt"
        counter_helper = (
            f"import time\n"
            f"p = {str(counter_file)!r}\n"
            "lock = p + '.lock'\n"
            "while True:\n"
            "    try:\n"
            "        os.mkdir(lock)\n"
            "        break\n"
            "    except FileExistsError:\n"
            "        time.sleep(0.001)\n"
            "try:\n"
            "    n = int(open(p).read()) if os.path.exists(p) else 0\n"
            "    n += 1\n"
            "    open(p, 'w').write(str(n))\n"
            "finally:\n"
            "    os.rmdir(lock)\n"
        )
        selective = _write_fake_kernel(
            self.root,
            "reject_cert",
            counter_helper
            + "if n >= 12:\n"
            "    sys.stderr.write('REJECTED: selective cert rejection\\n')\n"
            "    sys.exit(1)\n"
            f"res = subprocess.run([{str(KERNEL_BIN)!r}] + sys.argv[1:])\n"
            "sys.exit(res.returncode)\n",
        )
        env_sel = {**os.environ, "XIRYU_KERNEL": str(selective)}
        rej_cert = self.compare(small_old, small_new, "REJECTED", "--allow", small_allow, env=env_sel)
        self.assertEqual(rej_cert["kernel_proof"]["status"], "REJECTED")
        self.assertEqual(rej_cert["kernel_proof"]["kind"], "inductive_closure")
        self.assertIn("selective cert rejection", rej_cert["detail"])

        # 5c. Selective proof rejection under --depth 0 (depth cutoff) -> REJECTED (exit 4), kind bounded_bmc.
        # For --depth 0, InitDiff is the 11th kernel call (right after 10 TV calls).
        counter_file.unlink()
        selective_bmc = _write_fake_kernel(
            self.root,
            "reject_bmc",
            counter_helper
            + "if n >= 11:\n"
            "    sys.stderr.write('REJECTED: selective bmc rejection\\n')\n"
            "    sys.exit(1)\n"
            f"res = subprocess.run([{str(KERNEL_BIN)!r}] + sys.argv[1:])\n"
            "sys.exit(res.returncode)\n",
        )
        env_sel_bmc = {**os.environ, "XIRYU_KERNEL": str(selective_bmc)}
        rej_bmc = self.compare(small_old, small_new, "REJECTED", "--allow", small_allow, "--depth", "0", env=env_sel_bmc)
        self.assertEqual(rej_bmc["kernel_proof"]["status"], "REJECTED")
        self.assertEqual(rej_bmc["kernel_proof"]["kind"], "bounded_bmc")

    def test_allow_removed_requirements_and_changed_assumptions_not_silently_approved(self):
        old = PAYMENT.read_text(encoding="utf-8")
        removed_req = old.replace("auth_retries < 2", "auth_retries < 1").replace("forbid auth_retries > 2", "")
        doc = self.compare(old, removed_req, "ALLOWED", "--allow", str(PAYMENT_ALLOW), domain="workflow")
        self.assertEqual(doc["changes"], ["requirements"])
        self.assertIn("Property and fairness equivalence unchecked", doc["scope"])
        human = run_xiryu("diff", "--domain", "workflow", "--allow", str(PAYMENT_ALLOW),
                          str(PAYMENT), self.write("removed_req.dsl", removed_req))
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn("not approved by --allow: [\"requirements\"]", human.stdout)

        # Non-restricting assumption change is explicitly reported in `changes` and `assumptions`.
        extra_assume = old.replace("auth_retries < 2", "auth_retries < 1") + "\nassume auth_retries <= 3\n"
        doc_a = self.compare(old, extra_assume, "ALLOWED", "--allow", str(PAYMENT_ALLOW), domain="workflow")
        self.assertEqual(doc_a["changes"], ["assumptions"])
        self.assertTrue(doc_a["assumptions"]["changed"])
        self.assertEqual(doc_a["assumptions"]["old_count"], 0)
        self.assertEqual(doc_a["assumptions"]["new_count"], 1)
        self.assertIn("auth_retries <= 3", doc_a["assumptions"]["new"][0])
        human_a = run_xiryu("diff", "--domain", "workflow", "--allow", str(PAYMENT_ALLOW),
                            str(PAYMENT), self.write("extra_assume.dsl", extra_assume))
        self.assertEqual(human_a.returncode, 0, human_a.stderr)
        self.assertIn("Assumptions: old=0 new=1 (changed)", human_a.stdout)
        self.assertIn("not approved by --allow: [\"assumptions\"]", human_a.stdout)

        # Assumption that restricts an unallowed transition is caught as REMOVED (exit 1).
        blocking_assume = old.replace("auth_retries < 2", "auth_retries < 1") + "\nassume not risk_passed\n"
        blocked = self.compare(old, blocking_assume, "REMOVED", "--allow", str(PAYMENT_ALLOW), domain="workflow")
        self.assertEqual(blocked["changes"], ["assumptions"])
        self.assertTrue(blocked["assumptions"]["changed"])
        self.assertEqual(blocked["old_trace"][-1]["action"], "pass_fraud_check")

        # Initial-state difference cannot be exempted by any action allowance.
        many = MODEL.replace("init not x", "init true")
        allow_go = self.write(
            "allow_go.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\n'
            'direction = "removed"\n'
            'action = "go"\n'
            'pre = "true"\n'
            'post = "true"\n',
        )
        init_diff = self.compare(many, MODEL, "REMOVED", "--allow", allow_go)
        self.assertEqual(init_diff["step"], 0)

    def test_allow_validation_errors(self):
        cases = [
            ("missing file", str(self.root / "does_not_exist.toml"), "not found"),
            ("bad toml", self.write("bad.toml", "schema = ["), "not valid TOML"),
            ("wrong schema", self.write("schema.toml", 'schema = "wrong/v1"\n[[allow]]\ndirection="removed"\naction="go"\npre="true"\npost="true"\n'), "expected"),
            ("empty allow", self.write("empty.toml", 'schema = "xiryu-diff-allow/v1"\nallow = []\n'), "at least one"),
            ("missing post", self.write("nopost.toml", 'schema = "xiryu-diff-allow/v1"\n[[allow]]\ndirection="removed"\naction="go"\npre="true"\n'), "missing required key 'post'"),
            ("unknown key", self.write("extra_k.toml", 'schema = "xiryu-diff-allow/v1"\n[[allow]]\ndirection="removed"\naction="go"\npre="true"\npost="true"\nbogus="x"\n'), "unknown key"),
            ("bad direction", self.write("baddir.toml", 'schema = "xiryu-diff-allow/v1"\n[[allow]]\ndirection="changed"\naction="go"\npre="true"\npost="true"\n'), "direction"),
            ("unknown action", self.write("badact.toml", 'schema = "xiryu-diff-allow/v1"\n[[allow]]\ndirection="removed"\naction="nope"\npre="true"\npost="true"\n'), "unknown action"),
            ("next in pre", self.write("nextpre.toml", 'schema = "xiryu-diff-allow/v1"\n[[allow]]\ndirection="removed"\naction="go"\npre="next.x"\npost="true"\n'), "next"),
            ("next in post", self.write("nextpost.toml", 'schema = "xiryu-diff-allow/v1"\n[[allow]]\ndirection="removed"\naction="go"\npre="not x"\npost="next.x"\n'), "next"),
            ("unchanged in post", self.write("unch.toml", 'schema = "xiryu-diff-allow/v1"\n[[allow]]\ndirection="removed"\naction="go"\npre="not x"\npost="unchanged(x)"\n'), "unchanged"),
        ]
        for label, path, needle in cases:
            with self.subTest(case=label):
                err = self.compare(MODEL, MODEL, "ERROR", "--allow", path)
                self.assertIn(needle, err)

        # Duplicate id across repeatable --allow files is rejected.
        dup = self.write(
            "dup.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\n'
            'id = "same"\n'
            'direction = "removed"\n'
            'action = "go"\n'
            'pre = "not x"\n'
            'post = "x"\n',
        )
        err = self.compare(MODEL, MODEL, "ERROR", "--allow", dup, "--allow", dup)
        self.assertIn("duplicate allowance id", err)

    def test_phase2_assumptions_use_display_names(self):
        # Regression #63.10: assumptions.old/new must use display names, never lowered __st_/__mp_ names.
        schema = self.write(
            "maps_proto.toml",
            """[domain]
name = "maps_proto_diff"
extends = "protocol"

[features]
maps = true
""",
        )
        spec_v1 = """mode bmc
steps 2
type User = alice | bob
type Doc = doc1 | doc2
struct cfg {
    level : int 0..3 = 0
}
map perm : User, Doc -> bool = false
assume cfg.level <= 2 and not perm[bob, doc2]
action bump: cfg.level < 2 => next.cfg.level == cfg.level + 1
forbid false
"""
        doc = self.compare(spec_v1, spec_v1, "MATCH", domain=schema)
        self.assertEqual(doc["assumptions"]["old_count"], 1)
        self.assertEqual(doc["assumptions"]["new_count"], 1)
        for text in doc["assumptions"]["old"] + doc["assumptions"]["new"]:
            self.assertIn("cfg.level", text)
            self.assertIn("perm[bob,doc2]", text.replace(" ", ""))
            self.assertNotIn("__st_", text)
            self.assertNotIn("__mp_", text)
