"""Calibrate refinement against injected faults and a finite-state Python oracle."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from itertools import product
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helpers import make_python_exe  # also puts xiryu-forge/ on sys.path
from native_cli import native_xiryu
import bmc_compiler as bc
from domain_tv import _eval_a
import runner


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/refine"
DESIGN, REQ, MAP = ((EXAMPLE / name).read_text(encoding="utf-8") for name in ("design.xry", "requirements.xry", "map.txt"))


def _run_refine(args, env=None):
    """The native `xiryu refine` (Issue #137 P2b: `refine` is native only; the Python `refine.py` is gone)."""
    return subprocess.run(
        [str(native_xiryu()), "refine", *map(str, args)],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False, timeout=300,
        env=None if env is None else {**os.environ, **env},
    )


def _cli(design=DESIGN, req=REQ, mapping=MAP, extra_args=(), env=None):
    with tempfile.TemporaryDirectory() as temp:
        files = tuple(Path(temp) / n for n in ("d.xry", "r.xry", "map.txt"))
        for path, text in zip(files, (design, req, mapping)):
            path.write_text(text, encoding="utf-8")
        return _run_refine([*extra_args, *files], env=env)


def _holds(exprs, current, nxt=None) -> bool:
    """The oracles' evaluator: every expression holds on (current, nxt) (`domain_tv._eval_a`, as the removed
    `refine._holds` did); it is not the refinement checker under test (the native binary is)."""
    return all(_eval_a(expr, current, nxt) for expr in exprs)


VACUOUS = "VACUOUS"


def _cli_outcome(res) -> str:
    """What one native `xiryu refine` run decided: `REFINES`, the first failing obligation, or `VACUOUS`
    (no legal initial state: exit 2, no verdict). Anything else fails the test."""
    if res.returncode == 0 and res.stdout == "REFINES\n":
        return "REFINES"
    if res.returncode == 1 and res.stdout.startswith("REFINEMENT VIOLATION: "):
        return res.stdout.splitlines()[0][len("REFINEMENT VIOLATION: "):]
    if res.returncode == 2 and res.stdout == "" and "vacuous design: no legal initial state" in res.stderr:
        return VACUOUS
    raise AssertionError(f"unexpected refine outcome: exit {res.returncode}\n{res.stdout}{res.stderr}")


def _first_failure(decisions: dict) -> str:
    """The CLI outcome an obligation table (name -> holds, in obligation order) predicts: the CLI stops at the
    first obligation that fails (`InitialState` False is the vacuous design, exit 2)."""
    for name, holds in decisions.items():
        if not holds:
            return VACUOUS if name == "InitialState" else name
    return "REFINES"


def _observed_prefix(decisions: dict) -> dict:
    """The obligations a CLI run decides observably: all of them up to and including the first failure."""
    out = {}
    for name, holds in decisions.items():
        out[name] = holds
        if not holds:
            break
    return out


def _native_outcomes(jobs, extra_args=()):
    """[(design, requirement, mapping)] -> native CLI outcomes, run in parallel."""
    def one(job):
        return _cli_outcome(_cli(*job, extra_args=extra_args))

    with ThreadPoolExecutor(max_workers=min(16, os.cpu_count() or 1)) as pool:
        return list(pool.map(one, jobs))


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

    def test_rejected_proof_gives_no_verdict(self):
        """A kernel that rejects every DRAT proof: no verdict (exit 2, empty stdout), never REFINES or a
        violation. (The Python-internal variants, a mocked `_solve_and_certify` returning REJECTED / a
        non-replaying SAT model / raising, went with `refine.py`, Issue #137 P2b.)"""
        with tempfile.TemporaryDirectory() as td:
            kernel = make_python_exe(Path(td), "reject_all", (
                "if '--protocol' in sys.argv:\n"
                "    print('xiryu-kernel protocol 2')\n"
                "    sys.exit(0)\n"
                "sys.stdin.buffer.read()\n"
                "print('bad DRAT', file=sys.stderr)\n"
                "sys.exit(1)\n"
            ))
            res = _run_refine([str(EXAMPLE / n) for n in ("design.xry", "requirements.xry", "map.txt")],
                              env={"XIRYU_KERNEL": str(kernel)})
        self.assertEqual(res.returncode, 2, res)
        self.assertEqual(res.stdout, "")
        self.assertEqual(res.stderr, "[xiryu] ERROR: refine: DRuleInit: no certified verdict (REJECTED): bad DRAT\n")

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
            proc = _run_refine([
                "--design-domain", str(sp), "--req-domain", "state_machine",
                str(d_sm_file), str(r_file), str(m_sm_file),
            ])
            self.assertEqual(proc.returncode, 0, proc)
            self.assertEqual(proc.stdout, "REFINES\n")

            # The 1-step DRAT TV runs before refine and blocks it: with a kernel that rejects every
            # certificate, the design's TV fails (DOMAIN MISMATCH, exit 2) and no refinement verdict is printed.
            kernel = make_python_exe(td_p, "reject_all", (
                "if '--protocol' in sys.argv:\n"
                "    print('xiryu-kernel protocol 2')\n"
                "    sys.exit(0)\n"
                "sys.stdin.buffer.read()\n"
                "sys.exit(1)\n"
            ))
            proc = _run_refine([
                "--design-domain", "workflow", "--req-domain", "state_machine", str(d_file), str(r_file), str(m_file),
            ], env={"XIRYU_KERNEL": str(kernel)})
            self.assertEqual(proc.returncode, 2, proc)
            self.assertEqual(proc.stdout, "")
            self.assertIn(f"DOMAIN MISMATCH: 1-step translation validation failed on {d_file}", proc.stderr)
            # The same files with the real kernel refine (the TV failure above is the kernel's, not the specs').
            proc = _run_refine([
                "--design-domain", "workflow", "--req-domain", "state_machine", str(d_file), str(r_file), str(m_file),
            ])
            self.assertEqual((proc.returncode, proc.stdout), (0, "REFINES\n"), proc)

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
        """The independent finite-state oracle (`_oracle`, plain Python values, never the compiler) against the
        native `xiryu refine` on generated text. The CLI stops at the first failing obligation, so each case
        compares the oracle's first failure (or REFINES / the vacuous design) with the CLI's; the obligation
        statistics count the obligations the CLI decided (those up to and including the first failure).

        The frame check (an oracle that forgets the requirement's frame must disagree with the CLI somewhere):
        in this corpus the frame only changes obligations behind an earlier failing DRuleStep, which the CLI
        does not reach, so each case where the two oracles differ anywhere is also run without its
        DRuleStep-failing design actions; those variants are compared with the oracle as well, and at least one
        must have a different first failure under the frame-forgetting oracle."""
        seed, count = 0x51F17E, 608
        totals, families, outcomes, broken_cases, frame_variants = Counter(), Counter(), Counter(), [], []
        cases = list(_cases(seed, count))
        texts = [(dl.render(design), rl.render(req), _map_text(dl, rl, fault))
                 for _family, _sizes, dl, rl, design, req, fault in cases]
        actuals = _native_outcomes(texts)
        for i, ((family, sizes, dl, rl, design, req, fault), (d, r, m), actual) in enumerate(zip(cases, texts, actuals)):
            expected = _oracle(sizes, dl, rl, design, req, fault)
            self.assertEqual(actual, _first_failure(expected), f"seed={seed} case={i}\n{d}\n---\n{r}\n---\n{m}")
            verdict = "REFINES" if actual == "REFINES" else "VACUOUS" if actual == VACUOUS else "VIOLATION"
            totals[verdict] += 1
            families[family, verdict] += 1
            for name, accepted in _observed_prefix(expected).items():
                outcomes[name.split("(")[0], accepted] += 1
            if _oracle(sizes, dl, rl, design, req, fault, forget_req_frame=True) != expected:
                kept = tuple(a for j, a in enumerate(design.actions) if expected.get(f"DRuleStep(dact{j})", True))
                frame_variants.append((i, sizes, dl, rl, replace(design, actions=kept), req, fault))
        variant_texts = [(dl.render(design), rl.render(req), _map_text(dl, rl, fault))
                         for _i, _sizes, dl, rl, design, req, fault in frame_variants]
        for (i, sizes, dl, rl, design, req, fault), (d, r, m), actual in zip(
                frame_variants, variant_texts, _native_outcomes(variant_texts)):
            expected = _oracle(sizes, dl, rl, design, req, fault)
            self.assertEqual(actual, _first_failure(expected), f"frame variant of case {i}\n{d}\n---\n{r}\n---\n{m}")
            if _first_failure(_oracle(sizes, dl, rl, design, req, fault, forget_req_frame=True)) != actual:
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


def _explicit_tarjan_sccs(nodes: list, adj: dict) -> list[list]:
    idx_counter = [0]
    indices = {}
    low = {}
    on_stack = set()
    stack = []
    sccs = []

    def strongconnect(v):
        indices[v] = low[v] = idx_counter[0]
        idx_counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in adj.get(v, ()):
            if w not in indices:
                strongconnect(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], indices[w])
        if low[v] == indices[v]:
            comp = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(comp)

    for n in nodes:
        if n not in indices:
            strongconnect(n)
    return sccs


class Phase1DeadlockFreeTest(unittest.TestCase):
    REQ = "var q\ninit not q\nforbid false\n"
    MAP = "q := p\n"

    def test_deadlock_guards_unsat_effect_overflow_and_actionless(self):
        # 1. Initial state exists, all action guards false -> DeadlockFree violation
        d_guard = "var p\ninit not p\naction go: false => next.p\nforbid false\n"
        r1 = _cli(d_guard, self.REQ, self.MAP, extra_args=("--check-deadlock-free",))
        self.assertEqual(r1.returncode, 1, r1)
        self.assertIn("REFINEMENT VIOLATION: DeadlockFree", r1.stdout)
        self.assertIn('s = {"p": false}', r1.stdout)
        self.assertIn('map(s) = {"q": false}', r1.stdout)

        # Default mode without --check-deadlock-free still passes for backwards compatibility
        r_def = _cli(d_guard, self.REQ, self.MAP)
        self.assertEqual(r_def.returncode, 0, r_def)

        # 2. Guard is true, but effect is unsatisfiable (next.p and not next.p)
        d_eff = "var p\ninit not p\naction bad: true => next.p and not next.p\nforbid false\n"
        r2 = _cli(d_eff, self.REQ, self.MAP, extra_args=("--check-deadlock-free",))
        self.assertEqual(r2.returncode, 1, r2)
        self.assertIn("REFINEMENT VIOLATION: DeadlockFree", r2.stdout)

        # 3. Guard is true, but bounded int overflow blocks n==2
        d_ovf = "var p\nint n 0..2\ninit not p and n==0\naction inc: true => next.n==n+1 and next.p\nforbid false\n"
        r3 = _cli(d_ovf, self.REQ, self.MAP, extra_args=("--check-deadlock-free",))
        self.assertEqual(r3.returncode, 1, r3)
        self.assertIn("REFINEMENT VIOLATION: DeadlockFree", r3.stdout)
        self.assertIn('"n": 2', r3.stdout)

        # 4. Actionless trans false
        d_actless = "var p\ninit not p\ntrans false\nforbid false\n"
        r4 = _cli(d_actless, self.REQ, self.MAP, extra_args=("--check-deadlock-free",))
        self.assertEqual(r4.returncode, 1, r4)
        self.assertIn("REFINEMENT VIOLATION: DeadlockFree", r4.stdout)

    def test_terminal_exclusion_alias_declarative_and_flag_errors(self):
        # Approval example terminates intentionally at phase==paid
        r_fail = _cli(extra_args=("--check-deadlock-free",))
        self.assertEqual(r_fail.returncode, 1, r_fail)
        self.assertIn("REFINEMENT VIOLATION: DeadlockFree", r_fail.stdout)
        self.assertIn('"phase": "paid"', r_fail.stdout)

        for flag in ("--check-deadlock-free", "--check-enabledness"):
            r_ok = _cli(extra_args=(flag, "--terminal", "phase==paid"))
            self.assertEqual(r_ok.returncode, 0, r_ok)
            self.assertEqual(r_ok.stdout, "REFINES\n")

        # --terminal without --check-deadlock-free is an error (exit 2)
        r_bad_term = _cli(extra_args=("--terminal", "phase==paid"))
        self.assertEqual(r_bad_term.returncode, 2, r_bad_term)
        self.assertIn("--terminal requires --check-deadlock-free", r_bad_term.stderr)

        # --max-states < 1 is an error (exit 2)
        r_bad_ms = _cli(extra_args=("--check-deadlock-free", "--max-states", "0"))
        self.assertEqual(r_bad_ms.returncode, 2, r_bad_ms)
        self.assertIn("--max-states", r_bad_ms.stderr)

        # Declarative state_machine with --check-deadlock-free --terminal
        d_sm = (
            "mode bmc\nsteps 2\nstates idle, done\ninitial idle\nflags ok\n"
            "assume state == done -> ok\n"
            "transition finish: idle -> done set ok\n"
            "never state == done and not ok\n"
        )
        r_sm = (
            "mode bmc\nsteps 1\nstates idle, done\ninitial idle\n"
            "transition go: idle -> done\n"
            "never false\n"
        )
        m_sm = "state := case (state == idle) -> idle | (state == done) -> done\n"
        r_dsl = _cli(
            d_sm, r_sm, m_sm,
            extra_args=("--domain", "state_machine", "--check-deadlock-free", "--terminal", "state == done"),
        )
        self.assertEqual(r_dsl.returncode, 0, r_dsl)
        self.assertEqual(r_dsl.stdout, "REFINES\n")

    def test_frame_generalized_cegar_scales_to_16_untouched_flags(self):
        flags = [f"f{i}" for i in range(16)]
        decls = "\n".join(f"var {f}" for f in flags)
        d = (
            "var p\n"
            + decls
            + "\ninit not p\n"
            + "action keep_p: p => next.p and unchanged(" + ", ".join(flags) + ")\n"
            + "action set_p: not p => next.p and unchanged(" + ", ".join(flags) + ")\n"
            + "forbid false\n"
        )
        r = _cli(d, self.REQ, self.MAP, extra_args=("--check-deadlock-free", "--max-states", "20"))
        self.assertEqual(r.returncode, 0, r)
        self.assertEqual(r.stdout, "REFINES\n")

    def test_deadlock_free_finite_state_differential_oracle(self):
        """Explicit brute-force oracle against the native `xiryu refine --check-deadlock-free`. The CLI reports the
        first failing obligation; before DeadlockFree only DRuleStep can fail here (the initial state is legal under
        either rule, the map is total and the requirement has no rule, step or action), so the oracle predicts
        DRuleStep from the same explicit states and DeadlockFree after it."""
        rng = random.Random(0xD3AD10C4)
        req_txt = "var qa\nenum qe = s0 | s1\ninit not qa and qe==s0\nforbid false\n"
        passed, failed, jobs = 0, 0, []
        for case_idx in range(100):
            use_actions = case_idx % 5 != 0
            n_max = 2
            rule_a = rng.choice([None, 0, 1])  # if not None: rule `e==s1 -> not a` or `rule n < 2`
            term_mode = rng.choice(["false", "e==s1", "a and n==2"])

            lines = ["var a", "enum e = s0 | s1", f"int n 0..{n_max}", "init not a and e==s0 and n==0", "forbid false"]
            if rule_a == 0:
                lines.append("rule e==s1 -> not a")
            elif rule_a == 1:
                lines.append("rule n < 2")

            # Global trans filter on odd cases
            use_trans_block = rng.randrange(4) == 0
            if use_trans_block:
                lines.append("trans not (e==s1 and next.e==s0 and next.n==0)")

            actions_spec = []
            if use_actions:
                # 2 randomized actions whose guards may leave gaps, or whose effects may overflow n or break rules
                for j in range(2):
                    g_cond = rng.choice(["true", "not a", "e==s0", "e==s1", "n < 2"])
                    n_upd = rng.choice(["next.n==n", "next.n==n+1", "next.n==0"])
                    e_upd = rng.choice(["unchanged(e)", "next.e==s0", "next.e==s1"])
                    a_upd = rng.choice(["unchanged(a)", "next.a", "not next.a"])
                    lines.append(f"action act{j}: {g_cond} => {n_upd} and {e_upd} and {a_upd}")
                    actions_spec.append((g_cond, n_upd, e_upd, a_upd))
            else:
                if rng.randrange(3) == 0:
                    lines.append("trans next.n==n+1 and unchanged(a) and unchanged(e)")
                else:
                    lines.append("trans (n < 2 -> next.n==n+1) and (n==2 -> next.n==0) and unchanged(a) and unchanged(e)")

            d_txt = "\n".join(lines) + "\n"
            m_txt = "qa := a\nqe := case (e==s0) -> s0 | (e==s1) -> s1\n"
            d_spec = bc.parse_spec(d_txt)

            # Explicit brute-force oracle over all 2 * 2 * 3 = 12 states
            states = [(a, e, n) for a in (False, True) for e in ("s0", "s1") for n in (0, 1, 2)]

            def legal(st):
                a, e, n = st
                if rule_a == 0 and e == "s1" and a:
                    return False
                if rule_a == 1 and n >= 2:
                    return False
                return True

            def is_term(st):
                a, e, n = st
                if term_mode == "e==s1":
                    return e == "s1"
                if term_mode == "a and n==2":
                    return a and n == 2
                return False

            def step_ok(s0, s1):
                st0 = {"a": s0[0], "e": s0[1], "n": s0[2]}
                st1 = {"a": s1[0], "e": s1[1], "n": s1[2]}
                if not _holds(d_spec.transitions, st0, st1):
                    return False
                if not d_spec.actions:
                    return True
                return any(_holds((act.guard, act.effect), st0, st1) for act in d_spec.actions)

            def act_step(act, s0, s1):
                st0 = {"a": s0[0], "e": s0[1], "n": s0[2]}
                st1 = {"a": s1[0], "e": s1[1], "n": s1[2]}
                return _holds(d_spec.transitions, st0, st1) and (act is None or _holds((act.guard, act.effect), st0, st1))

            legal_states = [st for st in states if legal(st)]
            expected_dl_free = all(
                is_term(st) or any(step_ok(st, st2) for st2 in legal_states)
                for st in legal_states
            )
            expected = "REFINES" if expected_dl_free else "DeadlockFree"
            for act in d_spec.actions or (None,):
                if not all(legal(t) for s in legal_states for t in states if act_step(act, s, t)):
                    expected = f"DRuleStep({'trans' if act is None else act.name})"
                    break
            jobs.append(((d_txt, req_txt, m_txt), term_mode, expected))
        actuals = []
        with ThreadPoolExecutor(max_workers=min(16, os.cpu_count() or 1)) as pool:
            actuals = list(pool.map(lambda job: _cli_outcome(_cli(*job[0], extra_args=(
                "--check-deadlock-free", "--terminal", job[1], "--max-states", "200"))), jobs))
        for case_idx, ((texts, term_mode, expected), actual) in enumerate(zip(jobs, actuals)):
            self.assertEqual(actual, expected, f"case {case_idx}\n{texts[0]}\nterm={term_mode}")
            if actual == "REFINES":
                passed += 1
            elif actual == "DeadlockFree":
                failed += 1
        self.assertGreater(passed, 20)
        self.assertGreater(failed, 20)


class Phase2RankingTest(unittest.TestCase):
    REQ = "var q\ninit q\ntrans (q -> (next.q or not next.q)) and ((not q) -> (not next.q))\nforbid false\n"

    def test_stutter_loop_negative_rank_convergent_and_at_rank(self):
        # 1. Stuttering spin loop violating StutterDecreases
        d_spin = (
            "var q\nint k 0..2\ninit q and k==2\n"
            "action spin: q => unchanged(q) and next.k==k\n"
            "action finish: q and k==0 => not next.q and next.k==0\n"
            "forbid false\n"
        )
        m_rank = "q := q\nrank := k\n"
        r_spin = _cli(d_spin, self.REQ, m_rank)
        self.assertEqual(r_spin.returncode, 1, r_spin)
        self.assertIn("REFINEMENT VIOLATION: StutterDecreases(spin)", r_spin.stdout)
        self.assertIn("  rank(s) = ", r_spin.stdout)
        self.assertIn("  rank(s') = ", r_spin.stdout)

        # 2. Negative rank violating RankNonNeg
        d_neg = (
            "var q\nint k -1..2\ninit q and k==2\n"
            "action dec: q and k > 0 => unchanged(q) and next.k==k-1\n"
            "action stay: not q => unchanged(q) and unchanged(k)\n"
            "forbid false\n"
        )
        r_neg = _cli(d_neg, self.REQ, m_rank)
        self.assertEqual(r_neg.returncode, 1, r_neg)
        self.assertIn("REFINEMENT VIOLATION: RankNonNeg", r_neg.stdout)
        self.assertIn("  rank(s) = -1", r_neg.stdout)

        # 3. Convergent bounded stuttering + terminal non-decreasing is skipped because terminal has no stuttering?
        # Wait: when !q, `finish` or `stay` leaves q==false, which is map-stuttering -> only if stay decreases OR goes to deadlock!
        d_conv = (
            "var q\nint k 0..2\ninit q and k==2\n"
            "action dec: q and k > 0 => unchanged(q) and next.k==k-1\n"
            "action finish: q and k==0 => not next.q and next.k==0\n"
            "forbid false\n"
        )
        r_conv = _cli(d_conv, self.REQ, m_rank)
        self.assertEqual(r_conv.returncode, 0, r_conv)
        self.assertEqual(r_conv.stdout, "REFINES\n")

        # 4. `@rank := ...` disambiguates when requirement itself declares `int rank`
        req_with_rank = "var q\nint rank 0..2\ninit q and rank==0\nforbid false\n"
        d_with_k = (
            "var q\nint k 0..2\nint r 0..2\ninit q and k==2 and r==0\n"
            "action dec: q and k > 0 => unchanged(q, r) and next.k==k-1\n"
            "action step: q and k==0 => not next.q and next.k==0 and next.r==1\n"
            "forbid false\n"
        )
        m_at = "q := q\nrank := r\n@rank := k\n"
        r_at = _cli(d_with_k, req_with_rank, m_at)
        self.assertEqual(r_at.returncode, 0, r_at)
        self.assertEqual(r_at.stdout, "REFINES\n")

        # 5. Declarative .dsl + `rank := ...` on integer counter
        d_sm = (
            "mode bmc\nsteps 2\nstates idle, prep, done\ninitial idle\ncounter work 2\n"
            "assume state == idle -> work == 0\n"
            "assume state == prep -> work == 1\n"
            "assume state == done -> work == 2\n"
            "transition p1: idle -> prep inc work\n"
            "transition p2: prep -> done inc work\n"
            "never false\n"
        )
        r_sm = (
            "mode induction\nsteps 1\nstates start, done\ninitial start\n"
            "transition go: start -> done\n"
            "never false\n"
        )
        m_sm = (
            "state := case (state == idle or state == prep) -> start | (state == done) -> done\n"
            "rank := 2 - work\n"
        )
        r_dsl = _cli(d_sm, r_sm, m_sm, extra_args=("--domain", "state_machine"))
        self.assertEqual(r_dsl.returncode, 0, r_dsl)
        self.assertEqual(r_dsl.stdout, "REFINES\n")

        # 6. Duplicate rank or `case` on rank fails cleanly (exit 2)
        for bad_map in (m_rank + "rank := k\n", "q := q\nrank := case (q) -> 0\n"):
            r_err = _cli(d_conv, self.REQ, bad_map)
            self.assertEqual(r_err.returncode, 2, r_err)
            self.assertIn("SPEC ERROR", r_err.stderr)

    def test_ranking_finite_state_differential_oracle(self):
        """Explicit oracle for RankNonNeg / StutterDecreases against the native `xiryu refine`. The CLI reports the
        first failing obligation (DRuleStep(a0), DRuleStep(a1), then RankNonNeg, StutterDecreases(a0),
        StutterDecreases(a1); the initial state is legal, the map total and the requirement has no rule or step);
        the oracle predicts that first failure from the same explicit states. The counters count the rank
        obligations the CLI decided."""
        rng = random.Random(0x2A4C02A1)
        req_txt = "var q\ninit q\nforbid false\n"
        passed_nn, failed_nn, passed_sd, failed_sd = 0, 0, 0, 0
        jobs = []

        for idx in range(100):
            lo_k = rng.choice([-1, 0])
            hi_k = 2
            offset = rng.choice([-1, 0, 1])
            rule_k = rng.choice([None, "k >= 0", "k <= 2"])
            # Two actions
            d_lines = ["var q", f"int k {lo_k}..{hi_k}", "init q and k==2", "forbid false"]
            if rule_k:
                d_lines.append(f"rule {rule_k}")
            act0_eff = rng.choice([
                f"next.k==k-1 and unchanged(q)" if lo_k == 0 else "next.k==k-1 and unchanged(q)",
                "next.k==k and unchanged(q)",
                "next.k==0 and not next.q",
            ])
            act1_eff = rng.choice([
                "next.k==k and not next.q",
                "next.k==k-1 and (next.q <-> q)",
                "unchanged(k, q)",
            ])
            d_lines.append(f"action a0: k > {lo_k} => {act0_eff}")
            d_lines.append(f"action a1: k == 0 => {act1_eff}")
            d_txt = "\n".join(d_lines) + "\n"
            m_txt = f"q := q\nrank := k + ({offset})\n"

            d_spec = bc.parse_spec(d_txt)

            # Explicit oracle, in the CLI's obligation order
            states = [(q, k) for q in (False, True) for k in range(lo_k, hi_k + 1)]
            legal = [
                st for st in states
                if _holds(d_spec.rules, {"q": st[0], "k": st[1]})
            ]

            def step(act, s0, s1):
                return _holds((act.guard, act.effect), {"q": s0[0], "k": s0[1]}, {"q": s1[0], "k": s1[1]})

            decisions = {}
            for act in d_spec.actions:
                decisions[f"DRuleStep({act.name})"] = all(t in legal for s0 in legal for t in states if step(act, s0, t))
            decisions["RankNonNeg"] = all(st[1] + offset >= 0 for st in legal)
            for act in d_spec.actions:
                decisions[f"StutterDecreases({act.name})"] = not any(
                    step(act, s0, s1) and s0[0] == s1[0] and (s1[1] + offset) >= (s0[1] + offset)
                    for s0 in legal for s1 in legal
                )
            jobs.append(((d_txt, req_txt, m_txt), decisions))

        actuals = _native_outcomes([texts for texts, _ in jobs])
        for idx, ((texts, decisions), actual) in enumerate(zip(jobs, actuals)):
            self.assertEqual(actual, _first_failure(decisions), f"idx={idx}\n{texts[0]}\n{texts[2]}")
            for name, holds in _observed_prefix(decisions).items():
                if name == "RankNonNeg":
                    passed_nn, failed_nn = passed_nn + holds, failed_nn + (not holds)
                elif name.startswith("StutterDecreases("):
                    passed_sd, failed_sd = passed_sd + holds, failed_sd + (not holds)

        self.assertGreater(passed_nn, 15)
        self.assertGreater(failed_nn, 15)
        self.assertGreater(passed_sd, 30)
        self.assertGreater(failed_sd, 30)


class Phase3LivenessTest(unittest.TestCase):
    def test_liveness_eventually_always_eventually_fairness_and_errors(self):
        req_ev = "mode ltl_complete\nsteps 4\nvar done\ninit not done\neventually done\n"
        req_ae = "mode ltl_complete\nsteps 4\nvar req_pend\nvar done\nalways_eventually req_pend -> done\n"

        # 1. Multi-step stuttering design with weak_fair passes eventually
        d_fair = (
            "mode ltl_complete\nsteps 4\n"
            "enum ph = init_p | prep | finished\n"
            "init ph==init_p\n"
            "action spin: ph==init_p => next.ph==init_p\n"
            "action go_prep: ph==init_p => next.ph==prep\n"
            "action finish: ph==prep => next.ph==finished\n"
            "action idle: ph==finished => next.ph==finished\n"
            "weak_fair go_prep\n"
            "weak_fair finish\n"
            "eventually ph==finished\n"
        )
        m_ev = "done := ph==finished\n"
        res_ok = _cli(d_fair, req_ev, m_ev, extra_args=("--check-liveness", "--check-deadlock-free"))
        self.assertEqual(res_ok.returncode, 0, res_ok)
        self.assertEqual(res_ok.stdout, "REFINES\n")

        # 2. Drop weak_fair -> spin loop breaks eventually -> REFINEMENT VIOLATION: Liveness + lasso trace
        d_unfair = d_fair.replace("weak_fair go_prep\n", "")
        res_bad = _cli(d_unfair, req_ev, m_ev, extra_args=("--check-liveness",))
        self.assertEqual(res_bad.returncode, 1, res_bad)
        self.assertIn("REFINEMENT VIOLATION: Liveness", res_bad.stdout)
        self.assertIn("Lasso trace (loop back to step", res_bad.stdout)
        self.assertIn("map(s) =", res_bad.stdout)

        # 3. always_eventually: good request handler passes, forgotten handler fails with lasso
        d_ae_good = (
            "mode ltl_complete\nsteps 4\nvar pend\nvar served\n"
            "init not pend and not served\n"
            "action req_in: not pend and not served => next.pend and not next.served\n"
            "action handle: pend => not next.pend and next.served\n"
            "action clear: served => unchanged(pend) and not next.served\n"
            "action idle: true => unchanged(pend, served)\n"
            "weak_fair handle\n"
            "always_eventually pend -> served\n"
        )
        m_ae = "req_pend := pend\ndone := served\n"
        self.assertEqual(_cli(d_ae_good, req_ae, m_ae, extra_args=("--check-liveness",)).returncode, 0)
        d_ae_bad = d_ae_good.replace("weak_fair handle\n", "")
        res_ae_bad = _cli(d_ae_bad, req_ae, m_ae, extra_args=("--check-liveness",))
        self.assertEqual(res_ae_bad.returncode, 1, res_ae_bad)
        self.assertIn("REFINEMENT VIOLATION: Liveness", res_ae_bad.stdout)

        # 4. Deadlocked design with --check-liveness alone fails closed (exit 2),
        #    and with --check-deadlock-free --check-liveness catches DeadlockFree (exit 1).
        d_dead = "var p\ninit not p\naction never_go: false => next.p\nforbid false\n"
        r_dl_live = _cli(d_dead, req_ev, "done := p\n", extra_args=("--check-liveness",))
        self.assertEqual(r_dl_live.returncode, 2, r_dl_live)
        r_both = _cli(d_dead, req_ev, "done := p\n", extra_args=("--check-deadlock-free", "--check-liveness"))
        self.assertEqual(r_both.returncode, 1, r_both)
        self.assertIn("REFINEMENT VIOLATION: DeadlockFree", r_both.stdout)

        # 5. CLI flag validation errors
        r_ls_no_cl = _cli(d_fair, req_ev, m_ev, extra_args=("--liveness-steps", "4"))
        self.assertEqual(r_ls_no_cl.returncode, 2, r_ls_no_cl)
        r_safety_req = _cli("var q\ninit q\nforbid false\n", "var q\nforbid false\n", "q := q\n", extra_args=("--check-liveness",))
        self.assertEqual(r_safety_req.returncode, 2, r_safety_req)

    def test_liveness_explicit_tarjan_fair_scc_differential_oracle(self):
        """Explicit BFS + Tarjan fair-SCC oracle against the native `xiryu refine --check-liveness`. Every earlier
        obligation holds by construction (no design rule, the requirement has no rule or step, the mapped initial
        state satisfies its `init`), so the CLI's verdict is the Liveness decision."""
        rng = random.Random(0x117E55C)
        req_ev_txt = "mode ltl_complete\nsteps 4\nvar g\ninit not g\neventually g\n"
        req_ae_txt = "mode ltl_complete\nsteps 4\nvar tr\nvar g\ninit not tr and not g\nalways_eventually tr -> g\n"

        passed, failed = 0, 0
        jobs = []
        for idx in range(60):
            use_ae = (idx % 2 == 1)
            # 3-state enum pc = s0 | s1 | s2, bool flag `t`
            s0_next = rng.choice(["s0", "s1", "s2"])
            s1_next = rng.choice(["s1", "s2", "s0"])
            s2_next = rng.choice(["s2", "s0", "s1"])
            spin0 = rng.choice([True, False])
            spin1 = rng.choice([True, False])
            fair_adv0 = rng.choice([True, False])
            fair_adv1 = rng.choice([True, False])

            d_lines = [
                "mode ltl_complete",
                "steps 6",
                "enum pc = s0 | s1 | s2",
                "var trig",
                "init pc==s0 and (not trig)",
                f"action adv0: pc==s0 => next.pc=={s0_next} and next.trig",
                f"action adv1: pc==s1 => next.pc=={s1_next} and next.trig",
                f"action adv2: pc==s2 => next.pc=={s2_next} and not next.trig",
            ]
            if spin0:
                d_lines.append("action stay0: pc==s0 => unchanged(pc, trig)")
            if spin1:
                d_lines.append("action stay1: pc==s1 => unchanged(pc, trig)")
            if fair_adv0:
                d_lines.append("weak_fair adv0")
            if fair_adv1:
                d_lines.append("weak_fair adv1")
            goal_state = rng.choice(["s1", "s2"])
            if use_ae:
                d_lines.append(f"always_eventually trig -> pc=={goal_state}")
                req_txt = req_ae_txt
                m_txt = f"tr := trig\ng := pc=={goal_state}\n"
            else:
                d_lines.append(f"eventually pc=={goal_state}")
                req_txt = req_ev_txt
                m_txt = f"g := pc=={goal_state}\n"

            d_txt = "\n".join(d_lines) + "\n"
            d_spec = bc.parse_spec(d_txt)

            # Explicit BFS + Tarjan Fair-SCC oracle on concrete states (pc, trig)
            all_states = [(pc, tr) for pc in ("s0", "s1", "s2") for tr in (False, True)]
            edges = []
            for s in all_states:
                st0 = {"pc": s[0], "trig": s[1]}
                for act in d_spec.actions:
                    if _holds((act.guard,), st0):
                        for s2 in all_states:
                            st1 = {"pc": s2[0], "trig": s2[1]}
                            if _holds((act.effect,), st0, st1):
                                edges.append((s, s2, act.name))

            adj = {s: set() for s in all_states}
            for s, s2, _ in edges:
                adj[s].add(s2)

            # Reachable from init = {("s0", False)}
            reach = {("s0", False)}
            stack = [("s0", False)]
            while stack:
                u = stack.pop()
                for v in adj[u]:
                    if v not in reach:
                        reach.add(v)
                        stack.append(v)

            def has_fair_bad_cycle(start_nodes, bad_set):
                sub_nodes = sorted(start_nodes & bad_set)
                # Restrict reachable in bad_set from start_nodes
                r_bad = set(sub_nodes)
                q = list(sub_nodes)
                while q:
                    u = q.pop()
                    for v in adj[u]:
                        if v in bad_set and v not in r_bad:
                            r_bad.add(v)
                            q.append(v)
                nodes_list = sorted(r_bad)
                sub_adj = {u: [v for v in sorted(adj[u]) if v in r_bad] for u in nodes_list}
                for comp in _explicit_tarjan_sccs(nodes_list, sub_adj):
                    cset = set(comp)
                    if len(comp) == 1 and comp[0] not in sub_adj[comp[0]]:
                        continue
                    comp_edges = [(u, v, aname) for (u, v, aname) in edges if u in cset and v in cset]
                    # Check all design justices satisfied on comp_edges
                    fair_ok = True
                    for jexpr in d_spec.justices:
                        if not any(
                            _eval_a(jexpr, {"pc": u[0], "trig": u[1]}, {"pc": v[0], "trig": v[1]}, action=an)
                            for (u, v, an) in comp_edges
                        ):
                            fair_ok = False
                            break
                    if fair_ok:
                        return True
                return False

            if not use_ae:
                bad = {s for s in all_states if s[0] != goal_state}
                expected_ok = not has_fair_bad_cycle({("s0", False)}, bad)
            else:
                bad = {s for s in all_states if s[0] != goal_state}
                trig_bad = {s for s in reach if s[1] and s[0] != goal_state}
                expected_ok = not has_fair_bad_cycle(trig_bad, bad)

            jobs.append(((d_txt, req_txt, m_txt), expected_ok))

        actuals = _native_outcomes([texts for texts, _ in jobs], extra_args=("--check-liveness", "--liveness-steps", "10"))
        for idx, ((texts, expected_ok), actual) in enumerate(zip(jobs, actuals)):
            self.assertEqual(actual, "REFINES" if expected_ok else "Liveness", f"idx={idx}\n{texts[0]}")
            if expected_ok:
                passed += 1
            else:
                failed += 1

        self.assertGreater(passed, 15)
        self.assertGreater(failed, 15)


if __name__ == "__main__":
    unittest.main()
