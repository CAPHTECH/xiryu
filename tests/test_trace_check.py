"""Tests for the `.xry` trace conformance checker: `xiryu trace check` (native since Issue #137 P4b; the command
line tests run the native binary) and the pure-Python `trace_check` module that `check --json` still replays
counterexamples with (the in-process tests). tests/golden/trace.*.json pins the native output to what the Python
implementation printed."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO
from native_cli import native_xiryu

FORGE_DIR = REPO / "xiryu-forge"
if str(FORGE_DIR) not in sys.path:
    sys.path.insert(0, str(FORGE_DIR))

import bmc_compiler as bc
import domain_tv
import runner
import trace_check


def _run_trace_cli(
    spec_text: str | Path,
    trace_input: str | bytes | Path,
    *extra_args: str,
    use_stdin_trace: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        if isinstance(spec_text, Path):
            spec_arg = str(spec_text)
        else:
            sp = tmp_path / "spec.xry"
            sp.write_text(spec_text, encoding="utf-8")
            spec_arg = str(sp)

        stdin_bytes: bytes | None = None
        if use_stdin_trace:
            trace_arg = "-"
            stdin_bytes = trace_input if isinstance(trace_input, bytes) else trace_input.encode("utf-8")
        elif isinstance(trace_input, Path):
            trace_arg = str(trace_input)
        else:
            tp = tmp_path / "trace.dat"
            if isinstance(trace_input, bytes):
                tp.write_bytes(trace_input)
            else:
                tp.write_text(trace_input, encoding="utf-8")
            trace_arg = str(tp)

        return subprocess.run(
            [str(native_xiryu()), "trace", "check", spec_arg, trace_arg, *extra_args],
            cwd=str(REPO),
            input=stdin_bytes,
            capture_output=True,
            timeout=30,
        )


WORKFLOW_SPEC = """\
mode bmc
steps 3
enum st = draft | submitted | paid
var mgr_ok
init st == draft and not mgr_ok
action submit: st == draft => next.st == submitted and not next.mgr_ok
action approve: st == submitted => next.st == paid and next.mgr_ok
action pay_unapproved: st == submitted => next.st == paid and not next.mgr_ok
invariant st == paid -> mgr_ok
"""


class TraceCheckCoreTest(unittest.TestCase):
    def test_conforming_expect_violation_and_no_check_init(self):
        good = {
            "steps": [
                {"state": {"st": "draft", "mgr_ok": False}},
                {"action": "submit", "state": {"st": "submitted", "mgr_ok": False}},
                {"action": "approve", "state": {"st": "paid", "mgr_ok": True}},
            ],
            "loop_start": None,
        }
        rep = trace_check.check_trace(WORKFLOW_SPEC, json.dumps(good))
        self.assertEqual(rep["schema"], "xiryu-trace-check/v1")
        self.assertEqual(rep["status"], "CONFORMS")
        self.assertEqual(rep["exit_code"], 0)
        self.assertTrue(rep["check_init"])
        self.assertFalse(rep["action_inference_used"])
        self.assertEqual(rep["liveness"], "not_applicable")
        self.assertEqual([s["inferred"] for s in rep["steps"]], [False, False, False])

        # --expect-violation flips CONFORMS -> exit 1
        rep_ev = trace_check.check_trace(WORKFLOW_SPEC, json.dumps(good), expect_violation=True)
        self.assertEqual(rep_ev["status"], "CONFORMS")
        self.assertEqual(rep_ev["exit_code"], 1)

        # --no-check-init skips init, keeps assume
        spec_assume = "mode bmc\nsteps 1\nvar x\nvar y\ninit x and y\nassume y\naction step: true => next.x == x\nforbid not x\n"
        bad_init_ok_assume = {"steps": [{"state": {"x": False, "y": True}}]}
        rep_init_fail = trace_check.check_trace(spec_assume, json.dumps(bad_init_ok_assume))
        self.assertEqual(rep_init_fail["exit_code"], 5)
        self.assertEqual(rep_init_fail["reason_code"], "INIT_VIOLATED")

        rep_no_init = trace_check.check_trace(spec_assume, json.dumps({"steps": [{"state": {"x": True, "y": True}}]}), check_init=False)
        self.assertEqual(rep_no_init["exit_code"], 0)
        self.assertFalse(rep_no_init["check_init"])

        # Mid-start allowed via `--no-check-init`, still fails if `assume` is violated
        rep_no_init_assume = trace_check.check_trace(
            spec_assume, json.dumps({"steps": [{"state": {"x": True, "y": False}}]}), check_init=False
        )
        self.assertEqual(rep_no_init_assume["exit_code"], 5)
        self.assertEqual(rep_no_init_assume["reason_code"], "ASSUME_VIOLATED")

        # CLI checks check_init=false in stdout text and JSON
        proc = _run_trace_cli(
            WORKFLOW_SPEC,
            json.dumps({"steps": [{"state": {"st": "submitted", "mgr_ok": False}}]}),
            "--no-check-init",
            "--json-out",
            "-",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout.decode("utf-8"))
        self.assertFalse(data["check_init"])
        proc_txt = _run_trace_cli(
            WORKFLOW_SPEC,
            json.dumps({"steps": [{"state": {"st": "submitted", "mgr_ok": False}}]}),
            "--no-check-init",
        )
        self.assertIn("check_init=false", proc_txt.stdout.decode("utf-8"))

    def test_safety_violation_mid_trace_and_include_positions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "props.xry").write_text(
                "\n".join([
                    "invariant st == paid -> mgr_ok",
                    "forbid st == paid and not mgr_ok",
                ]) + "\n",
                encoding="utf-8",
            )
            main_xry = "\n".join([
                "mode bmc",
                "steps 3",
                "enum st = draft | submitted | paid",
                "var mgr_ok",
                "init st == draft and not mgr_ok",
                "action submit: st == draft => next.st == submitted and not next.mgr_ok",
                "action bad_pay: st == submitted => next.st == paid and not next.mgr_ok",
                "action fix: st == paid => next.mgr_ok",
                "include props.xry",
            ]) + "\n"
            trace_obj = {
                "steps": [
                    {"state": {"st": "draft", "mgr_ok": False}},
                    {"action": "submit", "state": {"st": "submitted", "mgr_ok": False}},
                    {"action": "bad_pay", "state": {"st": "paid", "mgr_ok": False}},
                    {"action": "fix", "state": {"st": "paid", "mgr_ok": True}},
                ]
            }
            rep = trace_check.check_trace(
                main_xry, json.dumps(trace_obj), base_dir=root, source_name="main.xry"
            )
            self.assertEqual(rep["status"], "PROPERTY_VIOLATED")
            self.assertEqual(rep["exit_code"], 1)
            self.assertEqual(rep["first_bad_step"], 2)
            vprops = rep["violated_properties"]
            self.assertEqual(len(vprops), 2)
            self.assertEqual(vprops[0]["positional_id"], "F1")
            self.assertEqual(vprops[0]["kind"], "invariant")
            self.assertEqual(vprops[0]["index"], 0)
            self.assertEqual(vprops[0]["file"], "props.xry")
            self.assertEqual(vprops[0]["line"], 1)
            self.assertEqual(vprops[1]["positional_id"], "F2")
            self.assertEqual(vprops[1]["kind"], "forbid")
            self.assertEqual(vprops[1]["index"], 1)
            self.assertEqual(vprops[1]["file"], "props.xry")
            self.assertEqual(vprops[1]["line"], 2)

            rep_ev = trace_check.check_trace(
                main_xry, json.dumps(trace_obj), base_dir=root, source_name="main.xry", expect_violation=True
            )
            self.assertEqual(rep_ev["exit_code"], 0)

    def test_ltl_prefix_lasso_and_always_eventually_witness_semantics(self):
        ltl_spec = """\
mode ltl_complete
steps 2
var req
var ack
init req and not ack
action send: req and not ack => next.req and next.ack
action keep: true => next.req == req and next.ack == ack
weak_fair keep
eventually ack
always_eventually req -> ack
"""
        # Finite prefix without loop_start -> CONFORMS (exit 0) even when unreached
        prefix = {"steps": [{"state": {"req": True, "ack": False}}, {"state": {"req": True, "ack": False}}]}
        rep_p = trace_check.check_trace(ltl_spec, json.dumps(prefix))
        self.assertEqual(rep_p["status"], "CONFORMS")
        self.assertEqual(rep_p["exit_code"], 0)
        self.assertEqual(rep_p["liveness"], "not_checked")

        # LTL without loop_start + --expect-violation -> exit 2
        proc_err = _run_trace_cli(ltl_spec, json.dumps(prefix), "--expect-violation")
        self.assertEqual(proc_err.returncode, 2)

        # Closed fair lasso that never reaches ack -> PROPERTY_VIOLATED (liveness="violated")
        bad_lasso = {
            "steps": [
                {"state": {"req": True, "ack": False}},
                {"state": {"req": True, "ack": False}},
                {"state": {"req": True, "ack": False}},
            ],
            "loop_start": 1,
        }
        rep_v = trace_check.check_trace(ltl_spec, json.dumps(bad_lasso))
        self.assertEqual(rep_v["status"], "PROPERTY_VIOLATED")
        self.assertEqual(rep_v["exit_code"], 1)
        self.assertIsNone(rep_v["first_bad_step"])
        self.assertEqual(rep_v["liveness"], "violated")
        self.assertEqual(rep_v["lasso_loop_start"], 1)
        self.assertEqual(rep_v["lasso_closure_step"], 2)
        self.assertEqual([p["positional_id"] for p in rep_v["violated_properties"]], ["E1", "AE1"])
        self.assertIsNone(rep_v["violated_properties"][0]["witness_trigger_step"])
        self.assertEqual(rep_v["violated_properties"][1]["witness_trigger_step"], 0)

        # Closed fair lasso reaching ack inside cycle (req true at step 0, ack becomes true at step 2 before looping 1->2->3=1)
        ae_spec = """\
mode ltl_complete
steps 2
var req
var ack
init req and not ack
action step1: not ack => next.req and next.ack
action step2: ack => next.req and not next.ack
weak_fair step1
weak_fair step2
always_eventually req -> ack
"""
        good_lasso = {
            "steps": [
                {"state": {"req": True, "ack": False}},
                {"state": {"req": True, "ack": True}},
                {"state": {"req": True, "ack": False}},
            ],
            "loop_start": 0,
        }
        rep_sat = trace_check.check_trace(ae_spec, json.dumps(good_lasso))
        self.assertEqual(rep_sat["status"], "CONFORMS")
        self.assertEqual(rep_sat["liveness"], "satisfied")
        self.assertEqual(rep_sat["exit_code"], 0)
        self.assertEqual(trace_check.check_trace(ae_spec, json.dumps(good_lasso), expect_violation=True)["exit_code"], 1)

        # Violated when t0 >= loop_start AND goal never holds in [loop_start..N]:
        # Cycle stays ack=False at steps 2..3 (loop_start=2) while req=True at step 2
        ae_fail_spec = """\
mode ltl_complete
steps 2
var req
var ack
init not req and ack
action drop_ack: true => next.req and not next.ack
action hold: true => next.req == req and next.ack == ack
fair hold
always_eventually req -> ack
"""
        fail_lasso = {
            "steps": [
                {"state": {"req": False, "ack": True}},
                {"state": {"req": False, "ack": True}},
                {"state": {"req": True, "ack": False}},
                {"state": {"req": True, "ack": False}},
            ],
            "loop_start": 2,
        }
        rep_ae_fail = trace_check.check_trace(ae_fail_spec, json.dumps(fail_lasso))
        self.assertEqual(rep_ae_fail["status"], "PROPERTY_VIOLATED")
        self.assertEqual(rep_ae_fail["violated_properties"][0]["witness_trigger_step"], 2)

        # `eventually` satisfied strictly BEFORE loop_start (prefix only) -> CONFORMS (satisfied)
        ev_prefix_spec = """\
mode ltl_complete
steps 2
var ok
init ok
action drop: ok => not next.ok
action stay: not ok => not next.ok
eventually ok
"""
        ev_prefix_trace = {
            "steps": [{"state": {"ok": True}}, {"state": {"ok": False}}, {"state": {"ok": False}}],
            "loop_start": 1,
        }
        rep_ev_pre = trace_check.check_trace(ev_prefix_spec, json.dumps(ev_prefix_trace))
        self.assertEqual(rep_ev_pre["status"], "CONFORMS")
        self.assertEqual(rep_ev_pre["liveness"], "satisfied")

        # `always_eventually` satisfied by cycle wrap (`goal` holds at loop step 2 BEFORE `t0=3` within loop 1..4)
        ae_wrap_spec = """\
mode ltl_complete
steps 4
var trig
var goal
init not trig and not goal
action to_goal: not trig and not goal => not next.trig and next.goal
action to_trig: not trig and goal => next.trig and not next.goal
action reset: trig and not goal => not next.trig and not next.goal
action idle: not trig and not goal => not next.trig and not next.goal
always_eventually trig -> goal
"""
        ae_wrap_trace = {
            "steps": [
                {"state": {"trig": False, "goal": False}},
                {"action": "idle", "state": {"trig": False, "goal": False}},
                {"action": "to_goal", "state": {"trig": False, "goal": True}},
                {"action": "to_trig", "state": {"trig": True, "goal": False}},
                {"action": "reset", "state": {"trig": False, "goal": False}},
            ],
            "loop_start": 1,
        }
        rep_wrap = trace_check.check_trace(ae_wrap_spec, json.dumps(ae_wrap_trace))
        self.assertEqual(rep_wrap["status"], "CONFORMS")
        self.assertEqual(rep_wrap["liveness"], "satisfied")


class FairnessAndFireablePerformanceTest(unittest.TestCase):
    def test_fairness_long_lasso_ambiguity_unfair_and_budget(self):
        spec = """\
mode ltl_complete
steps 1
var tick
init not tick
action a_fast: true => next.tick <-> not tick
action b_fair: true => next.tick <-> not tick
fair b_fair
eventually tick and not tick
"""
        # 2,050 transitions (> 2000), explicit a_fast everywhere except last step (must pick b_fair at last step without hitting recursion limit)
        steps = [{"state": {"tick": False}}]
        for t in range(1, 2051):
            st = {"tick": (t % 2 == 1)}
            if t < 2050:
                steps.append({"action": "a_fast", "state": st})
            else:
                steps.append({"state": st})
        rep = trace_check.check_trace(spec, json.dumps({"steps": steps, "loop_start": 0}))
        self.assertEqual(rep["status"], "PROPERTY_VIOLATED")
        self.assertEqual(rep["fairness_outcome"], "fair")
        self.assertEqual(rep["steps"][1]["action"], "a_fast")
        self.assertFalse(rep["steps"][1]["inferred"])
        self.assertEqual(rep["steps"][2050]["action"], "b_fair")
        self.assertTrue(rep["steps"][2050]["inferred"])

        # Explicit wrong action on loop is NOT overwritten -> UNFAIR_LASSO (exit 5)
        unfair_trace = {
            "steps": [
                {"state": {"tick": False}},
                {"action": "a_fast", "state": {"tick": True}},
                {"action": "a_fast", "state": {"tick": False}},
            ],
            "loop_start": 0,
        }
        rep_unfair = trace_check.check_trace(spec, json.dumps(unfair_trace))
        self.assertEqual(rep_unfair["status"], "INVALID_TRACE")
        self.assertEqual(rep_unfair["exit_code"], 5)
        self.assertEqual(rep_unfair["reason_code"], "UNFAIR_LASSO")
        self.assertEqual(rep_unfair["fairness_outcome"], "no_assignment")

        # Budget exhaustion -> exit 2 (XiryuError, no JSON written)
        budget_spec = """\
mode ltl_complete
steps 1
var tick
init not tick
action b1: true => next.tick <-> not tick
action b2: true => next.tick <-> not tick
fair b1
fair b2
eventually tick and not tick
"""
        budget_trace = json.dumps({
            "steps": [{"state": {"tick": False}}, {"state": {"tick": True}}, {"state": {"tick": False}}],
            "loop_start": 0,
        })
        with mock.patch("trace_check.FAIRNESS_MAX_NODES", 2):
            with self.assertRaises(runner.XiryuError):
                trace_check.check_trace(budget_spec, budget_trace)

    def test_strong_fair_compassion_inference_unfair_and_vacuous(self):
        sf_spec = """\
mode ltl_complete
steps 1
var en
init en
action a: true => next.en == en
action b: en => next.en == en
strong_fair b
eventually not en
"""
        # Enabled `b` everywhere on loop, explicit `a` -> UNFAIR_LASSO
        tr_exp = {
            "steps": [{"state": {"en": True}}, {"action": "a", "state": {"en": True}}],
            "loop_start": 0,
        }
        rep_exp = trace_check.check_trace(sf_spec, json.dumps(tr_exp))
        self.assertEqual(rep_exp["reason_code"], "UNFAIR_LASSO")

        # Omitted action with `b` enabled -> infers `b` to satisfy `strong_fair b`
        tr_inf = {
            "steps": [{"state": {"en": True}}, {"state": {"en": True}}],
            "loop_start": 0,
        }
        rep_inf = trace_check.check_trace(sf_spec, json.dumps(tr_inf))
        self.assertEqual(rep_inf["fairness_outcome"], "fair")
        self.assertEqual(rep_inf["steps"][1]["action"], "b")
        self.assertTrue(rep_inf["steps"][1]["inferred"])

        # Loop where `b` guard (`en`) is False everywhere -> `a` satisfies compassion vacuously
        sf_vac_spec = """\
mode ltl_complete
steps 1
var en
init not en
action a: true => next.en == en
action b: en => next.en == en
strong_fair b
eventually en
"""
        tr_vac = {
            "steps": [{"state": {"en": False}}, {"action": "a", "state": {"en": False}}],
            "loop_start": 0,
        }
        rep_vac = trace_check.check_trace(sf_vac_spec, json.dumps(tr_vac))
        self.assertEqual(rep_vac["fairness_outcome"], "fair")
        self.assertEqual(rep_vac["status"], "PROPERTY_VIOLATED")

    def test_havoc_fireable_and_20_var_iff_chain_performance(self):
        # `int c 0..2`, `int p 0..9`, `havoc(p)`: c == 2 -> DEADLOCKED_ACTION without budget exhaustion
        havoc_spec = """\
mode bmc
steps 1
int c 0..2
int p 0..9
init c == 2 and p == 0
action inc: true => next.c == c + 1 and havoc(p)
forbid c == 0
"""
        bad_tr = {"steps": [{"state": {"c": 2, "p": 0}}, {"action": "inc", "state": {"c": 2, "p": 5}}]}
        rep = trace_check.check_trace(havoc_spec, json.dumps(bad_tr))
        self.assertEqual(rep["exit_code"], 5)
        self.assertEqual(rep["reason_code"], "DEADLOCKED_ACTION")
        self.assertEqual(rep["diagnostic"]["guard_holds"], True)
        self.assertEqual(rep["diagnostic"]["fireable"], False)

        # 20-variable `<->` / bool `==` chain -> `< 10 ms` per fireable check (both SAT and UNSAT)
        n = 20
        decls = "\n".join(f"var b{i}" for i in range(n))
        chain_links = " and ".join(f"(next.b{i} <-> next.b{i + 1})" if i % 2 == 0 else f"(next.b{i} == next.b{i + 1})" for i in range(n - 1))
        spec_chain = (
            f"mode bmc\nsteps 1\n{decls}\ninit not b0\n"
            f"action step_sat: not b0 => {chain_links} and next.b0\n"
            f"action step_unsat: not b0 => {chain_links} and next.b0 and not next.b{n - 1}\n"
            "forbid false\n"
        )
        parsed_spec = bc.parse_spec(spec_chain)
        s0 = {f"b{i}": False for i in range(n)}
        act_sat, act_unsat = parsed_spec.actions

        t0 = time.perf_counter()
        self.assertTrue(trace_check._is_fireable(parsed_spec, (), s0, act_sat))
        self.assertFalse(trace_check._is_fireable(parsed_spec, (), s0, act_unsat))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms / 2.0, 10.0, f"20-var chain fireable took {elapsed_ms / 2.0:.2f} ms")

        # Trigger FIREABLE_MAX_TICKS budget exhaustion
        spec_bt_real = """\
mode bmc
steps 1
int a 0..2
int b 0..2
init a == 0 and b == 0
action step: true => (next.a == 0 or next.a == 1) and (next.b == 0 or next.b == 1) and (next.a != next.b)
forbid false
"""
        with mock.patch("trace_check.FIREABLE_MAX_TICKS", 1):
            with self.assertRaises(runner.XiryuError):
                trace_check.check_trace(
                    spec_bt_real,
                    json.dumps({"steps": [{"state": {"a": 0, "b": 0}}, {"action": "step", "state": {"a": 0, "b": 0}}]}),
                )

    def test_fireable_negated_unit_literal_pruning_and_negated_iff(self):
        # Negated unit literals (`next.c != 0 and next.c != 1` over `0..1`) -> DEADLOCKED_ACTION (`fireable=False`)
        spec_neg = """\
mode bmc
steps 1
int c 0..1
init c == 0
action dead_neg: true => next.c != 0 and next.c != 1
action ok_neg: true => next.c != 0
forbid false
"""
        rep_dn = trace_check.check_trace(
            spec_neg, json.dumps({"steps": [{"state": {"c": 0}}, {"action": "dead_neg", "state": {"c": 0}}]})
        )
        self.assertEqual(rep_dn["reason_code"], "DEADLOCKED_ACTION")
        self.assertFalse(rep_dn["diagnostic"]["fireable"])

        rep_on = trace_check.check_trace(
            spec_neg, json.dumps({"steps": [{"state": {"c": 0}}, {"action": "ok_neg", "state": {"c": 0}}]})
        )
        self.assertEqual(rep_on["reason_code"], "EFFECT_MISMATCH")
        self.assertTrue(rep_on["diagnostic"]["fireable"])

        # Negated compound `<->` (`not (next.a <-> next.b)`) in `_eval3_folded`
        spec_xor = """\
mode bmc
steps 1
var a
var b
init not a and not b
action dead_xor: true => (not (next.a <-> next.b)) and (next.a <-> next.b)
action ok_xor: true => not (next.a <-> next.b)
forbid false
"""
        rep_dx = trace_check.check_trace(
            spec_xor,
            json.dumps({"steps": [{"state": {"a": False, "b": False}}, {"action": "dead_xor", "state": {"a": False, "b": True}}]}),
        )
        self.assertEqual(rep_dx["reason_code"], "DEADLOCKED_ACTION")
        self.assertFalse(rep_dx["diagnostic"]["fireable"])

        rep_ox = trace_check.check_trace(
            spec_xor,
            json.dumps({"steps": [{"state": {"a": False, "b": False}}, {"action": "ok_xor", "state": {"a": True, "b": True}}]}),
        )
        self.assertEqual(rep_ox["reason_code"], "EFFECT_MISMATCH")
        self.assertTrue(rep_ox["diagnostic"]["fireable"])

        # Enum negated literal pruning (`next.e != a` shrinks `{a,b,c}` -> `{b,c}`; inverting would yield `{a}` & UNSAT!)
        spec_enum_neg = """\
mode bmc
steps 1
enum e = a | b | c
init e == a
action ok_neg_enum: true => next.e != a and next.e == b
forbid false
"""
        rep_en = trace_check.check_trace(
            spec_enum_neg,
            json.dumps({"steps": [{"state": {"e": "a"}}, {"action": "ok_neg_enum", "state": {"e": "a"}}]}),
        )
        self.assertEqual(rep_en["reason_code"], "EFFECT_MISMATCH")
        self.assertTrue(rep_en["diagnostic"]["fireable"])


class ReasonCodesAndModesTest(unittest.TestCase):
    def test_all_10_reason_codes_and_edge_before_later_assume(self):
        # 1. ASSUME_VIOLATED (step 0)
        s_asm = "mode bmc\nsteps 1\nvar x\ninit x\nassume x\naction a: x => next.x\nforbid false\n"
        self.assertEqual(trace_check.check_trace(s_asm, json.dumps({"steps": [{"state": {"x": False}}]}))["reason_code"], "ASSUME_VIOLATED")
        # 2. INIT_VIOLATED
        self.assertEqual(trace_check.check_trace("mode bmc\nsteps 1\nvar x\ninit x\naction a: true => true\nforbid false\n", json.dumps({"steps": [{"state": {"x": False}}]}))["reason_code"], "INIT_VIOLATED")
        # 3. GUARD_FALSE
        self.assertEqual(trace_check.check_trace("mode bmc\nsteps 1\nvar x\ninit x\naction a: not x => next.x\nforbid false\n", json.dumps({"steps": [{"state": {"x": True}}, {"action": "a", "state": {"x": True}}]}))["reason_code"], "GUARD_FALSE")
        # 4. DEADLOCKED_ACTION
        self.assertEqual(trace_check.check_trace("mode bmc\nsteps 1\nvar x\ninit x\naction a: x => next.x and not next.x\nforbid false\n", json.dumps({"steps": [{"state": {"x": True}}, {"action": "a", "state": {"x": True}}]}))["reason_code"], "DEADLOCKED_ACTION")
        # 5. EFFECT_MISMATCH
        self.assertEqual(trace_check.check_trace("mode bmc\nsteps 1\nvar x\ninit x\naction a: x => not next.x\nforbid false\n", json.dumps({"steps": [{"state": {"x": True}}, {"action": "a", "state": {"x": True}}]}))["reason_code"], "EFFECT_MISMATCH")
        # 6. NO_ENABLED_ACTION
        self.assertEqual(trace_check.check_trace("mode bmc\nsteps 1\nvar x\ninit x\naction a: not x => next.x\nforbid false\n", json.dumps({"steps": [{"state": {"x": True}}, {"state": {"x": True}}]}))["reason_code"], "NO_ENABLED_ACTION")
        # 7. DEADLOCKED_STATE
        self.assertEqual(trace_check.check_trace("mode bmc\nsteps 1\nvar x\ninit x\naction a: x => next.x and not next.x\nforbid false\n", json.dumps({"steps": [{"state": {"x": True}}, {"state": {"x": True}}]}))["reason_code"], "DEADLOCKED_STATE")
        # 8. NO_MATCHING_TRANSITION
        self.assertEqual(trace_check.check_trace("mode bmc\nsteps 1\nvar x\ninit x\naction a: x => not next.x\nforbid false\n", json.dumps({"steps": [{"state": {"x": True}}, {"state": {"x": True}}]}))["reason_code"], "NO_MATCHING_TRANSITION")
        # 9. LASSO_NOT_CLOSED
        s_ltl = "mode ltl\nsteps 1\nvar x\ninit x\naction a: true => not next.x\neventually x\n"
        self.assertEqual(trace_check.check_trace(s_ltl, json.dumps({"steps": [{"state": {"x": True}}, {"state": {"x": False}}], "loop_start": 0}))["reason_code"], "LASSO_NOT_CLOSED")
        # 10. UNFAIR_LASSO
        s_ltl_u = "mode ltl\nsteps 1\nvar x\ninit x\naction a: true => next.x\naction b: true => next.x\nfair b\neventually not x\n"
        self.assertEqual(trace_check.check_trace(s_ltl_u, json.dumps({"steps": [{"state": {"x": True}}, {"action": "a", "state": {"x": True}}], "loop_start": 0}))["reason_code"], "UNFAIR_LASSO")

        # Chronological priority: edge 0->1 failure beats step 2 `ASSUME_VIOLATED`
        s_chrono = "mode bmc\nsteps 2\nvar x\nvar ok\ninit x and ok\nassume ok\naction step: x => not next.x\nforbid false\n"
        tr_chrono = {
            "steps": [
                {"state": {"x": True, "ok": True}},
                {"action": "step", "state": {"x": True, "ok": True}},  # EFFECT_MISMATCH on step 1
                {"action": "step", "state": {"x": False, "ok": False}},  # ASSUME_VIOLATED on step 2
            ]
        }
        rep_c = trace_check.check_trace(s_chrono, json.dumps(tr_chrono))
        self.assertEqual(rep_c["invalid_step"], 1)
        self.assertEqual(rep_c["reason_code"], "EFFECT_MISMATCH")

    def test_trans_only_spec_behavior(self):
        trans_spec = """\
mode bmc
steps 2
int c 0..2
init c == 0
trans (c < 2 -> next.c == c + 1) and (c == 2 -> false)
forbid c == 2
"""
        ok_rep = trace_check.check_trace(trans_spec, json.dumps({"steps": [{"state": {"c": 0}}, {"state": {"c": 1}}]}))
        self.assertEqual(ok_rep["status"], "CONFORMS")
        self.assertFalse(ok_rep["action_inference_used"])
        self.assertEqual(ok_rep["steps"][1], {"index": 1, "action": None, "inferred": False})

        bad_match = trace_check.check_trace(trans_spec, json.dumps({"steps": [{"state": {"c": 0}}, {"state": {"c": 0}}]}))
        self.assertEqual(bad_match["reason_code"], "NO_MATCHING_TRANSITION")

        dead_spec = "mode bmc\nsteps 1\nvar x\ninit x\ntrans false\nforbid not x\n"
        bad_dead = trace_check.check_trace(dead_spec, json.dumps({"steps": [{"state": {"x": True}}, {"state": {"x": True}}]}))
        self.assertEqual(bad_dead["reason_code"], "DEADLOCKED_STATE")

        # Explicit action in trans-only -> exit 2
        with self.assertRaises(runner.XiryuError):
            trace_check.check_trace(trans_spec, json.dumps({"steps": [{"state": {"c": 0}}, {"action": "foo", "state": {"c": 1}}]}))

    def test_action_plus_trans_enforces_trans_on_explicit_and_inferred_edges(self):
        combo_spec = """\
mode bmc
steps 1
var x
var y
init not x and not y
action step: true => next.x and havoc(y)
trans next.y
forbid false
"""
        tr_bad = lambda act: json.dumps(
            {
                "steps": [
                    {"state": {"x": False, "y": False}},
                    ({"action": act, "state": {"x": True, "y": False}} if act else {"state": {"x": True, "y": False}}),
                ]
            }
        )
        rep_exp = trace_check.check_trace(combo_spec, tr_bad("step"))
        self.assertEqual(rep_exp["reason_code"], "EFFECT_MISMATCH")
        rep_inf = trace_check.check_trace(combo_spec, tr_bad(None))
        self.assertEqual(rep_inf["reason_code"], "NO_MATCHING_TRANSITION")


class CexAndErrorMatrixTest(unittest.TestCase):
    def test_from_cex_roundtrip_and_strict_grammar(self):
        # 1. All-false bools `(none)`, negative int `-2`, digit-starting enum `0_s`
        spec_all = """\
mode bmc
steps 2
var a
var b
int temp -2..1
enum dig = 0_s | 1_s
init not a and not b and temp == -2 and dig == 0_s
action step: temp == -2 => next.a and not next.b and next.temp == -1 and next.dig == 1_s
forbid a and dig == 1_s
"""
        # bool-only spec with `(none)`
        spec_bool = "mode bmc\nsteps 1\nvar a\nvar b\ninit not a and not b\naction flip: true => next.a\nforbid a\n"
        cex_bool = "[xiryu] Result: VIOLATION\nCounterexample Trace:\n  Step 0: (none)\n  Step 1: a\n[xiryu] Detail: failed\n"
        rep_b = trace_check.check_trace(spec_bool, cex_bool, fmt="cex")
        self.assertEqual(rep_b["status"], "PROPERTY_VIOLATED")
        self.assertTrue(rep_b["action_inference_used"])

        cex_mixed = "\n".join([
            "[xiryu] Result: VIOLATION",
            "Counterexample Trace:",
            "  Step 0: dig==0_s, temp==-2",
            "  Step 1: a, dig==1_s, temp==-1",
            "[xiryu] Detail: counterexample",
        ]) + "\n"
        rep_m = trace_check.check_trace(spec_all, cex_mixed, fmt="cex")
        self.assertEqual(rep_m["status"], "PROPERTY_VIOLATED")
        self.assertEqual(rep_m["first_bad_step"], 1)

        # LTL lasso CEX roundtrip
        spec_ltl = "mode ltl\nsteps 2\nvar ok\ninit not ok\naction loop: true => next.ok == ok\neventually ok\n"
        cex_ltl = "\n".join([
            "[xiryu] Result: VIOLATION",
            "Counterexample Trace:",
            "               Step 0: (none)",
            "  [LOOP START] Step 1: (none)",
            "               Step 2: (none)",
            "  ---> Step 2 equals Step 1: Steps 1..1 repeat forever (Liveness violated)",
        ]) + "\n"
        rep_l = trace_check.check_trace(spec_ltl, cex_ltl, fmt="cex")
        self.assertEqual(rep_l["status"], "PROPERTY_VIOLATED")
        self.assertEqual(rep_l["lasso_loop_start"], 1)

        # Malformed CEX matrix -> exit 2 regardless of --expect-violation
        bad_cex_cases = [
            "Counterexample Trace:\n  Step 0: (none)\n  Step 0: a\n",
            "Counterexample Trace:\n  Step 0: (none)\n  Step 2: a\n",
            "Counterexample Trace:\n  Step X: a\n",
            "[xiryu] Result: VERIFIED\nCounterexample Trace:\n  Step 0: (none)\n",
            "[xiryu] Assurance: tv\nCounterexample Trace:\n  Step 0: (none)\n",
            "Counterexample Trace:\n  Step 0: (none)\n\nCounterexample Trace:\n  Step 0: (none)\n",
            "=== a.xry ===\nCounterexample Trace:\n  Step 0: (none)\n",
            "[xiryu] Counterexample to induction (CTI):\n  Step 0: (none)\n",
            "Counterexample Trace:\n  [LOOP START] Step 0: (none)\n  Step 1: (none)\n",  # missing trailer
            "Counterexample Trace:\n  Step 0: (none)\n  Step 1: (none)\n  ---> Step 1 equals Step 0: Steps 0..0 repeat forever (Liveness violated)\n",
            "Counterexample Trace:\n  [LOOP START] Step 0: (none)\n  Step 1: (none)\n  ---> Step 1 equals Step 0: Steps 0..1 repeat forever (Liveness violated)\n",
            # Safety violation followed by broken tail -> STILL exit 2!
            "Counterexample Trace:\n  Step 0: a\nBROKEN TAIL\n",
        ]
        for bad_txt in bad_cex_cases:
            for exp_v in ((), ("--expect-violation",)):
                p = _run_trace_cli(spec_bool, bad_txt, "--from-cex", *exp_v)
                self.assertEqual(p.returncode, 2, (bad_txt, exp_v, p.stderr))

    def test_all_6_invalid_traces_stay_exit_5_even_with_expect_violation_and_prop_violation(self):
        s_safe = """\
mode bmc
steps 2
var x
var bad
init x and not bad
assume not bad
action step: x => not next.x and not next.bad
forbid bad
"""
        # Safety violation happens at step 0 (`bad=True`) OR simultaneously at step 1, AND invalid trace: exit MUST stay 5!
        cases = [
            # init violated + property violated
            (s_safe, {"steps": [{"state": {"x": False, "bad": False}}]}),
            # assume violated + property violated (`bad=True` violates forbid AND assume)
            (s_safe, {"steps": [{"state": {"x": True, "bad": True}}]}),
            # guard false + property violated at step 0 if `init` allowed -> put bad in safety spec without assume
            ("mode bmc\nsteps 1\nvar x\nvar bad\ninit x\naction step: not x => next.x and next.bad\nforbid x\n",
             {"steps": [{"state": {"x": True, "bad": False}}, {"action": "step", "state": {"x": True, "bad": True}}]}),
            # auto-frame violated (bad modified without next.) + forbid violated
            ("mode bmc\nsteps 1\nvar x\nvar ok\ninit x and ok\naction step: x => not next.x\nforbid x\n",
             {"steps": [{"state": {"x": True, "ok": True}}, {"action": "step", "state": {"x": False, "ok": False}}]}),
            # unclosed lasso + eventually violated
            ("mode ltl\nsteps 1\nvar x\ninit x\naction step: true => not next.x\neventually not x\n",
             {"steps": [{"state": {"x": True}}, {"state": {"x": False}}], "loop_start": 0}),
            # unfair lasso + eventually violated
            ("mode ltl\nsteps 1\nvar x\ninit x\naction a: true => next.x\naction b: true => next.x\nfair b\neventually not x\n",
             {"steps": [{"state": {"x": True}}, {"action": "a", "state": {"x": True}}], "loop_start": 0}),
        ]
        for sp, tr in cases:
            p = _run_trace_cli(sp, json.dumps(tr), "--expect-violation")
            self.assertEqual(p.returncode, 5, (tr, p.stdout, p.stderr))

    def test_input_errors_cli_json_out_jsonl_and_stdin(self):
        spec = "mode bmc\nsteps 1\nvar b\nint n 0..3\nenum e = u | v\ninit b and n == 0 and e == u\naction a: true => true\nforbid not b\n"
        # Valid JSONL forms: meta.loop_start vs step loop_start: true (LTL)
        spec_ltl = spec.replace("mode bmc", "mode ltl").replace("forbid not b", "eventually not b")
        jsonl_meta = '{"meta": {"loop_start": 0}}\n\n{"state": {"b": true, "n": 0, "e": "u"}}\n{"action": "a", "state": {"b": true, "n": 0, "e": "u"}}\n'
        self.assertEqual(trace_check.check_trace(spec_ltl, jsonl_meta, fmt="jsonl")["lasso_loop_start"], 0)
        jsonl_step = '{"state": {"b": true, "n": 0, "e": "u"}, "loop_start": true}\n{"state": {"b": true, "n": 0, "e": "u"}, "loop_start": false}\n'
        self.assertEqual(trace_check.check_trace(spec_ltl, jsonl_step, fmt="jsonl")["lasso_loop_start"], 0)

        # Deep JSON nesting (10000 nested objects exceeds C `_json` limit across CPython 3.12/3.13) -> exit 2
        deep = '{"a":' * 10000 + "0" + "}" * 10000
        # Bad inputs list (all exit 2) with isolated reason verification via stderr substrings
        bad_json_payloads = [
            ("{bad json", (), b"invalid JSON"),
            ('{"steps": [{"state": {"b": true, "n": 0, "e": "u"}}], "steps": [{"state": {"b": true, "n": 0, "e": "u"}}]}', (), b"duplicate JSON key"),
            ('{"steps": [{"state": {"b": true, "n": NaN, "e": "u"}}]}', (), b"non-standard JSON constant"),
            (deep, (), b"depth exceeded"),
            ('{"steps": []}', (), b"at least 1 step"),
            ('{"steps": [{"state": {"b": true, "n": 0, "e": "u"}}], "extra": 1}', (), b"unknown top-level"),
            ('{"steps": [{"state": {"b": true, "n": 0, "e": "u"}, "k": 1}]}', (), b"unknown key"),
            ('{"steps": [{"action": "a", "state": {"b": true, "n": 0, "e": "u"}}]}', (), b"step 0 must not specify"),
            ('{"steps": [{"state": {"b": true, "n": true, "e": "u"}}]}', (), b"expected int"),
            ('{"steps": [{"state": {"b": true, "n": 99, "e": "u"}}]}', (), b"outside"),
            ('{"steps": [{"state": {"b": "yes", "n": 0, "e": "u"}}]}', (), b"expected bool"),
            ('{"steps": [{"state": {"b": true, "n": 0, "e": "bad"}}]}', (), b"invalid enum"),
            ('{"steps": [{"state": {"b": true, "n": 0}}]}', (), b"missing:"),
            ('{"steps": [{"state": {"b": true, "n": 0, "e": "u", "z": false}}]}', (), b"undeclared:"),
            ('{"steps": [{"state": {"b": true, "n": 0, "e": "u"}}, {"action": "nope", "state": {"b": true, "n": 0, "e": "u"}}]}', (), b"undeclared action"),
            ('{"steps": [{"state": {"b": true, "n": 0, "e": "u"}}, {"action": "a", "state": {"b": true, "n": 0, "e": "u"}}], "loop_start": 0}', (), b"mode bmc"),
            ('{"state": {"b": true, "n": 0, "e": "u"}}\n{"meta": {"loop_start": 0}}\n', ("--jsonl",), b"sole key on the first record"),
            ('{"meta": {"loop_start": 0}}\n{"state": {"b": true, "n": 0, "e": "u"}, "loop_start": true}\n{"state": {"b": true, "n": 0, "e": "u"}}\n', ("--jsonl",), b"conflicting"),
            ('{"state": {"b": true, "n": 0, "e": "u"}, "loop_start": true}\n{"state": {"b": true, "n": 0, "e": "u"}, "loop_start": true}\n', ("--jsonl",), b"duplicate"),
            ('{"state": {"b": true, "n": 0, "e": "u"}, "loop_start": 0}\n', ("--jsonl",), b"must be a boolean"),
        ]
        for payload, flags, err_sub in bad_json_payloads:
            target_sp = spec_ltl if flags == ("--jsonl",) and "loop_start" in payload and "bmc" not in payload else spec
            p = _run_trace_cli(target_sp, payload, *flags)
            self.assertEqual(p.returncode, 2, (payload, flags, p.stderr))
            self.assertIn(err_sub, p.stderr, (payload, flags, p.stderr))
            self.assertNotIn(b"Traceback", p.stderr)

        # Explicitly verify `loop_start == N` and `loop_start < 0` in LTL -> out of range exit 2
        for bad_ls in (1, -1):
            p_ls = _run_trace_cli(
                spec_ltl,
                json.dumps({"steps": [{"state": {"b": True, "n": 0, "e": "u"}}, {"action": "a", "state": {"b": True, "n": 0, "e": "u"}}], "loop_start": bad_ls}),
            )
            self.assertEqual(p_ls.returncode, 2, p_ls.stderr)
            self.assertIn(b"out of range", p_ls.stderr)

        # Mutually exclusive --jsonl / --from-cex -> exit 2
        p_mx = _run_trace_cli(spec, '{"steps": [{"state": {"b": true, "n": 0, "e": "u"}}]}', "--jsonl", "--from-cex")
        self.assertEqual(p_mx.returncode, 2)

        # Invalid .xry & .dsl passed to trace check -> SPEC ERROR exit 2
        p_bad_xry = _run_trace_cli("mode bogus\n", '{"steps": [{"state": {}}]}')
        self.assertEqual(p_bad_xry.returncode, 2)
        p_dsl = _run_trace_cli("mode bmc\nsteps 1\nstates s0, s1\ninitial s0\n", '{"steps": [{"state": {}}]}')
        self.assertEqual(p_dsl.returncode, 2)

        # Invalid UTF-8 bytes on stdin (`TRACE = -`) -> exit 2
        p_utf8 = _run_trace_cli(spec, b"\xff\xfe", use_stdin_trace=True)
        self.assertEqual(p_utf8.returncode, 2)

        # SPEC and TRACE both stdin -> exit 2
        if sys.platform != "win32" and Path("/dev/stdin").exists():
            p_dbl = _run_trace_cli(Path("/dev/stdin"), '{"steps":[]}', use_stdin_trace=True)
            self.assertEqual(p_dbl.returncode, 2)

        # --json-out PATH writes JSON file + prints text to stdout; exit 2 writes NO JSON file
        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "out.json"
            p_ok = _run_trace_cli(spec, '{"steps": [{"state": {"b": true, "n": 0, "e": "u"}}]}', "--json-out", str(jpath))
            self.assertEqual(p_ok.returncode, 0)
            self.assertIn("[trace] Result: CONFORMS", p_ok.stdout.decode("utf-8"))
            self.assertTrue(jpath.is_file())
            self.assertEqual(json.loads(jpath.read_text(encoding="utf-8"))["status"], "CONFORMS")

            jbad = Path(tmp) / "should_not_exist.json"
            p_err = _run_trace_cli(spec, "{broken", "--json-out", str(jbad))
            self.assertEqual(p_err.returncode, 2)
            self.assertFalse(jbad.exists())


class PrivateApiAndFaultInjectionTest(unittest.TestCase):
    def test_private_dependencies_compatibility(self):
        # Verify exact contract of domain_tv._eval_a and bmc_compiler.domain_expr_count
        spec = bc.parse_spec(
            "mode ltl\nsteps 1\nenum s = a | b\nint n -1..1\nvar ok\n"
            "init s == a and n == -1 and ok\nassume ok\n"
            "action go: s == a => next.s == b and next.n == 0 and not next.ok\n"
            "action idle: true => true\neventually not ok\n"
        )
        self.assertGreater(bc.domain_expr_count(spec), 0)
        self.assertEqual(len(spec.rules[bc.domain_expr_count(spec) :]), 1)
        s0 = {"s": "a", "n": -1, "ok": True}
        s1 = {"s": "b", "n": 0, "ok": False}
        self.assertTrue(domain_tv._eval_a(spec.actions[0].guard, s0, None))
        self.assertTrue(domain_tv._eval_a(spec.actions[0].effect, s0, s1))
        self.assertTrue(domain_tv._eval_a(bc.ActionTaken(True, "go"), s0, s1, action="go"))
        self.assertFalse(domain_tv._eval_a(bc.ActionTaken(True, "go"), s0, s1, action="idle"))

    def test_4_fault_injections_all_caught(self):
        # 1. Disabling next-state `assume` check causes transition into assume-violating state to slip past
        s_asm = "mode bmc\nsteps 1\nvar x\ninit x\nassume x\naction drop: x => not next.x\nforbid false\n"
        tr_asm = json.dumps({"steps": [{"state": {"x": True}}, {"action": "drop", "state": {"x": False}}]})

        def check_asm_case():
            rep = trace_check.check_trace(s_asm, tr_asm)
            self.assertEqual(rep["exit_code"], 5)
            self.assertEqual(rep["reason_code"], "ASSUME_VIOLATED")

        check_asm_case()
        with mock.patch("trace_check._check_assume", lambda ur, st: True if st["x"] is False else True):
            with self.assertRaises(AssertionError):
                check_asm_case()

        # 2. Making `_is_fireable` always return True conflates DEADLOCKED_ACTION into EFFECT_MISMATCH
        s_dl = "mode bmc\nsteps 1\nint c 0..1\ninit c == 1\naction inc: true => next.c == c + 1\nforbid false\n"
        tr_dl = json.dumps({"steps": [{"state": {"c": 1}}, {"action": "inc", "state": {"c": 1}}]})

        def check_fireable_case():
            rep = trace_check.check_trace(s_dl, tr_dl)
            self.assertEqual(rep["reason_code"], "DEADLOCKED_ACTION")

        check_fireable_case()
        with mock.patch("trace_check._is_fireable", return_value=True):
            with self.assertRaises(AssertionError):
                check_fireable_case()

        # 3. Disabling mid-trace safety property check misses safety violation at step 1
        s_mid = "mode bmc\nsteps 2\nvar x\ninit not x\naction flip: true => (next.x <-> not x)\nforbid x\n"
        tr_mid = json.dumps({"steps": [{"state": {"x": False}}, {"action": "flip", "state": {"x": True}}, {"action": "flip", "state": {"x": False}}]})

        def check_mid_safety():
            rep = trace_check.check_trace(s_mid, tr_mid)
            self.assertEqual(rep["exit_code"], 1)
            self.assertEqual(rep["first_bad_step"], 1)

        check_mid_safety()
        with mock.patch("trace_check._check_safety_properties", return_value=(None, [])):
            with self.assertRaises(AssertionError):
                check_mid_safety()

        # 4. Disabling fairness assignment passes an unfair lasso
        s_fair = "mode ltl\nsteps 1\nvar x\ninit x\naction a: true => next.x\naction b: true => next.x\nfair b\neventually not x\n"
        tr_fair = json.dumps({"steps": [{"state": {"x": True}}, {"action": "a", "state": {"x": True}}], "loop_start": 0})

        def check_unfair():
            rep = trace_check.check_trace(s_fair, tr_fair)
            self.assertEqual(rep["exit_code"], 5)
            self.assertEqual(rep["reason_code"], "UNFAIR_LASSO")

        check_unfair()
        with mock.patch("trace_check._assign_fair_actions", return_value=("fair", {})):
            with self.assertRaises(AssertionError):
                check_unfair()


class AnnotationIntegrationTest(unittest.TestCase):
    """Acceptance tests for Issue #13: integrating `annotation_reader` into `xiryu trace check`."""

    def test_included_property_annotations_appear_in_json_and_text_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "sub").mkdir()
            (root / "sub" / "props.xry").write_text(
                "\n".join([
                    "#: 支払には上長承認が必須",
                    "#: id: pay_needs_ok",
                    "#: ref: REQ-15",
                    "#: src: ../docs/requirements.md#L42",
                    "invariant st == paid -> mgr_ok",
                    "",
                    "forbid st == draft and mgr_ok",
                ]) + "\n",
                encoding="utf-8",
            )
            spec_path = root / "main.xry"
            spec_path.write_text(
                "\n".join([
                    "mode bmc",
                    "steps 2",
                    "enum st = draft | submitted | paid",
                    "var mgr_ok",
                    "init st == draft and not mgr_ok",
                    "action submit: st == draft => next.st == submitted and not next.mgr_ok",
                    "action bad_pay: st == submitted => next.st == paid and not next.mgr_ok",
                    "include sub/props.xry",
                ]) + "\n",
                encoding="utf-8",
            )
            trace_path = root / "trace.json"
            trace_path.write_text(
                json.dumps({
                    "steps": [
                        {"state": {"st": "draft", "mgr_ok": False}},
                        {"action": "submit", "state": {"st": "submitted", "mgr_ok": False}},
                        {"action": "bad_pay", "state": {"st": "paid", "mgr_ok": False}},
                    ]
                }),
                encoding="utf-8",
            )
            jout = root / "report.json"
            proc = _run_trace_cli(spec_path, trace_path, "--json-out", str(jout))
            self.assertEqual(proc.returncode, 1, proc.stderr)
            stdout = proc.stdout.decode("utf-8")
            self.assertIn("[trace] Result: PROPERTY_VIOLATED", stdout)
            self.assertIn("[trace] Violated at step 2:", stdout)
            self.assertIn(
                "  F1 [pay_needs_ok] 支払には上長承認が必須 (ref: REQ-15; src: docs/requirements.md#L42) -- invariant st == paid -> mgr_ok",
                stdout,
            )

            rep = json.loads(jout.read_text(encoding="utf-8"))
            vp = rep["violated_properties"]
            self.assertEqual(len(vp), 1)
            self.assertEqual(vp[0]["positional_id"], "F1")
            self.assertEqual(vp[0]["id"], "pay_needs_ok")
            self.assertEqual(vp[0]["doc_label"], "支払には上長承認が必須")
            self.assertEqual(vp[0]["ref"], ["REQ-15"])
            self.assertEqual(vp[0]["src"], ["docs/requirements.md#L42"])
            self.assertEqual(vp[0]["kind"], "invariant")
            self.assertEqual(vp[0]["index"], 0)
            self.assertEqual(vp[0]["file"], "sub/props.xry")
            self.assertEqual(vp[0]["line"], 5)

        # Also verify LTL annotated liveness violation (`eventually`)
        ltl_spec = """\
mode ltl_complete
steps 1
var ok
init not ok
action idle: true => true
#: System must eventually reach ok
#: id: liveness_ok
#: ref: LIV-1
#: src: liveness.md#sec1
eventually ok
"""
        proc_ltl = _run_trace_cli(
            ltl_spec,
            json.dumps({"steps": [{"state": {"ok": False}}, {"action": "idle", "state": {"ok": False}}], "loop_start": 0}),
            "--json-out",
            "-",
        )
        self.assertEqual(proc_ltl.returncode, 1, proc_ltl.stderr)
        rep_l = json.loads(proc_ltl.stdout.decode("utf-8"))
        self.assertEqual(rep_l["violated_properties"][0]["positional_id"], "E1")
        self.assertEqual(rep_l["violated_properties"][0]["id"], "liveness_ok")
        self.assertEqual(rep_l["violated_properties"][0]["ref"], ["LIV-1"])

        # Also verify LTL annotated `always_eventually` violation (`AE1`) in both text and JSON
        ae_spec = """\
mode ltl_complete
steps 2
var req
var ack
init req and not ack
action wait: true => true
#: Request must always eventually be acknowledged
#: id: req_ack
#: ref: LIV-2
#: src: liveness.md#ae
always_eventually req -> ack
"""
        ae_trace = json.dumps({
            "steps": [
                {"state": {"req": True, "ack": False}},
                {"action": "wait", "state": {"req": True, "ack": False}},
                {"action": "wait", "state": {"req": True, "ack": False}},
            ],
            "loop_start": 1,
        })
        with tempfile.TemporaryDirectory() as tmp_ae:
            ae_jout = Path(tmp_ae) / "ae.json"
            proc_ae = _run_trace_cli(ae_spec, ae_trace, "--json-out", str(ae_jout))
            self.assertEqual(proc_ae.returncode, 1, proc_ae.stderr)
            ae_stdout = proc_ae.stdout.decode("utf-8")
            self.assertIn(
                "  AE1 [req_ack] Request must always eventually be acknowledged (ref: LIV-2; src: liveness.md#ae) -- always_eventually req -> ack",
                ae_stdout,
            )
            rep_ae = json.loads(ae_jout.read_text(encoding="utf-8"))
            vp_ae = rep_ae["violated_properties"]
            self.assertEqual(len(vp_ae), 1)
            self.assertEqual(vp_ae[0]["positional_id"], "AE1")
            self.assertEqual(vp_ae[0]["kind"], "always_eventually")
            self.assertEqual(vp_ae[0]["id"], "req_ack")
            self.assertEqual(vp_ae[0]["doc_label"], "Request must always eventually be acknowledged")
            self.assertEqual(vp_ae[0]["ref"], ["LIV-2"])
            self.assertEqual(vp_ae[0]["src"], ["liveness.md#ae"])

    def test_unannotated_conformance_and_violation_unchanged(self):
        unann = """\
mode bmc
steps 1
enum st = draft | paid
var mgr_ok
init st == draft and not mgr_ok
action go: st == draft => next.st == paid and next.mgr_ok
forbid st == draft and mgr_ok
"""
        proc_ok = _run_trace_cli(
            unann,
            json.dumps({"steps": [{"state": {"st": "draft", "mgr_ok": False}}, {"action": "go", "state": {"st": "paid", "mgr_ok": True}}]}),
        )
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
        self.assertIn("[trace] Result: CONFORMS", proc_ok.stdout.decode("utf-8"))

        proc_viol = _run_trace_cli(
            "mode bmc\nsteps 1\nvar bad\ninit bad\naction keep: true => true\nforbid bad\n",
            json.dumps({"steps": [{"state": {"bad": True}}]}),
        )
        self.assertEqual(proc_viol.returncode, 1)
        self.assertIn("  F1 -- forbid bad", proc_viol.stdout.decode("utf-8"))

    def test_invalid_annotations_fail_before_trace_check_with_exit_2_and_spec_error_wins(self):
        bad_ann_spec = """\
mode bmc
steps 1
#: id: reserved_collision
#: unknown_key: nope
var x
init x
action step: true => true
forbid not x
"""
        with tempfile.TemporaryDirectory() as tmp:
            jout = Path(tmp) / "should_not_exist.json"
            for tr in (
                '{"steps": [{"state": {"x": true}}]}',        # conforming trace
                '{"steps": [{"state": {"x": false}}]}',       # invalid init trace
                '{broken json trace',                          # syntactically broken trace
            ):
                p = _run_trace_cli(bad_ann_spec, tr, "--json-out", str(jout))
                self.assertEqual(p.returncode, 2, (tr, p.stdout, p.stderr))
                self.assertIn(b"[xiryu] ANNOTATION ERROR:", p.stderr)
                self.assertNotIn(b"[xiryu] SPEC ERROR:", p.stderr)
                self.assertFalse(jout.exists())

        # Both SPEC ERROR and invalid `#:` annotation -> `SPEC ERROR` must win (Contract 5 order)
        both_bad = """\
mode bogus_mode
steps 0
#: unknown_key: nope
var x
init x
forbid not x
"""
        p_both = _run_trace_cli(both_bad, '{"steps": [{"state": {"x": true}}]}')
        self.assertEqual(p_both.returncode, 2)
        self.assertIn(b"[xiryu] SPEC ERROR:", p_both.stderr)
        self.assertNotIn(b"[xiryu] ANNOTATION ERROR:", p_both.stderr)


_REVIEW_SPEC = "mode bmc\nsteps 1\nvar x\ninit not x\ntrans not next.x\nforbid x\n"
_REVIEW_INT_SPEC = "mode bmc\nsteps 1\nint x 0..2\ninit x == 0\ntrans next.x == 1\nforbid x == 1\n"
_REVIEW_DIFF_LEGEND = "[diff: Step 0 is the full state, later steps list only changed variables, !v = v became false; --full-trace for full states]"
# (spec, trace, extra args) of the Codex review of PR #148 and its neighbours.
_REVIEW_CASES = {
 "top_empty_key": (_REVIEW_SPEC, '{"":0,"steps":[{"state":{"x":false}}]}', []),
 "step_empty_key": (_REVIEW_SPEC, '{"steps":[{"state":{"x":false},"":1}]}', []),
 "jsonl_step_empty_key": (_REVIEW_SPEC, '{"state":{"x":false},"":1}\n', ["--jsonl"]),
 "jsonl_meta_empty_key": (_REVIEW_SPEC, '{"meta":{"":1}}\n{"state":{"x":false}}\n', ["--jsonl"]),
 "state_empty_key": (_REVIEW_SPEC, '{"steps":[{"state":{"x":false,"":0}}]}', []),
 "state_only_empty_key": (_REVIEW_SPEC, '{"steps":[{"state":{"":0}}]}', []),
 "surr_pair_vs_lone": (_REVIEW_SPEC, '{"\\ud800":1,"\\udb80\\udc00":2}', []),
 "valid_f0000_key": (_REVIEW_SPEC, '{"\\udb80\\udc00":1}', []),
 "literal_backslash_U": (_REVIEW_SPEC, '{"\\\\U000f0000":1}', []),
 "surr_dup": (_REVIEW_SPEC, '{"\\ud800":1,"\\ud800":2}', []),
 "surr_state_key": (_REVIEW_SPEC, '{"steps":[{"state":{"x":false,"\\udfff":0}}]}', []),
 "surr_enum": ("mode bmc\nsteps 1\nenum s = a | b\ninit s == a\nforbid s == b\n", '{"steps":[{"state":{"s":"\\ud800\\udb80\\udc00x"}}]}', []),
 "surr_action": (_REVIEW_SPEC, '{"steps":[{"state":{"x":false}},{"state":{"x":false},"action":"\\ud800"}]}', []),
 "cex_long_value": (_REVIEW_INT_SPEC, "Counterexample Trace:\nStep 0: x==" + "9"*4301 + "\n", ["--from-cex"]),
 "cex_4300_value": (_REVIEW_INT_SPEC, "Counterexample Trace:\nStep 0: x==" + "9"*4300 + "\n", ["--from-cex"]),
 "cex_long_step": (_REVIEW_INT_SPEC, "Counterexample Trace:\nStep " + "1"*4301 + ": x==0\n", ["--from-cex"]),
 "cex_4300_step": (_REVIEW_INT_SPEC, "Counterexample Trace:\nStep " + "1"*4300 + ": x==0\n", ["--from-cex"]),
 "cex_neg_long_value": (_REVIEW_INT_SPEC, "Counterexample Trace:\nStep 0: x==-" + "9"*4301 + "\n", ["--from-cex"]),
 "cex_raw_f0000_enum": ("mode bmc\nsteps 1\nenum s = a | b\ninit s == a\nforbid s == b\n", "Counterexample Trace:\nStep 0: s==\U000f0000\n", ["--from-cex"]),
 "cex_raw_f0000_title": (_REVIEW_SPEC, "Counterexample Trace: \U000f0000\U000f0800\nStep 0: (none)\n", ["--from-cex"]),
 "cex_diff_long_value": (_REVIEW_INT_SPEC, "Counterexample Trace: " + _REVIEW_DIFF_LEGEND + "\nStep 0: x==0\nStep 1: x==" + "9"*4301 + "\n", ["--from-cex"]),
 "cex_lasso_long": ("mode ltl\nsteps 2\nvar x\ninit not x\ntrans next.x == x\neventually x\n", "Counterexample Trace:\n[LOOP START] Step 0: (none)\n  ---> Step " + "1"*4301 + " equals Step 0: Steps 0..0 repeat forever (Liveness violated)\n", ["--from-cex"]),
 "jsonl_surr_keys": (_REVIEW_SPEC, '{"state":{"x":false},"\\udfff":1,"\\ud800":2,"\\ud83d\\ude00":3}\n', ["--jsonl"]),
 "surr_enum_value": ("mode bmc\nsteps 1\nenum s = a | b\ninit s == a\nforbid s == b\n", '{"steps":[{"state":{"s":"\\ud800\\udb80\\udc00\\u0027x"}}]}', []),
 "dup_after_many": (_REVIEW_SPEC, '{"steps":[{"state":{"x":{' + ",".join(f'"{i}":0' for i in range(40000)) + ',"7":1}}}]}', []),
}
# (exit code, stderr) that `xiryu-forge/delegate.py trace check` printed for each case at 9a4743a (the Python implementation,
# run on CPython 3.13.5); stdout was empty for all. {N9} / {N1}: 4300 nines / ones.
_REVIEW_PYTHON = {
    'top_empty_key': (2, '[xiryu] ERROR: trace JSON: unknown top-level key(s)\n'),
    'step_empty_key': (2, '[xiryu] ERROR: trace JSON: step 0 unknown key(s)\n'),
    'jsonl_step_empty_key': (2, '[xiryu] ERROR: trace JSONL line 1: unknown key(s)\n'),
    'jsonl_meta_empty_key': (2, '[xiryu] ERROR: trace JSONL line 1: unknown `meta` key(s)\n'),
    'state_empty_key': (2, '[xiryu] ERROR: step 0 state keys mismatch (undeclared: )\n'),
    'state_only_empty_key': (2, '[xiryu] ERROR: step 0 state keys mismatch (missing: x; undeclared: )\n'),
    'surr_pair_vs_lone': (2, '[xiryu] ERROR: trace JSON: unknown top-level key(s) \\u{d800}, \\u{f0000}\n'),
    'valid_f0000_key': (2, '[xiryu] ERROR: trace JSON: unknown top-level key(s) \\u{f0000}\n'),
    'literal_backslash_U': (2, '[xiryu] ERROR: trace JSON: unknown top-level key(s) \\U000f0000\n'),
    'surr_dup': (2, "[xiryu] ERROR: trace JSON: invalid JSON (duplicate JSON key '\\ud800')\n"),
    'surr_state_key': (2, '[xiryu] ERROR: step 0 state keys mismatch (undeclared: \\u{dfff})\n'),
    'surr_enum': (2, "[xiryu] ERROR: step 0 variable 's': invalid enum value '\\ud800\\U000f0000x'\n"),
    'surr_action': (2, "[xiryu] ERROR: step 1: trace specifies `action` '\\ud800', but spec has no actions\n"),
    'cex_long_value': (2, '[xiryu] ERROR: trace check: internal error (ValueError): Exceeds the limit (4300 digits) for integer string conversion: value has 4301 digits; use sys.set_int_max_str_digits() to increase the limit; no verdict\n'),
    'cex_4300_value': (2, "[xiryu] ERROR: --from-cex line 2: out-of-range int {N9} for 'x'\n"),
    'cex_long_step': (2, '[xiryu] ERROR: trace check: internal error (ValueError): Exceeds the limit (4300 digits) for integer string conversion: value has 4301 digits; use sys.set_int_max_str_digits() to increase the limit; no verdict\n'),
    'cex_4300_step': (2, '[xiryu] ERROR: --from-cex line 2: expected Step 0, got Step {N1}\n'),
    'cex_neg_long_value': (2, '[xiryu] ERROR: trace check: internal error (ValueError): Exceeds the limit (4300 digits) for integer string conversion: value has 4301 digits; use sys.set_int_max_str_digits() to increase the limit; no verdict\n'),
    'cex_raw_f0000_enum': (2, "[xiryu] ERROR: --from-cex line 2: invalid value '\\U000f0000' for enum 's'\n"),
    'cex_raw_f0000_title': (2, "[xiryu] ERROR: --from-cex line 1: expected `Counterexample Trace:`, got 'Counterexample Trace: \\U000f0000\\U000f0800'\n"),
    'cex_diff_long_value': (2, '[xiryu] ERROR: trace check: internal error (ValueError): Exceeds the limit (4300 digits) for integer string conversion: value has 4301 digits; use sys.set_int_max_str_digits() to increase the limit; no verdict\n'),
    'cex_lasso_long': (2, '[xiryu] ERROR: trace check: internal error (ValueError): Exceeds the limit (4300 digits) for integer string conversion: value has 4301 digits; use sys.set_int_max_str_digits() to increase the limit; no verdict\n'),
    'jsonl_surr_keys': (2, '[xiryu] ERROR: trace JSONL line 1: unknown key(s) \\u{d800}, \\u{dfff}, 😀\n'),
    'surr_enum_value': (2, '[xiryu] ERROR: step 0 variable \'s\': invalid enum value "\\ud800\\U000f0000\'x"\n'),
    'dup_after_many': (2, "[xiryu] ERROR: trace JSON: invalid JSON (duplicate JSON key '7')\n"),
}


class ReviewReproTest(unittest.TestCase):
    """Codex review of PR #148: empty keys, lone surrogates, the 4300-digit limit of `--from-cex` and the
    duplicate-key scan, each as the Python implementation answered (exit 2, its message, nothing on stdout)."""

    def test_native_matches_python(self):
        self.assertEqual(set(_REVIEW_CASES), set(_REVIEW_PYTHON))
        for name, (spec, trace, extra) in _REVIEW_CASES.items():
            with self.subTest(case=name):
                proc = _run_trace_cli(spec, trace.encode("utf-8"), *extra)
                rc, err = _REVIEW_PYTHON[name]
                want = err.replace("{N9}", "9" * 4300).replace("{N1}", "1" * 4300)
                self.assertEqual((proc.returncode, proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8")),
                                 (rc, "", want))


class OutputFailureTest(unittest.TestCase):
    """Codex review of PR #148: a failed write of the report is Python's `aborted (...)` error, exit 2 and no
    verdict (never the report's exit 0 / 1), and an unwritable stderr never turns an error into a crash (exit
    101). Linux: stdout / stderr on /dev/full, as `xiryu-forge/delegate.py trace check` printed at 9a4743a. Every OS: the
    reduced form through a pipe whose reader is closed."""

    OK = '{"steps": [{"state": {"x": false}}]}'

    def _run(self, args, *, stdout=None, stderr=subprocess.PIPE, trace=OK, spec=_REVIEW_SPEC):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "s.xry").write_text(spec, encoding="utf-8")
            (Path(tmp) / "t.json").write_text(trace, encoding="utf-8")
            return subprocess.run([str(native_xiryu()), "trace", "check", *args], cwd=tmp, stdout=stdout,
                                  stderr=stderr, stdin=subprocess.DEVNULL, timeout=60)

    def _closed_pipe(self):
        r, w = os.pipe()
        os.close(r)
        return w

    def test_report_to_a_full_stdout_is_no_verdict(self):
        if not sys.platform.startswith("linux"):
            return self.test_report_to_a_closed_pipe_is_no_verdict()
        want = b"[xiryu] ERROR: aborted (OSError: [Errno 28] No space left on device); no verdict\n"
        violating = "mode bmc\nsteps 1\nvar x\ninit not x\ntrans not next.x\nforbid not x\n"
        for args, spec in ((["s.xry", "t.json"], _REVIEW_SPEC), (["s.xry", "t.json"], violating),
                           (["--json", "s.xry", "t.json"], _REVIEW_SPEC), (["--json-out", "-", "s.xry", "t.json"], violating),
                           (["--help"], _REVIEW_SPEC)):
            with self.subTest(args=args, violating=spec is violating), open("/dev/full", "wb") as full:
                proc = self._run(args, stdout=full, spec=spec)
                self.assertEqual((proc.returncode, proc.stderr), (2, want))

    def test_report_to_a_closed_pipe_is_no_verdict(self):
        w = self._closed_pipe()
        try:
            proc = self._run(["s.xry", "t.json"], stdout=w)
        finally:
            os.close(w)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        err = proc.stderr.decode("utf-8")
        self.assertTrue(err.startswith("[xiryu] ERROR: aborted (") and err.endswith("); no verdict\n"), err)
        if sys.platform.startswith("linux"):
            self.assertEqual(err, "[xiryu] ERROR: aborted (BrokenPipeError: [Errno 32] Broken pipe); no verdict\n")

    def test_unwritable_stderr_still_exits_2(self):
        targets = [self._closed_pipe]
        if sys.platform.startswith("linux"):
            targets.append(lambda: os.open("/dev/full", os.O_WRONLY))
        for make in targets:
            for args, trace in ((["s.xry", "t.json"], "{}"), (["--bogus"], self.OK), (["s.xry", "missing.json"], self.OK)):
                fd = make()
                try:
                    with self.subTest(target=make, args=args):
                        proc = self._run(args, stdout=subprocess.PIPE, stderr=fd, trace=trace)
                        self.assertEqual((proc.returncode, proc.stdout), (2, b""))
                finally:
                    os.close(fd)


_RECURSION = "[xiryu] ERROR: trace check: resource limit (RecursionError); no verdict\n"


class StackDepthTest(unittest.TestCase):
    """The native binary at the accepted nesting limits and one past them, on the stack it really runs on
    (its main thread: 8 MiB on Linux and macOS, `/STACK:8388608` on Windows). Expected values: xiryu-forge/delegate.py at
    9a4743a. A stack overflow would abort (no exit 2), which no handler in the binary can turn into an error."""

    def test_trace_json_at_and_past_the_depth_limit(self):
        spec = "mode bmc\nsteps 1\nvar x\ninit not x\ntrans not next.x\nforbid x\n"
        for depth, fmt, want in (
            (9994, "json", "[xiryu] ERROR: step 0 variable 'x': expected bool, got list\n"),
            (9995, "json", "[xiryu] ERROR: trace JSON: JSON nesting depth exceeded\n"),
            (9996, "jsonl", "[xiryu] ERROR: step 0 variable 'x': expected bool, got list\n"),
            (9997, "jsonl", "[xiryu] ERROR: trace JSONL line 1: JSON nesting depth exceeded\n"),
        ):
            value = "[" * depth + "]" * depth
            if fmt == "json":
                trace, extra = '{"steps":[{"state":{"x":' + value + "}}]}", ()
            else:
                trace, extra = '{"state":{"x":' + value + "}}\n", ("--jsonl",)
            with self.subTest(depth=depth, fmt=fmt):
                proc = _run_trace_cli(spec, trace, *extra)
                self.assertEqual((proc.returncode, proc.stdout, proc.stderr.decode("utf-8")), (2, b"", want))

    def test_include_chain_at_and_past_the_annotation_reader_limit(self):
        self._chains(((980, "var y", 0, ""), (981, "var y", 2, _RECURSION)))

    def test_include_chain_at_and_past_the_spec_resolver_limit(self):
        # The spec resolver runs first (before the annotation reader) and alone could overflow the stack:
        # a file 983 levels deep is read; its `include` of a file not yet included is xiryu-forge/delegate.py's RecursionError
        # (here: missing, and 12,000 levels), while a malformed `include` line there is still a spec error.
        self._chains((
            (983, "bogus x", 2, "[xiryu] SPEC ERROR: f982.xry:1: Unsupported syntax: bogus x\n"),
            (983, "include", 2, "[xiryu] SPEC ERROR: f982.xry:1: `include` needs a file path: `include <path>`\n"),
            (982, "include missing.xry", 2,
             "[xiryu] SPEC ERROR: f981.xry:1: cannot include 'missing.xry': No such file or directory\n"),
            (983, "include missing.xry", 2, _RECURSION),
            (984, "bogus x", 2, _RECURSION),
            (12000, "", 2, _RECURSION),
        ))

    def _chains(self, cases):
        for n, last, rc, err in cases:
            with self.subTest(levels=n, last=last), tempfile.TemporaryDirectory() as tmp:
                d = Path(tmp)
                for i in range(n):
                    (d / f"f{i}.xry").write_text(f"include f{i + 1}.xry\n" if i + 1 < n else last + "\n", encoding="utf-8")
                (d / "main.xry").write_text("mode bmc\nsteps 1\nvar x\ninclude f0.xry\ninit not x\ntrans not next.x\nforbid x\n",
                                            encoding="utf-8")
                (d / "t.json").write_text('{"steps":[{"state":{"x":false,"y":false}}]}', encoding="utf-8")
                proc = subprocess.run([str(native_xiryu()), "trace", "check", "main.xry", "t.json"], cwd=d,
                                      capture_output=True, stdin=subprocess.DEVNULL, timeout=120)
                got = proc.stderr.decode("utf-8")
                if sys.platform == "win32" and "No such file" in err:
                    # Reduced form on Windows, whose OS error text may differ: the message up to the reason.
                    got, err = got.split("': ")[0], err.split("': ")[0]
                self.assertEqual((proc.returncode, got), (rc, err))
                if rc == 0:
                    self.assertIn(b"[trace] Result: CONFORMS", proc.stdout)


if __name__ == "__main__":
    unittest.main()
