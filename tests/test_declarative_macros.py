"""Tests for reusable `[exprs.<name>]` expression macros, `[effects.<name>]` + `apply`
compound effect macros, and the declarative gate's macro coverage checks (native `xiryu domain check`).
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import requires_cadical, requires_kernel

import bmc_compiler as bc
import declarative_domain as dd
import domain_tv
from test_native_declarative import native_gate


def _native_gate(schema_path):
    """`(passed, report)` of the declarative gate, from the native `xiryu domain check` (Issue #137 P2b: the gate
    is native only; `report` has the keys the Python report had, see `test_native_declarative.native_gate`)."""
    report = native_gate(schema_path)
    return report["passed"], report


def _write_schema(td: Path, body: str, name: str = "dom.toml") -> Path:
    p = td / name
    p.write_text(body, encoding="utf-8")
    return p


def _verify(schema: dd.DeclarativeSchema, spec_text: str, *, auto_steps: int | None = None):
    return dd._verify_one_declarative(
        schema,
        spec_text,
        base_dir=None,
        source_name="<test>",
        emit_xry_path=None,
        auto_steps=auto_steps,
        require_reference=False,
        reference_timeout=60.0,
        max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
    )


class ExprEffectMacroSchemaValidationTest(unittest.TestCase):
    """Schema loading, name collisions, cycle detection, inheritance, and `apply` keyword handling."""

    def test_name_validation_and_cross_section_collisions(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            bad_names = [
                "foo__bar",
                "not",
                "and",
                "or",
                "next",
                "unchanged",
                "true",
                "false",
                "when",
                "set",
                "clear",
                "inc",
                "dec",
                "reset",
                "record",
                "clear_record",
                "do",
                "havoc",
                "apply",
                "enqueue",
                "dequeue",
                "drop",
                "duplicate",
                "mode",
                "forbid",
                "action",
                "pool",
                "forall",
                "exists",
                "count",
                "in",
                "actor",
                "has_role",
                "none",
                "state",
            ]
            for idx, bname in enumerate(bad_names):
                sp_e = _write_schema(
                    td_p,
                    f'[domain]\nname = "bad_e_{idx}"\nextends = "state_machine"\n'
                    f'[exprs.{bname}]\nexpr = "true"\n',
                    f"bad_e_{idx}.toml",
                )
                with self.assertRaises(dd.XiryuError, msg=f"expected [exprs.{bname}] rejection"):
                    dd.load_declarative_schema(sp_e)

                sp_f = _write_schema(
                    td_p,
                    f'[domain]\nname = "bad_f_{idx}"\nextends = "state_machine"\n'
                    f'[effects.{bname}]\nclauses = "when true"\n',
                    f"bad_f_{idx}.toml",
                )
                with self.assertRaises(dd.XiryuError, msg=f"expected [effects.{bname}] rejection"):
                    dd.load_declarative_schema(sp_f)

            # Duplicate with [properties.*] or between [exprs.*] and [effects.*]
            for body in (
                '[domain]\nname = "dup1"\nextends = "protocol"\n'
                '[properties.shared]\nkind = "forbid"\nexpr = "true"\n'
                '[exprs.shared]\nexpr = "true"\n',
                '[domain]\nname = "dup2"\nextends = "protocol"\n'
                '[properties.shared]\nkind = "forbid"\nexpr = "true"\n'
                '[effects.shared]\nclauses = "when true"\n',
                '[domain]\nname = "dup3"\nextends = "protocol"\n'
                '[exprs.shared]\nexpr = "true"\n'
                '[effects.shared]\nclauses = "when true"\n',
            ):
                sp = _write_schema(td_p, body, "dup.toml")
                with self.assertRaises(dd.XiryuError) as ctx:
                    dd.load_declarative_schema(sp)
                self.assertIn("collides", str(ctx.exception))

            # Unknown keys, invalid params/distinct_params/placeholders/clauses
            bad_schemas = [
                '[domain]\nname = "b1"\n[exprs.e]\nkind = "forbid"\nexpr = "true"\n',
                '[domain]\nname = "b2"\n[exprs.e]\nexpr = "{missing}"\n',
                '[domain]\nname = "b3"\n[exprs.e]\nparams = [{name = "a", type = "bogus"}]\nexpr = "true"\n',
                '[domain]\nname = "b4"\n[exprs.e]\nparams = [{name = "a", type = "flag"}]\ndistinct_params = [["a", "b"]]\nexpr = "{a}"\n',
                '[domain]\nname = "b5"\n[effects.ef]\nclauses = ""\n',
                '[domain]\nname = "b6"\n[effects.ef]\nclauses = []\n',
                '[domain]\nname = "b7"\n[effects.ef]\nclauses = ["set {x}", ""]\n',
                '[domain]\nname = "b8"\n[effects.ef]\nclauses = "apply unknown_eff"\n',
                '[domain]\nname = "b9"\n[effects.ef]\nclauses = "bogus_kw a"\n',
            ]
            for i, body in enumerate(bad_schemas):
                sp = _write_schema(td_p, body, f"invalid_{i}.toml")
                with self.assertRaises(dd.XiryuError, msg=f"bad_schemas[{i}]"):
                    dd.load_declarative_schema(sp)

    def test_cycle_rejection_and_dag_allowance(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)

            # Expr self-cycle & mutual cycle (including via extends)
            sp_self = _write_schema(
                td_p,
                '[domain]\nname = "eself"\nextends = "protocol"\n[exprs.loop]\nexpr = "loop"\n',
                "eself.toml",
            )
            with self.assertRaises(dd.XiryuError) as ctx1:
                dd.load_declarative_schema(sp_self)
            self.assertIn("cyclic expression macro", str(ctx1.exception))

            sp_mut = _write_schema(
                td_p,
                '[domain]\nname = "emut"\nextends = "protocol"\n'
                '[exprs.a]\nparams = [{name = "x", type = "flag"}]\nexpr = "b({x})"\n'
                '[exprs.b]\nparams = [{name = "y", type = "flag"}]\nexpr = "not a({y})"\n',
                "emut.toml",
            )
            with self.assertRaises(dd.XiryuError) as ctx2:
                dd.load_declarative_schema(sp_mut)
            self.assertIn("cyclic expression macro", str(ctx2.exception))

            # Effect self-cycle & mutual cycle
            sp_ef_self = _write_schema(
                td_p,
                '[domain]\nname = "efself"\nextends = "protocol"\n[effects.loop]\nclauses = "apply loop"\n',
                "efself.toml",
            )
            with self.assertRaises(dd.XiryuError) as ctx3:
                dd.load_declarative_schema(sp_ef_self)
            self.assertIn("cyclic effect macro", str(ctx3.exception))

            sp_ef_mut = _write_schema(
                td_p,
                '[domain]\nname = "efmut"\nextends = "protocol"\n'
                '[effects.e1]\nclauses = "apply e2"\n'
                '[effects.e2]\nclauses = ["set a", "apply e1"]\n',
                "efmut.toml",
            )
            with self.assertRaises(dd.XiryuError) as ctx4:
                dd.load_declarative_schema(sp_ef_mut)
            self.assertIn("cyclic effect macro", str(ctx4.exception))

            # Cross-extends cycle
            _write_schema(
                td_p,
                '[domain]\nname = "parent_dag"\nextends = "protocol"\n'
                '[exprs.base_ok]\nexpr = "leaf_ok"\n'
                '[exprs.leaf_ok]\nexpr = "true"\n',
                "parent_dag.toml",
            )
            sp_child_cyc = _write_schema(
                td_p,
                '[domain]\nname = "child_cyc"\nextends = "parent_dag.toml"\n'
                '[exprs.leaf_ok]\nexpr = "base_ok"\n',
                "child_cyc.toml",
            )
            with self.assertRaises(dd.XiryuError) as ctx5:
                dd.load_declarative_schema(sp_child_cyc)
            self.assertIn("cyclic expression macro", str(ctx5.exception))

            # Non-cyclic diamond DAG for both exprs and effects succeeds!
            sp_dag = _write_schema(
                td_p,
                '[domain]\nname = "dag"\nextends = "protocol"\n'
                '[exprs.leaf]\nparams = [{name = "x", type = "flag"}]\nexpr = "{x}"\n'
                '[exprs.left]\nparams = [{name = "x", type = "flag"}]\nexpr = "leaf({x})"\n'
                '[exprs.right]\nparams = [{name = "x", type = "flag"}]\nexpr = "not leaf({x})"\n'
                '[exprs.top]\nparams = [{name = "x", type = "flag"}]\nexpr = "left({x}) or right({x})"\n'
                '[effects.e_leaf]\nparams = [{name = "f", type = "flag"}]\nclauses = "set {f}"\n'
                '[effects.e_a]\nparams = [{name = "f", type = "flag"}]\nclauses = "apply e_leaf({f})"\n'
                '[effects.e_b]\nparams = [{name = "f", type = "flag"}]\nclauses = "apply e_leaf({f})"\n'
                '[effects.e_top]\nparams = [{name = "f", type = "flag"}]\nclauses = ["apply e_a({f})", "apply e_b({f})"]\n',
                "dag.toml",
            )
            dag_schema = dd.load_declarative_schema(sp_dag)
            self.assertIn("top", dag_schema.expr_macros)
            self.assertIn("e_top", dag_schema.effect_macros)

    def test_extends_inheritance_and_apply_keyword_allowlist(self):
        self.assertIn("apply", dd.CANONICAL_KEYWORDS)
        self.assertIn("apply", dd._CLAUSE_KEYWORDS)
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            _write_schema(
                td_p,
                '[domain]\nname = "base_m"\nextends = "state_machine"\n'
                '[exprs.is_ready]\nparams = [{name = "f", type = "flag"}]\nexpr = "{f}"\n'
                '[effects.mark_flag]\nparams = [{name = "f", type = "flag"}]\nclauses = "set {f}"\n',
                "base_m.toml",
            )
            sp_child = _write_schema(
                td_p,
                '[domain]\nname = "child_m"\nextends = "base_m.toml"\n'
                '[keywords]\nsteps = "horizon"\ntransition = "step"\n'
                '[exprs.both_ready]\nparams = [{name = "a", type = "flag"}, {name = "b", type = "flag"}]\n'
                'expr = "is_ready({a}) and is_ready({b})"\n'
                '[effects.mark_two]\nparams = [{name = "a", type = "flag"}, {name = "b", type = "flag"}]\n'
                'clauses = ["apply mark_flag({a})", "set {b}"]\n',
                "child_m.toml",
            )
            child = dd.load_declarative_schema(sp_child)
            self.assertEqual(child.own_expr_macros, ("both_ready",))
            self.assertEqual(child.own_effect_macros, ("mark_two",))
            self.assertIn("is_ready", child.expr_macros)
            self.assertIn("mark_flag", child.effect_macros)

            spec = dd.parse_declarative_spec(
                child,
                """
                mode bmc
                horizon 2
                states idle, done
                initial idle
                flags f1, f2
                step go: idle -> done apply mark_two(f1, f2)
                never state == done and not both_ready(f1, f2)
                """,
            )
            self.assertEqual(spec.used_expr_macros, ("both_ready", "is_ready"))
            self.assertEqual(spec.used_effect_macros, ("mark_two", "mark_flag"))

            # `apply` is reserved as a clause keyword in state_machine mode
            with self.assertRaises(bc.XrySpecError) as ctx_res:
                dd.parse_declarative_spec(
                    child,
                    "states s0, s1\ninitial s0\nflags apply\nnever state == s1\n",
                )
            self.assertIn("reserved", str(ctx_res.exception))

            # Renaming `apply` / `action` or renaming an allowlisted keyword to `apply` is rejected
            for bad_name, kw_block in [
                ("ren_apply.toml", '[keywords]\napply = "invoke"\n'),
                ("ren_action.toml", '[keywords]\naction = "apply"\n'),
                ("tgt_apply.toml", '[keywords]\ntransition = "apply"\n'),
            ]:
                sp_col = _write_schema(
                    td_p,
                    f'[domain]\nname = "col_apply"\nextends = "state_machine"\n{kw_block}',
                    bad_name,
                )
                with self.assertRaises(dd.XiryuError):
                    dd.load_declarative_schema(sp_col)


class ExprEffectMacroParserAndErrorTest(unittest.TestCase):
    """Frontend parsing, user-var collisions, conflict detection, and argument errors."""

    def test_expr_and_effect_macro_error_contracts(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """
[domain]
name = "err_dom"
extends = "workflow"

[features]
users = true
pools = true
queues = true
raw_forbid = true

[exprs.ready_zero]
expr = "ok and not blocked"

[exprs.pair_ok]
params = [{ name = "a", type = "flag" }, { name = "b", type = "flag" }]
distinct_params = [["a", "b"]]
expr = "{a} and {b}"

[exprs.next_ok]
params = [{ name = "f", type = "flag" }]
expr = "next.{f}"

[exprs.actor_ok]
params = [{ name = "slot", type = "record" }]
expr = "actor == {slot}"

[effects.set_both]
params = [{ name = "a", type = "flag" }, { name = "b", type = "flag" }]
distinct_params = [["a", "b"]]
clauses = ["set {a}", "set {b}"]

[effects.bump_and_clear]
params = [{ name = "c", type = "int" }, { name = "f", type = "flag" }]
clauses = "inc {c} clear {f}"

[effects.audit]
params = [{ name = "slot", type = "record" }]
clauses = "record {slot}"

[effects.enq]
params = [{ name = "q", type = "queue" }]
clauses = "enqueue {q} req"
""",
            )
            schema = dd.load_declarative_schema(sp)
            hdr = (
                "mode bmc\nhorizon 2\nstates s0, s1\ninitial s0\nroles r\n"
                "user alice: r\nrecords rec\nflags ok, blocked\ncounter cnt 3\n"
                "pool nodes 2 { up: bool = true }\nqueue q cap 2 of (req, ack)\n"
            )

            # User variable / pool / queue / quantifier / param collisions with [exprs.*]
            for bad_decl in (
                "states s0, s1\ninitial s0\nroles r\nflags ready_zero\nforbid false\n",
                "states s0, s1\ninitial s0\nroles r\npool ready_zero 2 { f: bool }\nforbid false\n",
                "states s0, s1\ninitial s0\nroles r\nqueue ready_zero cap 2 of (a)\nforbid false\n",
                hdr + "forbid forall(ready_zero in nodes: ready_zero.up)\n",
                hdr + "transition t(ready_zero in nodes): s0 -> s1 by r\nforbid false\n",
            ):
                with self.assertRaises(bc.XrySpecError) as ctx:
                    dd.parse_declarative_spec(schema, bad_decl)
                self.assertIn("collides", str(ctx.exception))

            # Disallowed `next.` / `actor` / comparison / wrong arity / distinct_params on expr macros
            bad_expr_specs = [
                (hdr + "forbid next_ok(ok)\n", "not allowed"),
                (hdr + "forbid actor_ok(rec)\n", "`actor` can only be used"),
                (hdr + "forbid ready_zero(ok)\n", "takes 0 arguments"),
                (hdr + "forbid pair_ok\n", "expects arguments"),
                (hdr + "forbid pair_ok()\n", "expects arguments"),
                (hdr + "forbid pair_ok(ok, ok)\n", "requires distinct"),
                (hdr + "forbid ready_zero == true\n", "cannot be compared"),
                (hdr + "ready_zero\nforbid false\n", "cannot be used as a top-level directive"),
                (hdr + "set_both ok blocked\nforbid false\n", "cannot be used as a top-level directive"),
            ]
            for sp_txt, sub in bad_expr_specs:
                with self.assertRaises(bc.XrySpecError, msg=sp_txt) as ctx:
                    dd.parse_declarative_spec(schema, sp_txt)
                self.assertIn(sub, str(ctx.exception))

            # Effect macro conflict checks across transition + apply and multiple applies
            conflict_specs = [
                (hdr + "transition t: s0 -> s1 by r apply set_both(ok, blocked) clear ok\nforbid false\n", "both sets and clears"),
                (hdr + "transition t: s0 -> s1 by r apply set_both(ok, blocked) havoc blocked\nforbid false\n", "cannot be both explicitly updated and in `havoc`"),
                (hdr + "transition t: s0 -> s1 by r havoc ok apply set_both(ok, blocked)\nforbid false\n", "cannot be both explicitly updated and in `havoc`"),
                (hdr + "transition t: s0 -> s1 by r dec cnt apply bump_and_clear(cnt, ok)\nforbid false\n", 'modifies counter/int "cnt" multiple times'),
                (hdr + "transition t: s0 -> s1 by r dequeue q apply enq(q)\nforbid false\n", 'modifies container "q" multiple times'),
                (hdr + "transition t: s0 -> s1 by r apply set_both(ok, ok)\nforbid false\n", "requires distinct"),
                (hdr + "transition t: s0 -> s1 by r apply bogus\nforbid false\n", "unknown effect macro"),
                (hdr + "transition t: s0 -> s1 by r apply set_both(ok, blocked) trailing\nforbid false\n", "invalid `apply` call"),
                (hdr + "action a: apply audit(rec)\nforbid false\n", "require at least one `user`"),
            ]
            for sp_txt, sub in conflict_specs:
                with self.assertRaises(bc.XrySpecError, msg=sp_txt) as ctx:
                    dd.parse_declarative_spec(schema, sp_txt)
                self.assertIn(sub, str(ctx.exception))


@requires_cadical
@requires_kernel
class ExprEffectMacroTVVerificationTest(unittest.TestCase):
    """End-to-end Path A/B 1-step DRAT TV + explicit search across bmc, induction, ltl_complete."""

    def test_bmc_workflow_with_expr_and_effect_macros_tv(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """
[domain]
name = "wf_macros"
extends = "workflow"

[features]
users = true
raw_forbid = true

[exprs.both_signed]
params = [{ name = "a", type = "flag" }, { name = "b", type = "flag" }]
distinct_params = [["a", "b"]]
expr = "{a} and {b}"

[exprs.actor_fresh]
params = [{ name = "slot", type = "record" }]
expr = "actor != {slot}"

[exprs.is_ready]
expr = "ready"

[properties.must_have_both]
kind = "forbid"
params = [{ name = "s", type = "state" }, { name = "a", type = "flag" }, { name = "b", type = "flag" }]
expr = "state == {s} and not both_signed({a}, {b})"

[effects.approve_step]
params = [{ name = "f", type = "flag" }, { name = "slot", type = "record" }, { name = "c", type = "int" }]
clauses = ["set {f}", "record {slot}", "inc {c}"]

[effects.reset_ready]
clauses = "clear ready"

[[examples]]
name = "safe_wf"
expect = "VERIFIED"
spec = \"\"\"
mode bmc
horizon 4
states draft, reviewed, paid
initial draft
roles author, reviewer
user alice: author, reviewer
user bob: reviewer
records rev_by, auth_by
flags sig_rev, sig_auth
var ready
counter approvals 3
init is_ready()
transition review: draft -> reviewed by reviewer when is_ready apply approve_step(sig_rev, rev_by, approvals)
transition pay: reviewed -> paid by author when actor_fresh(rev_by) apply approve_step(sig_auth, auth_by, approvals) apply reset_ready()
must_have_both paid sig_rev sig_auth
separate rev_by auth_by
forbid state == paid and (approvals != 2 or is_ready)
\"\"\"

[[examples]]
name = "unsafe_wf"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
horizon 3
states draft, reviewed, paid
initial draft
roles author, reviewer
user alice: author
user bob: reviewer
records rev_by, auth_by
flags sig_rev, sig_auth
var ready
counter approvals 3
transition skip: draft -> paid by author when actor_fresh(rev_by)
must_have_both paid sig_rev sig_auth
\"\"\"
""",
            )
            passed, report = _native_gate(sp)
            self.assertTrue(passed, report)
            self.assertEqual(report["examples_passed"], 2)

    def test_induction_and_ltl_complete_with_pool_bound_vars_and_nested_macros_tv(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """
[domain]
name = "cluster_macros"
extends = "cluster"

[exprs.node_healthy]
params = [{ name = "n", type = "pool" }]
expr = "{n}.healthy"

[exprs.node_draining]
params = [{ name = "n", type = "pool" }]
expr = "{n}.draining"

[exprs.quorum_ok]
params = [{ name = "p", type = "pool" }]
expr = "count(x in {p}: node_healthy(x) and not node_draining(x)) >= 2"

[exprs.all_recovered]
params = [{ name = "p", type = "pool" }]
expr = "forall(x in {p}: node_healthy(x) and not node_draining(x))"

[effects.mark_draining]
params = [{ name = "n", type = "pool" }]
clauses = ["when not node_draining({n})", "set {n}.draining", "clear {n}.healthy"]

[effects.drain_with_bump]
params = [{ name = "n", type = "pool" }, { name = "q", type = "queue" }, { name = "item", type = "expr" }]
clauses = ["apply mark_draining({n})", "enqueue {q} drain_ev", "when {item}"]

[effects.finish_recover]
params = [{ name = "n", type = "pool" }, { name = "q", type = "queue" }]
clauses = ["when node_draining({n})", "set {n}.healthy", "clear {n}.draining", "dequeue {q} drain_ev"]

[[examples]]
name = "ind_safe"
expect = "VERIFIED"
spec = \"\"\"
mode induction
steps 1
pool nodes 3 { healthy: bool = true; draining: bool = false }
queue events cap 3 of (drain_ev)
action drain(i in nodes): when quorum_ok(nodes) and count(m in nodes: node_healthy(m) and not node_draining(m)) > 2 apply drain_with_bump(i, events, i.healthy)
action recover(i in nodes): apply finish_recover(i, events)
assume forall(x in nodes: node_healthy(x) <-> not node_draining(x))
forbid not quorum_ok(nodes)
\"\"\"

[[examples]]
name = "ind_unsafe"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
steps 2
pool nodes 3 { healthy: bool = true; draining: bool = false }
queue events cap 3 of (drain_ev)
action crash(i in nodes): clear i.healthy
forbid not quorum_ok(nodes)
\"\"\"

[[examples]]
name = "ltl_safe"
expect = "VERIFIED"
auto_steps = 8
spec = \"\"\"
mode ltl_complete
steps 1
pool nodes 2 { healthy: bool = true; draining: bool = false }
queue events cap 2 of (drain_ev)
action fault(i in nodes): when all_recovered(nodes) apply drain_with_bump(i, events, true)
action repair(i in nodes): apply finish_recover(i, events)
action idle: when all_recovered(nodes)
weak_fair repair
always_recovers exists(i in nodes: node_draining(i)) -> all_recovered(nodes)
\"\"\"

[[examples]]
name = "ltl_unsafe"
expect = "VIOLATION"
auto_steps = 4
spec = \"\"\"
mode ltl_complete
steps 1
pool nodes 2 { healthy: bool = true; draining: bool = false }
queue events cap 2 of (drain_ev)
action fault(i in nodes): when all_recovered(nodes) apply drain_with_bump(i, events, true)
action repair(i in nodes): apply finish_recover(i, events)
action stall: when true
always_recovers exists(i in nodes: node_draining(i)) -> all_recovered(nodes)
\"\"\"
""",
            )
            passed, report = _native_gate(sp)
            self.assertTrue(passed, report)
            self.assertEqual(report["examples_passed"], 4)

    def test_expr_macro_in_do_havoc_and_gate_coverage_failures(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)

            # `do` using expr macro containing `next.{f}` triggers auto-framing + havoc conflict
            sp_do = _write_schema(
                td_p,
                """
[domain]
name = "do_macro"
extends = "protocol"

[exprs.flip_on]
params = [{ name = "f", type = "flag" }]
expr = "not {f} and next.{f}"

[effects.flip_with_havoc]
params = [{ name = "a", type = "flag" }, { name = "b", type = "flag" }]
clauses = ["do flip_on({a})", "havoc {b}"]
""",
                "do_macro.toml",
            )
            schema_do = dd.load_declarative_schema(sp_do)
            res = _verify(
                schema_do,
                """
mode bmc
steps 2
var a
var b
var kept
init not a and not b and not kept
action step: apply flip_with_havoc(a, b)
never kept
""",
            )
            self.assertEqual(res.status, "VERIFIED", res.detail)
            self.assertEqual(res.assurance, "declarative_tv_explore")

            res_v = _verify(
                schema_do,
                """
mode bmc
steps 2
var a
var b
var kept
init not a and not b and not kept
action step: apply flip_with_havoc(a, b)
never a and b
""",
            )
            self.assertEqual(res_v.status, "VIOLATION", res_v.detail)

            with self.assertRaises(bc.XrySpecError) as ctx_h:
                dd.parse_declarative_spec(
                    schema_do,
                    "mode bmc\nsteps 1\nvar a\ninit not a\naction step: apply flip_with_havoc(a, a)\nnever false\n",
                )
            self.assertIn("cannot be both explicitly updated and in `havoc`", str(ctx_h.exception))

            # Gate coverage: unused own_expr_macros fails
            sp_unused_expr = _write_schema(
                td_p,
                """
[domain]
name = "unused_expr"
extends = "state_machine"

[exprs.never_called]
expr = "true"

[[examples]]
name = "ok"
expect = "VERIFIED"
spec = "mode bmc\\nsteps 1\\nstates a, b\\ninitial a\\ntransition t: a -> b\\nnever false\\n"

[[examples]]
name = "viol"
expect = "VIOLATION"
spec = "mode bmc\\nsteps 1\\nstates a, b\\ninitial a\\ntransition t: a -> b\\nnever state == b\\n"

[[examples]]
name = "err"
expect = "SPEC ERROR"
spec = "mode bmc\\nsteps 1\\nstates a, b\\ninitial a\\ntransition t: a -> b\\nnever unknown_var\\n"
""",
                "unused_expr.toml",
            )
            p_ue, r_ue = _native_gate(sp_unused_expr)
            self.assertFalse(p_ue)
            self.assertTrue(any("expression macro 'never_called'" in f for f in r_ue["failures"]), r_ue)

            # Gate coverage: unused own_effect_macros (only in SPEC ERROR doesn't count!) fails
            sp_unused_eff = _write_schema(
                td_p,
                """
[domain]
name = "unused_eff"
extends = "state_machine"

[effects.never_applied]
clauses = "set ok"

[[examples]]
name = "ok"
expect = "VERIFIED"
spec = "mode bmc\\nsteps 1\\nstates a, b\\ninitial a\\nflags ok\\ntransition t: a -> b\\nnever ok\\n"

[[examples]]
name = "viol"
expect = "VIOLATION"
spec = "mode bmc\\nsteps 1\\nstates a, b\\ninitial a\\ntransition t: a -> b\\nnever state == b\\n"

[[examples]]
name = "err"
expect = "SPEC ERROR"
spec = "mode bmc\\nsteps 1\\nstates a, b\\ninitial a\\ntransition t: a -> b apply never_applied\\nnever false\\n"
""",
                "unused_eff.toml",
            )
            p_uf, r_uf = _native_gate(sp_unused_eff)
            self.assertFalse(p_uf)
            self.assertTrue(any("effect macro 'never_applied'" in f for f in r_uf["failures"]), r_uf)

    def test_precedence_bag_defaults_and_param_transition_with_roles_tv(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """
[domain]
name = "rich_macros"
extends = "workflow"

[features]
users = true
pools = true
bags = true
raw_forbid = true

[exprs.either_flag]
params = [{ name = "a", type = "flag" }, { name = "b", type = "flag" }]
expr = "{a} or {b}"

[exprs.bag_nonempty]
params = [{ name = "b", type = "bag" }]
expr = "not {b}.empty"

[exprs.slot_busy]
params = [{ name = "n", type = "pool" }]
expr = "{n}.busy"

[properties.eventually_clean]
kind = "always_eventually"
params = [{ name = "b", type = "bag" }]
trigger = "bag_nonempty({b})"
goal = "not bag_nonempty({b})"

[effects.claim_slot]
params = [{ name = "n", type = "pool" }, { name = "b", type = "bag" }, { name = "slot", type = "record" }]
clauses = ["when not slot_busy({n})", "set {n}.busy", "enqueue {b} job", "record {slot}"]

[effects.drop_and_release]
params = [{ name = "n", type = "pool" }, { name = "b", type = "bag" }, { name = "slot", type = "record" }]
clauses = ["when slot_busy({n})", "clear {n}.busy", "drop {b} job", "clear_record {slot}"]

[[examples]]
name = "prec_and_param_tr_safe"
expect = "VERIFIED"
auto_steps = 8
spec = \"\"\"
mode ltl_complete
horizon 1
states idle, active
initial idle
roles worker
user alice: worker
records last_worker
flags f1, f2, f3
pool workers 2 { busy: bool = false }
bag inbox cap 2 of (job)
rule not (not either_flag(f1, f2) and f3)
transition claim(i in workers): idle -> active by worker apply claim_slot(i, inbox, last_worker)
transition release(i in workers): active -> idle by worker apply drop_and_release(i, inbox, last_worker)
weak_fair release
eventually_clean inbox
\"\"\"

[[examples]]
name = "ltl_violation"
expect = "VIOLATION"
auto_steps = 4
spec = \"\"\"
mode ltl_complete
horizon 1
states idle, active
initial idle
roles worker
user alice: worker
records last_worker
pool workers 1 { busy: bool = false }
bag inbox cap 2 of (job)
transition claim(i in workers): idle -> active by worker apply claim_slot(i, inbox, last_worker)
transition stay: active -> active by worker
eventually_clean inbox
\"\"\"

[[examples]]
name = "prec_safe"
expect = "VERIFIED"
spec = \"\"\"
mode bmc
horizon 3
states idle, active
initial idle
roles worker
user alice: worker
records last_worker
flags f1, f2, f3
pool workers 1 { busy: bool = false }
bag inbox cap 2 of (job)
transition step(i in workers): idle -> active by worker set f1, f3 apply claim_slot(i, inbox, last_worker)
transition back(i in workers): active -> idle by worker apply drop_and_release(i, inbox, last_worker)
forbid (not either_flag(f1, f2) and f3) or (state == idle and bag_nonempty(inbox))
\"\"\"

[[examples]]
name = "prec_violation"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
horizon 2
states idle, active
initial idle
roles worker
user alice: worker
records last_worker
flags f1, f2, f3
pool workers 1 { busy: bool = false }
bag inbox cap 2 of (job)
transition step: idle -> active by worker set f3
forbid not either_flag(f1, f2) and f3
\"\"\"
""",
            )
            passed, report = _native_gate(sp)
            self.assertTrue(passed, report)
            self.assertEqual(report["examples_passed"], 4)


@requires_cadical
@requires_kernel
class ReviewRegressionsB1M1AndMinorsTest(unittest.TestCase):
    """Regressions for Blocker B1 (capture-avoiding macros, shadowing, vacuous macro gate),
    Major M1 (post-apply `do` & structured target conflicts), and `distinct_params` canonicalization.
    """

    def test_capture_avoiding_macro_expansion_cap1_to_cap4_and_ce1(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cap_p = _write_schema(
                td_p,
                """
[domain]
name = "cap"
extends = "cluster"

[exprs.other_busy]
params = [{ name = "x", type = "expr" }]
expr = "exists(w in nodes: w.busy and {x})"

[exprs.peer_busy]
params = [{ name = "n", type = "pool" }]
expr = "exists(w in nodes: w != {n} and {n}.busy)"

[exprs.free_w]
expr = "w.busy"
""",
                "cap.toml",
            )
            cap_schema = dd.load_declarative_schema(cap_p)

            # cap1.dsl: forall(w: exists(u: u.busy and not w.busy)) is unsatisfiable -> VERIFIED
            res_cap1 = _verify(
                cap_schema,
                """
mode bmc
steps 3
pool nodes 2 { busy: bool = false }
action grab(v in nodes): when not v.busy do next.v.busy
forbid forall(w in nodes: other_busy(not w.busy))
""",
            )
            self.assertEqual(res_cap1.status, "VERIFIED", res_cap1.detail)

            # cap2.dsl vs cap2_manual.dsl: mixed state (one busy, one idle) -> VIOLATION at step 1
            cap2_spec = """
mode bmc
steps 3
pool nodes 2 { busy: bool = false }
action grab(v in nodes): when not v.busy do next.v.busy
forbid exists(w in nodes: other_busy(not w.busy))
"""
            cap2_manual_spec = """
mode bmc
steps 3
pool nodes 2 { busy: bool = false }
action grab(v in nodes): when not v.busy do next.v.busy
forbid exists(w in nodes: exists(u in nodes: u.busy and (not w.busy)))
"""
            res_cap2 = _verify(cap_schema, cap2_spec)
            res_cap2_man = _verify(cap_schema, cap2_manual_spec)
            self.assertEqual(res_cap2.status, "VIOLATION", res_cap2.detail)
            self.assertEqual(res_cap2_man.status, "VIOLATION", res_cap2_man.detail)
            self.assertEqual(len(res_cap2.translator_trace), len(res_cap2_man.translator_trace))

            # cap3.dsl: `peer_busy(w)` must not capture `w` in `w != {n}` -> VIOLATION
            res_cap3 = _verify(
                cap_schema,
                """
mode bmc
steps 3
pool nodes 2 { busy: bool = false }
action grab(v in nodes): when not v.busy do next.v.busy
forbid exists(w in nodes: peer_busy(w))
""",
            )
            self.assertEqual(res_cap3.status, "VIOLATION", res_cap3.detail)

            # cap4.dsl: zero-arg `free_w` (`w.busy`) must NOT dynamically capture caller's `w` -> SPEC ERROR
            with self.assertRaises(bc.XrySpecError) as ctx_cap4:
                dd.parse_declarative_spec(
                    cap_schema,
                    """
mode bmc
steps 3
pool nodes 2 { busy: bool = false }
action grab(v in nodes): when not v.busy do next.v.busy
forbid exists(w in nodes: free_w)
""",
                )
            self.assertIn("w.busy", str(ctx_cap4.exception))

            # ce1.dsl: effect macro `when exists(w in nodes: w.busy and {e})` must not capture action param `w`
            ce_p = _write_schema(
                td_p,
                """
[domain]
name = "ce"
extends = "cluster"

[effects.only_if_other]
params = [{ name = "e", type = "expr" }]
clauses = ["when exists(w in nodes: w.busy and {e})"]
""",
                "ce.toml",
            )
            ce_schema = dd.load_declarative_schema(ce_p)
            res_ce1 = _verify(
                ce_schema,
                """
mode bmc
steps 3
pool nodes 2 { busy: bool = false; done: bool = false }
action grab(v in nodes): when not v.busy do next.v.busy
action fin(w in nodes): apply only_if_other(not w.busy) set w.done
forbid nodes[0].done or nodes[1].done
""",
            )
            self.assertEqual(res_ce1.status, "VIOLATION", res_ce1.detail)

    def test_bound_variable_shadowing_rejected_and_cluster_n_symbol_safe(self):
        cluster = dd.load_declarative_schema(dd.TEMPLATES_DIR / "cluster.toml")

        # Nested quantifier shadowing & parameterized action/transition shadowing -> SPEC ERROR
        shadow_specs = [
            "mode bmc\nsteps 1\npool nodes 2 { ok: bool = true }\nforbid exists(w in nodes: exists(w in nodes: w.ok))\n",
            "mode bmc\nsteps 1\npool nodes 2 { ok: bool = true }\nforbid forall(w in nodes: count(w in nodes: w.ok) >= 1)\n",
            "mode bmc\nsteps 1\npool nodes 2 { ok: bool = true }\naction a(w in nodes): when exists(w in nodes: w.ok) set w.ok\nforbid false\n",
            "mode bmc\nsteps 1\npool nodes 2 { ok: bool = true }\naction a(w in nodes): forall(w in nodes: w.ok) => next(w.ok)\nforbid false\n",
            "mode bmc\nsteps 1\nint n 0..2\npool nodes 2 { ok: bool = true }\nforbid forall(n in nodes: n.ok)\n",
        ]
        for bad_s in shadow_specs:
            with self.assertRaises(bc.XrySpecError, msg=bad_s):
                dd.parse_declarative_spec(cluster, bad_s)

        # `cluster.toml` property macros (`single_leader`, `no_total_outage`, `quorum_ready`) bind `n`
        # internally in `.toml`, which α-renaming keeps disjoint from user-declared `int n`!
        res_n = _verify(
            cluster,
            """
mode bmc
steps 2
int n 0..2
init n == 1
pool nodes 3 { healthy: bool = true; leader: bool = false }
action elect(v in nodes): when n == 1 and count(m in nodes: m.leader) == 0 set v.leader
single_leader nodes when n == 1
no_total_outage nodes
quorum_ready nodes when n >= 0
""",
        )
        self.assertEqual(res_n.status, "VERIFIED", res_n.detail)

        # Even if user also declares `_mbv0` in the spec, fresh binder allocation avoids it!
        res_mbv = _verify(
            cluster,
            """
mode bmc
steps 1
var _mbv0
var n
init not _mbv0 and n
pool nodes 2 { healthy: bool = true; leader: bool = false }
single_leader nodes when n and not _mbv0
quorum_ready nodes
""",
        )
        self.assertEqual(res_mbv.status, "VERIFIED", res_mbv.detail)

    def test_schema_template_validation_catches_typos_comments_and_shadowing(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            bad_tomls = [
                # Inline `#` comment inside macro expr
                '[domain]\nname = "h"\nextends = "state_machine"\n[exprs.e]\nexpr = "true # and false"\n',
                # Forgotten braces around declared param `x`
                '[domain]\nname = "u"\nextends = "state_machine"\n[exprs.e]\nparams = [{name = "x", type = "flag"}]\nexpr = "x"\n',
                # Unbound dotted var `w.busy` inside parameterized macro
                '[domain]\nname = "ub"\nextends = "cluster"\n[exprs.e]\nparams = [{name = "x", type = "expr"}]\nexpr = "w.busy and {x}"\n',
                # Nested quantifier shadowing inside macro template
                '[domain]\nname = "sh"\nextends = "cluster"\n[exprs.e]\nexpr = "forall(w in nodes: exists(w in nodes: w.busy))"\n',
            ]
            for idx, body in enumerate(bad_tomls):
                sp = _write_schema(td_p, body, f"bad_tmpl_{idx}.toml")
                with self.assertRaises(dd.XiryuError, msg=body):
                    dd.load_declarative_schema(sp)

    def test_post_apply_do_and_structured_target_conflicts_m1(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """
[domain]
name = "eff"
extends = "state_machine"

[effects.zero_n]
params = [{ name = "v", type = "int" }]
clauses = ["do next.{v} == 0"]

[effects.raise_f]
params = [{ name = "f", type = "flag" }]
clauses = ["set {f}"]

[effects.bump]
params = [{ name = "v", type = "int" }]
clauses = ["inc {v}"]

[exprs.nxt]
params = [{ name = "f", type = "flag" }]
expr = "next.{f}"
""",
            )
            schema = dd.load_declarative_schema(sp)
            hdr = "mode bmc\nsteps 3\nstates s0, s1\ninitial s0\nflags ok\nint n 0..3\nint m 0..3\ninit n == 0 and m == 1\n"

            # e1.dsl, e7.dsl, e8.dsl, inc+do, transition dst+do next.state -> all SPEC ERROR
            for bad_tr in (
                "transition go: s0 -> s1 do next.n == 2 apply zero_n(n)\n",
                "transition go: s0 -> s1 apply zero_n(n) apply zero_n(n)\n",
                "transition go: s0 -> s1 set ok do not next.ok\n",
                "transition go: s0 -> s1 apply raise_f(ok) do not nxt(ok)\n",
                "transition go: s0 -> s1 apply bump(n) apply zero_n(n)\n",
                "transition go: s0 -> s1 do next.state == s0\n",
            ):
                with self.assertRaises(bc.XrySpecError, msg=bad_tr):
                    dd.parse_declarative_spec(schema, hdr + bad_tr + "forbid state == s1\n")

            # Disjoint `do` targets across two `apply` calls (`n` vs `m`) succeed cleanly!
            res_ok = _verify(
                schema,
                hdr + "transition go: s0 -> s1 apply zero_n(n) apply zero_n(m)\nforbid state == s1 and (n != 0 or m != 0)\n",
            )
            self.assertEqual(res_ok.status, "VERIFIED", res_ok.detail)

    def test_distinct_params_token_canonicalization(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """
[domain]
name = "dist"
extends = "workflow"

[features]
pools = true
raw_forbid = true

[exprs.two_differ]
params = [{ name = "a", type = "pool" }, { name = "b", type = "pool" }]
distinct_params = [["a", "b"]]
expr = "{a}.busy and not {b}.busy"

[exprs.diff_expr]
params = [{ name = "x", type = "expr" }, { name = "y", type = "expr" }]
distinct_params = [["x", "y"]]
expr = "{x} and not {y}"

[properties.diff_sof]
kind = "forbid"
params = [{ name = "x", type = "state_or_flag" }, { name = "y", type = "state_or_flag" }]
distinct_params = [["x", "y"]]
expr = "{x} and {y}"

[effects.set_two]
params = [{ name = "a", type = "flag" }, { name = "b", type = "flag" }]
distinct_params = [["a", "b"]]
clauses = ["set {a}", "set {b}"]
""",
            )
            schema = dd.load_declarative_schema(sp)
            hdr = "mode bmc\nhorizon 1\nstates s0, s1\ninitial s0\nroles r\nflags ok\npool nodes 2 { busy: bool = false }\n"

            for bad_call in (
                hdr + "forbid two_differ(nodes[0], nodes[ 0 ])\n",
                hdr + "forbid two_differ(nodes[00], nodes[0])\n",
                hdr + "forbid diff_expr((ok), ok)\n",
                hdr + "forbid diff_expr((nodes[0].busy and ok), nodes[ 0 ].busy  and  ok)\n",
                hdr + "diff_sof state:s0 s0\n",
                hdr + "diff_sof flag:ok ok\n",
                hdr + "transition t: s0 -> s1 by r apply set_two(nodes[0].busy, nodes[ 0 ].busy)\nforbid false\n",
            ):
                with self.assertRaises(bc.XrySpecError, msg=bad_call) as ctx:
                    dd.parse_declarative_spec(schema, bad_call)
                self.assertIn("requires distinct", str(ctx.exception))

    def test_gate_rejects_vacuous_tautological_expr_and_dead_effect_macros(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)

            # 1. Exact `vac.toml` reproducer fails `domain check`
            vac_p = _write_schema(
                td_p,
                """
[domain]
name = "vac"
extends = "cluster"

[exprs.peer_busy]
params = [{ name = "n", type = "pool" }]
expr = "exists(w in nodes: w != {n} and {n}.busy)"

[effects.zero_n]
params = [{ name = "v", type = "int" }]
clauses = ["do next.{v} == 0"]

[[examples]]
name = "uses_both_verified"
expect = "VERIFIED"
spec = \"\"\"
mode bmc
steps 2
pool nodes 2 { busy: bool = false }
int n 0..3
init n == 0
action grab(v in nodes): when not v.busy do next.v.busy
action z: do next.n == 2 apply zero_n(n)
forbid exists(w in nodes: peer_busy(w))
\"\"\"

[[examples]]
name = "viol"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
steps 2
pool nodes 2 { busy: bool = false }
action grab(v in nodes): when not v.busy do next.v.busy
forbid nodes[0].busy
\"\"\"
""",
                "vac.toml",
            )
            p_vac, r_vac = _native_gate(vac_p)
            self.assertFalse(p_vac)

            # 2. Tautological expr macro (`{f} or not {f}`), contradictory expr macro (`{f} and not {f}`),
            #    and dead/non-observable effect macro (`set unused_f`) all fail `domain check` even when
            #    syntactically exercised in passing VERIFIED + VIOLATION examples!
            taut_dead_p = _write_schema(
                td_p,
                """
[domain]
name = "taut_dead"
extends = "state_machine"

[exprs.taut_expr]
params = [{ name = "f", type = "flag" }]
expr = "{f} or not {f}"

[exprs.contra_expr]
params = [{ name = "f", type = "flag" }]
expr = "{f} and not {f}"

[effects.dead_eff]
params = [{ name = "f", type = "flag" }]
clauses = "set {f}"

[[examples]]
name = "ok"
expect = "VERIFIED"
spec = \"\"\"
mode bmc
steps 2
states s0, s1
initial s0
flags a, unused_f
transition go: s0 -> s1 apply dead_eff(unused_f)
never (state == s1 and not taut_expr(a)) or contra_expr(a)
\"\"\"

[[examples]]
name = "viol"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
steps 2
states s0, s1
initial s0
flags a, unused_f
transition go: s0 -> s1 apply dead_eff(unused_f)
never state == s1 and taut_expr(a)
\"\"\"
""",
                "taut_dead.toml",
            )
            p_td, r_td = _native_gate(taut_dead_p)
            self.assertFalse(p_td, r_td)
            self.assertIn("expr macro 'taut_expr' is vacuous/non-load-bearing on [[examples]]", r_td["failures"])
            self.assertIn("expr macro 'contra_expr' is vacuous/non-load-bearing on [[examples]]", r_td["failures"])
            self.assertIn("effect macro 'dead_eff' has no observable effect on [[examples]]", r_td["failures"])


if __name__ == "__main__":
    unittest.main()
