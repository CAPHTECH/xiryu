"""Calibrate refinement against injected faults and a finite-state Python oracle."""

from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
import io
from itertools import product
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import xiryu  # also sets the module path for the forge
import bmc_compiler as bc
import refine


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/refine"
DESIGN, REQ, MAP = ((EXAMPLE / name).read_text() for name in ("design.xry", "requirements.xry", "map.txt"))


def _cli(design=DESIGN, req=REQ, mapping=MAP, extra_args=()):
    with tempfile.TemporaryDirectory() as temp:
        files = tuple(Path(temp) / n for n in ("d.xry", "r.xry", "map.txt"))
        for path, text in zip(files, (design, req, mapping)):
            path.write_text(text)
        return subprocess.run(
            [sys.executable, str(ROOT / "xiryu.py"), "refine", *extra_args, *files],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )


def _decisions(d, r, m):
    design, req = bc.parse_spec(d), bc.parse_spec(r)
    mapping = refine.parse_mapping(m, design, req)
    results = {}
    try:
        for res in refine.obligations(design, req, mapping):
            results[res.name] = res.design is None
    except refine.VacuousDesign:
        results["InitialState"] = False
    return results


class RefineCLI(unittest.TestCase):
    def test_approval_example(self):
        res = _cli()
        self.assertEqual(res.returncode, 0, res)
        self.assertEqual(res.stdout, "REFINES\n")

    def test_injected_approval_faults(self):
        faults = (
            ("shift finance review to draft", DESIGN, MAP.replace(
                "(phase==manager_review or phase==finance_review) -> submitted",
                "(phase==manager_review) -> submitted | (phase==finance_review) -> draft",
            ), "Step(manager_pass)"),
            ("weaken pay guard", DESIGN.replace(
                "action pay: phase==approved", "action pay: phase==approved or phase==finance_review",
            ), MAP, "Step(pay)"),
            ("add unmodelled step", DESIGN +
             "\naction reopen: phase==paid and manager_ok and finance_ok => next.phase==approved\n",
             MAP, "Step(reopen)"),
            ("weaken init", DESIGN.replace("init phase==draft and", "init (phase==draft or phase==paid) and"),
             MAP, "Init"),
            ("drop rule", DESIGN.replace("rule phase==approved -> (manager_ok and finance_ok)\n", ""),
             MAP, "Rule"),
            ("enum gap", DESIGN, MAP.replace(" | (phase==paid) -> paid", ""), "MapTotal"),
        )
        for name, design, mapping, ob in faults:
            with self.subTest(name=name):
                self.assertNotEqual((design, mapping), (DESIGN, MAP))
                res = _cli(design=design, mapping=mapping)
                self.assertEqual(res.returncode, 1, res)
                self.assertEqual(res.stdout.splitlines()[0], f"REFINEMENT VIOLATION: {ob}")
                self.assertIn("  s = {", res.stdout)
                self.assertIn("  map(s) = {", res.stdout)
                self.assertEqual("  s' = {" in res.stdout, ob.startswith("Step("))
                self.assertEqual("  map(s') = {" in res.stdout, ob.startswith("Step("))
                if ob == "MapTotal":
                    self.assertIn('"matches": []', res.stdout)

    def test_invalid_input(self):
        for mapping in (
            MAP.split("authorized :=")[0], MAP + "authorized := true\n", MAP + "extra := true\n",
            MAP.replace("manager_ok and finance_ok", "next.manager_ok"),
            MAP.replace("manager_ok and finance_ok", "returns + 1"),
            MAP.replace("-> paid", "-> missing"), MAP.replace("(phase==paid) -> paid", "phase==paid -> paid"),
        ):
            with self.subTest(mapping=mapping):
                res = _cli(mapping=mapping)
                self.assertEqual(res.returncode, 2, res)
                self.assertEqual(res.stdout, "")
                self.assertIn("SPEC ERROR", res.stderr)

    def test_design_rule_cannot_mask_unsafe_pay(self):
        unsafe = DESIGN.replace("action pay: phase==approved", "action pay: phase==approved or phase==finance_review")
        for rule, name in (
            ("not phase==paid", "DRuleStep(pay)"),
            ("phase==paid -> (manager_ok and finance_ok)", "DRuleStep(pay)"),
            ("false", "DRuleInit"),
        ):
            with self.subTest(rule=rule):
                res = _cli(design=unsafe + f"\nrule {rule}\n")
                self.assertEqual(res.returncode, 1, res)
                self.assertEqual(res.stdout.splitlines()[0], f"REFINEMENT VIOLATION: {name}")
                self.assertIn("  s = {", res.stdout)
                self.assertEqual("  s' = {" in res.stdout, name.startswith("DRuleStep"))
                if name == "DRuleInit":
                    self.assertIn("This initial state does not satisfy the design rules.", res.stdout)
                    self.assertNotIn("strengthen", res.stdout)
                else:
                    self.assertIn("strengthen", res.stdout)

    def test_design_rule_induction_without_actions(self):
        d = "var p\ninit not p\nrule not p\ntrans next.p\nforbid false\n"
        r = "var q\ninit not q\nforbid false\n"
        res = _cli(d, r, "q := p\n")
        self.assertEqual(res.returncode, 1, res)
        self.assertIn("REFINEMENT VIOLATION: DRuleStep(trans)", res.stdout)
        self.assertIn('  s\' = {"p": true}', res.stdout)

    def test_requirement_must_be_safety_mode(self):
        for mode in ("ltl", "ltl_complete"):
            with self.subTest(mode=mode):
                liveness = f"mode {mode}\nsteps 1\nvar q\neventually q\n"
                safety = "var q\nforbid false\n"
                res = _cli(safety, liveness, "q := q\n")
                self.assertEqual(res.returncode, 2, res)
                self.assertEqual(res.stdout, "")
                self.assertIn("requirements must use mode bmc or induction", res.stderr)
                res = _cli(liveness, safety, "q := q\n")
                self.assertEqual(res.returncode, 0, res)

    def test_vacuous_design_is_not_a_verdict(self):
        res = _cli(design=DESIGN + "\ninit not phase==draft\n")
        self.assertEqual(res.returncode, 2, res)
        self.assertEqual(res.stdout, "")
        self.assertIn("vacuous design: no legal initial state", res.stderr)

    def test_map_allows_initial_bom(self):
        res = _cli(mapping="\ufeff" + MAP)
        self.assertEqual(res.returncode, 0, res)

    def test_bool_case_diagnostic(self):
        res = _cli(mapping=MAP.replace("manager_ok and finance_ok", "case (manager_ok) -> true"))
        self.assertEqual(res.returncode, 2, res)
        self.assertIn("case is only allowed for enum mappings", res.stderr)

    def test_tool_failure_and_replay_disagreement_dont_give_verdict(self):
        argv = ["xiryu.py", "refine", *(str(EXAMPLE / n) for n in ("design.xry", "requirements.xry", "map.txt"))]
        total_state = dict(phase="draft", manager_ok=False, finance_ok=False, returns=0)
        for answer, message in (
            (("REJECTED", None, None, "bad DRAT"), "no certified verdict (REJECTED)"),
            (("SAT", [total_state], None, ""), "internal error: SAT model did not replay"),
        ):
            with self.subTest(answer=answer), patch.object(sys, "argv", argv), patch.object(
                refine.runner, "_solve_and_certify", return_value=answer,
            ), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as raised:
                    xiryu.main()
                self.assertEqual(raised.exception.code, 2)
                self.assertEqual(out.getvalue(), "")
                self.assertIn(message, err.getvalue())

    def test_unexpected_exception_cannot_be_a_violation(self):
        argv = ["xiryu.py", "refine", *(str(EXAMPLE / n) for n in ("design.xry", "requirements.xry", "map.txt"))]
        with patch.object(sys, "argv", argv), patch.object(
            refine.runner, "_solve_and_certify", side_effect=RuntimeError("unexpected fault"),
        ), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as raised:
                xiryu.main()
        self.assertEqual(raised.exception.code, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("internal error", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_actionless_steps_and_stutter(self):
        design = "var p\ninit not p\ntrans next.p\nforbid false\n"
        req = "var q\ninit not q\ntrans not q and next.q\nforbid q\n"
        res = _cli(design, req, "q := p\n")
        self.assertEqual(res.returncode, 0, res)  # second design step stutters, even though req.trans is false then
        res = _cli(design, req.replace("trans not q and next.q", "trans false"), "q := p\n")
        self.assertEqual(res.returncode, 1, res)
        self.assertIn("REFINEMENT VIOLATION: Step(trans)", res.stdout)

    def test_duplicate_enum_results_and_int_range(self):
        d = "var p\nint n 0..2\ninit n==0\nrule n < 2\ntrans next.n==n\nforbid false\n"
        r = "enum e = yes | no\nint x 0..2\nforbid false\n"
        m = "e := case (p -> p) -> yes | (p) -> yes\nx := n + 1\n"
        res = _cli(d, r, m)
        self.assertEqual(res.returncode, 0, res)
        res = _cli(d.replace("rule n < 2\n", ""), r, m)
        self.assertEqual(res.returncode, 1, res)
        self.assertIn("REFINEMENT VIOLATION: MapTotal", res.stdout)
        self.assertIn('"x": 3', res.stdout)
        res = _cli(d, r, m.replace("(p) -> yes", "(p) -> no"))
        self.assertEqual(res.returncode, 1, res)
        self.assertIn("REFINEMENT VIOLATION: MapTotal", res.stdout)
        self.assertIn('"matches": ["yes", "no"]', res.stdout)

    def test_map_trailing_hash_comments_and_line_numbers(self):
        self.assertIs(refine.parse_refinement_map, refine.parse_mapping)
        d = "var p\nint n 0..2\ninit n==0\nrule n < 2\ntrans next.n==n\nforbid false\n"
        r = "enum e = yes | no\nint x 0..2\nvar q\nforbid false\n"
        m_ok = (
            "   # leading indented comment with := and ->\n"
            "e := case (p) -> yes | (not p) -> no # enum trailing comment | -> :=\n"
            "\n"
            "x := n + 1 # int trailing comment\n"
            "q := p and true # bool trailing comment # second hash\n"
        )
        res = _cli(d, r, m_ok)
        self.assertEqual(res.returncode, 0, res)
        self.assertEqual(res.stdout, "REFINES\n")

        # Line numbers in SPEC ERROR diagnostics must stay exact after comment stripping.
        m_bad_line5 = (
            "# line 1 comment\n"
            "e := case (p) -> yes | (not p) -> no # line 2 ok\n"
            "\n"
            "x := n + 1 # line 4 ok\n"
            "q := undeclared_var # line 5 bad\n"
        )
        res_bad = _cli(d, r, m_bad_line5)
        self.assertEqual(res_bad.returncode, 2, res_bad)
        self.assertIn("map.txt:5:", res_bad.stderr)
        self.assertIn("undeclared_var", res_bad.stderr)

        # `:= # comment` has an empty RHS after stripping `#` and must report the exact line.
        m_empty_rhs = (
            "e := case (p) -> yes | (not p) -> no\n"
            "x := n + 1\n"
            "q := # nothing before comment\n"
        )
        res_empty = _cli(d, r, m_empty_rhs)
        self.assertEqual(res_empty.returncode, 2, res_empty)
        self.assertIn("map.txt:3:", res_empty.stderr)
        self.assertIn("Expected `<requirement variable> := <expression>`", res_empty.stderr)


class DeclarativeRefineTest(unittest.TestCase):
    WORKFLOW_DESIGN = """\
mode bmc
horizon 6
states draft, manager_review, finance_review, approved, paid
initial draft
roles clerk, manager, finance
flags manager_ok, finance_ok
counter returns 2

assume (state == draft or state == manager_review) -> (not manager_ok and not finance_ok)
assume state == finance_review -> (manager_ok and not finance_ok)
assume state == approved -> (manager_ok and finance_ok)

transition send: draft -> manager_review by clerk
transition manager_pass: manager_review -> finance_review by manager set manager_ok
transition send_back: finance_review -> manager_review by finance when returns < 2 clear manager_ok inc returns
transition finance_pass: finance_review -> approved by finance set finance_ok
transition pay: approved -> paid by finance

forbid_state paid when not (manager_ok and finance_ok)
"""

    SM_REQ = """\
mode induction
steps 1
states draft, submitted, approved, paid
initial draft
flags authorized

assume state == approved -> authorized

transition submit: draft -> submitted
transition approve: submitted -> approved set authorized
transition pay: approved -> paid

never state == paid and not authorized
"""

    DSL_MAP = """\
# Concrete workflow -> abstract state_machine refinement map
state := case (state == draft) -> draft | (state == manager_review or state == finance_review) -> submitted | (state == approved) -> approved | (state == paid) -> paid # trailing comment
authorized := manager_ok and finance_ok # both approvals required
"""

    def test_same_domain_state_machine_verified_and_violation(self):
        d_sm = """\
mode bmc
steps 4
states idle, step1, step2, done
initial idle
flags a_ok, b_ok
assume state == idle -> (not a_ok and not b_ok)
assume state == step1 -> (a_ok and not b_ok)
assume state == step2 -> (a_ok and b_ok)
assume state == done -> (a_ok and b_ok)
transition start: idle -> step1 set a_ok
transition finish_prep: step1 -> step2 set b_ok
transition complete: step2 -> done when a_ok and b_ok
never state == done and not (a_ok and b_ok)
"""
        r_sm = """\
mode induction
steps 1
states idle, working, done
initial idle
flags ready
assume state == done -> ready
transition begin: idle -> working
transition mark_ready: working -> working set ready
transition complete: working -> done when ready
never state == done and not ready
"""
        m_sm = (
            "state := case (state == idle) -> idle | (state == step1 or state == step2) -> working | (state == done) -> done # map states\n"
            "ready := a_ok and b_ok # readiness\n"
        )
        res = _cli(d_sm, r_sm, m_sm, extra_args=("--domain", "state_machine"))
        self.assertEqual(res.returncode, 0, res)
        self.assertEqual(res.stdout, "REFINES\n")

        # Fault: allow `step1 -> done` without `b_ok` (after dropping `assume state == done -> ...` so DRuleStep doesn't catch it first)
        d_bad = d_sm.replace("assume state == done -> (a_ok and b_ok)\n", "") + "transition shortcut: step1 -> done\n"
        r_no_rule = r_sm.replace("assume state == done -> ready\n", "")
        res_bad = _cli(d_bad, r_no_rule, m_sm, extra_args=("--domain", "state_machine"))
        self.assertEqual(res_bad.returncode, 1, res_bad)
        self.assertIn("REFINEMENT VIOLATION: Step(shortcut)", res_bad.stdout)
        self.assertIn('"state": "step1"', res_bad.stdout)
        self.assertIn('"state": "done"', res_bad.stdout)
        self.assertIn('"ready": false', res_bad.stdout)

    def test_cross_domain_workflow_refines_state_machine_and_violation(self):
        res = _cli(
            self.WORKFLOW_DESIGN,
            self.SM_REQ,
            self.DSL_MAP,
            extra_args=("--design-domain", "workflow", "--req-domain", "state_machine"),
        )
        self.assertEqual(res.returncode, 0, res)
        self.assertEqual(res.stdout, "REFINES\n")

        # Fault: map finance_review back to draft -> manager_pass violates Step
        bad_map = self.DSL_MAP.replace(
            "(state == manager_review or state == finance_review) -> submitted",
            "(state == manager_review) -> submitted | (state == finance_review) -> draft",
        )
        res_bad = _cli(
            self.WORKFLOW_DESIGN,
            self.SM_REQ,
            bad_map,
            extra_args=("--design-domain", "workflow", "--req-domain", "state_machine"),
        )
        self.assertEqual(res_bad.returncode, 1, res_bad)
        self.assertIn("REFINEMENT VIOLATION: Step(manager_pass)", res_bad.stdout)
        self.assertIn('"state": "manager_review"', res_bad.stdout)
        self.assertIn('"state": "finance_review"', res_bad.stdout)
        self.assertIn('map(s) = {"authorized": false, "state": "submitted"}', res_bad.stdout)
        self.assertIn('map(s\') = {"authorized": false, "state": "draft"}', res_bad.stdout)

    def test_cluster_pool_refines_state_machine_and_mixed_dsl_xry(self):
        cluster_design = """\
mode induction
steps 1
pool nodes 3 {
  healthy: bool = true
  leader: bool = false
}
assume forall(n in nodes: n.leader -> n.healthy)
assume count(n in nodes: n.leader) <= 1
action elect(n in nodes): n.healthy and count(m in nodes: m.leader) == 0 => next(n.leader)
action step_down(n in nodes): n.leader => not next(n.leader)
quorum_ready nodes
single_leader nodes
"""
        sm_req = """\
mode induction
steps 1
states leaderless, active
initial leaderless
transition elect_any: leaderless -> active
transition lose_leader: active -> leaderless
never false
"""
        m_cluster = (
            "state := case (count(n in nodes: n.leader) == 0) -> leaderless "
            "| (count(n in nodes: n.leader) == 1) -> active # pool aggregate in map\n"
        )
        res = _cli(
            cluster_design,
            sm_req,
            m_cluster,
            extra_args=("--design-domain", "cluster", "--req-domain", "state_machine"),
        )
        self.assertEqual(res.returncode, 0, res)
        self.assertEqual(res.stdout, "REFINES\n")

        # Mix concrete `.dsl` design (`workflow`) against raw `.xry` requirement (`REQ`)
        res_mix1 = _cli(
            self.WORKFLOW_DESIGN,
            REQ,
            self.DSL_MAP.replace("state :=", "stage :="),
            extra_args=("--design-domain", "workflow"),
        )
        self.assertEqual(res_mix1.returncode, 0, res_mix1)

        # Mix raw `.xry` design (`DESIGN`) against declarative `.dsl` requirement (`SM_REQ`)
        res_mix2 = _cli(
            DESIGN,
            self.SM_REQ,
            MAP.replace("stage :=", "state :="),
            extra_args=("--req-domain", "state_machine"),
        )
        self.assertEqual(res_mix2.returncode, 0, res_mix2)

    def test_custom_toml_schema_and_drat_tv_enforced_before_refine(self):
        schema_toml = """\
[domain]
name = "custom_ref_dom"
extends = "state_machine"

[exprs.both_ok]
params = [{ name = "a", type = "flag" }, { name = "b", type = "flag" }]
expr = "{a} and {b}"
"""
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            sp = td_p / "custom_ref_dom.toml"
            sp.write_text(schema_toml, encoding="utf-8")
            d_file = td_p / "d.dsl"
            r_file = td_p / "r.dsl"
            m_file = td_p / "map.txt"
            d_file.write_text(self.WORKFLOW_DESIGN, encoding="utf-8")
            r_file.write_text(self.SM_REQ, encoding="utf-8")
            m_file.write_text(self.DSL_MAP, encoding="utf-8")

            # Use custom .toml with [exprs.both_ok] on design side:
            d_sm = (
                "mode bmc\nsteps 3\nstates draft, review, approved, paid\ninitial draft\n"
                "flags m_ok, f_ok\n"
                "assume (state == draft or state == review) -> not both_ok(m_ok, f_ok)\n"
                "assume state == approved -> both_ok(m_ok, f_ok)\n"
                "transition submit: draft -> review\n"
                "transition approve: review -> approved set m_ok, f_ok\n"
                "transition pay: approved -> paid\n"
                "never state == paid and not both_ok(m_ok, f_ok)\n"
            )
            d_sm_file = td_p / "d_sm.dsl"
            d_sm_file.write_text(d_sm, encoding="utf-8")
            m_sm_file = td_p / "map_sm.txt"
            m_sm_file.write_text(
                "state := case (state == draft) -> draft | (state == review) -> submitted "
                "| (state == approved) -> approved | (state == paid) -> paid\n"
                "authorized := both_ok(m_ok, f_ok) # expr macro in map.txt\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "xiryu.py"),
                    "refine",
                    "--design-domain",
                    str(sp),
                    "--req-domain",
                    "state_machine",
                    str(d_sm_file),
                    str(r_file),
                    str(m_sm_file),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc)
            self.assertEqual(proc.stdout, "REFINES\n")

            # Verify 1-step DRAT TV is called and blocks refine on TV_FAIL
            fake_fail = refine.domain_tv.TVResult(status=refine.domain_tv.TV_FAIL, reason="injected mismatch")
            argv = [
                "xiryu.py",
                "refine",
                "--design-domain",
                "workflow",
                "--req-domain",
                "state_machine",
                str(d_file),
                str(r_file),
                str(m_file),
            ]
            with patch.object(sys, "argv", argv), patch.object(
                refine.domain_tv, "validate_translation", return_value=fake_fail
            ) as tv_mock, redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as raised:
                    xiryu.main()
                self.assertEqual(raised.exception.code, 2)
                self.assertEqual(tv_mock.call_count, 1)
                self.assertEqual(out.getvalue(), "")
                self.assertIn("DOMAIN MISMATCH", err.getvalue())

    def test_python_dsfl_and_unknown_domain_errors(self):
        for flag in ("--domain", "--design-domain", "--req-domain"):
            with self.subTest(flag=flag, domain="approval_flow"):
                res = _cli(extra_args=(flag, "approval_flow"))
                self.assertEqual(res.returncode, 2, res)
                self.assertEqual(res.stdout, "")
                self.assertIn("[xiryu] ERROR:", res.stderr)
                self.assertIn("declarative .toml DSFLs", res.stderr)

        res_unk = _cli(extra_args=("--domain", "nonexistent_domain_xyz"))
        self.assertEqual(res_unk.returncode, 2, res_unk)
        self.assertEqual(res_unk.stdout, "")
        self.assertIn("[xiryu] ERROR:", res_unk.stderr)
        self.assertIn("declarative .toml DSFLs", res_unk.stderr)

        liveness_req = (
            "mode ltl_complete\nsteps 1\nstates draft, paid\ninitial draft\n"
            "transition pay: draft -> paid\nleads_to state == draft -> state == paid\n"
        )
        res_ltl = _cli(
            self.WORKFLOW_DESIGN,
            liveness_req,
            "state := case (state == paid) -> paid | (state != paid) -> draft\n",
            extra_args=("--design-domain", "workflow", "--req-domain", "state_machine"),
        )
        self.assertEqual(res_ltl.returncode, 2, res_ltl)
        self.assertIn("SPEC ERROR", res_ltl.stderr)
        self.assertIn("requirements must use mode bmc or induction", res_ltl.stderr)


# Independent structured generator and interpreter. The compiler and refine never see
# these objects: they get text from the renderer, while the oracle uses Python values.
@dataclass(frozen=True)
class Model:
    init: tuple                  # conjunction of (slot, value) tests
    rule: tuple                  # two tests, first implies second
    trans: tuple | bool          # a current-state test implies a next-state test, or constant
    actions: tuple               # (guard test, updates), updates are constants or relative offsets


@dataclass(frozen=True)
class Layout:
    prefix: str
    flips: tuple
    enum_order: tuple
    reflect: bool
    extra: str = ""
    int_max: int = 2

    @property
    def e(self):
        return len(self.flips)

    def var(self, slot):
        if slot < self.e:
            return f"{self.prefix}b{slot}"
        return self.prefix + ("phase", "n", "aux")[slot - self.e]

    def enum(self, physical):
        return f"{self.prefix}v{physical}"

    def literal(self, test, nxt=False):
        i, v = test
        name = ("next." if nxt else "") + self.var(i)
        if i < self.e or (i == self.e + 2 and self.extra == "bool"):
            flip = self.flips[i] if i < self.e else False
            return name if bool(v) != flip else "not " + name
        if i == self.e:
            return f"{name}=={self.enum(self.enum_order.index(v))}"
        return f"{name}=={2 - v if i == self.e + 1 and self.reflect else v}"

    def render(self, model):
        lines = [*(f"var {self.var(i)}" for i in range(self.e)),
                 f"enum {self.var(self.e)} = " + " | ".join(self.enum(i) for i in range(len(self.enum_order))),
                 f"int {self.var(self.e + 1)} 0..{self.int_max}", "forbid false"]
        if self.extra == "bool":
            lines.append(f"var {self.var(self.e + 2)}")
        elif self.extra == "int":
            lines.append(f"int {self.var(self.e + 2)} 0..2")
        lines.extend(f"init {self.literal(t)}" for t in model.init)
        if model.rule:
            lines.append(f"rule {self.literal(model.rule[0])} -> {self.literal(model.rule[1])}")
        if isinstance(model.trans, bool):
            lines.append(f"trans {str(model.trans).lower()}")
        else:
            lines.append(f"trans {self.literal(model.trans[0])} -> {self.literal(model.trans[1], True)}")
        for j, (test, updates) in enumerate(model.actions):
            effect = []
            for i, v, relative in updates:
                name = self.var(i)
                delta = -v if self.reflect else v
                effect.append(f"next.{name}=={name}{delta:+d}" if relative else self.literal((i, v), True))
            lines.append(f"action {self.prefix}act{j}: {self.literal(test)} => {' and '.join(effect)}")
        return "\n".join(lines)

    def decode(self, state):
        n = state[self.e + 1]
        return (*[v ^ flip for v, flip in zip(state, self.flips)], self.enum_order[state[self.e]],
                2 - n if self.reflect else n, *state[self.e + 2:])


def _map_text(layout, req, fault):
    lines = []
    for i, flip in enumerate(layout.flips):
        name = layout.var(i)
        expr = f"({name} <-> false)" if flip else f"{name} and true"
        lines.append(f"{req.var(i)} := {expr}")
    i = layout.e
    branches = [f"({layout.var(i)}=={layout.enum(p)}) -> {req.enum(v)}" for p, v in enumerate(layout.enum_order)]
    if fault == "gap":
        branches = branches[1:]
    if fault == "overlap":
        branches.append(f"({layout.var(i)}=={layout.enum(0)}) -> {req.enum((layout.enum_order[0] + 1) % len(branches))}")
    lines.append(f"{req.var(i)} := case " + " | ".join(branches))
    n = layout.var(i + 1)
    expr = f"(2 - {n})" if layout.reflect else f"({n} + 0)"
    if layout.extra == "int":
        expr += f" + {layout.var(i + 2)}"
    lines.append(f"{req.var(i + 1)} := {expr}" + (" + 1" if fault == "range" else ""))
    return "\n".join(lines)


def _cases(seed, count):
    rng = random.Random(seed)
    for j in range(count):
        bits, vals = rng.choice((3, 4)), rng.choice((2, 3))
        sizes = (2,) * bits + (vals, 3)
        dl = Layout("d", tuple(bool(rng.getrandbits(1)) for _ in range(bits)),
                    tuple(rng.sample(range(vals), vals)), bool(rng.getrandbits(1)))
        rl = Layout("r", (False,) * bits, tuple(range(vals)), False)

        def lit(i=None):
            i = rng.randrange(len(sizes)) if i is None else i
            return i, rng.randrange(sizes[i])

        def action():
            updates = []
            for i in rng.sample(range(len(sizes)), rng.choice((1, 1, 2))):
                relative = i == bits + 1 and bool(rng.getrandbits(1))
                updates.append((i, rng.choice((-1, 1)) if relative else rng.randrange(sizes[i]), relative))
            return (lit(), tuple(updates))

        d = Model((lit(rng.randrange(bits)), lit(bits + 1)), (lit(), lit()),
                  rng.choice((True, (lit(), lit()))), tuple(action() for _ in range(rng.randint(2, 4))))
        mode = j % 8
        r = d
        if mode == 2:
            i, v = d.init[0]
            r = replace(d, init=((i, 1 - v), d.init[1]))
        elif mode == 3:
            r = replace(d, rule=(lit(), lit()))
        elif mode == 4:
            r = replace(d, trans=(lit(), lit()))
        elif mode == 5:
            r = replace(d, actions=(action(),) + d.actions[1:])
        elif mode == 6:
            r = replace(d, init=(lit(),), rule=(lit(), lit()), trans=(lit(), lit()),
                        actions=tuple(action() for _ in range(rng.randint(2, 4))))
        elif mode == 7:
            r = replace(d, actions=tuple(reversed(d.actions)))
        fault = ("gap", "overlap", "range")[j % 3] if 320 <= j < 344 else None
        family = "original"
        if j >= 344:
            # Keep the extra families independently populated with both passing and failing
            # examples. The random layouts, initial constraints and base actions vary within each.
            family = ("many-to-one", "two ints", "no actions")[j % 3]
            favorable = (j // 3) % 2 == 0
            d = replace(d, rule=(), trans=True)
            if family == "many-to-one":
                dl = replace(dl, extra="bool")
                hidden_update = (lit(), ((len(sizes), 1, False),))
                r = replace(d, trans=favorable)
                d = replace(d, actions=d.actions[:-1] + (hidden_update,))
                # Keep a nonstuttering shared action; the private update must stutter.
                change = ((0, 0), ((0, 1, False),))
                d = replace(d, actions=(change,) + d.actions[1:])
                r = replace(r, actions=(change,) + r.actions[1:])
            elif family == "two ints":
                dl, rl = replace(dl, extra="int"), replace(rl, int_max=4)
                change = (lit(), ((len(sizes), rng.choice((0, 1, 2)), False),))
                d = replace(d, actions=(change,) + d.actions[1:])
                r = Model((), (), favorable, ())
            else:
                d = replace(d, actions=(), trans=(lit(), lit()))
                r = replace(d, trans=d.trans if favorable else False)
            if j % 17 == 0:
                i, v = d.init[0]  # a boolean initial test
                d = replace(d, init=d.init + ((i, 1 - v),))
        yield family, sizes, dl, rl, d, r, fault


def _oracle(sizes, dl, rl, d, r, fault, *, forget_req_frame=False):
    extra_sizes = (2,) if dl.extra == "bool" else (3,) if dl.extra == "int" else ()
    concrete = [(s, dl.decode(s)) for s in product(*(range(n) for n in sizes + extra_sizes))]
    raw = [sem for _, sem in concrete]
    r_states = tuple(product(*(range(n) for n in sizes[:-1] + (rl.int_max + 1,))))
    domain = set(r_states)

    def test(st, lit):
        i, v = lit
        return st[i] == v

    def legal(st, model):
        return not model.rule or not test(st, model.rule[0]) or test(st, model.rule[1])

    def transition(s, t, model):
        if isinstance(model.trans, bool):
            return model.trans
        return not test(s, model.trans[0]) or test(t, model.trans[1])

    def edges(sources, targets, model, action, forget_frame=False):
        if action is None:
            yield from ((s, t) for s in sources for t in targets if transition(s, t, model))
            return
        guard, updates = action
        for s in sources:
            if not test(s, guard):
                continue
            target = {i: s[i] + v if relative else v for i, v, relative in updates}
            for t in targets:
                if (transition(s, t, model)
                        and all(t[i] == v for i, v in target.items())
                        and (forget_frame or all(t[i] == v for i, v in enumerate(s) if i not in target))):
                    yield s, t

    def actions(model):
        return model.actions or (None,)

    def tag(j, action):
        return "trans" if action is None else f"dact{j}"

    initial = [s for s in raw if all(test(s, a) for a in d.init)]
    init_preserves_rule = all(legal(s, d) for s in initial)
    result = {"DRuleInit": init_preserves_rule}
    if not init_preserves_rule:
        return result
    if not initial:
        return {**result, "InitialState": False}
    d_legal = [s for s in raw if legal(s, d)]
    for j, action in enumerate(actions(d)):
        result[f"DRuleStep({tag(j, action)})"] = all(legal(t, d) for _, t in edges(d_legal, raw, d, action))
    images = {}
    for physical, s in concrete:
        if not legal(s, d):
            continue
        if physical[dl.e] == 0 and fault in ("gap", "overlap"):
            return {**result, "MapTotal": False}
        image = s[:len(sizes)]
        if dl.extra == "int":
            image = (*image[:-1], image[-1] + s[-1])
        if fault == "range":
            image = (*image[:-1], image[-1] + 1)
        if image not in domain:
            return {**result, "MapTotal": False}
        images[s] = image
    result.update({
        "MapTotal": True,
        "Init": all(not all(test(s, a) for a in d.init) or all(test(images[s], a) for a in r.init)
                    for s in d_legal),
        "Rule": all(legal(images[s], r) for s in d_legal),
    })
    # Include steps at illegal requirement endpoints here: Rule is checked separately,
    # so Step must not implicitly filter the mapped endpoints when Rule fails.
    r_edges = {edge for action in actions(r) for edge in edges(r_states, r_states, r, action, forget_req_frame)}
    for j, action in enumerate(actions(d)):
        result[f"Step({tag(j, action)})"] = all(images[s] == images[t] or (images[s], images[t]) in r_edges
                                               for s, t in edges(d_legal, d_legal, d, action))
    return result


class DifferentialRefine(unittest.TestCase):
    def test_finite_state_oracle(self):
        seed, count = 0x51F17E, 608
        totals, families, outcomes, broken_cases = Counter(), Counter(), Counter(), []
        for i, (family, sizes, dl, rl, design, req, fault) in enumerate(_cases(seed, count)):
            d, r, m = dl.render(design), rl.render(req), _map_text(dl, rl, fault)
            expected = _oracle(sizes, dl, rl, design, req, fault)
            actual = _decisions(d, r, m)
            self.assertEqual(actual, expected, f"seed={seed} case={i}\n{d}\n---\n{r}\n---\n{m}")
            verdict = "REFINES" if all(actual.values()) else "VACUOUS" if "InitialState" in actual else "VIOLATION"
            totals[verdict] += 1
            families[family, verdict] += 1
            for name, accepted in actual.items():
                outcomes[name.split("(")[0], accepted] += 1
            if _oracle(sizes, dl, rl, design, req, fault, forget_req_frame=True) != actual:
                broken_cases.append(i)
        self.assertGreaterEqual(totals["REFINES"], 80)
        self.assertGreaterEqual(totals["VIOLATION"], 80)
        self.assertGreaterEqual(outcomes["MapTotal", True], 300)
        for family in ("many-to-one", "two ints", "no actions"):
            self.assertGreater(families[family, "REFINES"], 0, family)
            self.assertGreater(families[family, "VIOLATION"], 0, family)
        for kind in ("DRuleInit", "DRuleStep", "MapTotal", "Init", "Rule", "Step"):
            self.assertGreater(outcomes[kind, False], 0, kind)
        self.assertTrue(broken_cases, "ignoring requirement frame must change at least one verdict")
        print(f"refine differential: seed={seed}, pairs={count}, {dict(totals)}, mismatches=0; "
              f"obligations={dict(sorted(outcomes.items()))}; "
              f"families={dict(sorted(families.items()))}; "
              f"broken oracle: {len(broken_cases)} mismatching pairs, first case={broken_cases[0]}", flush=True)


if __name__ == "__main__":
    unittest.main()
