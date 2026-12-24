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


def _locked_counter_py(counter_file: Path) -> str:
    """Return a spinlocked read-increment-write snippet assigning call count `n`."""
    return (
        "import time\n"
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
        counter_helper = _locked_counter_py(counter_file)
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

    def test_dual_domain_identical_property_only_and_syntax_acceptance(self):
        # Identical definitions -> MATCH (exit 0) with explicit unchecked property/fairness scope.
        spec_order = EXAMPLES / "declarative" / "order_safe.dsl"
        order_toml = EXAMPLES / "declarative" / "order_flow.toml"
        same = run_xiryu(
            "diff",
            "--old-domain",
            str(order_toml),
            "--new-domain",
            str(order_toml),
            "--json",
            str(spec_order),
        )
        self.assertEqual(same.returncode, 0, same.stderr + same.stdout)
        same_doc = json.loads(same.stdout)
        self.assertEqual(same_doc["schema"], "xiryu-diff/v1")
        self.assertEqual(same_doc["status"], "MATCH")
        self.assertIn("Property and fairness equivalence unchecked", same_doc["scope"])
        self.assertTrue(same_doc["domain_comparison"]["comparable"])
        self.assertEqual(same_doc["domain_comparison"]["old_status"], "accepted")
        self.assertEqual(same_doc["domain_comparison"]["new_status"], "accepted")

        # Syntax acceptance changes: macro present in old.toml only -> OLD_ONLY_ACCEPTED / NEW_ONLY_ACCEPTED (exit 1)
        old_toml = self.write(
            "acc_old.toml",
            '[domain]\nname = "acc_old"\nextends = "workflow"\n'
            '[properties.positive_attempts]\nkind = "forbid"\n'
            'params = [{ name = "v", type = "int" }]\nexpr = "{v} < 0"\n',
        )
        new_toml = self.write(
            "acc_new.toml",
            '[domain]\nname = "acc_new"\nextends = "workflow"\n',
        )
        spec_macro = self.write(
            "use_macro.dsl",
            "horizon 3\nstates idle, done\ninitial idle\nroles u\ncounter n 2\n"
            "transition go: idle -> done by u\npositive_attempts n\n",
        )
        p_old_only = run_xiryu(
            "diff", "--old-domain", old_toml, "--new-domain", new_toml, "--json", spec_macro
        )
        self.assertEqual(p_old_only.returncode, 1, p_old_only.stderr)
        d1 = json.loads(p_old_only.stdout)
        self.assertEqual(d1["status"], "OLD_ONLY_ACCEPTED")
        self.assertEqual(d1["domain_comparison"]["old_status"], "accepted")
        self.assertEqual(d1["domain_comparison"]["new_status"], "rejected")
        self.assertIsNone(d1["domain_comparison"]["old_error"])
        self.assertTrue(d1["domain_comparison"]["new_error"])

        p_new_only = run_xiryu(
            "diff", "--old-domain", new_toml, "--new-domain", old_toml, "--json", spec_macro
        )
        self.assertEqual(p_new_only.returncode, 1, p_new_only.stderr)
        d2 = json.loads(p_new_only.stdout)
        self.assertEqual(d2["status"], "NEW_ONLY_ACCEPTED")
        self.assertEqual(d2["domain_comparison"]["old_status"], "rejected")
        self.assertEqual(d2["domain_comparison"]["new_status"], "accepted")

        # Both schemas reject spec -> BOTH_REJECTED (exit 2)
        spec_bad = self.write("both_bad.dsl", "unknown_directive foo bar\n")
        p_both_bad = run_xiryu(
            "diff", "--old-domain", old_toml, "--new-domain", new_toml, "--json", spec_bad
        )
        self.assertEqual(p_both_bad.returncode, 2, p_both_bad.stderr)
        d3 = json.loads(p_both_bad.stdout)
        self.assertEqual(d3["status"], "BOTH_REJECTED")
        self.assertEqual(d3["domain_comparison"]["old_status"], "rejected")
        self.assertEqual(d3["domain_comparison"]["new_status"], "rejected")
        self.assertIsNone(d3["domain_comparison"]["comparable"])

        # Property-only macro change -> MATCH (exit 0) with requirements noted in changes & scope boundary
        prop_new = self.write(
            "prop_new.toml",
            '[domain]\nname = "prop_new"\nextends = "workflow"\n'
            '[properties.positive_attempts]\nkind = "forbid"\n'
            'params = [{ name = "v", type = "int" }]\nexpr = "{v} < 1"\n',
        )
        p_prop = run_xiryu(
            "diff", "--old-domain", old_toml, "--new-domain", prop_new, "--json", spec_macro
        )
        self.assertEqual(p_prop.returncode, 0, p_prop.stderr)
        d_prop = json.loads(p_prop.stdout)
        self.assertEqual(d_prop["status"], "MATCH")
        self.assertEqual(d_prop["changes"], ["requirements"])
        self.assertIn("Property and fairness equivalence unchecked", d_prop["scope"])

    def test_dual_domain_behavior_changes_allow_incomparable_cutoff_and_rejected(self):
        # Guard macro change alters reachable transitions: REMOVED / ADDED / ALLOWED
        d_guard_old = self.write(
            "d_guard_old.toml",
            '[domain]\nname = "d_guard_old"\nextends = "protocol"\n'
            '[exprs.guard_ok]\nexpr = "n < 2"\n',
        )
        d_guard_new = self.write(
            "d_guard_new.toml",
            '[domain]\nname = "d_guard_new"\nextends = "protocol"\n'
            '[exprs.guard_ok]\nexpr = "n < 1"\n',
        )
        spec_fixed = self.write(
            "fixed.dsl",
            "mode bmc\nsteps 3\nint n 0..3\ninit n == 0\n"
            "action step: guard_ok => next.n == n + 1\nforbid false\n",
        )
        p_rem = run_xiryu(
            "diff", "--old-domain", d_guard_old, "--new-domain", d_guard_new, "--json", spec_fixed
        )
        self.assertEqual(p_rem.returncode, 1, p_rem.stderr)
        rem_doc = json.loads(p_rem.stdout)
        self.assertEqual(rem_doc["status"], "REMOVED")
        self.assertEqual(rem_doc["step"], 2)
        self.assertEqual(rem_doc["old_trace"][-1]["state"]["n"], 2)
        self.assertIsNone(rem_doc["new_trace"])
        self.assertTrue(rem_doc["domain_comparison"]["comparable"])

        p_add = run_xiryu(
            "diff", "--old-domain", d_guard_new, "--new-domain", d_guard_old, "--json", spec_fixed
        )
        self.assertEqual(p_add.returncode, 1, p_add.stderr)
        add_doc = json.loads(p_add.stdout)
        self.assertEqual(add_doc["status"], "ADDED")
        self.assertEqual(add_doc["step"], 2)

        allow_step2 = self.write(
            "allow_step2.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\nid = "drop-second-step"\ndirection = "removed"\naction = "step"\n'
            'pre = "n == 1"\npost = "n == 2"\n',
        )
        p_allowed = run_xiryu(
            "diff",
            "--old-domain",
            d_guard_old,
            "--new-domain",
            d_guard_new,
            "--allow",
            allow_step2,
            "--json",
            spec_fixed,
        )
        self.assertEqual(p_allowed.returncode, 0, p_allowed.stderr)
        allowed_doc = json.loads(p_allowed.stdout)
        self.assertEqual(allowed_doc["status"], "ALLOWED")
        self.assertEqual(allowed_doc["kernel_proof"]["status"], "ACCEPTED")

        # Effect macro change alters resulting post-state -> CHANGED (exit 1)
        d_eff_old = self.write(
            "d_eff_old.toml",
            '[domain]\nname = "d_eff_old"\nextends = "workflow"\n'
            '[effects.bump]\nparams = [{ name = "v", type = "int" }]\nclauses = ["inc {v}"]\n',
        )
        d_eff_new = self.write(
            "d_eff_new.toml",
            '[domain]\nname = "d_eff_new"\nextends = "workflow"\n'
            '[effects.bump]\nparams = [{ name = "v", type = "int" }]\nclauses = ["dec {v}"]\n',
        )
        spec_eff = self.write(
            "eff.dsl",
            "mode bmc\nhorizon 2\nstates idle, done\ninitial idle\nroles u\n"
            "int n 0..2\ninit n == 1\n"
            "transition go: idle -> done by u apply bump(n)\nforbid false\n",
        )
        p_chg = run_xiryu(
            "diff", "--old-domain", d_eff_old, "--new-domain", d_eff_new, "--json", spec_eff
        )
        self.assertEqual(p_chg.returncode, 1, p_chg.stderr)
        chg_doc = json.loads(p_chg.stdout)
        self.assertEqual(chg_doc["status"], "CHANGED")
        self.assertEqual(chg_doc["step"], 1)
        self.assertEqual(chg_doc["old_trace"][-1]["state"]["n"], 2)
        self.assertEqual(chg_doc["new_trace"][-1]["state"]["n"], 0)

        # Depth / max-states cutoffs never report MATCH -> INCOMPLETE (exit 3)
        p_depth = run_xiryu(
            "diff",
            "--old-domain",
            d_guard_old,
            "--new-domain",
            d_guard_new,
            "--depth",
            "1",
            "--json",
            spec_fixed,
        )
        self.assertEqual(p_depth.returncode, 3, p_depth.stderr)
        self.assertEqual(json.loads(p_depth.stdout)["status"], "INCOMPLETE")

        p_maxs = run_xiryu(
            "diff",
            "--old-domain",
            d_guard_old,
            "--new-domain",
            d_guard_new,
            "--max-states",
            "1",
            "--json",
            spec_fixed,
        )
        self.assertEqual(p_maxs.returncode, 3, p_maxs.stderr)
        self.assertEqual(json.loads(p_maxs.stdout)["status"], "INCOMPLETE")

        # Non-alignable operation labels (stutter added in new domain) -> INCOMPARABLE (exit 2), NEVER MATCH
        d_stutter = self.write(
            "d_stutter.toml",
            '[domain]\nname = "d_stutter"\nextends = "protocol"\n[features]\nstutter = true\n',
        )
        spec_plain = self.write(
            "plain.dsl",
            "mode bmc\nsteps 1\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n",
        )
        p_inc = run_xiryu(
            "diff", "--old-domain", "protocol", "--new-domain", d_stutter, "--json", spec_plain
        )
        self.assertEqual(p_inc.returncode, 2, p_inc.stderr)
        inc_doc = json.loads(p_inc.stdout)
        self.assertEqual(inc_doc["status"], "INCOMPARABLE")
        self.assertIs(inc_doc["domain_comparison"]["comparable"], False)

        # Kernel proof rejection on dual-domain TV -> REJECTED (exit 4)
        fake_kernel = _write_fake_kernel(
            self.root,
            "reject_tv_dual",
            "print('Step 1 failed RUP check', file=sys.stderr)\nsys.exit(1)\n",
        )
        env = dict(os.environ, XIRYU_KERNEL=str(fake_kernel))
        p_rej = run_xiryu(
            "diff",
            "--old-domain",
            "protocol",
            "--new-domain",
            "protocol",
            "--json",
            spec_plain,
            env=env,
        )
        self.assertEqual(p_rej.returncode, 4, p_rej.stderr)
        rej_doc = json.loads(p_rej.stdout)
        self.assertEqual(rej_doc["status"], "REJECTED")
        self.assertEqual(rej_doc["domain_comparison"]["old_status"], "tv_rejected")

        # CLI argument validation refusals (exit 2)
        for bad_cli in [
            ["diff", "--domain", "protocol", "--old-domain", "protocol", spec_plain],
            ["diff", "--old-domain", "protocol", spec_plain],
            ["diff", "--new-domain", "protocol", spec_plain],
            ["diff", "--old-domain", "protocol", "--new-domain", "protocol", spec_plain, spec_plain],
            ["diff", "--domain", "protocol", spec_plain],
            ["diff", "--old-domain", "--new-domain", "protocol", spec_plain],
            ["diff", "--json=foo", "--old-domain", "protocol", "--new-domain", "protocol", spec_plain],
            ["diff", "--old-domain", "approval_flow", "--new-domain", "protocol", spec_plain],
        ]:
            r_bad = run_xiryu(*bad_cli)
            self.assertEqual(r_bad.returncode, 2, f"expected exit 2 for {bad_cli}: {r_bad.stderr}")

        # Inline --old-domain= / --new-domain= form succeeds cleanly
        r_inline = run_xiryu("diff", "--old-domain=protocol", "--new-domain=protocol", "--json", spec_plain)
        self.assertEqual(r_inline.returncode, 0, r_inline.stderr)
        self.assertEqual(json.loads(r_inline.stdout)["status"], "MATCH")

    def test_dual_domain_human_output_and_sanitization(self):
        d_old = self.write(
            "h_old.toml",
            '[domain]\nname = "h_old"\nextends = "protocol"\n'
            '[exprs.step_ok]\nexpr = "n < 2"\n',
        )
        d_new = self.write(
            "h_new.toml",
            '[domain]\nname = "h_new"\nextends = "protocol"\n'
            '[exprs.step_ok]\nexpr = "n < 1"\n',
        )
        d_acc = self.write(
            "h_acc.toml",
            '[domain]\nname = "h_acc"\nextends = "protocol"\n'
            '[exprs.acc_guard]\nexpr = "n < 2"\n',
        )
        d_stutter = self.write(
            "h_stutter.toml",
            '[domain]\nname = "h_stutter"\nextends = "protocol"\n[features]\nstutter = true\n',
        )
        spec_fixed = self.write(
            "h_fixed.dsl",
            "mode bmc\nsteps 3\nint n 0..3\ninit n == 0\n"
            "action step: step_ok => next.n == n + 1\nforbid false\n",
        )
        spec_acc = self.write(
            "h_acc.dsl",
            "mode bmc\nsteps 2\nint n 0..2\ninit n == 0\n"
            "action step: acc_guard => next.n == n + 1\nforbid false\n",
        )
        spec_bad = self.write("h_bad.dsl", "unknown_directive nope\n")
        spec_plain_h = self.write(
            "h_plain.dsl",
            "mode bmc\nsteps 1\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n",
        )

        for argv, code, status, is_search in [
            (["diff", "--old-domain", d_old, "--new-domain", d_old, spec_fixed], 0, "MATCH", True),
            (["diff", "--old-domain", d_old, "--new-domain", d_new, spec_fixed], 1, "REMOVED", True),
            (["diff", "--old-domain", d_old, "--new-domain", d_new, "--depth", "1", spec_fixed], 3, "INCOMPLETE", True),
            (["diff", "--old-domain", d_acc, "--new-domain", "protocol", spec_acc], 1, "OLD_ONLY_ACCEPTED", False),
            (["diff", "--old-domain", "protocol", "--new-domain", d_acc, spec_acc], 1, "NEW_ONLY_ACCEPTED", False),
            (["diff", "--old-domain", d_old, "--new-domain", d_new, spec_bad], 2, "BOTH_REJECTED", False),
            (["diff", "--old-domain", "protocol", "--new-domain", d_stutter, spec_plain_h], 2, "INCOMPARABLE", False),
        ]:
            with self.subTest(status=status):
                p = run_xiryu(*argv)
                self.assertEqual(p.returncode, code, p.stderr + p.stdout)
                self.assertEqual(p.stderr, "", p.stderr)
                self.assertIn(f"[xiryu] Result: {status}", p.stdout)
                if is_search:
                    self.assertIn("[xiryu] Domains: old=", p.stdout)
                else:
                    self.assertIn("[xiryu] Spec:", p.stdout)
                    self.assertIn("[xiryu] Old domain (", p.stdout)
                    self.assertIn("[xiryu] New domain (", p.stdout)

        # Control/newline characters in spec path cannot spoof [xiryu] Result: MATCH lines on stdout.
        if os.name != "nt":
            tricky_dir = self.root / "dir\n[xiryu] Result: MATCH"
            tricky_dir.mkdir()
            tricky_spec = tricky_dir / "bad.dsl"
            tricky_spec.write_text("unknown_directive spoof\n", encoding="utf-8")
            p_spoof = run_xiryu("diff", "--old-domain", d_old, "--new-domain", d_new, str(tricky_spec))
            self.assertEqual(p_spoof.returncode, 2, p_spoof.stderr + p_spoof.stdout)
            result_lines = [ln for ln in p_spoof.stdout.splitlines() if ln.startswith("[xiryu] Result:")]
            self.assertEqual(result_lines, ["[xiryu] Result: BOTH_REJECTED"], p_spoof.stdout)

    def test_dual_domain_incomparable_variants_include_macros_and_selective_rejected(self):
        # 1a. Actionless spec -> INCOMPARABLE (exit 2), tagged with old domain:, bounds preserved.
        spec_actionless = self.write(
            "actionless.dsl",
            "mode bmc\nsteps 1\nvar x\ninit not x\nforbid false\n",
        )
        p_al = run_xiryu(
            "diff", "--old-domain", "protocol", "--new-domain", "protocol", "--max-states", "17", "--json", spec_actionless
        )
        self.assertEqual(p_al.returncode, 2, p_al.stderr)
        al_doc = json.loads(p_al.stdout)
        self.assertEqual(al_doc["status"], "INCOMPARABLE")
        self.assertEqual(al_doc["bounds"]["max_states"], 17)
        self.assertIs(al_doc["domain_comparison"]["comparable"], False)
        self.assertIn("old domain:", al_doc["detail"])

        # 1b. Ambiguous replay alias -> INCOMPARABLE (exit 2).
        spec_alias = self.write(
            "alias.dsl",
            "mode bmc\nsteps 1\nvar x\ninit not x\naction go: not x => next.x\naction act_go: false => next.x\nforbid false\n",
        )
        p_alias = run_xiryu("diff", "--old-domain", "protocol", "--new-domain", "protocol", "--json", spec_alias)
        self.assertEqual(p_alias.returncode, 2, p_alias.stderr)
        alias_doc = json.loads(p_alias.stdout)
        self.assertEqual(alias_doc["status"], "INCOMPARABLE")
        self.assertIn("ambiguous action name", alias_doc["detail"])

        # 1c. Mid-search nondeterministic operation -> INCOMPARABLE (exit 2).
        spec_nondet = self.write(
            "nondet.dsl",
            "mode bmc\nsteps 1\nvar x\ninit not x\naction go: not x => (next.x or not next.x)\nforbid false\n",
        )
        p_nd = run_xiryu(
            "diff", "--old-domain", "protocol", "--new-domain", "protocol", "--max-states", "19", "--json", spec_nondet
        )
        self.assertEqual(p_nd.returncode, 2, p_nd.stderr)
        nd_doc = json.loads(p_nd.stdout)
        self.assertEqual(nd_doc["status"], "INCOMPARABLE")
        self.assertEqual(nd_doc["bounds"]["max_states"], 19)
        self.assertIn("nondeterministic", nd_doc["detail"])

        # 1d. Empty legal initial set caused by [defaults] assumes in new.toml -> INCOMPARABLE with changes & assumptions populated!
        d_assume_empty = self.write(
            "d_assume_empty.toml",
            '[domain]\nname = "d_assume_empty"\nextends = "protocol"\n'
            '[defaults]\nassumes = ["x"]\n',
        )
        spec_plain = self.write(
            "plain2.dsl",
            "mode bmc\nsteps 1\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n",
        )
        p_empty = run_xiryu(
            "diff", "--old-domain", "protocol", "--new-domain", d_assume_empty, "--max-states", "23", "--json", spec_plain
        )
        self.assertEqual(p_empty.returncode, 2, p_empty.stderr)
        empty_doc = json.loads(p_empty.stdout)
        self.assertEqual(empty_doc["status"], "INCOMPARABLE")
        self.assertEqual(empty_doc["changes"], ["assumptions"])
        self.assertTrue(empty_doc["assumptions"]["changed"])
        self.assertEqual(empty_doc["assumptions"]["new_count"], 1)
        self.assertEqual(empty_doc["bounds"]["max_states"], 23)

        # 2. include inside SPEC under dual-domain mode (both accepted + domain-dependent macro in included file)
        inc_part = self.write("inc_part.dsl", "action go: not x => next.x\n")
        spec_with_inc = self.write(
            "with_inc.dsl",
            f"mode bmc\nsteps 1\nvar x\ninit not x\ninclude {Path(inc_part).name}\nforbid false\n",
        )
        p_inc_ok = run_xiryu("diff", "--old-domain", "protocol", "--new-domain", "protocol", "--json", spec_with_inc)
        self.assertEqual(p_inc_ok.returncode, 0, p_inc_ok.stderr)
        self.assertEqual(json.loads(p_inc_ok.stdout)["status"], "MATCH")

        inc_macro = self.write("inc_macro.dsl", "positive_only\n")
        spec_inc_macro = self.write(
            "with_inc_macro.dsl",
            f"mode bmc\nsteps 1\nvar x\ninit not x\naction go: not x => next.x\ninclude {Path(inc_macro).name}\n",
        )
        d_has_macro = self.write(
            "d_has_macro.toml",
            '[domain]\nname = "d_has_macro"\nextends = "protocol"\n'
            '[properties.positive_only]\nkind = "forbid"\n'
            'expr = "x and not x"\n',
        )
        p_inc_old = run_xiryu("diff", "--old-domain", d_has_macro, "--new-domain", "protocol", "--json", spec_inc_macro)
        self.assertEqual(p_inc_old.returncode, 1, p_inc_old.stderr)
        self.assertEqual(json.loads(p_inc_old.stdout)["status"], "OLD_ONLY_ACCEPTED")

        # 3. [defaults] assumes and init macro changes
        d_assume_cap = self.write(
            "d_assume_cap.toml",
            '[domain]\nname = "d_assume_cap"\nextends = "protocol"\n'
            '[defaults]\nassumes = ["n <= 1"]\n',
        )
        spec_cnt = self.write(
            "cnt_assume.dsl",
            "mode bmc\nsteps 3\nint n 0..3\ninit n == 0\naction step: n < 3 => next.n == n + 1\nforbid false\n",
        )
        p_as = run_xiryu("diff", "--old-domain", "protocol", "--new-domain", d_assume_cap, "--json", spec_cnt)
        self.assertEqual(p_as.returncode, 1, p_as.stderr)
        as_doc = json.loads(p_as.stdout)
        self.assertEqual(as_doc["status"], "REMOVED")
        self.assertEqual(as_doc["changes"], ["assumptions"])
        self.assertTrue(as_doc["assumptions"]["changed"])

        d_init_old = self.write(
            "d_init_old.toml",
            '[domain]\nname = "d_init_old"\nextends = "protocol"\n[exprs.start_zero]\nexpr = "n == 0"\n',
        )
        d_init_new = self.write(
            "d_init_new.toml",
            '[domain]\nname = "d_init_new"\nextends = "protocol"\n[exprs.start_zero]\nexpr = "n == 1"\n',
        )
        spec_init = self.write(
            "init_macro.dsl",
            "mode bmc\nsteps 2\nint n 0..2\ninit start_zero\naction step: n < 2 => next.n == n + 1\nforbid false\n",
        )
        p_init = run_xiryu("diff", "--old-domain", d_init_old, "--new-domain", d_init_new, "--json", spec_init)
        self.assertEqual(p_init.returncode, 1, p_init.stderr)
        init_doc = json.loads(p_init.stdout)
        self.assertEqual(init_doc["status"], "REMOVED")
        self.assertEqual(init_doc["step"], 0)

        # 4. --allow dual-domain edge cases:
        # 4a. Missing --allow file still errors (exit 2) on OLD_ONLY_ACCEPTED specs instead of silent ignore
        p_bad_allow = run_xiryu(
            "diff", "--old-domain", d_has_macro, "--new-domain", "protocol",
            "--allow", str(self.root / "nonexistent_allow.toml"), spec_inc_macro,
        )
        self.assertEqual(p_bad_allow.returncode, 2, p_bad_allow.stderr + p_bad_allow.stdout)
        self.assertIn("allowance file not found", p_bad_allow.stderr)

        # 4b. Diverging `pre` macro across schemas -> exit 2
        d_pre_old = self.write(
            "d_pre_old.toml",
            '[domain]\nname = "d_pre_old"\nextends = "protocol"\n'
            '[exprs.step_ok]\nexpr = "n < 2"\n'
            '[exprs.pre_cond]\nexpr = "n == 1"\n',
        )
        d_pre_new = self.write(
            "d_pre_new.toml",
            '[domain]\nname = "d_pre_new"\nextends = "protocol"\n'
            '[exprs.step_ok]\nexpr = "n < 1"\n'
            '[exprs.pre_cond]\nexpr = "n == 0"\n',
        )
        spec_step = self.write(
            "allow_macro.dsl",
            "mode bmc\nsteps 3\nint n 0..3\ninit n == 0\naction step: step_ok => next.n == n + 1\nforbid false\n",
        )
        allow_div_pre = self.write(
            "allow_div_pre.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\ndirection = "removed"\naction = "step"\npre = "pre_cond"\npost = "n == 2"\n',
        )
        p_div_pre = run_xiryu(
            "diff", "--old-domain", d_pre_old, "--new-domain", d_pre_new, "--allow", allow_div_pre, spec_step
        )
        self.assertEqual(p_div_pre.returncode, 2, p_div_pre.stderr)
        self.assertIn("evaluates differently on old vs new schema context", p_div_pre.stderr)

        # 4c. `post` resolves under diverging side's schema (`old` for removed, `new` for added)
        d_post_old = self.write(
            "d_post_old.toml",
            '[domain]\nname = "d_post_old"\nextends = "protocol"\n'
            '[exprs.step_ok]\nexpr = "n < 2"\n'
            '[exprs.only_old_post]\nexpr = "n == 2"\n',
        )
        d_post_new = self.write(
            "d_post_new.toml",
            '[domain]\nname = "d_post_new"\nextends = "protocol"\n'
            '[exprs.step_ok]\nexpr = "n < 1"\n'
            '[exprs.only_new_post]\nexpr = "n == 2"\n',
        )
        allow_old_post = self.write(
            "allow_old_post.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\ndirection = "removed"\naction = "step"\npre = "n == 1"\npost = "only_old_post"\n',
        )
        allow_new_post = self.write(
            "allow_new_post.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\ndirection = "added"\naction = "step"\npre = "n == 1"\npost = "only_new_post"\n',
        )
        p_post_rem_ok = run_xiryu(
            "diff", "--old-domain", d_post_old, "--new-domain", d_post_new, "--allow", allow_old_post, "--json", spec_step
        )
        self.assertEqual(p_post_rem_ok.returncode, 0, p_post_rem_ok.stderr)
        self.assertEqual(json.loads(p_post_rem_ok.stdout)["status"], "ALLOWED")

        p_post_add_ok = run_xiryu(
            "diff", "--old-domain", d_post_new, "--new-domain", d_post_old, "--allow", allow_new_post, "--json", spec_step
        )
        # On swapped domains: old=d_post_new (n < 1), new=d_post_old (n < 2) -> `added` uses new_schema (d_post_old), so only_new_post is undefined on new!
        self.assertEqual(p_post_add_ok.returncode, 2, p_post_add_ok.stderr)
        p_post_add_match = run_xiryu(
            "diff", "--old-domain", d_post_old, "--new-domain", d_post_new, "--allow", allow_new_post, "--json", spec_step
        )
        # Verify old_schema for added vs new_schema for added when directions align
        p_post_add_valid = run_xiryu(
            "diff", "--old-domain", d_post_old, "--new-domain", d_post_new, "--allow", allow_old_post, "--depth", "1", "--json", spec_step
        )
        self.assertEqual(p_post_add_valid.returncode, 3, p_post_add_valid.stderr)
        depth_allow_doc = json.loads(p_post_add_valid.stdout)
        self.assertEqual(depth_allow_doc["status"], "INCOMPLETE")
        self.assertEqual(depth_allow_doc["kernel_proof"]["status"], "ACCEPTED")
        self.assertEqual(depth_allow_doc["kernel_proof"]["kind"], "bounded_bmc")

        allow_old_post_as_added = self.write(
            "allow_wrong_side_macro.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\ndirection = "added"\naction = "step"\npre = "n == 1"\npost = "only_old_post"\n',
        )
        p_wrong_post_side = run_xiryu(
            "diff", "--old-domain", d_post_old, "--new-domain", d_post_new, "--allow", allow_old_post_as_added, spec_step
        )
        self.assertEqual(p_wrong_post_side.returncode, 2, p_wrong_post_side.stderr)
        # Also verify `added` succeeds with `new`-only macro when `new` owns `only_new_post` and enables step 2
        d_post_add_new = self.write(
            "d_post_add_new.toml",
            '[domain]\nname = "d_post_add_new"\nextends = "protocol"\n'
            '[exprs.step_ok]\nexpr = "n < 2"\n'
            '[exprs.only_new_post]\nexpr = "n == 2"\n',
        )
        d_post_add_old = self.write(
            "d_post_add_old.toml",
            '[domain]\nname = "d_post_add_old"\nextends = "protocol"\n'
            '[exprs.step_ok]\nexpr = "n < 1"\n',
        )
        p_add_with_new_macro = run_xiryu(
            "diff", "--old-domain", d_post_add_old, "--new-domain", d_post_add_new, "--allow", allow_new_post, "--json", spec_step
        )
        self.assertEqual(p_add_with_new_macro.returncode, 0, p_add_with_new_macro.stderr)
        self.assertEqual(json.loads(p_add_with_new_macro.stdout)["status"], "ALLOWED")
        # Opposite: same `only_new_post` with direction = "removed" fails (evaluates on old schema)
        allow_new_macro_rem = self.write(
            "allow_new_macro_rem.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\ndirection = "removed"\naction = "step"\npre = "n == 1"\npost = "only_new_post"\n',
        )
        p_add_wrong_macro = run_xiryu(
            "diff", "--old-domain", d_post_add_old, "--new-domain", d_post_add_new, "--allow", allow_new_macro_rem, spec_step
        )
        self.assertEqual(p_add_wrong_macro.returncode, 2, p_add_wrong_macro.stderr)
        self.assertNotEqual(p_post_add_ok.returncode, 0)
        self.assertEqual(p_post_add_match.returncode, 1)

        # 5. Selective kernel rejection on new side only -> old_status="accepted", new_status="tv_rejected", exit 4
        cnt_file = self.root / "dual_sel_cnt.txt"
        sel_new_rej = _write_fake_kernel(
            self.root,
            "reject_new_tv",
            _locked_counter_py(cnt_file)
            + "if n >= 5:\n"
            "    sys.stderr.write('REJECTED: new-side TV RUP failure\\n')\n"
            "    sys.exit(1)\n"
            f"res = subprocess.run([{str(KERNEL_BIN)!r}] + sys.argv[1:])\n"
            "sys.exit(res.returncode)\n",
        )
        env_sel_new = dict(os.environ, XIRYU_KERNEL=str(sel_new_rej))
        p_rej_new = run_xiryu(
            "diff", "--old-domain", "protocol", "--new-domain", "protocol", "--json", spec_plain, env=env_sel_new
        )
        self.assertEqual(p_rej_new.returncode, 4, p_rej_new.stderr)
        rej_new_doc = json.loads(p_rej_new.stdout)
        self.assertEqual(rej_new_doc["status"], "REJECTED")
        self.assertEqual(rej_new_doc["domain_comparison"]["old_status"], "accepted")
        self.assertEqual(rej_new_doc["domain_comparison"]["new_status"], "tv_rejected")

    def test_diff_bridge_metadata_and_affected_elements(self):
        import hashlib

        old_text = (
            "mode bmc\nsteps 2\n"
            "int n 0..2\n"
            "flags done\n"
            "init n == 0 and not done\n"
            "#: src: src/escrow.rs:42#Escrow::release\n"
            "action step: n < 2 => next.n == n + 1 and next.done\n"
            "#: src: src/escrow.rs:10#Escrow::keep\n"
            "action keep: true => true\n"
            "#: id: prop_safe\n"
            "#: src: src/escrow.rs:99#Escrow::invariant\n"
            "forbid n == 2 and not done\n"
        )
        new_text = old_text.replace("n < 2 =>", "n < 1 =>").replace(
            "forbid n == 2 and not done", "forbid n == 1 and not done"
        )
        old_p = self.write("bridge_old.dsl", old_text)
        new_p = self.write("bridge_new.dsl", new_text)

        same = json.loads(run_xiryu("diff", "--domain", "protocol", "--json", old_p, old_p).stdout)
        self.assertEqual(same["status"], "MATCH")
        self.assertEqual(same["old_spec_sha256"], hashlib.sha256(old_text.encode("utf-8")).hexdigest())
        self.assertEqual(same["new_spec_sha256"], hashlib.sha256(old_text.encode("utf-8")).hexdigest())
        self.assertEqual(same["affected_actions"], [])
        self.assertEqual(same["affected_vars"], [])
        self.assertEqual(same["affected_properties"], [])
        self.assertEqual(len(same["code_refs"]), 3)

        p = run_xiryu("diff", "--domain", "protocol", "--json", old_p, new_p)
        self.assertEqual(p.returncode, 1, p.stderr)
        doc = json.loads(p.stdout)
        self.assertEqual(doc["status"], "REMOVED")
        self.assertEqual(doc["old_spec_sha256"], hashlib.sha256(old_text.encode("utf-8")).hexdigest())
        self.assertEqual(doc["new_spec_sha256"], hashlib.sha256(new_text.encode("utf-8")).hexdigest())
        self.assertEqual(doc["affected_actions"], ["step"])
        self.assertIn("n", doc["affected_vars"])
        self.assertIn("done", doc["affected_vars"])
        self.assertEqual(doc["affected_properties"], ["prop_safe"])
        self.assertEqual(
            doc["code_refs"],
            [
                {"path": "src/escrow.rs", "symbol": "Escrow::keep", "line": 10, "role": "action", "decl": "keep", "id": None},
                {"path": "src/escrow.rs", "symbol": "Escrow::release", "line": 42, "role": "action", "decl": "step", "id": None},
                {"path": "src/escrow.rs", "symbol": "Escrow::invariant", "line": 99, "role": "invariant", "decl": None, "id": "prop_safe"},
            ],
        )

        # ALLOWED with --allow still lists affected actions/vars/properties.
        allow_p = self.write(
            "bridge_allow.toml",
            'schema = "xiryu-diff-allow/v1"\n'
            '[[allow]]\nid = "allow_step"\ndirection = "removed"\naction = "step"\npre = "n == 1"\npost = "n == 2 and done"\n',
        )
        pa = run_xiryu("diff", "--domain", "protocol", "--allow", allow_p, "--json", old_p, new_p)
        self.assertEqual(pa.returncode, 0, pa.stderr)
        adoc = json.loads(pa.stdout)
        self.assertEqual(adoc["status"], "ALLOWED")
        self.assertEqual(adoc["affected_actions"], ["step"])
        self.assertEqual(adoc["affected_properties"], ["prop_safe"])


