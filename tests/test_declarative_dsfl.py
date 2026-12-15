"""Tests for full-mode translation validation (induction / ltl / ltl_complete)
and the single-file TOML Declarative DSFL engine (`xiryu-forge/declarative_domain.py`).
"""
from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, make_python_exe, requires_cadical, requires_kernel, result_line, run_cli, run_xiryu

import bmc_compiler as bc
import declarative_domain as dd
import domain_tv

DECL_EX = REPO / "examples/declarative"


def _same_var_frame(var: str, vals) -> list:
    return ["or", *(["and", ["cur", var, v], ["next", var, v]] for v in vals)]


@requires_cadical
@requires_kernel
class FullModeTVTest(unittest.TestCase):
    """Direct tests of `domain_tv` extensions for induction, ltl, ltl_complete, fairness, and lasso replay."""

    def test_induction_steps_zero_checks_trans_obligations(self):
        xry = (
            "mode induction\nsteps 0\nvar x\ninit not x\n"
            "action step: true => next.x\nforbid x\n"
        )
        sem_good = domain_tv.parse_semantics({
            "mode": "induction",
            "horizon": 0,
            "vars": [{"name": "x", "kind": "bool"}],
            "init": ["cur", "x", False],
            "assume": True,
            "transitions": [{"name": "step", "rel": ["next", "x", True]}],
            "bad": ["cur", "x", True],
        })
        tv_ok = domain_tv.validate_translation(sem_good, bc.parse_spec(xry))
        self.assertEqual(tv_ok.status, domain_tv.TV_PASS, tv_ok.reason)
        self.assertTrue(any(o.name == "Trans(step)" for o in tv_ok.obligations))

        # Faulty transition in induction with steps=0 MUST be caught (never skipped unlike bmc steps=0)
        xry_bad_step = xry.replace("action step: true => next.x", "action step: false => next.x")
        tv_fail = domain_tv.validate_translation(sem_good, bc.parse_spec(xry_bad_step))
        self.assertEqual(tv_fail.status, domain_tv.TV_FAIL, tv_fail.reason)
        self.assertIn("Trans(step)", tv_fail.reason)

        exp = domain_tv.explore_induction(sem_good)
        self.assertEqual(exp.status, "VIOLATION")
        self.assertEqual(exp.depth, 1)

    def test_ltl_complete_tv_catches_liveness_and_fairness_faults(self):
        xry = (
            "mode ltl_complete\nsteps 2\n"
            "enum st = wait | done\n"
            "init st==wait\n"
            "action go: st==wait => next.st==done\n"
            "action stay: st==done => next.st==done\n"
            "always_eventually st==wait -> st==done\n"
            "fair stay\n"
            "weak_fair go\n"
            "strong_fair go\n"
        )
        sem_obj = {
            "mode": "ltl_complete",
            "horizon": 2,
            "vars": [{"name": "st", "kind": "enum", "values": ["wait", "done"]}],
            "init": ["cur", "st", "wait"],
            "assume": True,
            "transitions": [
                {"name": "go", "rel": ["and", ["cur", "st", "wait"], ["next", "st", "done"]]},
                {"name": "stay", "rel": ["and", ["cur", "st", "done"], ["next", "st", "done"]]},
            ],
            "bad": False,
            "eventuallies": [],
            "always_eventuallies": [[["cur", "st", "wait"], ["cur", "st", "done"]]],
            "justices": [
                ["action", "stay"],
                ["or", ["not", ["cur", "st", "wait"]], ["action", "go"]],
            ],
            "compassions": [[["cur", "st", "wait"], ["action", "go"]]],
        }
        sem = domain_tv.parse_semantics(json.loads(json.dumps(sem_obj)))
        tv_ok = domain_tv.validate_translation(sem, bc.parse_spec(xry))
        self.assertEqual(tv_ok.status, domain_tv.TV_PASS, tv_ok.reason)
        exp = domain_tv.explore_ltl(sem)
        self.assertEqual(exp.status, "VERIFIED")

        # Faults in trigger, weak_fair, and strong_fair must all fail TV
        for label, bad_xry in [
            ("ae trigger", xry.replace("st==wait -> st==done", "false -> st==done")),
            ("weak_fair", xry.replace("weak_fair go", "weak_fair true -> next.st==done")),
            ("strong_fair", xry.replace("strong_fair go", "strong_fair st==done -> next.st==done")),
            ("fair", xry.replace("fair stay", "fair go")),
        ]:
            tv_bad = domain_tv.validate_translation(sem, bc.parse_spec(bad_xry))
            self.assertEqual(tv_bad.status, domain_tv.TV_FAIL, f"{label} should fail TV")

    def test_explore_ltl_vacuous_and_replay_lasso(self):
        sem_deadlock = domain_tv.parse_semantics({
            "mode": "ltl_complete",
            "horizon": 2,
            "vars": [{"name": "x", "kind": "bool"}],
            "init": ["cur", "x", False],
            "assume": True,
            "transitions": [{"name": "once", "rel": ["and", ["not", ["cur", "x", True]], ["next", "x", True]]}],
            "eventuallies": [["cur", "x", True]],
        })
        self.assertEqual(domain_tv.explore_ltl(sem_deadlock).status, "VACUOUS")

        sem_starve = domain_tv.parse_semantics({
            "mode": "ltl",
            "horizon": 2,
            "vars": [{"name": "x", "kind": "bool"}],
            "init": ["cur", "x", False],
            "assume": True,
            "transitions": [
                {"name": "idle", "rel": ["and", ["not", ["cur", "x", True]], ["not", ["next", "x", True]]]},
                {"name": "finish", "rel": ["next", "x", True]},
            ],
            "eventuallies": [["cur", "x", True]],
            "justices": [["action", "idle"]],
        })
        self.assertEqual(domain_tv.explore_ltl(sem_starve).status, "VIOLATION")

        good_trace = [{"x": False}, {"x": False}, {"x": False}]
        replayed = domain_tv.replay_lasso(sem_starve, good_trace, loop_start=0)
        self.assertTrue(replayed[0].get("loop_start"))
        self.assertEqual(replayed[1]["transition"], "idle")

        # Reject invalid loop target, missing transition, and non-violated goal
        with self.assertRaises(ValueError):
            domain_tv.replay_lasso(sem_starve, [{"x": False}, {"x": True}, {"x": False}], loop_start=1)
        with self.assertRaises(ValueError):
            domain_tv.replay_lasso(sem_starve, [{"x": True}, {"x": True}, {"x": True}], loop_start=0)


class DeclarativeSchemaAndParserTest(unittest.TestCase):
    """Schema validation, template inheritance, parser diagnostics, and `include` checks."""

    def test_extends_cycle_and_relative_path(self):
        with tempfile.TemporaryDirectory() as td:
            p_a = Path(td) / "a.toml"
            p_b = Path(td) / "b.toml"
            p_a.write_text('[domain]\nname = "a"\nextends = "b.toml"\n', encoding="utf-8")
            p_b.write_text('[domain]\nname = "b"\nextends = "a.toml"\n', encoding="utf-8")
            with self.assertRaises(dd.XiryuError) as ctx:
                dd.load_declarative_schema(p_a)
            self.assertIn("circular `extends`", str(ctx.exception))

    def test_parenthesized_int_lhs_and_did_you_mean_and_distinct_params(self):
        schema = dd.load_declarative_schema(DECL_EX / "order_flow.toml")
        # Parenthesized integer arithmetic on LHS parses cleanly & emits valid .xry / BSemantics
        spec = dd.parse_declarative_spec(
            schema,
            """
            mode bmc
            horizon 2
            states init_s, done_s
            initial init_s
            roles r
            counter x 3
            counter y 3
            transition go: init_s -> done_s by r when (x + y) == 0 inc x
            forbid_state done_s
            """,
        )
        sem = domain_tv.parse_semantics(dd.build_semantics(spec))
        tv = domain_tv.validate_translation(sem, bc.parse_spec(dd.emit_xry(spec)))
        self.assertEqual(tv.status, domain_tv.TV_PASS, tv.reason)

        # Typo yields `did you mean` and line number
        with self.assertRaises(bc.XrySpecError) as ctx:
            dd.parse_declarative_spec(
                schema,
                "states s0, s1\ninitial s0\nroles clerk\nforbid_state s0\nforbid_stat s1\n",
                source_name="bad.dsl",
            )
        self.assertIn("bad.dsl:5:", str(ctx.exception))
        self.assertIn("did you mean 'forbid_state'?", str(ctx.exception))

        # distinct_params enforced on `separate`
        with self.assertRaises(bc.XrySpecError) as ctx2:
            dd.parse_declarative_spec(
                schema,
                "states s0, s1\ninitial s0\nroles r\nuser u: r\nrecords rec1\nseparate rec1 rec1\n",
                source_name="dup_sep.dsl",
            )
        self.assertIn("distinct", str(ctx2.exception))

    def test_include_cycle_diamond_and_stdin_rejection(self):
        schema = dd.load_declarative_schema(DECL_EX / "peterson_dsl.toml")
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "a.dsl").write_text("include b.dsl\n", encoding="utf-8")
            (d / "b.dsl").write_text("include a.dsl\n", encoding="utf-8")
            with self.assertRaises(bc.XrySpecError) as ctx:
                dd.parse_declarative_spec(schema, "include a.dsl\n", base_dir=d, source_name="main.dsl")
            self.assertIn("circular include", str(ctx.exception))

            # Stdin / no base_dir refuses include
            with self.assertRaises(bc.XrySpecError) as ctx2:
                dd.parse_declarative_spec(schema, "include a.dsl\n", base_dir=None, source_name="<stdin>")
            self.assertIn("file-backed", str(ctx2.exception))


@requires_cadical
@requires_kernel
class DeclarativeCLIE2ETest(unittest.TestCase):
    """End-to-end CLI tests across all 4 modes, shipped examples, domain init/list/new/verify."""

    def test_order_flow_all_modes_emit_verbose_multispec(self):
        schema = DECL_EX / "order_flow.toml"
        with tempfile.TemporaryDirectory() as td:
            emitted = Path(td) / "order.xry"
            p_safe = run_cli(
                "check", "--domain", str(schema), "--emit-xry", str(emitted), str(DECL_EX / "order_safe.dsl")
            )
            self.assertEqual(p_safe.returncode, 0, p_safe.stdout + p_safe.stderr)
            self.assertEqual(result_line(p_safe.stdout), "VERIFIED")
            self.assertIn("Assurance: declarative+tv+explore", p_safe.stdout)
            self.assertTrue(emitted.is_file())

            # Bounded LTL starvation lasso must print [LOOP START] in domain terms and exit 1
            p_starve = run_cli("check", "--domain", str(schema), str(DECL_EX / "order_starvation.dsl"))
            self.assertEqual(p_starve.returncode, 1, p_starve.stdout + p_starve.stderr)
            self.assertEqual(result_line(p_starve.stdout), "VIOLATION")
            self.assertIn("[LOOP START]", p_starve.stdout)
            self.assertIn("repeat forever", p_starve.stdout)
            self.assertIn("state=reserved", p_starve.stdout)

            # Complete fair LTL with --auto-steps climbs from horizon 1 -> 3 and verifies infinitely
            p_live = run_cli(
                "check", "--domain", str(schema), "--auto-steps", "10", str(DECL_EX / "order_liveness.dsl")
            )
            self.assertEqual(p_live.returncode, 0, p_live.stdout + p_live.stderr)
            self.assertEqual(result_line(p_live.stdout), "VERIFIED")
            self.assertIn("complete LTL", p_live.stdout)

            # Multi-spec CLI prints per-spec sections + Summary + max exit code
            p_multi = run_cli(
                "check", "--domain", str(schema),
                str(DECL_EX / "order_safe.dsl"),
                str(DECL_EX / "order_unsafe.dsl"),
            )
            self.assertEqual(p_multi.returncode, 1, p_multi.stdout + p_multi.stderr)
            self.assertIn("Summary: exit 0 VERIFIED", p_multi.stdout)
            self.assertIn("Summary: exit 1 VIOLATION", p_multi.stdout)

    def test_peterson_dsl_induction_and_ltl_complete_with_include(self):
        schema = DECL_EX / "peterson_dsl.toml"
        p_safe = run_cli("domain", "verify", str(schema), str(DECL_EX / "peterson_safety.dsl"))
        self.assertEqual(p_safe.returncode, 0, p_safe.stdout + p_safe.stderr)
        self.assertEqual(result_line(p_safe.stdout), "VERIFIED")
        self.assertIn("k-Induction", p_safe.stdout)

        p_live = run_cli(
            "check", "--domain", str(schema), "--auto-steps", "20", str(DECL_EX / "peterson_liveness.dsl")
        )
        self.assertEqual(p_live.returncode, 0, p_live.stdout + p_live.stderr)
        self.assertEqual(result_line(p_live.stdout), "VERIFIED")
        self.assertIn("INFINITE-STEP VERIFIED (complete LTL, steps=13)", p_live.stdout)

    def test_approval_declarative_and_require_reference_budget(self):
        schema = DECL_EX / "approval_declarative.toml"
        p_chk = run_xiryu("domain", "check", str(schema))
        self.assertEqual(p_chk.returncode, 0, p_chk.stdout + p_chk.stderr)
        self.assertIn("Declarative gate PASSED: approval_declarative", p_chk.stdout)

        # User-mode SoD spec with --verbose and --require-reference works end-to-end
        sod_spec = """horizon 5
states draft, submitted, reviewed, paid
initial draft
roles requester, reviewer, payer
user alice: requester, reviewer
user bob: reviewer, payer
records req_by, rev_by
flags ok
transition submit: draft -> submitted by requester record req_by set ok
transition review: submitted -> reviewed by reviewer when ok and actor != req_by record rev_by
transition pay: reviewed -> paid by payer when rev_by != none and rev_by has_role reviewer
deny requester pay
separate req_by rev_by
"""
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "sod.dsl"
            sp.write_text(sod_spec, encoding="utf-8")
            p_ver = run_cli("check", "--domain", str(schema), "--require-reference", "-v", str(sp))
            self.assertEqual(p_ver.returncode, 0, p_ver.stdout + p_ver.stderr)
            self.assertEqual(result_line(p_ver.stdout), "VERIFIED")
            self.assertIn("Assurance: declarative+tv+explore", p_ver.stdout)

    def test_domain_list_init_and_forge_declarative(self):
        p_list = run_cli("domain", "list")
        self.assertEqual(p_list.returncode, 0, p_list.stdout + p_list.stderr)
        for tmpl in ("workflow", "state_machine", "protocol", "db_migration"):
            self.assertIn(f"{tmpl}: READY", p_list.stdout)

        # `domain init` for every built-in template generates a valid schema passing `domain check`
        with tempfile.TemporaryDirectory() as td:
            for tmpl in ("workflow", "state_machine", "protocol", "db_migration"):
                out_p = Path(td) / f"{tmpl}_custom.toml"
                p_init = run_xiryu("domain", "init", str(out_p), "--template", tmpl)
                self.assertEqual(p_init.returncode, 0, p_init.stdout + p_init.stderr)
                p_chk = run_xiryu("domain", "check", str(out_p))
                self.assertEqual(p_chk.returncode, 0, f"{tmpl}: {p_chk.stdout}\n{p_chk.stderr}")
                self.assertIn("Declarative gate PASSED", p_chk.stdout)

            # `domain new --declarative` with a mock LLM command writes TOML and runs gate without Python
            req = Path(td) / "req.md"
            req.write_text("# Simple Door DSL\n", encoding="utf-8")
            mock_llm = make_python_exe(
                Path(td),
                "mock_llm",
                "sys.stdin.read()\n"
                "print('''=== FILE: domain.toml ===\n"
                "[domain]\nname = \"door_dsl\"\nextends = \"state_machine\"\n"
                "[[examples]]\nname = \"door_safe\"\nexpect = \"VERIFIED\"\n"
                "spec = \"\"\"\nmode bmc\nsteps 2\nstates closed, open\ninitial closed\n"
                "flags unlocked\ntransition unlock_open: closed -> open set unlocked\n"
                "never state == open and not unlocked\n\"\"\"\n"
                "[[examples]]\nname = \"door_unsafe\"\nexpect = \"VIOLATION\"\n"
                "spec = \"\"\"\nmode bmc\nsteps 2\nstates closed, open\ninitial closed\n"
                "flags unlocked\ntransition force_open: closed -> open\n"
                "never state == open and not unlocked\n\"\"\"\n"
                "=== END ===''')\n",
            )
            out_decl = Path(td) / "door.toml"
            p_new = run_xiryu(
                "domain", "new", "door_dsl", str(req),
                "--declarative", "--out", str(out_decl), "--llm-cmd", f'"{mock_llm}"',
            )
            self.assertEqual(p_new.returncode, 0, p_new.stdout + p_new.stderr)
            self.assertIn("Declarative gate PASSED: door_dsl", p_new.stdout)
            self.assertTrue(out_decl.is_file())

    def test_review_regressions_m1_m2_m5_and_minors(self):
        # M5: Python DSFL guard rejects non-bmc semantics when allowed_modes=("bmc",)
        with self.assertRaises(domain_tv.SemanticsError):
            domain_tv.parse_semantics(
                {
                    "mode": "ltl",
                    "horizon": 1,
                    "vars": [{"name": "x", "kind": "bool"}],
                    "init": True,
                    "assume": True,
                    "transitions": [],
                    "eventuallies": [["cur", "x", True]],
                },
                allowed_modes=("bmc",),
            )

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)

            # M1: Bounded `mode ltl` when infinite fair counterexample exists beyond `steps` -> INCONCLUSIVE (exit 3)
            m1_spec = td_p / "m1.dsl"
            m1_spec.write_text(
                "mode ltl\nsteps 2\n"
                "states a, b, c, d\ninitial a\n"
                "transition loop_a: a -> a\ntransition t1: a -> b\ntransition t2: b -> c\ntransition t3: c -> d\ntransition loop_d: d -> d\n"
                "leads_to state == c -> state == a\n",
                encoding="utf-8",
            )
            p_m1 = run_cli("check", "--domain", "state_machine", str(m1_spec))
            self.assertEqual(p_m1.returncode, 3, p_m1.stdout + p_m1.stderr)
            self.assertEqual(result_line(p_m1.stdout), "INCONCLUSIVE")
            self.assertIn("Assurance: none", p_m1.stdout)
            self.assertIn("infinite fair counterexample beyond this bound", p_m1.stdout)

            # Round-2 Minor 1 & 3: `ltl_complete` INCONCLUSIVE reports Assurance: none and does not emit `.xry`
            inc_spec = td_p / "inc_complete.dsl"
            inc_spec.write_text(
                "mode ltl_complete\nsteps 2\n"
                "states a, b, c, d\ninitial a\n"
                "transition loop_a: a -> a\ntransition t1: a -> b\ntransition t2: b -> c\ntransition t3: c -> d\ntransition loop_d: d -> d\n"
                "leads_to state == c -> state == a\n",
                encoding="utf-8",
            )
            emit_inc = td_p / "out_inc.xry"
            p_inc = run_cli("check", "--domain", "state_machine", "--emit-xry", str(emit_inc), str(inc_spec))
            self.assertEqual(p_inc.returncode, 3, p_inc.stdout + p_inc.stderr)
            self.assertEqual(result_line(p_inc.stdout), "INCONCLUSIVE")
            self.assertIn("Assurance: none (not a verdict)", p_inc.stdout)
            self.assertNotIn("explore() agreed", p_inc.stdout)
            self.assertFalse(emit_inc.exists())

            # Round-2 Minor 2 & 3: VACUOUS (fair_run) where explicit search ran does not claim skipped and does not emit `.xry`
            vac_fair_spec = td_p / "vac_fair.dsl"
            vac_fair_spec.write_text(
                "mode ltl\nsteps 1\n"
                "states a, b\ninitial a\n"
                "transition ab: a -> b\ntransition ba: b -> a\n"
                "inevitable state == b\n",
                encoding="utf-8",
            )
            emit_vac = td_p / "out_vac.xry"
            p_vac = run_cli("check", "--domain", "state_machine", "--emit-xry", str(emit_vac), str(vac_fair_spec))
            self.assertEqual(p_vac.returncode, 3, p_vac.stdout + p_vac.stderr)
            self.assertEqual(result_line(p_vac.stdout), "VACUOUS")
            self.assertIn("Assurance: none (not a verdict)", p_vac.stdout)
            self.assertNotIn("skipped or over budget", p_vac.stdout)
            self.assertIn("explicit search ran", p_vac.stdout)
            self.assertFalse(emit_vac.exists())

            # Round-2 Minor 1 & 3: contradictory init VACUOUS reports Assurance: none and does not emit `.xry`
            vac_init_spec = td_p / "vac_init.dsl"
            vac_init_spec.write_text(
                "mode bmc\nsteps 2\nstates a, b\ninitial a\nassume false\ntransition go: a -> b\nnever state == b\n",
                encoding="utf-8",
            )
            emit_vac2 = td_p / "out_vac2.xry"
            p_vac2 = run_cli("check", "--domain", "state_machine", "--emit-xry", str(emit_vac2), str(vac_init_spec))
            self.assertEqual(p_vac2.returncode, 3, p_vac2.stdout + p_vac2.stderr)
            self.assertEqual(result_line(p_vac2.stdout), "VACUOUS")
            self.assertIn("Assurance: none (not a verdict)", p_vac2.stdout)
            self.assertFalse(emit_vac2.exists())

            # Minor 8: `declarative_tv` over-budget verdict adds Result suffix
            bmc_sp = td_p / "bmc_ok.dsl"
            bmc_sp.write_text(
                "mode bmc\nsteps 2\nstates s0, s1\ninitial s0\ntransition go: s0 -> s1\nnever state == s0 and state == s1\n",
                encoding="utf-8",
            )
            res_lst = dd.verify_declarative_specs(dd.TEMPLATES_DIR / "state_machine.toml", [bmc_sp], max_states=0)
            self.assertIsNone(res_lst[0][2])
            self.assertEqual(res_lst[0][1].assurance, "declarative_tv")
            from io import StringIO
            from contextlib import redirect_stdout
            import domain_engine
            buf = StringIO()
            with redirect_stdout(buf):
                domain_engine.print_domain_check_result(res_lst[0][1])
            self.assertIn("[xiryu] Result: VERIFIED (TV-only; explicit search skipped)", buf.getvalue())

            # Minor 7: stderr notices for --reference-memory / --no-cache and --count rejection on domain new --declarative
            p_flags = run_cli("check", "--domain", "state_machine", "--no-cache", "--reference-memory", "512", str(bmc_sp))
            self.assertEqual(p_flags.returncode, 0, p_flags.stdout + p_flags.stderr)
            self.assertIn("--no-cache has no effect", p_flags.stderr)
            self.assertIn("--reference-memory is ignored", p_flags.stderr)

            req_p = td_p / "r.md"
            req_p.write_text("req\n", encoding="utf-8")
            p_bad_new1 = run_xiryu("domain", "new", "BadName", str(req_p), "--declarative")
            self.assertEqual(p_bad_new1.returncode, 2)
            p_bad_new2 = run_xiryu("domain", "new", "good_name", str(req_p), "--declarative", "--count", "50")
            self.assertEqual(p_bad_new2.returncode, 2)
            self.assertIn("--count", p_bad_new2.stderr)

            # M2: Strict gate fails on 0 examples, missing VIOLATION, unused macro, dead always-false macro
            s_empty = td_p / "empty.toml"
            s_empty.write_text('[domain]\nname = "empty"\nextends = "state_machine"\n', encoding="utf-8")
            self.assertEqual(run_xiryu("domain", "check", str(s_empty)).returncode, 1)

            s_dead = td_p / "dead_macro.toml"
            s_dead.write_text(
                '[domain]\nname = "dead_m"\nextends = "state_machine"\n'
                '[properties.dead_prop]\nkind = "forbid"\nparams = [{name = "f", type = "flag"}]\nexpr = "({f}) and false"\n'
                '[[examples]]\nname = "ok"\nexpect = "VERIFIED"\n'
                'spec = """\nmode bmc\nsteps 2\nstates s0, s1\ninitial s0\nflags fl\ntransition go: s0 -> s1 set fl\ndead_prop fl\n"""\n'
                '[[examples]]\nname = "viol"\nexpect = "VIOLATION"\n'
                'spec = """\nmode bmc\nsteps 2\nstates s0, s1\ninitial s0\nflags fl\ntransition go: s0 -> s1 set fl\ndead_prop fl\nnever state == s1\n"""\n',
                encoding="utf-8",
            )
            p_dead = run_xiryu("domain", "check", str(s_dead))
            self.assertEqual(p_dead.returncode, 1, p_dead.stdout)
            self.assertIn("vacuous/dead", p_dead.stdout)

            # Minors 1, 2, 3, 4, 5, 6, 12
            # Minor 3: `transition` param type rejected
            s_tr_param = td_p / "bad_param.toml"
            s_tr_param.write_text(
                '[domain]\nname = "bp"\n[properties.p]\nkind = "forbid"\nparams = [{name = "t", type = "transition"}]\nexpr = "{t}"\n',
                encoding="utf-8",
            )
            with self.assertRaises(dd.XiryuError):
                dd.load_declarative_schema(s_tr_param)

            # Minor 12: non-string in defaults rejected
            s_bad_def = td_p / "bad_def.toml"
            s_bad_def.write_text('[domain]\nname = "bd"\n[defaults]\nassumes = [123]\n', encoding="utf-8")
            with self.assertRaises(dd.XiryuError):
                dd.load_declarative_schema(s_bad_def)

            # Minor 1 & 6: defaults.forbids does not break LTL + expect_error checks substring
            s_def_forbid = td_p / "def_forbid.toml"
            s_def_forbid.write_text(
                '[domain]\nname = "df"\nextends = "state_machine"\n'
                '[defaults]\nforbids = ["false"]\n'
                '[[examples]]\nname = "ltl_ok"\nexpect = "VERIFIED"\nauto_steps = 3\n'
                'spec = """\nmode ltl_complete\nsteps 1\nstates a, b\ninitial a\ntransition g: a -> b\ntransition stay: b -> b\ninevitable state == b\n"""\n'
                '[[examples]]\nname = "viol"\nexpect = "VIOLATION"\n'
                'spec = """\nmode bmc\nsteps 2\nstates a, b\ninitial a\ntransition g: a -> b\nnever state == b\n"""\n'
                '[[examples]]\nname = "err_range"\nexpect = "SPEC ERROR"\nexpect_error = "outside"\n'
                'spec = """\nmode bmc\nsteps 2\nstates a, b\ninitial a\ncounter c 3\ntransition g: a -> b when (c) == 99\nnever state == b\n"""\n',
                encoding="utf-8",
            )
            p_df = run_xiryu("domain", "check", str(s_def_forbid))
            self.assertEqual(p_df.returncode, 0, p_df.stdout + p_df.stderr)

            # Minors 2, 4, 5 direct parser checks
            wf = dd.load_declarative_schema(dd.TEMPLATES_DIR / "workflow.toml")
            with self.assertRaises(bc.XrySpecError) as c_m2:
                dd.parse_declarative_spec(
                    wf,
                    "states a, b\ninitial a\nroles r1, r2\ntransition t: a -> b by r1, r2\nforbid_state b\n",
                )
            self.assertIn("multiple roles in `by`", str(c_m2.exception))

            with self.assertRaises(bc.XrySpecError) as c_m4:
                dd.parse_declarative_spec(
                    wf,
                    "states a, b\ninitial a\nroles r1\nflags reset\nforbid_state b\n",
                )
            self.assertIn("reserved", str(c_m4.exception))

            with self.assertRaises(bc.XrySpecError) as c_m5:
                dd.parse_declarative_spec(
                    wf,
                    "states a, b\ninitial a\nroles r1\ncounter c 3\ntransition t: a -> b by r1 when (c) == 99\nforbid_state b\n",
                )
            self.assertIn("outside", str(c_m5.exception))

    def test_inevitable_replaces_reachable_and_trailing_comments(self):
        sm = dd.load_declarative_schema(dd.TEMPLATES_DIR / "state_machine.toml")
        proto = dd.load_declarative_schema(dd.TEMPLATES_DIR / "protocol.toml")
        cluster = dd.load_declarative_schema(dd.TEMPLATES_DIR / "cluster.toml")

        self.assertIn("inevitable", sm.properties)
        self.assertNotIn("reachable", sm.properties)
        self.assertIn("inevitable", proto.properties)
        self.assertNotIn("reachable", proto.properties)

        # Legacy `reachable` macro is cleanly rejected in both `state_machine` and `protocol`
        with self.assertRaises(bc.XrySpecError) as ctx_sm_old:
            dd.parse_declarative_spec(
                sm,
                "mode ltl_complete\nsteps 1\nstates a, b\ninitial a\ntransition g: a -> b\nreachable state == b\n",
            )
        self.assertIn("unknown directive 'reachable'", str(ctx_sm_old.exception))

        with self.assertRaises(bc.XrySpecError) as ctx_pr_old:
            dd.parse_declarative_spec(
                proto,
                "mode ltl_complete\nsteps 1\nvar done\ninit not done\naction g: true => next.done\nreachable done\n",
            )
        self.assertIn("unknown directive 'reachable'", str(ctx_pr_old.exception))

        # Trailing `#` comments work across directives, includes, single/multi-line pools, transitions, actions, and properties
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            (td_p / "base.dsl").write_text(
                "var ready # trailing comment in included file\n"
                "init not ready # init comment\n",
                encoding="utf-8",
            )
            commented_spec = (
                "mode ltl_complete # liveness mode\n"
                "steps 1 # lasso bound\n"
                "include base.dsl # trailing comment on include\n"
                "pool single_p 2 { ok: bool = true } # single-line pool with { braces }\n"
                "pool nodes 2 { # open pool { comment }\n"
                "  healthy: bool = true # field comment with }\n"
                "  # full-line comment inside pool\n"
                "  done: bool = false # second field\n"
                "} # close pool { comment }\n"
                "action finish(n in nodes): not n.done => next(n.done) and next.ready # action => comment\n"
                "action hold: ready => true # stutter when ready\n"
                "weak_fair finish # fairness comment\n"
                "inevitable ready and forall(n in nodes: n.done) and forall(s in single_p: s.ok) # property comment\n"
            )
            spec_p = td_p / "main.dsl"
            spec_p.write_text(commented_spec, encoding="utf-8")
            proc = run_cli("check", "--domain", "cluster", "--auto-steps", "5", str(spec_p))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(result_line(proc.stdout), "VERIFIED")

            # `include # comment` without path still reports missing path
            with self.assertRaises(bc.XrySpecError) as ctx_inc_empty:
                dd.parse_declarative_spec(cluster, "include # missing path\n", base_dir=td_p, source_name="bad.dsl")
            self.assertIn("needs a file path", str(ctx_inc_empty.exception))

            # Control / line-separator characters inside trailing `#` comments are still rejected
            with self.assertRaises(bc.XrySpecError) as ctx_ctrl:
                dd.parse_declarative_spec(
                    sm,
                    "mode bmc\nsteps 1\nstates a, b # comment\u2028never state == b\ninitial a\nnever state == b\n",
                )
            self.assertIn("control or line-separator", str(ctx_ctrl.exception))


class DeclarativeModuleBoundariesTest(unittest.TestCase):
    """Verify module split DAG, Path A/B physical isolation, and facade backward compatibility."""

    FORGE_DIR = REPO / "xiryu-forge"

    def test_module_split_dag_and_path_a_isolation(self):
        layer_rank = {
            "declarative_schema": 0,
            "declarative_expr": 1,
            "declarative_parser": 2,
            "declarative_xry": 3,
            "declarative_semantics": 3,
            "declarative_domain": 5,
        }
        # The gate / init / forge layer (`declarative_gate`, rank 4) is native only since Issue #137 P2b.
        self.assertFalse((self.FORGE_DIR / "declarative_gate.py").exists(), "declarative_gate.py is native only now")
        split = {p.stem for p in self.FORGE_DIR.glob("declarative_*.py")}
        self.assertEqual(split, set(layer_rank), "every declarative_*.py module has a rank in the DAG")
        for mod_name, rank in layer_rank.items():
            mod_path = self.FORGE_DIR / f"{mod_name}.py"
            self.assertTrue(mod_path.is_file(), f"missing split module {mod_path}")
            tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))

            # Top-level imports must strictly follow the layered DAG (no circular or sibling top-level edges).
            for node in tree.body:
                targets: list[str] = []
                if isinstance(node, ast.Import):
                    targets = [a.name.split(".")[0] for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    targets = [node.module.split(".")[0]]
                for dep in targets:
                    if dep in layer_rank:
                        self.assertLess(
                            layer_rank[dep],
                            rank,
                            f"{mod_name} (rank {rank}) must not top-level import {dep} (rank {layer_rank[dep]})",
                        )

            # `declarative_xry` (Path A) must NEVER import `declarative_semantics` or `domain_tv` anywhere (even locally).
            if mod_name == "declarative_xry":
                all_imports: set[str] = set()
                for sub in ast.walk(tree):
                    if isinstance(sub, ast.Import):
                        all_imports.update(a.name.split(".")[0] for a in sub.names)
                    elif isinstance(sub, ast.ImportFrom) and sub.module:
                        all_imports.add(sub.module.split(".")[0])
                self.assertNotIn("declarative_semantics", all_imports)
                self.assertNotIn("domain_tv", all_imports)
                self.assertEqual(all_imports - {"__future__", "re"}, {"declarative_schema"})

        # Fresh interpreter check: importing `declarative_xry` loads neither `declarative_semantics` nor `domain_tv`.
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                (
                    f"import sys; sys.path.insert(0, {str(self.FORGE_DIR)!r}); "
                    "import declarative_xry; "
                    "assert 'declarative_semantics' not in sys.modules; "
                    "assert 'domain_tv' not in sys.modules"
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_declarative_domain_facade_under_200_lines_and_api_complete(self):
        facade_path = self.FORGE_DIR / "declarative_domain.py"
        line_count = len(facade_path.read_text(encoding="utf-8").splitlines())
        self.assertLess(line_count, 200, f"declarative_domain.py facade has {line_count} lines (expected < 200)")

        expected_symbols = (
            "DOMAINS_DIR",
            "TEMPLATES_DIR",
            "CANONICAL_KEYWORDS",
            "RENAMEABLE_KEYWORDS",
            "DEFAULT_FEATURES",
            "DEFAULT_LIMITS",
            "DEFAULT_EXPLICIT_MAX_STATES",
            "DeclarativeSchema",
            "DeclarativeSpec",
            "PropertyParam",
            "PropertyMacro",
            "ExprMacro",
            "EffectMacro",
            "SchemaExample",
            "VarDecl",
            "PoolFieldDef",
            "PoolDef",
            "QueueDef",
            "BagDef",
            "ReachabilityExploreResult",
            "list_declarative_templates",
            "is_declarative_domain",
            "resolve_declarative_schema",
            "load_declarative_schema",
            "parse_declarative_spec",
            "emit_xry",
            "build_semantics",
            "explore_reachability",
            "verify_declarative_specs",
            "XiryuError",
            "_CLAUSE_KEYWORDS",
            "_QUEUE_CLAUSE_KEYWORDS",
            "_BAG_CLAUSE_KEYWORDS",
            "_ExprParser",
            "_expr_to_xry",
            "_int_to_xry",
            "_split_balanced_call",
            "_strip_optional_when",
            "_verify_one_declarative",
            "_cross_check_explicit",
            "_resolve_includes",
            "_parse_transition_clauses",
        )
        for sym in expected_symbols:
            self.assertTrue(hasattr(dd, sym), f"declarative_domain facade missing symbol {sym!r}")
        # The gate, `domain init` and `domain new --declarative` are native only (Issue #137 P2b).
        for sym in ("run_declarative_gate", "init_declarative_domain", "forge_declarative_domain"):
            self.assertFalse(hasattr(dd, sym), f"declarative_domain facade still exports {sym!r}")
        self.assertEqual(sorted(dd.__all__), sorted(set(dd.__all__)))
        self.assertTrue(all(hasattr(dd, sym) for sym in dd.__all__))

    def test_resolve_declarative_schema_helper(self):
        wf = dd.resolve_declarative_schema("workflow")
        self.assertEqual(wf.name, "workflow")

        with self.assertRaises(dd.XiryuError) as ctx_py:
            dd.resolve_declarative_schema("approval_flow", "refine --domain")
        self.assertIn("refine --domain", str(ctx_py.exception))
        self.assertIn("declarative .toml DSFLs only", str(ctx_py.exception))

        with self.assertRaises(dd.XiryuError) as ctx_unk:
            dd.resolve_declarative_schema("nonexistent_domain_xyz", "meta --domain")
        self.assertIn("unknown domain", str(ctx_unk.exception))
        self.assertIn("declarative .toml DSFLs only", str(ctx_unk.exception))


if __name__ == "__main__":
    unittest.main()
