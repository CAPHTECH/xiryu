"""Tests for observational distinguishing sequence generation and `#29` stdio replay (`xiryu distinguish`, Issue #163)
plus declarative DSFL `--domain` conformance."""
from __future__ import annotations

import json
import shlex
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, REPO, requires_cadical, requires_kernel, run_xiryu

EX_CONF = EXAMPLES / "conformance"
BOOKING_SPEC = EX_CONF / "booking.xry"
BOOKING_OBS = EX_CONF / "obs.toml"
BOOKING_IMPL = EX_CONF / "booking_impl.py"

EX_API = EXAMPLES / "api"
PAYMENT_SPEC = EX_API / "payment_v2_design.dsl"
PAYMENT_OBS = EX_API / "payment_diff_obs.toml"


def _cmd(*argv: str | Path) -> str:
    return " ".join(shlex.quote(str(a)) for a in argv)


_PAYMENT_IMPL = textwrap.dedent("""\
    import json, sys
    MAX_RETRIES = int(sys.argv[1])
    REJECT_ALL = len(sys.argv) > 2 and sys.argv[2] == "reject_all"
    st = {}
    def reset():
        st.clear()
        st.update({"state": "received", "risk_passed": False, "gateway_authed": False, "auth_retries": 0})
    def step(act):
        if REJECT_ALL and act == "retry_gateway_timeout":
            return "rejected", "retries disabled"
        s = st["state"]
        if act == "submit_payment" and s == "received":
            st["state"] = "fraud_screening"
            return "applied", None
        if act == "dispatch_async_checks" and s == "fraud_screening":
            st["state"] = "gateway_retry"
            return "applied", None
        if act == "pass_fraud_check" and s == "gateway_retry":
            st["risk_passed"] = True
            return "applied", None
        if act == "retry_gateway_timeout" and s == "gateway_retry" and st["auth_retries"] < MAX_RETRIES:
            st["auth_retries"] += 1
            return "applied", None
        if act == "receive_auth_webhook" and s == "gateway_retry":
            st["gateway_authed"] = True
            return "applied", None
        if act == "complete_authorization" and s == "gateway_retry" and st["risk_passed"] and st["gateway_authed"]:
            st["state"] = "auth_webhook_ok"
            return "applied", None
        if act == "enqueue_settlement" and s == "auth_webhook_ok":
            st["state"] = "settlement_queued"
            return "applied", None
        if act == "settle_capture" and s == "settlement_queued":
            st["state"] = "settled"
            return "applied", None
        return "rejected", "guard false"
    reset()
    for line in sys.stdin:
        req = json.loads(line)
        op = req["op"]
        if op == "handshake":
            out = {"protocol": "xiryu-stdio/v1", "env": [], "parallel": False}
        elif op == "reset":
            reset()
            out = {"state": dict(st)}
        elif op == "step":
            oc, det = step(req["action"])
            out = {"outcome": oc, "state": dict(st)}
            if det is not None:
                out["detail"] = det
        else:
            sys.exit(2)
        sys.stdout.write(json.dumps(out) + "\\n")
        sys.stdout.flush()
""")


_SCRIPTED_IMPL = textwrap.dedent("""\
    import json, sys, time
    PLAN = json.loads(sys.argv[1])
    seen = {}
    for line in sys.stdin:
        req = json.loads(line)
        op = req["op"]
        lst = PLAN.get(op)
        if lst is None:
            sys.exit(3)
        i = seen.get(op, 0)
        seen[op] = i + 1
        ans = lst[min(i, len(lst) - 1)]
        if ans == "__EXIT__":
            sys.exit(4)
        if ans == "__SLEEP__":
            time.sleep(30)
        if isinstance(ans, str) and ans.startswith("__RAW__"):
            sys.stdout.write(ans[len("__RAW__"):] + "\\n")
        else:
            sys.stdout.write(json.dumps(ans) + "\\n")
        sys.stdout.flush()
    if PLAN.get("__trail__"):
        sys.stdout.write('{"extra":1}\\n')
        sys.stdout.flush()
    sys.exit(int(PLAN.get("__exit__", 0)))
""")


@requires_cadical
@requires_kernel
class DistinguishTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.payment_impl = self.root / "payment_impl.py"
        self.payment_impl.write_text(_PAYMENT_IMPL, encoding="utf-8")
        self.scripted = self.root / "scripted.py"
        self.scripted.write_text(_SCRIPTED_IMPL, encoding="utf-8")

    def write(self, name: str, text: str) -> Path:
        p = self.root / name
        p.write_text(text, encoding="utf-8")
        return p

    def run_dist_json(self, *args: str) -> tuple[int, dict, str]:
        proc = run_xiryu("distinguish", "--json", *args)
        if proc.returncode == 2:
            self.assertEqual(proc.stdout, "", proc.stdout)
            return 2, {}, proc.stderr
        self.assertEqual(proc.stderr, "", proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1, proc.stdout)
        return proc.returncode, json.loads(lines[0]), proc.stderr

    def scripted_cmd(self, plan: dict) -> str:
        return _cmd(sys.executable, self.scripted, json.dumps(plan))

    # ------------------------------------------------------------------ Criterion 1: meta reuse & scope
    def test_meta_list_and_property_strengthening_vs_transition_mutants(self):
        code, doc, _ = self.run_dist_json("--list-mutants", str(BOOKING_SPEC))
        self.assertEqual((code, doc["status"]), (0, "MUTANTS_LISTED"))
        self.assertEqual(doc["schema"], "xiryu-distinguish/v1")
        by_id = {m["id"]: m for m in doc["mutants"]}
        self.assertIn("M1", by_id)
        self.assertEqual(by_id["M1"]["category"], "weakening")
        self.assertEqual(by_id["M1"]["kind"], "weaken_action_guard")
        self.assertEqual(by_id["M1"]["mutation_scope"], "transitions")
        self.assertFalse(by_id["M1"]["leaves_transitions_unchanged"])
        self.assertEqual(by_id["M1"]["location"]["line"], 13)
        self.assertIn("P1", by_id)
        self.assertEqual(by_id["P1"]["category"], "property_strengthening")
        self.assertEqual(by_id["P1"]["mutation_scope"], "property_only")
        self.assertTrue(by_id["P1"]["leaves_transitions_unchanged"])

        # Selecting a property-strengthening mutation explicitly reports transitions unchanged (exit 3, UNPLAYED).
        code_p, doc_p, _ = self.run_dist_json("--mutant", "P1", str(BOOKING_SPEC), str(BOOKING_OBS))
        self.assertEqual((code_p, doc_p["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc_p["model"]["reason_code"], "PROPERTY_ONLY_MUTATION")
        self.assertFalse(doc_p["model"]["transitions_changed"])
        self.assertTrue(doc_p["mutant"]["leaves_transitions_unchanged"])
        self.assertEqual(doc_p["replay"]["status"], "UNPLAYED")
        self.assertEqual(doc_p["replay"]["reason_code"], "PROPERTY_ONLY_MUTATION")

        # Declarative DSFL meta listing and P1 selection.
        code_d, doc_d, _ = self.run_dist_json("--domain", "workflow", "--list-mutants", str(PAYMENT_SPEC))
        self.assertEqual((code_d, doc_d["status"]), (0, "MUTANTS_LISTED"))
        d_by_id = {m["id"]: m for m in doc_d["mutants"]}
        self.assertEqual(d_by_id["M1"]["kind"], "weaken_guard_drop")
        self.assertEqual(d_by_id["M1"]["location"]["line"], 16)
        self.assertTrue(d_by_id["P1"]["leaves_transitions_unchanged"])
        code_dp, doc_dp, _ = self.run_dist_json(
            "--domain", "workflow", "--mutant", "P1", str(PAYMENT_SPEC), str(PAYMENT_OBS)
        )
        self.assertEqual((code_dp, doc_dp["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc_dp["model"]["reason_code"], "PROPERTY_ONLY_MUTATION")

        # Fairness-only mutation leaves finite transitions unchanged as well.
        ltl_spec = self.write(
            "ltl.xry",
            "mode ltl_complete\nsteps 3\nvar x\ninit not x\naction go: not x => next.x\nweak_fair go\neventually x\n",
        )
        ltl_obs = self.write("ltl_obs.toml", 'schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n')
        code_f, doc_f, _ = self.run_dist_json("--mutant", "M2", str(ltl_spec), str(ltl_obs))
        self.assertEqual((code_f, doc_f["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc_f["model"]["reason_code"], "FAIRNESS_ONLY_MUTATION")
        self.assertTrue(doc_f["mutant"]["leaves_transitions_unchanged"])

    def test_rejects_nondeterministic_vacuous_and_mismatched_models(self):
        obs = self.write("o.toml", 'schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n')
        base = self.write("base.xry", "mode bmc\nsteps 2\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n")
        nd_init = self.write("nd_init.xry", "mode bmc\nsteps 2\nvar x\ninit true\naction go: not x => next.x\nforbid false\n")
        vac = self.write("vac.xry", "mode bmc\nsteps 2\nvar x\ninit false\naction go: not x => next.x\nforbid false\n")
        nd_act = self.write("nd_act.xry", "mode bmc\nsteps 2\nvar x\ninit not x\naction go: true => (next.x or not next.x)\nforbid false\n")
        diff_act = self.write("diff_act.xry", "mode bmc\nsteps 2\nvar x\ninit not x\naction alt: not x => next.x\nforbid false\n")
        no_act = self.write("no_act.xry", "mode bmc\nsteps 2\nvar x\ninit not x\ntrans next.x\nforbid false\n")

        for other, needle in (
            (nd_init, "nondeterministic initial"),
            (vac, "empty legal initial"),
            (nd_act, "nondeterministic action"),
            (diff_act, "same input action set"),
            (no_act, "named `action`"),
        ):
            with self.subTest(other=other.name):
                code, _, err = self.run_dist_json("--compare", str(other), str(base), str(obs))
                self.assertEqual(code, 2, err)
                self.assertIn(needle, err)

        code_u, _, err_u = self.run_dist_json("--mutant", "M999", str(base), str(obs))
        self.assertEqual(code_u, 2)
        self.assertIn("unknown mutant id", err_u)

    # ------------------------------------------------------------------ Criteria 3 & 4: hidden obs & suggestions
    def test_internal_state_only_difference_suggests_observation_and_becomes_distinguishable(self):
        left = self.write(
            "left_hid.xry",
            textwrap.dedent("""\
                mode bmc
                steps 4
                var pub
                var internal
                init not pub and not internal
                action touch: true => next.internal
                action finish: not pub => next.pub
                forbid false
            """),
        )
        right = self.write(
            "right_hid.xry",
            textwrap.dedent("""\
                mode bmc
                steps 4
                var pub
                var internal
                init not pub and not internal
                action touch: true => not next.internal
                action finish: not pub => next.pub
                forbid false
            """),
        )
        obs_hidden = self.write(
            "obs_hidden.toml",
            'schema = "xiryu-obs/v1"\nhidden = ["internal"]\n[map]\npub = "$.pub"\n',
        )
        obs_exposed = self.write(
            "obs_exposed.toml",
            'schema = "xiryu-obs/v1"\n[map]\npub = "$.pub"\ninternal = "$.internal"\n',
        )

        # Under hidden obs, models are undistinguishable; suggestion names `internal`.
        code, doc, _ = self.run_dist_json("--compare", str(right), str(left), str(obs_hidden))
        self.assertEqual((code, doc["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc["model"]["reason_code"], "HIDDEN_ONLY_DIFFERENCE")
        self.assertIn("does NOT establish full indistinguishability", doc["scope"])
        suggs = doc["model"]["suggested_observations"]
        self.assertEqual(len(suggs), 1)
        self.assertEqual(suggs[0]["variable"], "internal")
        self.assertEqual(suggs[0]["distinguishing_depth"], 1)
        self.assertEqual(suggs[0]["input_sequence"], ["touch"])
        self.assertEqual((suggs[0]["left_value"], suggs[0]["right_value"]), (True, False))

        # Even with --cmd, hidden-only difference MUST NOT claim replay succeeded.
        plan_idle = {"handshake": [{"protocol": "xiryu-stdio/v1", "env": [], "parallel": False}]}
        code_cmd, doc_cmd, _ = self.run_dist_json(
            "--compare", str(right), "--cmd", self.scripted_cmd(plan_idle), str(left), str(obs_hidden)
        )
        self.assertEqual((code_cmd, doc_cmd["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc_cmd["replay"]["status"], "UNPLAYED")
        self.assertEqual(doc_cmd["replay"]["reason_code"], "HIDDEN_ONLY_DIFFERENCE")

        # Adding `internal` to obs.toml [map] makes them distinguishable at step 1!
        code2, doc2, _ = self.run_dist_json("--compare", str(right), str(left), str(obs_exposed))
        self.assertEqual((code2, doc2["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(doc2["model"]["input_sequence"], ["touch"])
        self.assertEqual(doc2["model"]["diverging_step"], 1)
        self.assertEqual(doc2["model"]["divergence_kind"], "state_observation")
        self.assertEqual(doc2["model"]["expected_trace"][1]["left_observed"], {"pub": False, "internal": True})
        self.assertEqual(doc2["model"]["expected_trace"][1]["right_observed"], {"pub": False, "internal": False})

    def test_product_bfs_finds_delayed_difference_through_hidden_state(self):
        left = self.write(
            "left_delay.xry",
            textwrap.dedent("""\
                mode bmc
                steps 4
                var done
                var armed
                init not done and not armed
                action arm: true => next.armed
                action fire: armed and not done => next.done
                forbid false
            """),
        )
        right = self.write(
            "right_delay.xry",
            textwrap.dedent("""\
                mode bmc
                steps 4
                var done
                var armed
                init not done and not armed
                action arm: true => not next.armed
                action fire: armed and not done => next.done
                forbid false
            """),
        )
        obs = self.write("obs_delay.toml", 'schema = "xiryu-obs/v1"\nhidden = ["armed"]\n[map]\ndone = "$.done"\n')
        code, doc, _ = self.run_dist_json("--compare", str(right), str(left), str(obs))
        self.assertEqual((code, doc["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(doc["model"]["input_sequence"], ["arm", "fire"])
        self.assertEqual(doc["model"]["diverging_step"], 2)
        self.assertEqual(doc["model"]["expected_trace"][1]["left_observed"], {"done": False})
        self.assertEqual(doc["model"]["expected_trace"][1]["right_observed"], {"done": False})
        self.assertEqual(doc["model"]["expected_trace"][2]["left_outcome"], "applied")
        self.assertEqual(doc["model"]["expected_trace"][2]["right_outcome"], "rejected")

    def test_undriven_env_does_not_claim_replay_and_suggests_env_action(self):
        # On booking.xry M1 (`book` guard -> true), `close` (role: env) is required to distinguish.
        # Model-only without --env: close is undriven -> NO_DIFFERENCE (UNDRIVEN_ENV_ONLY) + suggestion.
        code, doc, _ = self.run_dist_json("--mutant", "M1", str(BOOKING_SPEC), str(BOOKING_OBS))
        self.assertEqual((code, doc["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc["model"]["reason_code"], "UNDRIVEN_ENV_ONLY")
        self.assertEqual(doc["undriven_env"], ["close"])
        self.assertEqual(doc["model"]["suggested_env_actions"][0]["actions"], ["close"])
        self.assertEqual(doc["model"]["suggested_env_actions"][0]["input_sequence"], ["close", "book"])

        # With --cmd whose handshake declares env: [] -> UNPLAYED (UNDRIVEN_ENV_ONLY), NEVER claims replay succeeded.
        plan_no_env = {"handshake": [{"protocol": "xiryu-stdio/v1", "env": [], "parallel": False}]}
        code_c, doc_c, _ = self.run_dist_json(
            "--mutant", "M1", "--cmd", self.scripted_cmd(plan_no_env), str(BOOKING_SPEC), str(BOOKING_OBS)
        )
        self.assertEqual((code_c, doc_c["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc_c["replay"]["status"], "UNPLAYED")
        self.assertEqual(doc_c["replay"]["reason_code"], "UNDRIVEN_ENV_ONLY")
        self.assertEqual(doc_c["replay"]["undriven_env"], ["close"])

        # With --env close in model-only mode -> DISTINGUISHED (UNPLAYED: NO_CMD).
        code_e, doc_e, _ = self.run_dist_json("--mutant", "M1", "--env", "close", str(BOOKING_SPEC), str(BOOKING_OBS))
        self.assertEqual((code_e, doc_e["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(doc_e["model"]["input_sequence"], ["close", "book"])
        self.assertEqual(doc_e["replay"]["status"], "UNPLAYED")
        self.assertEqual(doc_e["replay"]["reason_code"], "NO_CMD")

    def test_horizon_and_state_budget_limits_never_claim_equivalence(self):
        new_pay = self.write(
            "payment_1retry.dsl",
            PAYMENT_SPEC.read_text(encoding="utf-8")
            .replace("auth_retries < 2", "auth_retries < 1")
            .replace("auth_retries > 2", "auth_retries > 1"),
        )
        code3, doc3, _ = self.run_dist_json(
            "--domain", "workflow", "--compare", str(new_pay), "--depth", "3", str(PAYMENT_SPEC), str(PAYMENT_OBS)
        )
        self.assertEqual((code3, doc3["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc3["model"]["reason_code"], "DEPTH_LIMIT")
        self.assertEqual(doc3["model"]["search"]["horizon"], 3)
        self.assertTrue(doc3["model"]["search"]["exhaustive_within_horizon"])
        self.assertFalse(doc3["model"]["search"]["reached_closure"])
        self.assertIn("does NOT establish full indistinguishability", doc3["scope"])

        code_cap, doc_cap, _ = self.run_dist_json(
            "--domain", "workflow", "--compare", str(new_pay), "--max-states", "2", str(PAYMENT_SPEC), str(PAYMENT_OBS)
        )
        self.assertEqual((code_cap, doc_cap["status"]), (3, "INCOMPLETE"))
        self.assertEqual(doc_cap["model"]["reason_code"], "STATE_BUDGET")
        self.assertFalse(doc_cap["model"]["search"]["exhaustive_within_horizon"])

        code4, doc4, _ = self.run_dist_json(
            "--domain", "workflow", "--compare", str(new_pay), "--depth", "4", str(PAYMENT_SPEC), str(PAYMENT_OBS)
        )
        self.assertEqual((code4, doc4["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(
            doc4["model"]["input_sequence"],
            ["submit_payment", "dispatch_async_checks", "retry_gateway_timeout", "retry_gateway_timeout"],
        )

    # ------------------------------------------------------------------ Criterion 2: 1st succeeds, 2nd rejected
    def test_first_succeeds_second_rejected_preserves_trace_refine_vs_conformance_semantics(self):
        """1st retry succeeds (`applied`), 2nd retry is `rejected` (state unchanged):
        - serial `trace refine` against 2-retry spec -> REFINEMENT_VIOLATED (REJECTION_GUARD_TRUE)
        - `#29` `conformance` against 2-retry spec -> CONFORMS (per-step rejection allowed; applied >= 1)
        - `#29` `conformance` when ALL retries rejected -> CONFORMANCE_VIOLATED (NEVER_APPLIED)
        - `distinguish --cmd` separates exact_observation (matches 1-retry; 2-retry gets REJECTION_GUARD_TRUE)
          from conformance_semantics (both CONFORMS on 1st-ok/2nd-rejected; both NEVER_APPLIED on reject-all).
        """
        new_pay = self.write(
            "payment_1retry.dsl",
            PAYMENT_SPEC.read_text(encoding="utf-8")
            .replace("auth_retries < 2", "auth_retries < 1")
            .replace("auth_retries > 2", "auth_retries > 1"),
        )
        trace_jsonl = self.root / "replayed.jsonl"

        # 1. Distinguish + replay against 1-retry implementation (1st retry applied, 2nd retry rejected)
        code, doc, _ = self.run_dist_json(
            "--domain", "workflow",
            "--compare", str(new_pay),
            "--cmd", _cmd(sys.executable, self.payment_impl, "1"),
            "--trace-out", str(trace_jsonl),
            str(PAYMENT_SPEC),
            str(PAYMENT_OBS),
        )
        self.assertEqual((code, doc["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(doc["replay"]["status"], "MATCHES_RIGHT")
        ev = doc["replay"]["evaluation"]
        # Exact observation contract (aligned with serial trace refine): left fails with REJECTION_GUARD_TRUE
        self.assertEqual(ev["exact_observation"]["matches_model"], "right")
        self.assertFalse(ev["exact_observation"]["left"]["matches"])
        self.assertEqual(ev["exact_observation"]["left"]["reason_code"], "REJECTION_GUARD_TRUE")
        self.assertTrue(ev["exact_observation"]["right"]["matches"])
        # #29 conformance contract: per-step rejection with unchanged state allowed + retry was applied once -> CONFORMS!
        self.assertEqual(ev["conformance_semantics"]["left"]["status"], "CONFORMS")
        self.assertEqual(ev["conformance_semantics"]["right"]["status"], "CONFORMS")

        # 2. Serial `trace refine` on the exact same recorded JSONL agrees: left = REJECTION_GUARD_TRUE, right = CONFORMS
        tr_left = run_xiryu(
            "trace", "refine", "--domain", "workflow", "--jsonl", "--json",
            str(PAYMENT_SPEC), str(PAYMENT_OBS), str(trace_jsonl),
        )
        self.assertEqual(tr_left.returncode, 1, tr_left.stdout + tr_left.stderr)
        tr_left_doc = json.loads(tr_left.stdout)
        self.assertEqual(tr_left_doc["status"], "REFINEMENT_VIOLATED")
        self.assertEqual(tr_left_doc["traces"][0]["reason_code"], "REJECTION_GUARD_TRUE")

        tr_right = run_xiryu(
            "trace", "refine", "--domain", "workflow", "--jsonl", "--json",
            str(new_pay), str(PAYMENT_OBS), str(trace_jsonl),
        )
        self.assertEqual(tr_right.returncode, 0, tr_right.stdout + tr_right.stderr)
        self.assertEqual(json.loads(tr_right.stdout)["status"], "CONFORMS")

        # 3. Direct `#29` `conformance --domain workflow` on the 1-retry impl against the 2-retry spec -> CONFORMS!
        cf_once = run_xiryu(
            "conformance", "--domain", "workflow", "--json",
            "--episodes", "6", "--depth", "8", "--seed", "1",
            str(PAYMENT_SPEC), str(PAYMENT_OBS),
            "--cmd", _cmd(sys.executable, self.payment_impl, "1"),
        )
        self.assertEqual(cf_once.returncode, 0, cf_once.stdout + cf_once.stderr)
        cf_once_doc = json.loads(cf_once.stdout)
        self.assertEqual(cf_once_doc["status"], "CONFORMS")
        self.assertEqual(cf_once_doc["spec_domain"], "workflow")
        self.assertEqual(cf_once_doc["translation_validation"]["status"], "PASS")
        self.assertTrue(cf_once_doc["translation_validation"]["transitions_included"])
        self.assertEqual(cf_once_doc["action_name_mapping"]["retry_gateway_timeout"], "act_retry_gateway_timeout")

        # 4. Direct `#29` `conformance --domain workflow` on reject_all impl -> CONFORMANCE_VIOLATED (NEVER_APPLIED)!
        cf_never = run_xiryu(
            "conformance", "--domain", "workflow", "--json",
            "--episodes", "6", "--depth", "8", "--seed", "1",
            str(PAYMENT_SPEC), str(PAYMENT_OBS),
            "--cmd", _cmd(sys.executable, self.payment_impl, "1", "reject_all"),
        )
        self.assertEqual(cf_never.returncode, 1, cf_never.stdout + cf_never.stderr)
        cf_never_doc = json.loads(cf_never.stdout)
        self.assertEqual(cf_never_doc["status"], "CONFORMANCE_VIOLATED")
        self.assertEqual(cf_never_doc["violation"]["reason_code"], "NEVER_APPLIED")

        # 5. Distinguish + replay on reject_all impl -> MISMATCH_BOTH (exit 1) and NEVER_APPLIED in conformance_semantics!
        code_n, doc_n, _ = self.run_dist_json(
            "--domain", "workflow",
            "--compare", str(new_pay),
            "--cmd", _cmd(sys.executable, self.payment_impl, "1", "reject_all"),
            str(PAYMENT_SPEC),
            str(PAYMENT_OBS),
        )
        self.assertEqual((code_n, doc_n["status"]), (1, "REPLAY_MISMATCH"))
        self.assertEqual(doc_n["replay"]["status"], "MISMATCH_BOTH")
        self.assertEqual(doc_n["replay"]["evaluation"]["conformance_semantics"]["left"]["reason_code"], "NEVER_APPLIED")
        self.assertEqual(doc_n["replay"]["evaluation"]["conformance_semantics"]["right"]["reason_code"], "NEVER_APPLIED")

    def test_declarative_conformance_ambiguous_names_steps0_and_python_domain_rejected(self):
        # steps 0 declarative spec still runs 1-step DRAT TV covering transitions!
        s0 = self.write(
            "s0.dsl",
            "mode bmc\nsteps 0\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n",
        )
        s0_obs = self.write("s0_obs.toml", 'schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n')
        plan = {
            "handshake": [{"protocol": "xiryu-stdio/v1", "env": [], "parallel": False}],
            "reset": [{"state": {"x": False}}],
            "step": [{"outcome": "applied", "state": {"x": True}}, {"outcome": "rejected", "state": {"x": True}}],
        }
        p = run_xiryu(
            "conformance", "--domain", "protocol", "--json", "--episodes", "1", "--depth", "2",
            str(s0), str(s0_obs), "--cmd", self.scripted_cmd(plan),
        )
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        doc = json.loads(p.stdout)
        self.assertEqual(doc["status"], "CONFORMS")
        self.assertTrue(doc["translation_validation"]["transitions_included"])

        # Ambiguous action name (`go` vs `act_go`) fails closed with exit 2.
        ambig = self.write(
            "ambig.dsl",
            "mode bmc\nsteps 2\nvar x\ninit not x\naction go: not x => next.x\naction act_go: false => next.x\nforbid false\n",
        )
        p_amb = run_xiryu(
            "conformance", "--domain", "protocol", "--episodes", "1", "--depth", "1",
            str(ambig), str(s0_obs), "--cmd", self.scripted_cmd(plan),
        )
        self.assertEqual(p_amb.returncode, 2)
        self.assertIn("ambiguous", p_amb.stderr)

        # Python DSFL rejected with exit 2.
        p_py = run_xiryu(
            "conformance", "--domain", "approval_flow", str(s0), str(s0_obs), "--cmd", self.scripted_cmd(plan)
        )
        self.assertEqual(p_py.returncode, 2)
        self.assertIn("ERROR", p_py.stderr)

    # ------------------------------------------------------------------ Criterion 5: replay verdicts, protocol errors, mismatch
    def test_replay_booking_correct_vs_guard_bug_and_deadlock(self):
        code_ok, doc_ok, _ = self.run_dist_json(
            "--mutant", "M1",
            "--cmd", _cmd(sys.executable, BOOKING_IMPL, "correct"),
            str(BOOKING_SPEC), str(BOOKING_OBS),
        )
        self.assertEqual((code_ok, doc_ok["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(doc_ok["model"]["input_sequence"], ["close", "book"])
        self.assertEqual(doc_ok["replay"]["status"], "MATCHES_LEFT")
        self.assertEqual(doc_ok["replay"]["evaluation"]["conformance_semantics"]["left"]["status"], "CONFORMS")
        self.assertEqual(doc_ok["replay"]["evaluation"]["conformance_semantics"]["right"]["reason_code"], "NEVER_APPLIED")

        code_bug, doc_bug, _ = self.run_dist_json(
            "--mutant", "M1",
            "--cmd", _cmd(sys.executable, BOOKING_IMPL, "guard_bug"),
            str(BOOKING_SPEC), str(BOOKING_OBS),
        )
        self.assertEqual((code_bug, doc_bug["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(doc_bug["replay"]["status"], "MATCHES_RIGHT")
        self.assertEqual(doc_bug["replay"]["evaluation"]["conformance_semantics"]["left"]["reason_code"], "GUARD_FALSE")
        self.assertEqual(doc_bug["replay"]["evaluation"]["conformance_semantics"]["right"]["status"], "CONFORMS")

        code_dl, doc_dl, _ = self.run_dist_json(
            "--mutant", "M1",
            "--cmd", _cmd(sys.executable, BOOKING_IMPL, "deadlock"),
            str(BOOKING_SPEC), str(BOOKING_OBS),
        )
        self.assertEqual((code_dl, doc_dl["status"]), (1, "REPLAY_MISMATCH"))
        self.assertEqual(doc_dl["replay"]["status"], "MISMATCH_BOTH")

    def test_replay_protocol_errors_and_response_mismatches(self):
        hs_ok = {"protocol": "xiryu-stdio/v1", "env": ["close"], "parallel": False}
        s3_open = {"phase": "OPEN", "capacity": 3, "bookings": [], "log": []}
        s3_closed = {"phase": "CLOSED", "capacity": 3, "bookings": [], "log": []}

        # Protocol errors -> exit 2 (fail closed, empty stdout)
        proto_cases = [
            ("wrong_proto", {"handshake": [{"protocol": "xiryu-stdio/v99", "env": [], "parallel": False}]}),
            ("malformed_json", {"handshake": ["__RAW__not-json"]}),
            ("bad_outcome", {"handshake": [hs_ok], "reset": [{"state": s3_open}], "step": [{"outcome": "bogus", "state": s3_closed}]}),
            ("early_exit", {"handshake": [hs_ok], "reset": ["__EXIT__"]}),
            ("nonzero_exit", {"handshake": [hs_ok], "reset": [{"state": s3_open}], "step": [
                {"outcome": "applied", "state": s3_closed},
                {"outcome": "rejected", "state": s3_closed},
            ], "__exit__": 1}),
            ("trailing_stdout", {"handshake": [hs_ok], "reset": [{"state": s3_open}], "step": [
                {"outcome": "applied", "state": s3_closed},
                {"outcome": "rejected", "state": s3_closed},
            ], "__trail__": True}),
            ("timeout", {"handshake": ["__SLEEP__"]}),
        ]
        for label, plan in proto_cases:
            with self.subTest(proto_error=label):
                extra = ["--timeout", "0.3"] if label == "timeout" else []
                code, _, err = self.run_dist_json(
                    "--mutant", "M1", *extra,
                    "--cmd", self.scripted_cmd(plan),
                    str(BOOKING_SPEC), str(BOOKING_OBS),
                )
                self.assertEqual(code, 2, f"{label}: {err}")
                self.assertIn("[xiryu] ERROR:", err)

        # Response mismatch: wrong state on step 2 (neither 3 nor 2 seats -> 1 seat) -> exit 1 (REPLAY_MISMATCH)
        plan_wrong_state = {
            "handshake": [hs_ok],
            "reset": [{"state": s3_open}],
            "step": [
                {"outcome": "applied", "state": s3_closed},
                {"outcome": "applied", "state": {"phase": "CLOSED", "capacity": 3, "bookings": ["a", "b"], "log": []}},
            ],
        }
        code_ws, doc_ws, _ = self.run_dist_json(
            "--mutant", "M1", "--cmd", self.scripted_cmd(plan_wrong_state), str(BOOKING_SPEC), str(BOOKING_OBS)
        )
        self.assertEqual((code_ws, doc_ws["status"]), (1, "REPLAY_MISMATCH"))
        self.assertEqual(doc_ws["replay"]["status"], "MISMATCH_BOTH")
        self.assertEqual(doc_ws["replay"]["reason_code"], "RESPONSE_MISMATCH")

        # Response mismatch: outcome == "error" -> exit 1 (IMPLEMENTATION_ERROR)
        plan_err = {
            "handshake": [hs_ok],
            "reset": [{"state": s3_open}],
            "step": [{"outcome": "error", "detail": "boom"}],
        }
        code_er, doc_er, _ = self.run_dist_json(
            "--mutant", "M1", "--cmd", self.scripted_cmd(plan_err), str(BOOKING_SPEC), str(BOOKING_OBS)
        )
        self.assertEqual((code_er, doc_er["status"]), (1, "REPLAY_MISMATCH"))
        self.assertEqual(doc_er["replay"]["reason_code"], "IMPLEMENTATION_ERROR")

        # Response mismatch: rejected with changed state -> exit 1 (REJECTED_STATE_CHANGED)
        plan_rej_chg = {
            "handshake": [hs_ok],
            "reset": [{"state": s3_open}],
            "step": [
                {"outcome": "applied", "state": s3_closed},
                {"outcome": "rejected", "state": {"phase": "CLOSED", "capacity": 3, "bookings": ["a"], "log": []}},
            ],
        }
        code_rc, doc_rc, _ = self.run_dist_json(
            "--mutant", "M1", "--cmd", self.scripted_cmd(plan_rej_chg), str(BOOKING_SPEC), str(BOOKING_OBS)
        )
        self.assertEqual((code_rc, doc_rc["status"]), (1, "REPLAY_MISMATCH"))
        self.assertEqual(doc_rc["replay"]["reason_code"], "REJECTED_STATE_CHANGED")

        # Projection failure (unmapped field) -> exit 5 (INVALID_TRACE)
        plan_unmapped = {
            "handshake": [hs_ok],
            "reset": [{"state": {**s3_open, "extra_unmapped": 42}}],
        }
        code_it, doc_it, _ = self.run_dist_json(
            "--mutant", "M1", "--cmd", self.scripted_cmd(plan_unmapped), str(BOOKING_SPEC), str(BOOKING_OBS)
        )
        self.assertEqual((code_it, doc_it["status"]), (5, "INVALID_TRACE"))
        self.assertEqual(doc_it["replay"]["status"], "INVALID_TRACE")
        self.assertEqual(doc_it["replay"]["reason_code"], "UNMAPPED_FIELD")

    def test_step0_initial_divergence_and_human_text_separation(self):
        left = self.write("init_f.xry", "mode bmc\nsteps 2\nvar x\ninit not x\naction flip: true => next.x\nforbid false\n")
        right = self.write("init_t.xry", "mode bmc\nsteps 2\nvar x\ninit x\naction flip: true => next.x\nforbid false\n")
        obs = self.write("init_obs.toml", 'schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n')
        hs = {"protocol": "xiryu-stdio/v1", "env": [], "parallel": False}

        code_l, doc_l, _ = self.run_dist_json(
            "--compare", str(right),
            "--cmd", self.scripted_cmd({"handshake": [hs], "reset": [{"state": {"x": False}}]}),
            str(left), str(obs),
        )
        self.assertEqual((code_l, doc_l["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(doc_l["model"]["diverging_step"], 0)
        self.assertEqual(doc_l["model"]["input_sequence"], [])
        self.assertEqual(doc_l["replay"]["status"], "MATCHES_LEFT")

        # Human text output separates Model, Replay, Exact observation, and Conformance semantics.
        proc = run_xiryu(
            "distinguish", "--mutant", "M1",
            "--cmd", _cmd(sys.executable, BOOKING_IMPL, "correct"),
            str(BOOKING_SPEC), str(BOOKING_OBS),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[distinguish] Model: DISTINGUISHED", proc.stdout)
        self.assertIn("[distinguish] Replay: MATCHES_LEFT", proc.stdout)
        self.assertIn("[distinguish] Exact observation:", proc.stdout)
        self.assertIn("[distinguish] Conformance semantics:", proc.stdout)
        self.assertIn("[xiryu] Scope:", proc.stdout)

    def test_dsl_role_qualified_conformance_roles_and_invalid_role_fail_closed(self):
        # Regression #63.5: role-qualified DSL transitions inherit `#: x.conformance.role:` and
        # invalid role values fail closed (exit 2).
        wf1 = self.write(
            "wf_env1.dsl",
            """mode bmc
horizon 2
states open, closed
initial open
flags done
roles ops
user alice: ops
user bob: ops
#: x.conformance.role: env
transition close: open -> closed by ops set done
forbid false
""",
        )
        wf2 = self.write(
            "wf_env2.dsl",
            """mode bmc
horizon 2
states open, closed
initial open
flags done
roles ops
user alice: ops
user bob: ops
#: x.conformance.role: env
transition close: open -> closed by ops when false set done
forbid false
""",
        )
        obs = self.write(
            "wf_env_obs.toml",
            """schema = "xiryu-obs/v1"
[map]
state = "$.state"
done = "$.done"
""",
        )
        code, doc, raw = self.run_dist_json(
            "--domain", "workflow", "--compare", str(wf2), str(wf1), str(obs),
        )
        self.assertEqual(code, 3, raw)
        self.assertEqual(doc["status"], "NO_DIFFERENCE")
        self.assertEqual(doc["roles"]["close by alice"], "env")
        self.assertEqual(doc["roles"]["close by bob"], "env")
        self.assertEqual(doc["model"]["reason_code"], "UNDRIVEN_ENV_ONLY")

        # Invalid role annotation on a role-qualified transition must fail closed (exit 2).
        wf_bogus = self.write(
            "wf_bogus.dsl",
            """mode bmc
horizon 2
states open, closed
initial open
flags done
roles ops
user alice: ops
user bob: ops
#: x.conformance.role: bogus_invalid_role
transition close: open -> closed by ops set done
forbid false
""",
        )
        proc = run_xiryu(
            "distinguish", "--domain", "workflow", "--compare", str(wf2), "--json", str(wf_bogus), str(obs),
        )
        self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)
        self.assertIn("bogus_invalid_role", proc.stderr)


if __name__ == "__main__":
    unittest.main()
