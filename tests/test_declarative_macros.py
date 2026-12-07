"""Tests for reusable `[exprs.<name>]` expression macros, `[effects.<name>]` + `apply`
compound effect macros, and `run_declarative_gate` macro coverage checks.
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

    def test_extends_inheritance_and_apply_keyword_renaming_and_compat(self):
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
                '[keywords]\napply = "invoke"\n'
                '[exprs.both_ready]\nparams = [{name = "a", type = "flag"}, {name = "b", type = "flag"}]\n'
                'expr = "is_ready({a}) and is_ready({b})"\n'
                '[effects.mark_two]\nparams = [{name = "a", type = "flag"}, {name = "b", type = "flag"}]\n'
                'clauses = ["invoke mark_flag({a})", "set {b}"]\n',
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
                steps 2
                states idle, done
                initial idle
                flags f1, f2
                transition go: idle -> done invoke mark_two(f1, f2)
                never state == done and not both_ready(f1, f2)
                """,
            )
            self.assertEqual(spec.used_expr_macros, ("both_ready", "is_ready"))
            self.assertEqual(spec.used_effect_macros, ("mark_two", "mark_flag"))

            # Renamed `invoke` becomes reserved in state_machine mode
            with self.assertRaises(bc.XrySpecError) as ctx_res:
                dd.parse_declarative_spec(
                    child,
                    "states s0, s1\ninitial s0\nflags invoke\nnever state == s1\n",
                )
            self.assertIn("reserved", str(ctx_res.exception))

            # Backward compat: older schema binding another directive to "apply" clears default `apply`
            sp_compat = _write_schema(
                td_p,
                '[domain]\nname = "compat_apply"\nextends = "protocol"\n'
                '[keywords]\naction = "apply"\n',
                "compat_apply.toml",
            )
            compat_schema = dd.load_declarative_schema(sp_compat)
            self.assertNotIn("apply", compat_schema.keywords)
            spec_compat = dd.parse_declarative_spec(
                compat_schema,
                """
                mode bmc
                steps 1
                var x
                init not x
                apply go: not x => next.x
                never false
                """,
            )
            self.assertEqual(len(spec_compat.actions), 1)

            # Explicit `keywords.apply` collision with clause/directive keyword rejected
            for bad_kw in ("when", "havoc", "forbid"):
                sp_col = _write_schema(
                    td_p,
                    '[domain]\nname = "col_apply"\nextends = "state_machine"\n'
                    f'[keywords]\napply = "{bad_kw}"\n',
                    f"col_{bad_kw}.toml",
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
                (hdr + "transition t: s0 -> s1 by r dec cnt apply bump_and_clear(cnt, ok)\nforbid false\n", "modifies counter/int 'cnt' multiple times"),
                (hdr + "transition t: s0 -> s1 by r dequeue q apply enq(q)\nforbid false\n", "modifies container 'q' multiple times"),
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
user alice: author
user bob: reviewer
records rev_by, auth_by
flags sig_rev, sig_auth
var ready
counter approvals 3
init is_ready()
transition review: draft -> reviewed by reviewer when is_ready apply approve_step(sig_rev, rev_by, approvals)
transition pay: reviewed -> paid by author when actor_fresh(rev_by) apply approve_step(sig_auth, auth_by, approvals) apply reset_ready()
must_have_both paid sig_rev sig_auth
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
transition skip: draft -> paid by author
must_have_both paid sig_rev sig_auth
\"\"\"
""",
            )
            passed, report = dd.run_declarative_gate(sp)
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
action drain(i in nodes): apply drain_with_bump(i, events, true)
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
            passed, report = dd.run_declarative_gate(sp)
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
            p_ue, r_ue = dd.run_declarative_gate(sp_unused_expr)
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
            p_uf, r_uf = dd.run_declarative_gate(sp_unused_eff)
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
transition step: idle -> active by worker set f1, f3
forbid either_flag(f1, f2) and f3
\"\"\"
""",
            )
            passed, report = dd.run_declarative_gate(sp)
            self.assertTrue(passed, report)
            self.assertEqual(report["examples_passed"], 3)


if __name__ == "__main__":
    unittest.main()
