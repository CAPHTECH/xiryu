"""Tests for Declarative DSFL Phase 1 (pools, quantifiers, count, parameterized
actions/transitions) and Phase 2 (bounded FIFO queue and multiset bag containers),
including Path A + Path B 1-step DRAT TV and explicit-state cross-checking.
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


def _write_schema(td: Path, body: str, name: str = "test_dom.toml") -> Path:
    p = td / name
    p.write_text(body, encoding="utf-8")
    return p


class PoolsAndContainersParserTest(unittest.TestCase):
    """Frontend parsing, desugaring, limits, validation, and backward compatibility."""

    def test_backward_compat_disabled_features(self):
        # When pools/queues/bags are False (default), words like count/forall/enqueue/none remain unreserved
        # in protocol-style schemas and disabled directives raise clean feature errors.
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                '[domain]\nname = "compat"\nextends = "protocol"\n',
            )
            schema = dd.load_declarative_schema(sp)
            self.assertFalse(schema.features["pools"])
            self.assertFalse(schema.features["queues"])
            self.assertFalse(schema.features["bags"])

            spec = dd.parse_declarative_spec(
                schema,
                """
                mode bmc
                steps 1
                var forall
                var enqueue
                counter count 3
                init not forall and not enqueue
                action go: true => next.forall and next.enqueue and next.count == count + 1
                never count > 3
                """,
            )
            self.assertIn("forall", {d.domain_name for d in spec.decls})
            self.assertIn("count", {d.domain_name for d in spec.decls})

            for bad_line in (
                "pool p 2 { f: bool }\nnever true\n",
                "queue q cap 2 of (a, b)\nnever true\n",
                "bag b cap 2 of (a, b)\nnever true\n",
            ):
                with self.assertRaises(bc.XrySpecError) as ctx:
                    dd.parse_declarative_spec(schema, bad_line)
                self.assertIn("not enabled", str(ctx.exception))

    def test_pool_declaration_expansion_and_bounds(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                '[domain]\nname = "pool_dom"\nextends = "protocol"\n'
                '[features]\npools = true\n'
                '[limits]\nmax_pools = 2\nmax_pool_size = 3\nmax_pool_fields = 3\n',
            )
            schema = dd.load_declarative_schema(sp)

            # Single-line and multi-line pool syntax with all field types and optional defaults
            spec = dd.parse_declarative_spec(
                schema,
                """
                mode bmc
                steps 1
                pool workers 2 {
                    ready: bool = false
                    phase: enum(idle, busy, done) = idle
                    epoch: int -1..2 = 0
                }
                pool single 2 { active: bool; tag: enum(a, b) }
                init single[0].active and single[1].tag == b
                action tick: workers[0].phase == idle => next(workers[0].phase) == busy and next(workers[0].ready) and next(workers[0].epoch) == workers[0].epoch + 1
                never workers[1].ready
                """,
            )
            for i in range(2):
                for fld in ("ready", "phase", "epoch"):
                    self.assertIn(f"workers__{i}__{fld}", {d.domain_name for d in spec.decls})
            sem = domain_tv.parse_semantics(dd.build_semantics(spec))
            self.assertEqual(len(sem.vars), 10)  # 2*3 + 2*2

            # Out-of-bounds index, size, pool count, field count, invalid default, unclosed block
            bad_specs = [
                ("pool p 0 { a: bool }\nnever true\n", "1..3"),
                ("pool p 4 { a: bool }\nnever true\n", "1..3"),
                ("pool p1 1 { a: bool }\npool p2 1 { a: bool }\npool p3 1 { a: bool }\nnever true\n", "max_pools"),
                ("pool p 1 { a: bool; b: bool; c: bool; d: bool }\nnever true\n", "max_pool_fields"),
                ("pool p 1 { a: bool = maybe }\nnever true\n", "true' or 'false"),
                ("pool p 1 { a: enum(x, y) = z }\nnever true\n", "unknown enum default"),
                ("pool p 1 { a: int 0..2 = 5 }\nnever true\n", "outside bounds"),
                ("pool p 1 { a: int 3..1 }\nnever true\n", "lo > hi"),
                ("pool p 1 { }\nnever true\n", "at least one field"),
                ("pool p 1 {\n  a: bool\n", "unclosed"),
                ("pool p 2 { a: bool }\nnever p[2].a\n", "out of bounds"),
                ("pool p 2 { a: bool }\nnever p[-1].a\n", "out of bounds"),
                ("pool p 2 { a: bool }\nnever forall(v in missing: v.a)\n", "unknown pool"),
                ("pool p 2 { a: bool }\nnever forall(v in p: v.nope)\n", "unknown field"),
            ]
            for bad_txt, msg in bad_specs:
                with self.assertRaises(bc.XrySpecError, msg=bad_txt) as ctx:
                    dd.parse_declarative_spec(schema, bad_txt)
                self.assertIn(msg, str(ctx.exception))

    def test_queue_and_bag_validation(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                '[domain]\nname = "cont_dom"\nextends = "state_machine"\n'
                '[features]\nqueues = true\nbags = true\n'
                '[limits]\nmax_queues = 2\nmax_queue_cap = 3\nmax_bags = 2\nmax_bag_cap = 3\n',
            )
            schema = dd.load_declarative_schema(sp)

            bad_specs = [
                ("states a, b\ninitial a\nqueue q cap 2 of (ok, none)\nnever true\n", "none"),
                ("states a, b\ninitial a\nqueue q cap 0 of (ok)\nnever true\n", "1..3"),
                ("states a, b\ninitial a\nqueue q cap 4 of (ok)\nnever true\n", "1..3"),
                ("states a, b\ninitial a\nbag b cap 4 of (ok)\nnever true\n", "1..3"),
                ("states a, b\ninitial a\nqueue q cap 2 of (m1, m2)\ntransition t: a -> b enqueue q nope\nnever true\n", "unknown item"),
                ("states a, b\ninitial a\nqueue q cap 2 of (m1, m2)\ntransition t: a -> b enqueue q m1 dequeue q\nnever true\n", "multiple times"),
                ("states a, b\ninitial a\nbag b cap 2 of (m1, m2)\ntransition t: a -> b dequeue b\nnever true\n", "needs `dequeue b <item>`"),
                ("states a, b\ninitial a\nqueue q cap 2 of (m1, m2)\ntransition t: a -> b enqueue q m1\nnever q.head == bad\n", "unknown item"),
                ("states a, b\ninitial a\nqueue q cap 2 of (m1, m2)\ntransition t: a -> b enqueue q m1\nnever q.contains(bad)\n", "unknown item"),
                ("states a, b\ninitial a\nbag b cap 2 of (m1, m2)\ntransition t: a -> b enqueue b m1\nnever b.has(bad)\n", "unknown item"),
            ]
            for bad_txt, msg in bad_specs:
                with self.assertRaises(bc.XrySpecError, msg=bad_txt) as ctx:
                    dd.parse_declarative_spec(schema, bad_txt)
                self.assertIn(msg, str(ctx.exception))


@requires_cadical
@requires_kernel
class PoolsQuantifiersTVTest(unittest.TestCase):
    """End-to-end Path A + Path B 1-step DRAT TV + explicit cross-check for Phase 1."""

    def test_pool_quantifiers_count_and_induction_tv(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """[domain]
name = "mutex_pool"
extends = "protocol"
default_mode = "induction"
allowed_modes = ["bmc", "induction", "ltl", "ltl_complete"]

[features]
pools = true

[properties.at_most_one_crit]
kind = "forbid"
params = [{ name = "p", type = "pool" }]
expr = "count(n in {p}: n.crit) > 1"
""",
            )
            schema = dd.load_declarative_schema(sp)

            # Safe mutual exclusion via token flag + pool quantifiers + count comparisons on both LHS & RHS
            safe_spec = """
mode induction
steps 1
var lock
pool nodes 3 {
    req: bool = false
    crit: bool = false
    epoch: int 0..2 = 0
}
init not lock
action request(n in nodes): not n.req and not n.crit => next.n.req and unchanged(lock)
action enter(n in nodes): n.req and not lock and count(m in nodes: m.crit) == 0 => next.lock and next(n.crit) and not next(n.req)
action exit(n in nodes): n.crit => not next.lock and not next(n.crit) and next(n.epoch) == 0

assume forall(n in nodes: n.crit -> lock)
assume not (exists(a in nodes: exists(b in nodes: a != b and a.crit and b.crit)))
assume 1 >= count(n in nodes: n.crit)
assume 0 <= count(n in nodes: n.crit)
assume count(n in nodes: n.crit) < 2
assume count(n in nodes: n.crit) != 2

at_most_one_crit nodes
"""
            res_ok = dd._verify_one_declarative(
                schema,
                safe_spec,
                base_dir=None,
                source_name="safe_mutex.dsl",
                emit_xry_path=None,
                auto_steps=None,
                require_reference=True,
                reference_timeout=30.0,
                max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
            )
            self.assertEqual(res_ok.status, "VERIFIED", res_ok.detail)
            self.assertEqual(res_ok.tv_status, domain_tv.TV_PASS)
            self.assertEqual(res_ok.assurance, "declarative_tv_explore")

            # Unsafe variant (missing lock check on enter) -> VIOLATION with TV + explicit agreement
            unsafe_spec = """
mode bmc
steps 3
pool nodes 3 {
    crit: bool = false
}
action enter(n in nodes): not n.crit => next.n.crit
at_most_one_crit nodes
"""
            res_bad = dd._verify_one_declarative(
                schema,
                unsafe_spec,
                base_dir=None,
                source_name="unsafe_mutex.dsl",
                emit_xry_path=None,
                auto_steps=None,
                require_reference=True,
                reference_timeout=30.0,
                max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
            )
            self.assertEqual(res_bad.status, "VIOLATION", res_bad.detail)
            self.assertEqual(res_bad.tv_status, domain_tv.TV_PASS)

    def test_parameterized_actions_and_transitions_ltl_complete_weak_fair(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """[domain]
name = "jobs_sm"
extends = "state_machine"
default_mode = "ltl_complete"
allowed_modes = ["bmc", "induction", "ltl", "ltl_complete"]

[features]
pools = true
""",
            )
            schema = dd.load_declarative_schema(sp)

            # Parameterized transition with weak_fair on parent transition name in ltl_complete
            live_spec = """
mode ltl_complete
steps 1
states running, idle
initial running
pool workers 2 {
    pending: bool = true
    done: bool = false
    tries: int 0..2 = 0
}
transition finish(w in workers): * -> * when w.pending set w.done clear w.pending inc w.tries
transition idle_loop: * -> * when forall(w in workers: w.done)
weak_fair finish
eventually forall(w in workers: w.done)
"""
            res_live = dd._verify_one_declarative(
                schema,
                live_spec,
                base_dir=None,
                source_name="live_jobs.dsl",
                emit_xry_path=None,
                auto_steps=6,
                require_reference=True,
                reference_timeout=30.0,
                max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
            )
            self.assertEqual(res_live.status, "VERIFIED", res_live.detail)
            self.assertEqual(res_live.tv_status, domain_tv.TV_PASS)
            self.assertEqual(res_live.assurance, "declarative_tv_explore")

            # Without weak_fair finish, idle_loop / starvation or worker[1] starvation can violate!
            # Add an explicit stall transition to test missing weak_fair -> VIOLATION
            starve_spec = """
mode ltl_complete
steps 1
states running, idle
initial running
pool workers 2 {
    pending: bool = true
    done: bool = false
}
transition finish(w in workers): * -> * when w.pending set w.done clear w.pending
transition stall: * -> *
eventually forall(w in workers: w.done)
"""
            res_starve = dd._verify_one_declarative(
                schema,
                starve_spec,
                base_dir=None,
                source_name="starve_jobs.dsl",
                emit_xry_path=None,
                auto_steps=4,
                require_reference=True,
                reference_timeout=30.0,
                max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
            )
            self.assertEqual(res_starve.status, "VIOLATION", res_starve.detail)
            self.assertEqual(res_starve.tv_status, domain_tv.TV_PASS)

    def test_multi_param_action_and_strong_fair(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """[domain]
name = "pair_proto"
extends = "protocol"

[features]
pools = true
""",
            )
            schema = dd.load_declarative_schema(sp)
            spec = """
mode ltl_complete
steps 1
pool src 2 { has_tok: bool = true }
pool dst 2 { got_tok: bool = false }
action forward(s in src, d in dst): s.has_tok and not d.got_tok => not next(s.has_tok) and next(d.got_tok)
action spin: true => true
strong_fair forward
eventually dst[0].got_tok and dst[1].got_tok
"""
            res = dd._verify_one_declarative(
                schema,
                spec,
                base_dir=None,
                source_name="multi_param.dsl",
                emit_xry_path=None,
                auto_steps=6,
                require_reference=True,
                reference_timeout=30.0,
                max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
            )
            self.assertEqual(res.status, "VERIFIED", res.detail)
            self.assertEqual(res.tv_status, domain_tv.TV_PASS)

    def test_pool_macro_gate(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """[domain]
name = "pool_gate"
extends = "protocol"
default_mode = "bmc"

[features]
pools = true

[properties.unique_leader]
kind = "forbid"
params = [{ name = "grp", type = "pool" }]
expr = "count(n in {grp}: n.leader) > 1"

[[examples]]
name = "safe"
expect = "VERIFIED"
spec = \"\"\"
mode bmc
steps 2
pool nodes 3 { leader: bool = false }
action elect(n in nodes): count(m in nodes: m.leader) == 0 => next(n.leader)
unique_leader nodes
\"\"\"

[[examples]]
name = "unsafe"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
steps 2
pool nodes 3 { leader: bool = false }
action elect(n in nodes): not n.leader => next(n.leader)
unique_leader nodes
\"\"\"
""",
            )
            passed, report = _native_gate(sp)
            self.assertTrue(passed, report)


@requires_cadical
@requires_kernel
class QueueAndBagContainersTVTest(unittest.TestCase):
    """End-to-end Path A + Path B 1-step DRAT TV + explicit cross-check for Phase 2."""

    def test_fifo_queue_ordering_and_clauses_tv(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """[domain]
name = "fifo_dom"
extends = "state_machine"
default_mode = "bmc"

[features]
queues = true
""",
            )
            schema = dd.load_declarative_schema(sp)

            # Enqueue req then ack; verify FIFO order (head is req first, ack never ahead of req until req dequeued)
            safe_fifo = """
mode bmc
steps 4
states s0, s1, s2, done
initial s0
queue q cap 2 of (req, ack)
transition push_req: s0 -> s1 when q.empty enqueue q req
transition push_ack: s1 -> s2 when not q.full and q.len == 1 enqueue q ack
transition pop_req: s2 -> done when q.head == req and req == q.head and q.contains(ack) dequeue q req
transition stay: done -> done
never state == s2 and (q.head != req or ack == q.head or not q.contains(req))
never state == done and (q.len != 1 or q.head != ack or q.empty)
"""
            res_ok = dd._verify_one_declarative(
                schema,
                safe_fifo,
                base_dir=None,
                source_name="fifo_safe.dsl",
                emit_xry_path=None,
                auto_steps=None,
                require_reference=True,
                reference_timeout=30.0,
                max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
            )
            self.assertEqual(res_ok.status, "VERIFIED", res_ok.detail)
            self.assertEqual(res_ok.tv_status, domain_tv.TV_PASS)
            self.assertEqual(res_ok.assurance, "declarative_tv_explore")

            # Dequeue without matching value also works and shifts properly
            shift_viol = """
mode bmc
steps 4
states s0, s1, s2, done
initial s0
queue q cap 2 of (req, ack)
transition push_req: s0 -> s1 enqueue q req
transition push_ack: s1 -> s2 enqueue q ack
transition pop_any: s2 -> done dequeue q
never state == done and q.head == ack
"""
            res_viol = dd._verify_one_declarative(
                schema,
                shift_viol,
                base_dir=None,
                source_name="fifo_shift_viol.dsl",
                emit_xry_path=None,
                auto_steps=None,
                require_reference=True,
                reference_timeout=30.0,
                max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
            )
            self.assertEqual(res_viol.status, "VIOLATION", res_viol.detail)
            self.assertEqual(res_viol.tv_status, domain_tv.TV_PASS)

    def test_bag_enqueue_dequeue_drop_duplicate_and_protocol_actions_tv(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """[domain]
name = "net_bag"
extends = "protocol"
default_mode = "bmc"

[features]
bags = true
""",
            )
            schema = dd.load_declarative_schema(sp)

            # Clause-style actions on protocol domain (state_machine = false)
            # Send req into bag, allow drop and duplicate, deliver ack on dequeue req.
            # Test duplicate allows count(req) == 2 -> VIOLATION when forbidding count(req) >= 2.
            dup_spec = """
mode bmc
steps 4
var sent
bag req_net cap 3 of (req)
bag ack_net cap 2 of (ack)
init not sent
action send: when not sent and req_net.empty enqueue req_net req set sent
action dup: duplicate req_net req
action lose: drop req_net req
action recv: dequeue req_net req enqueue ack_net ack
never req_net.count(req) >= 2 and req_net.has(req) and not req_net.empty
"""
            res_dup = dd._verify_one_declarative(
                schema,
                dup_spec,
                base_dir=None,
                source_name="bag_dup.dsl",
                emit_xry_path=None,
                auto_steps=None,
                require_reference=True,
                reference_timeout=30.0,
                max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
            )
            self.assertEqual(res_dup.status, "VIOLATION", res_dup.detail)
            self.assertEqual(res_dup.tv_status, domain_tv.TV_PASS)

            # Frame preservation & length invariant under induction: net.len == net.count(req) + net.count(ack)
            ind_spec = """
mode induction
steps 1
bag net cap 2 of (req, ack)
action send_req: enqueue net req
action send_ack: enqueue net ack
action recv_req: dequeue net req
action drop_ack: drop net ack
action dup_req: duplicate net req
invariant net.len == (net.count(req) + net.count(ack))
"""
            res_ind = dd._verify_one_declarative(
                schema,
                ind_spec,
                base_dir=None,
                source_name="bag_ind.dsl",
                emit_xry_path=None,
                auto_steps=None,
                require_reference=True,
                reference_timeout=30.0,
                max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
            )
            self.assertEqual(res_ind.status, "VERIFIED", res_ind.detail)
            self.assertEqual(res_ind.tv_status, domain_tv.TV_PASS)

            # LTL with lossy bag: without retry, drop + wait causes VIOLATION; with retry + strong_fair recv -> VERIFIED
            lossy_viol = """
mode ltl_complete
steps 1
var sent
var delivered
bag net cap 2 of (msg)
init not sent and not delivered
action send: when not sent enqueue net msg set sent
action lose: drop net msg
action recv: when not delivered dequeue net msg set delivered
action wait: not delivered => true
action idle: delivered => true
weak_fair send
weak_fair recv
eventually delivered
"""
            res_lossy = dd._verify_one_declarative(
                schema,
                lossy_viol,
                base_dir=None,
                source_name="bag_lossy.dsl",
                emit_xry_path=None,
                auto_steps=5,
                require_reference=True,
                reference_timeout=30.0,
                max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
            )
            self.assertEqual(res_lossy.status, "VIOLATION", res_lossy.detail)
            self.assertEqual(res_lossy.tv_status, domain_tv.TV_PASS)

            # With retransmission + strong_fair recv -> VERIFIED infinitely
            retry_ok = """
mode ltl_complete
steps 1
var delivered
bag net cap 2 of (msg)
init not delivered
action send: when not delivered and net.empty enqueue net msg
action lose: drop net msg
action recv: when not delivered dequeue net msg set delivered
action idle: delivered => true
weak_fair send
strong_fair recv
eventually delivered
"""
            res_retry = dd._verify_one_declarative(
                schema,
                retry_ok,
                base_dir=None,
                source_name="bag_retry.dsl",
                emit_xry_path=None,
                auto_steps=5,
                require_reference=True,
                reference_timeout=30.0,
                max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
            )
            self.assertEqual(res_retry.status, "VERIFIED", res_retry.detail)
            self.assertEqual(res_retry.tv_status, domain_tv.TV_PASS)


class WaveARegressionsTest(unittest.TestCase):
    """Regression tests for Wave A review fixes on declarative_domain, cluster.toml, and outbox."""

    def test_reject_mangled_double_underscore_names_and_refs(self):
        cluster = dd.load_declarative_schema(dd.TEMPLATES_DIR / "cluster.toml")
        bad_specs = [
            "var a__b\nnever a__b\n",
            "flags f__1\nnever f__1\n",
            "counter c__1 2\nnever c__1 > 0\n",
            "int x__1 0..2\nnever x__1 == 0\n",
            "enum e__1 = a | b\nnever e__1 == a\n",
            "enum e = a__1 | b\nnever e == b\n",
            "pool p__1 2 { f: bool }\nnever p__1[0].f\n",
            "pool p 2 { f__1: bool }\nnever p[0].f__1\n",
            "queue q__1 cap 2 of (ev)\nnever q__1.empty\n",
            "bag b__1 cap 2 of (ev)\nnever b__1.empty\n",
            "action a__1: true => true\nvar v\nnever v\n",
            "pool p 2 { f: bool = false }\nnever forall(v__1 in p: v__1.f)\n",
            "queue q cap 2 of (ev)\nnever q__len == 1\n",
            "queue q cap 2 of (ev)\nnever q__slot_0 == ev\n",
            "bag b cap 2 of (ev)\nnever b__len == 1\n",
            "bag b cap 2 of (ev)\nnever b__cnt_ev > 0\n",
            "pool p 2 { f: bool = false }\nnever p__0__f\n",
            "pool p 2 { f: bool = false }\naction a: true => next(p__0__f)\nnever p[0].f\n",
            "pool p 2 { f: bool = false }\naction a: true => unchanged(p__0__f)\nnever p[0].f\n",
            "queue q cap 2 of (ev)\naction a: true => unchanged(q__len)\nnever q.empty\n",
        ]
        for bad in bad_specs:
            with self.assertRaises(bc.XrySpecError, msg=bad):
                dd.parse_declarative_spec(cluster, bad)

        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                '[domain]\nname = "sm_mangle"\nextends = "state_machine"\n[features]\nqueues = true\npools = true\n',
            )
            sm = dd.load_declarative_schema(sp)
            for bad in (
                "states s__0, s1\ninitial s__0\nnever true\n",
                "states s0, s1\ninitial s0\ntransition t__1: s0 -> s1\nnever true\n",
                "states s0, s1\ninitial s0\npool p 2 { f: bool = false }\ntransition t: s0 -> s1 set p__0__f\nnever true\n",
            ):
                with self.assertRaises(bc.XrySpecError, msg=bad):
                    dd.parse_declarative_spec(sm, bad)

    def test_limit_loopholes_bag_items_and_expanded_vars(self):
        cluster = dd.load_declarative_schema(dd.TEMPLATES_DIR / "cluster.toml")

        # 17 items exceeds default max_bag_items=16; 300-item bag fails fast
        bag_17 = "bag b cap 2 of (" + ", ".join(f"i{k}" for k in range(17)) + ")\nnever b.empty\n"
        with self.assertRaises(bc.XrySpecError) as ctx17:
            dd.parse_declarative_spec(cluster, bag_17)
        self.assertIn("max_bag_items", str(ctx17.exception))

        bag_300 = "bag b cap 2 of (" + ", ".join(f"i{k}" for k in range(300)) + ")\nnever b.empty\n"
        with self.assertRaises(bc.XrySpecError) as ctx300:
            dd.parse_declarative_spec(cluster, bag_300)
        self.assertIn("max_bag_items", str(ctx300.exception))

        # 128-int pool (4 pools * 8 slots * 4 int fields) fails fast against max_ints=32
        pool_128 = "\n".join(
            f"pool p{k} 8 {{ i0: int 0..2; i1: int 0..2; i2: int 0..2; i3: int 0..2 }}"
            for k in range(4)
        ) + "\nnever true\n"
        with self.assertRaises(bc.XrySpecError) as ctx_ints:
            dd.parse_declarative_spec(cluster, pool_128)
        self.assertIn("max_ints", str(ctx_ints.exception))

        # Pool-expanded bools and enums and queue slots count toward max_flags / max_enums
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """[domain]
name = "tight_limits"
extends = "protocol"
[features]
pools = true
queues = true
bags = true
[limits]
max_flags = 4
max_ints = 4
max_enums = 3
max_bag_items = 8
""",
            )
            tight = dd.load_declarative_schema(sp)
            with self.assertRaises(bc.XrySpecError) as cf:
                dd.parse_declarative_spec(tight, "pool p 5 { b: bool = false }\nnever p[0].b\n")
            self.assertIn("max_flags", str(cf.exception))

            with self.assertRaises(bc.XrySpecError) as ce:
                dd.parse_declarative_spec(tight, "queue q cap 4 of (a, b)\nnever q.empty\n")
            self.assertIn("max_enums", str(ce.exception))

            with self.assertRaises(bc.XrySpecError) as cb:
                dd.parse_declarative_spec(tight, "bag b cap 2 of (i0, i1, i2, i3)\nnever b.empty\n")
            self.assertIn("max_ints", str(cb.exception))

    def test_parameterized_transition_at_user_hint_and_concrete_instance(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """[domain]
name = "param_user_fair"
extends = "state_machine"
[features]
roles = true
users = true
pools = true
[limits]
max_roles = 4
max_users = 4
""",
            )
            schema = dd.load_declarative_schema(sp)
            for fk in ("fair", "weak_fair", "strong_fair"):
                bad_spec = f"""mode ltl_complete
steps 1
states s0, s1
initial s0
roles r
user alice: r
pool p 2 {{ done: bool = false }}
transition step(n in p): * -> * by r set n.done
{fk} step@alice
eventually forall(n in p: n.done)
"""
                with self.assertRaises(bc.XrySpecError) as ctx:
                    dd.parse_declarative_spec(schema, bad_spec)
                self.assertIn("step__0@alice", str(ctx.exception))


@requires_cadical
@requires_kernel
class WaveATVRegressionsTest(unittest.TestCase):
    """End-to-end 1-step DRAT TV + explicit cross-check regressions for Wave A."""

    def test_outbox_without_assume_verifies_and_catches_drop(self):
        cluster = dd.load_declarative_schema(dd.TEMPLATES_DIR / "cluster.toml")
        outbox_path = Path(__file__).resolve().parent.parent / "examples/infra/outbox_network_safe.dsl"
        outbox_text = outbox_path.read_text(encoding="utf-8")
        self.assertNotIn("assume", outbox_text)

        res_ok = dd._verify_one_declarative(
            cluster,
            outbox_text,
            base_dir=outbox_path.parent,
            source_name=str(outbox_path),
            emit_xry_path=None,
            auto_steps=None,
            require_reference=True,
            reference_timeout=30.0,
            max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
        )
        self.assertEqual(res_ok.status, "VERIFIED", res_ok.detail)
        self.assertEqual(res_ok.tv_status, domain_tv.TV_PASS)

        # Adding `action lose: drop net ev` must now catch VIOLATION instead of being masked!
        outbox_with_lose = outbox_text.replace("mode induction\nsteps 1", "mode induction\nsteps 3").replace(
            "action deliver:",
            "action lose: drop net ev\naction deliver:",
        )
        res_bad = dd._verify_one_declarative(
            cluster,
            outbox_with_lose,
            base_dir=None,
            source_name="outbox_with_lose.dsl",
            emit_xry_path=None,
            auto_steps=None,
            require_reference=True,
            reference_timeout=30.0,
            max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
        )
        self.assertEqual(res_bad.status, "VIOLATION", res_bad.detail)
        self.assertEqual(res_bad.tv_status, domain_tv.TV_PASS)

    def test_next_container_queries_preserve_auto_framing(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """[domain]
name = "frame_test"
extends = "state_machine"
[features]
queues = true
bags = true
""",
            )
            schema = dd.load_declarative_schema(sp)
            spec_txt = """
mode bmc
steps 3
states s0, s1
initial s0
var flag
queue q cap 2 of (ev)
bag b cap 2 of (ev)
transition push_q: s0 -> s0 when q.empty enqueue q ev
transition push_b: s0 -> s0 when b.empty enqueue b ev
transition check_q_empty: s0 -> s1 do next.q.empty or next.flag
transition check_q_nonempty: s0 -> s1 do (not next.q.empty) and next.q.len == 1
transition check_b_has: s0 -> s1 do next.b.has(ev) or next.flag
never (q.len == 1 and q.head != ev) or (q.len == 0 and q.contains(ev)) or (b.len != b.count(ev))
"""
            res = dd._verify_one_declarative(
                schema,
                spec_txt,
                base_dir=None,
                source_name="frame_regression.dsl",
                emit_xry_path=None,
                auto_steps=None,
                require_reference=True,
                reference_timeout=30.0,
                max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
            )
            self.assertEqual(res.status, "VERIFIED", res.detail)
            self.assertEqual(res.tv_status, domain_tv.TV_PASS)

            # Also check explicit reachable states never contain phantom (q__len=1, q__slot_0=none)
            decl_spec = dd.parse_declarative_spec(schema, spec_txt)
            sem = domain_tv.parse_semantics(dd.build_semantics(decl_spec))
            # Check in `action` style as well (clause-form `do next.q.empty` without conflicting `enqueue`
            # frames `q`; combining `enqueue q` + `do next.q.len` on the same container is rejected).
            cluster = dd.load_declarative_schema(dd.TEMPLATES_DIR / "cluster.toml")
            act_spec = """
mode bmc
steps 2
var flag
queue q cap 2 of (ev)
action chk: true => next.q.empty or next.flag
action chk_len: true => next.q.len == 0 or next.flag
action chk_clause: do next.q.empty or next.flag
action push_q: when q.empty enqueue q ev
never (q.len == 1 and q.head != ev)
"""
            res_act = dd._verify_one_declarative(
                cluster,
                act_spec,
                base_dir=None,
                source_name="act_frame.dsl",
                emit_xry_path=None,
                auto_steps=None,
                require_reference=True,
                reference_timeout=30.0,
                max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
            )
            self.assertEqual(res_act.status, "VERIFIED", res_act.detail)
            self.assertEqual(res_act.tv_status, domain_tv.TV_PASS)
            self.assertTrue(len(sem.vars) >= 5)

            with self.assertRaises(bc.XrySpecError) as ctx_conf:
                dd.parse_declarative_spec(
                    cluster,
                    "mode bmc\nsteps 1\nqueue q cap 2 of (ev)\naction bad: enqueue q ev do next.q.len == 1\nnever false\n",
                )
            self.assertIn('modifies container "q" in both container clause and `do`', str(ctx_conf.exception))

    def test_constant_folded_count_passes_tv_and_explore(self):
        cluster = dd.load_declarative_schema(dd.TEMPLATES_DIR / "cluster.toml")
        spec_ok = """
mode induction
steps 1
pool p 3 { f: bool = false }
action a: count(i in p: true) >= 2 => next(p[0].f)
invariant count(i in p: true) >= 2 and count(i in p: false) == 0 and not (count(i in p: i.f) >= 4)
"""
        res_ok = dd._verify_one_declarative(
            cluster,
            spec_ok,
            base_dir=None,
            source_name="const_count_ok.dsl",
            emit_xry_path=None,
            auto_steps=None,
            require_reference=True,
            reference_timeout=30.0,
            max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
        )
        self.assertEqual(res_ok.status, "VERIFIED", res_ok.detail)
        self.assertEqual(res_ok.tv_status, domain_tv.TV_PASS)

        spec_viol = """
mode bmc
steps 1
pool p 3 { f: bool = false }
action a: true => next(p[0].f)
never count(i in p: true) >= 2 and count(i in p: false) == 0
"""
        res_viol = dd._verify_one_declarative(
            cluster,
            spec_viol,
            base_dir=None,
            source_name="const_count_viol.dsl",
            emit_xry_path=None,
            auto_steps=None,
            require_reference=True,
            reference_timeout=30.0,
            max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
        )
        self.assertEqual(res_viol.status, "VIOLATION", res_viol.detail)
        self.assertEqual(res_viol.tv_status, domain_tv.TV_PASS)

    def test_concrete_param_instance_at_user_fairness_tv(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """[domain]
name = "param_user_ok"
extends = "state_machine"
[features]
roles = true
users = true
pools = true
[limits]
max_roles = 4
max_users = 4
""",
            )
            schema = dd.load_declarative_schema(sp)
            spec_ok = """
mode ltl_complete
steps 1
states s0, s1
initial s0
roles r
user alice: r
pool p 2 { done: bool = false }
transition step(n in p): * -> * by r set n.done
weak_fair step__0@alice
weak_fair step__1@alice
eventually forall(n in p: n.done)
"""
            res = dd._verify_one_declarative(
                schema,
                spec_ok,
                base_dir=None,
                source_name="param_user_ok.dsl",
                emit_xry_path=None,
                auto_steps=4,
                require_reference=True,
                reference_timeout=30.0,
                max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
            )
            self.assertEqual(res.status, "VERIFIED", res.detail)
            self.assertEqual(res.tv_status, domain_tv.TV_PASS)


if __name__ == "__main__":
    unittest.main()
