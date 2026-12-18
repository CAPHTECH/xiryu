"""Issue #119 Phase 3 tests: Declarative DSFL symbolic indexing reads `m[x]` with independent
Path A (`xiryu-decl-xry` disjunctive `.xry` lowering) and Path B (`xiryu-decl-semantics`
conjunctive implication `BExpr` lowering), verified by 1-step DRAT TV (`declarative+tv+explore`),
exact framing preservation, CLI subcommands, fail-closed rejection matrix, Cartesian product cap,
and independent pre-expansion Python dict/set/record oracle with fault injection."""
from __future__ import annotations

import copy
import json
import subprocess
import tempfile
import unittest
from collections import deque
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel

XIRYU_BIN = REPO / "xiryu-forge-rs" / "target" / "release" / "xiryu"


BASE_PHASE3_SCHEMA = """
[domain]
name = "maps_phase3_schema"
extends = "cluster"
default_mode = "induction"
allowed_modes = ["bmc", "induction", "ltl", "ltl_complete"]
default_steps = 1

[features]
maps = true
pools = true
stutter = false

[limits]
max_steps = 16
max_maps = 12
max_map_cells = 256
max_structs = 8
max_types = 16
max_int_width = 128

[[examples]]
name = "safe_symbolic_read_frame"
expect = "VERIFIED"
spec = \"\"\"
mode induction
steps 1
type User = alice | bob
enum actor_u = alice | bob
int seen 0..3
init seen == 0
map u : User -> {
    status: enum(active, locked) = active
    failed: int 0..3 = 0
}
action snap: true => next.seen == u[actor_u].failed
action switch_actor: actor_u == alice => next.actor_u == bob
forbid seen > 0 or u[actor_u].status == locked or exists(k in u: u[k].failed > 0 or u[k].status == locked)
\"\"\"

[[examples]]
name = "unsafe_symbolic_read_detects_lock"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
steps 2
type User = alice | bob
enum target = alice | bob
init target == alice
map u : User -> {
    status: enum(active, locked) = active
    failed: int 0..3 = 0
}
action lock(k in u): u[k].status == active => next.u[k].status == locked
action select_bob: target == alice => next.target == bob
forbid u[target].status == locked
\"\"\"

[[examples]]
name = "reject_symbolic_write"
expect = "SPEC ERROR"
expect_error = "symbolic write"
spec = \"\"\"
mode bmc
steps 1
enum x = alice | bob
map m : alice | bob -> bool = false
action bad: true => next.m[x]
forbid m[alice]
\"\"\"
"""


def _run_xiryu(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(XIRYU_BIN), *args],
        cwd=str(cwd or REPO),
        capture_output=True,
        text=True,
        timeout=60,
    )


def _write(tmp: Path, name: str, content: str) -> Path:
    p = tmp / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


class PreExpansionSymbolicOracle:
    """Independent pre-expansion Python dict/set/record BFS oracle for §7.2 verification."""

    @staticmethod
    def _freeze(obj):
        if isinstance(obj, dict):
            return tuple((k, PreExpansionSymbolicOracle._freeze(v)) for k, v in sorted(obj.items()))
        if isinstance(obj, set):
            return frozenset(obj)
        if isinstance(obj, list):
            return tuple(PreExpansionSymbolicOracle._freeze(x) for x in obj)
        return obj

    @staticmethod
    def explore_safety(init_states, step_fn, bad_fn, max_steps: int) -> tuple[str, int | None, int]:
        """Return (verdict, min_viol_step_or_None, reachable_state_count)."""
        seen = set()
        q = deque()
        for st in init_states:
            k = PreExpansionSymbolicOracle._freeze(st)
            if k not in seen:
                seen.add(k)
                q.append((st, 0))
        first_viol: int | None = None
        while q:
            st, depth = q.popleft()
            if bad_fn(st) and first_viol is None:
                first_viol = depth
            if depth >= max_steps:
                continue
            for nxt in step_fn(st):
                k = PreExpansionSymbolicOracle._freeze(nxt)
                if k not in seen:
                    seen.add(k)
                    q.append((nxt, depth + 1))
        if first_viol is not None:
            return ("VIOLATION", first_viol, len(seen))
        return ("VERIFIED", None, len(seen))


@requires_cadical
@requires_kernel
class DeclarativePhase3SymbolicReadsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.schema_path = _write(self.tmp, "phase3_schema.toml", BASE_PHASE3_SCHEMA)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _check_json(self, spec_text: str, schema_path: Path | None = None) -> tuple[int, dict]:
        sp = _write(self.tmp, "spec.dsl", spec_text)
        res = _run_xiryu(["check", "--domain", str(schema_path or self.schema_path), "--json", str(sp)])
        self.assertIn(
            res.returncode,
            (0, 1),
            f"unexpected exit {res.returncode}\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}",
        )
        payload = json.loads(res.stdout)
        return res.returncode, payload["results"][0]

    def test_domain_check_gate_with_symbolic_read_examples(self) -> None:
        res = _run_xiryu(["domain", "check", str(self.schema_path)])
        self.assertEqual(res.returncode, 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}")
        self.assertIn("PASS", res.stdout)

    def test_scalar_bool_enum_int_maps_and_signed_int_subset_index_tv(self) -> None:
        # Scalar bool/enum/int maps with enum index and signed-int subset index (`0..1` into `-1..2`).
        spec_safe = """
mode induction
steps 1
type User = alice | bob
enum cur_u = alice | bob
int slot 0..1
int limit 0..5
init limit == 3
map active : User -> bool = true
map holder : -1..2 -> enum(none, alice, bob) = none
map bal : -1..2 -> int 0..4 = 1

action bump_neg: bal[-1] < 4 => next.bal[-1] == bal[-1] + 1
action set_top: holder[2] == none => next.holder[2] == alice
action switch_u: cur_u == alice => next.cur_u == bob
action switch_slot: slot == 0 => next.slot == 1

# `slot` ranges only over 0..1, so mutations to -1 and 2 never affect `holder[slot]` or `bal[slot]`!
# Helper inductive clause pins the untouched cells in 0..1 and `limit == 3`.
forbid not active[cur_u] or holder[slot] != none or bal[slot] + 1 > limit
forbid not active[alice] or not active[bob] or holder[0] != none or holder[1] != none or bal[0] != 1 or bal[1] != 1 or limit != 3
"""
        rc, data = self._check_json(spec_safe)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

        # Arithmetic on multiple symbolic reads + index variable itself (`bal[slot] + slot == 3`).
        spec_viol = """
mode bmc
steps 3
int slot 0..1
int out 0..5
init slot == 0 and out == 0
map bal : -1..2 -> int 0..4 = 1
action inc_one: when bal[1] < 2 inc bal[1]
action move_slot: slot == 0 => next.slot == 1
action capture: bal[slot] + slot <= 3 => next.out == bal[slot] + slot
forbid out == 3
"""
        rc, data = self._check_json(spec_viol)
        self.assertEqual(rc, 1)
        self.assertEqual(data["status"], "VIOLATION")
        self.assertEqual(data["assurance"], "declarative+tv+explore")
        # Needs 3 steps: inc bal[1] (to 2), move_slot (to 1), capture (out = 2 + 1 = 3)
        self.assertEqual(len(data["witness"]["changes"]), 3)

    def test_multi_arg_rel_set_record_map_and_generalized_pool_reads(self) -> None:
        spec = """
mode bmc
steps 3
type User = alice | bob
type Doc = doc1 | doc2
enum u = alice | bob
enum d = doc1 | doc2
counter c 1
init u == alice and d == doc1

rel perm : User, Doc = false
rel edge : User, User = false
set members of (alice, bob) = {alice}
map acct : User -> {
    status: enum(active, locked) = active
    failed: int 0..3 = 0
}
pool workers {alice, bob} {
    ready: bool = false
    load: int 0..2 = 0
}
pool slots 2 {
    ok: bool = true
}

action grant_bob_doc2: when not perm[bob, doc2] set perm[bob, doc2]
action link_bob: when not edge[bob, bob] set edge[bob, bob]
action add_bob: when not members.has(bob) insert members bob
action lock_bob: acct[bob].status == active => next.acct[bob].status == locked
action ready_bob: when not workers[bob].ready set workers[bob].ready
action select_bob: u == alice => next.u == bob
action select_doc2: d == doc1 => next.d == doc2

# Reads: multi-arg `perm[u, d]`, mixed `perm[bob, d]`, diagonal `edge[u, u]`,
# set `members[u]` & `members.has(u)`, record map `acct[u].status`, generalized pool `workers[u].ready`,
# and legacy numeric pool indexed by counter `slots[c].ok`.
forbid perm[u, d] and perm[bob, d] and edge[u, u] and members[u] and members.has(u) and acct[u].status == locked and workers[u].ready and slots[c].ok
"""
        # Needs > 3 steps (5 distinct mutations + 2 selections), so VERIFIED within 3 steps
        rc, data = self._check_json(spec)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

        # Now reach it in 2 steps with a focused combo:
        spec_hit = """
mode bmc
steps 2
type User = alice | bob
type Doc = doc1 | doc2
enum u = alice | bob
enum d = doc1 | doc2
counter c 1
init u == bob and d == doc2

rel perm : User, Doc = false
rel edge : User, User = false
set members of (alice, bob) = {alice}
map acct : User -> {
    status: enum(active, locked) = active
    failed: int 0..3 = 0
}
pool workers {alice, bob} {
    ready: bool = false
}
pool slots 2 {
    ok: bool = true
}

action step1: true => next.perm[bob, doc2] and next.edge[bob, bob] and next.members[bob]
action step2: perm[u, d] and edge[u, u] and members.has(u) and slots[c].ok => next.acct[bob].status == locked and next.workers[bob].ready
forbid acct[u].status == locked and workers[u].ready and members[u] and perm[bob, d]
"""
        rc, data = self._check_json(spec_hit)
        self.assertEqual(rc, 1)
        self.assertEqual(data["status"], "VIOLATION")
        self.assertEqual(data["assurance"], "declarative+tv+explore")
        self.assertEqual(len(data["witness"]["changes"]), 2)

    def test_exact_framing_preserved_on_symbolic_reads_in_effects(self) -> None:
        # Reading `m[x]`, `u[x].status`, `u[x].failed`, `s.has(x)`, `workers[x].ready` in effects
        # MUST NOT unframe ANY cell of `m`, `u`, `s`, `workers`, or `x` itself!
        spec = """
mode induction
steps 1
type User = alice | bob
enum x = alice | bob
enum out_st = active | locked
int out_int 0..3
var out_b
var out_w

map m : User -> int 0..3 = 1
map u : User -> {
    status: enum(active, locked) = active
    failed: int 0..3 = 2
}
set s of (alice, bob) = {alice}
pool workers {alice, bob} {
    ready: bool = true
}

init out_st == active and out_int == 1 and out_b and out_w

# Pure symbolic reads inside `=>` and `do` effects: only `out_*` are written!
action snap_arrow: true => (next.out_int == m[x]) and (next.out_st == u[x].status) and (next.out_b <-> s.has(x))
action snap_clause: when u[x].failed == 2 do (next.out_w <-> workers[x].ready) and (next.out_int == m[x])

# If ANY cell of m, u, s, or workers lost its frame, induction would immediately fail!
forbid m[alice] != 1 or m[bob] != 1 or u[alice].status != active or u[bob].status != active or u[alice].failed != 2 or u[bob].failed != 2 or not s.has(alice) or s.has(bob) or not workers[alice].ready or not workers[bob].ready
"""
        rc, data = self._check_json(spec)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

    def test_enum_to_enum_symbolic_comparison_and_quantifiers_and_ltl(self) -> None:
        # Enum-to-enum symbolic comparisons (`u[x].status == u[y].status`, `next.cur == u[x].status`),
        # quantifiers (`forall`/`exists`/`count`), and LTL (`always_eventually` + `fair`) with symbolic reads!
        spec_quant = """
mode induction
steps 1
type User = alice | bob
type Doc = doc1 | doc2
enum x = alice | bob
enum y = alice | bob
enum d = doc1 | doc2
map u : User -> {
    status: enum(active, locked) = active
    score: int 0..2 = 1
}
rel perm : User, Doc = true
set User_keys of User

action noop: u[x].status == u[y].status => true

forbid not forall(k in u: u[k].score == u[x].score)
forbid not exists(k in u: u[k].status == u[y].status)
forbid count(k in u: u[k].status == u[x].status) < 2
forbid not forall(k in User_keys: perm[k, d])
"""
        rc, data = self._check_json(spec_quant)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

        # LTL + always_eventually + fair with symbolic read
        spec_ltl = """
mode ltl_complete
steps 6
enum x = alice | bob
init x == alice
set ready of (alice, bob) = {}
action mark(k in ready): when not ready.has(k) insert ready k
action flip_x: x == alice => next.x == bob
action flip_back: x == bob => next.x == alice
weak_fair mark
fair ready.has(x) or not ready.has(x)
always_eventually not ready.has(x) -> ready.has(x)
"""
        rc, data = self._check_json(spec_ltl)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

    def test_cli_subcommands_meta_diff_capability_and_ambiguity(self) -> None:
        # 1. `meta --domain`: guard weakening on `when members.has(x)` MUST be caught!
        spec_meta = _write(
            self.tmp,
            "meta_sym.dsl",
            """
mode bmc
steps 2
enum x = alice | bob
init x == bob
set members of (alice, bob) = {alice}
var granted
init not granted
action grant: when members.has(x) set granted
action enroll_bob: when not members.has(bob) insert members bob # meta:allow-redundant:all
forbid granted and not members.has(x)
""",
        )
        res_meta = _run_xiryu(["meta", "--domain", str(self.schema_path), str(spec_meta)])
        self.assertEqual(res_meta.returncode, 0, f"stdout:\n{res_meta.stdout}\nstderr:\n{res_meta.stderr}")
        self.assertIn("PASS (caught)", res_meta.stdout)

        # 2. `diff --domain`: shows public symbolic display expression, never internal `__mp_`!
        diff_a = _write(
            self.tmp,
            "diff_a.dsl",
            """
mode bmc
steps 2
enum x = alice | bob
init x == alice
map m : alice | bob -> int 0..2 = 1
int out 0..2
init out == 0
action read_val: m[x] == 1 => next.out == m[x]
forbid false
""",
        )
        diff_b = _write(
            self.tmp,
            "diff_b.dsl",
            """
mode bmc
steps 2
enum x = alice | bob
init x == alice
map m : alice | bob -> int 0..2 = 1
int out 0..2
init out == 0
action read_val: false => next.out == m[x]
forbid false
""",
        )
        res_diff = _run_xiryu(["diff", "--domain", str(self.schema_path), str(diff_a), str(diff_b)])
        self.assertEqual(res_diff.returncode, 1, f"stdout:\n{res_diff.stdout}\nstderr:\n{res_diff.stderr}")
        self.assertNotIn("__mp_", res_diff.stdout)
        self.assertIn("m[alice]", res_diff.stdout)
        self.assertIn("1-step DRAT translation validation", res_diff.stdout)

        # `diff --allow` with symbolic read expressions (`m[x] == 1`, `out == m[x]`) approves the removal!
        allow_toml = _write(
            self.tmp,
            "allow_sym.toml",
            """
schema = "xiryu-diff-allow/v1"

[[allow]]
id = "disable-read"
direction = "removed"
action = "read_val"
pre = "m[x] == 1"
post = "out == m[x]"
reason = "Intentional removal of symbolic read action"
""",
        )
        res_diff_allow = _run_xiryu(
            [
                "diff",
                "--domain",
                str(self.schema_path),
                "--allow",
                str(allow_toml),
                str(diff_a),
                str(diff_b),
            ]
        )
        self.assertEqual(
            res_diff_allow.returncode,
            0,
            f"stdout:\n{res_diff_allow.stdout}\nstderr:\n{res_diff_allow.stderr}",
        )
        self.assertIn("ALLOWED", res_diff_allow.stdout)

        # 3. `capability --domain`: `--req` with `must_enable` using symbolic read `u[x].status == active`!
        cap_spec = _write(
            self.tmp,
            "cap_sym.dsl",
            """
mode bmc
steps 3
enum x = alice | bob
init x == alice
map u : alice | bob -> {
    status: enum(active, locked) = active
}
var ran
init not ran
action run_cur: when u[x].status == active set ran
action lock_alice: u[alice].status == active => next.u[alice].status == locked
forbid false
""",
        )
        cap_req = _write(
            self.tmp,
            "cap.req",
            "must_enable can_run_when_active: run_cur when u[x].status == active\n",
        )
        res_cap = _run_xiryu(
            ["capability", "--domain", str(self.schema_path), "--json", "--req", str(cap_req), str(cap_spec)]
        )
        self.assertEqual(res_cap.returncode, 0, f"stdout:\n{res_cap.stdout}\nstderr:\n{res_cap.stderr}")
        cap_doc = json.loads(res_cap.stdout)
        self.assertEqual(cap_doc["status"], "SATISFIED")
        self.assertIn("1-step DRAT translation validation", cap_doc["evidence"])

        # 4. `ambiguity --domain`: spec with symbolic reads + `--observe` / `--input` / `--allow`!
        amb_spec = _write(
            self.tmp,
            "amb_sym.dsl",
            """
mode bmc
steps 2
enum x = alice | bob
init x == alice
map m : alice | bob -> bool = false
var done
var outcome
init not done and not outcome
action choose_a: when not done and not m[x] set done, outcome
action choose_b: when not done and not m[x] set done
forbid false
""",
        )
        res_amb = _run_xiryu(
            [
                "ambiguity",
                "--domain",
                str(self.schema_path),
                "--json",
                "--internal-actions",
                "choose_a,choose_b",
                "--observe",
                "done,outcome",
                "--compare-when",
                "done and not m[x]",
                str(amb_spec),
            ]
        )
        self.assertEqual(res_amb.returncode, 1, f"stdout:\n{res_amb.stdout}\nstderr:\n{res_amb.stderr}")
        amb_doc = json.loads(res_amb.stdout)
        self.assertEqual(amb_doc["status"], "DIVERGENT")
        self.assertIn("1-step DRAT translation validation", amb_doc["evidence"])

    def test_fail_closed_rejection_matrix(self) -> None:
        # 1. `features.maps = false` rejects symbolic indexing on a legacy pool!
        no_maps_spec = _write(
            self.tmp,
            "no_maps_pool.dsl",
            """
mode bmc
steps 1
int idx 0..1
pool nodes 2 {
    ready: bool = false
}
forbid nodes[idx].ready
""",
        )
        res_nm = _run_xiryu(["check", "--domain", "cluster", str(no_maps_spec)])
        self.assertEqual(res_nm.returncode, 2, res_nm.stdout + res_nm.stderr)
        self.assertIn("features.maps = true", (res_nm.stdout + res_nm.stderr).lower())

        # 2. Full rejection matrix with `features.maps = true`
        prelude = """
mode bmc
steps 1
type User = alice | bob
enum x = alice | bob
enum wrong_enum = alice | carol
enum wrong_order = bob | alice
enum subset_enum = alice
enum super_enum = alice | bob | carol
int idx 0..1
int oob_hi 0..2
int oob_lo -1..1
var b
flags f
struct cfg {
    k: int 0..1 = 0
}
map mb : User -> bool = false
map me : User -> enum(active, locked) = active
map mi : 0..1 -> int 0..3 = 0
map ms : -1..1 -> int 0..3 = 0
map mp : User -> int 0..3 = 0
rel r : User, doc1 | doc2 = false
set s of (alice, bob) = {alice}
map u : User -> {
    status: enum(active, locked) = active
    failed: int 0..3 = 0
    active: bool = true
}
pool workers {alice, bob} {
    ready: bool = false
    load: int 0..2 = 0
}
"""
        rejection_cases = [
            # Symbolic writes via next.* / next(...)
            ("symbolic write", "action a: true => next.mb[x]\nforbid mb[alice]\n"),
            ("symbolic write", "action a: true => next(mb[x])\nforbid mb[alice]\n"),
            ("symbolic write", "action a: true => next.me[x] == locked\nforbid me[alice] == locked\n"),
            ("symbolic write", "action a: true => next.mi[idx] == 1\nforbid mi[0] == 1\n"),
            ("symbolic write", "action a: true => next.r[x, doc1]\nforbid r[alice, doc1]\n"),
            ("symbolic write", "action a: true => next.u[x].status == locked\nforbid u[alice].status == locked\n"),
            ("symbolic write", "action a: true => next.u[x].failed == 1\nforbid u[alice].failed == 1\n"),
            ("symbolic write", "action a: true => next.workers[x].ready\nforbid workers[alice].ready\n"),
            ("symbolic write", "action a: true => next.s[x]\nforbid s[alice]\n"),
            ("symbolic write", "action a: true => next.s.has(x)\nforbid s.has(alice)\n"),
            # Symbolic writes via clause commands
            ("symbolic write", "action a: set mb[x]\nforbid mb[alice]\n"),
            ("symbolic write", "action a: clear mb[x]\nforbid mb[alice]\n"),
            ("symbolic write", "action a: set u[x].active\nforbid u[alice].active\n"),
            ("symbolic write", "action a: clear workers[x].ready\nforbid workers[alice].ready\n"),
            ("symbolic write", "action a: inc mi[idx]\nforbid mi[0] > 0\n"),
            ("symbolic write", "action a: dec mi[idx]\nforbid mi[0] > 0\n"),
            ("symbolic write", "action a: reset mi[idx]\nforbid mi[0] > 0\n"),
            ("symbolic write", "action a: inc u[x].failed\nforbid u[alice].failed > 0\n"),
            ("symbolic write", "action a: dec u[x].failed\nforbid u[alice].failed > 0\n"),
            ("symbolic write", "action a: inc workers[x].load\nforbid workers[alice].load > 0\n"),
            ("symbolic index", "action a: insert s x\nforbid s.has(alice)\n"),
            ("symbolic index", "action a: remove s x\nforbid s.has(alice)\n"),
            ("symbolic index", "action a: true => unchanged(mb[x])\nforbid mb[alice]\n"),
            ("symbolic index", "action a: true => unchanged(u[x])\nforbid u[alice].active\n"),
            ("symbolic index", "action a: true => unchanged(u[x].status)\nforbid u[alice].active\n"),
            ("symbolic index", "action a: true => unchanged(workers[x])\nforbid workers[alice].ready\n"),
            ("symbolic index", "action a: true => unchanged(workers[x].ready)\nforbid workers[alice].ready\n"),
            ("symbolic write", "action a: havoc mb[x]\nforbid mb[alice]\n"),
            ("symbolic write", "action a: havoc u[x].status\nforbid u[alice].active\n"),
            ("symbolic write", "action a: havoc workers[x].ready\nforbid workers[alice].ready\n"),
            # next.x / next(x) as index
            ("next.", "action a: true => mb[next.x]\nforbid mb[alice]\n"),
            ("next.", "action a: true => mb[next(x)]\nforbid mb[alice]\n"),
            ("next.", "action a: true => s.has(next.x)\nforbid s.has(alice)\n"),
            ("next.", "action a: true => workers[next.x].ready\nforbid workers[alice].ready\n"),
            # Arithmetic / nested / dotted / parenthesized index
            ("arithmetic", "forbid mi[idx + 1] == 0\n"),
            ("arithmetic", "forbid mi[idx - 1] == 0\n"),
            ("arithmetic", "forbid mi[1 + idx] == 0\n"),
            ("arithmetic", "forbid ms[-idx] == 0\n"),
            ("arithmetic", "forbid s.has(x + 1)\n"),
            ("nested map", "forbid mi[mi[idx]] == 0\n"),
            ("dotted", "forbid mi[cfg.k] == 0\n"),
            ("expected", "forbid mi[(idx)] == 0\n"),
            # Mismatched enum domain
            ("do not match key domain", "forbid mb[wrong_enum]\n"),
            ("do not match key domain", "forbid mb[wrong_order]\n"),
            ("do not match key domain", "forbid mb[subset_enum]\n"),
            ("do not match key domain", "forbid mb[super_enum]\n"),
            # Out-of-range int domain
            ("out of range", "forbid mi[oob_hi] == 0\n"),
            ("out of range", "forbid mi[oob_lo] == 0\n"),
            # Wrong axis kind / bool index / unknown var
            ("integer variable", "forbid mb[idx]\n"),
            ("enum variable", "forbid mi[x] == 0\n"),
            ("boolean variable", "forbid mb[b]\n"),
            ("boolean variable", "forbid mb[f]\n"),
            ("boolean variable", "forbid mi[b] == 0\n"),
            ("boolean variable", "forbid s.has(b)\n"),
            ("boolean variable", "forbid workers[b].ready\n"),
            ("out of domain", "forbid mb[unknown_var]\n"),
            ("unknown key", "forbid s.has(unknown_var)\n"),
            # Out-of-bounds literal on symbolic int lookup
            ("outside", "forbid mi[idx] == 99\n"),
            # Ambiguous index: label name collides with declared variable
            ("ambiguous", "enum alice = alice | bob\nforbid mb[alice]\n"),
            ("ambiguous", "var alice\nforbid mb[alice]\n"),
        ]
        for expected_substr, tail in rejection_cases:
            sp = _write(self.tmp, "reject.dsl", prelude + tail)
            res = _run_xiryu(["check", "--domain", str(self.schema_path), str(sp)])
            self.assertEqual(
                res.returncode,
                2,
                f"expected exit 2 ({expected_substr!r}) for:\n{tail}\ngot rc={res.returncode}\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}",
            )
            combined = (res.stdout + res.stderr).lower()
            self.assertIn(
                expected_substr.lower(),
                combined,
                f"expected {expected_substr!r} in error for:\n{tail}\ngot:\n{combined}",
            )

        # Standalone integer expression in `structure --conserve "mi[idx]"` fails closed
        sp_ok = _write(self.tmp, "ok_conserve.dsl", prelude + "forbid mi[idx] > 3\n")
        res_cons = _run_xiryu(
            ["structure", "--domain", str(self.schema_path), "--conserve", "mi[idx]", str(sp_ok)]
        )
        self.assertEqual(res_cons.returncode, 2, res_cons.stdout + res_cons.stderr)
        self.assertIn("standalone integer", (res_cons.stdout + res_cons.stderr).lower())

    def test_cartesian_product_dos_cap_enforced_before_expansion(self) -> None:
        # 17 * 17 * 17 = 4913 > 4096 across `m[x] + n[y] + p[z] == 0` (total cells = 51 <= 256!)
        dos_int = _write(
            self.tmp,
            "dos_sym_int.dsl",
            """
mode bmc
steps 1
int x 0..16
int y 0..16
int z 0..16
map m : 0..16 -> int 0..1 = 0
map n : 0..16 -> int 0..1 = 0
map p : 0..16 -> int 0..1 = 0
forbid m[x] + n[y] + p[z] == 0
""",
        )
        res = _run_xiryu(["check", "--domain", str(self.schema_path), str(dos_int)])
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("4096", (res.stdout + res.stderr))

        # 65 * 65 = 4225 > 4096 across `e1[x] == e2[y]` (total cells = 130 <= 256!)
        dos_enum = _write(
            self.tmp,
            "dos_sym_enum.dsl",
            """
mode bmc
steps 1
int x 0..64
int y 0..64
map e1 : 0..64 -> enum(a, b) = a
map e2 : 0..64 -> enum(a, b) = a
forbid e1[x] == e2[y]
""",
        )
        res_e = _run_xiryu(["check", "--domain", str(self.schema_path), str(dos_enum)])
        self.assertEqual(res_e.returncode, 2, res_e.stdout + res_e.stderr)
        self.assertIn("4096", (res_e.stdout + res_e.stderr))

    def test_independent_pre_expansion_oracle_and_fault_injection(self) -> None:
        """Proposal §7.2: cross-check symbolic reads against an independent pre-expansion Python
        dict/set/record oracle (exact state space + verdicts + min step) and verify fault injection."""
        users = ("alice", "bob", "carol")
        init_state = {
            "cur": "alice",
            "u": {k: {"status": "active", "failed": 0} for k in users},
            "members": {"alice"},
            "seen_fail": 0,
            "seen_mem": False,
        }

        def make_stepper(drop_last_key: bool = False, break_frame_on_read: bool = False):
            def step(st):
                out = []
                # rotate cur: alice -> bob -> carol -> alice
                nxt_user = {"alice": "bob", "bob": "carol", "carol": "alice"}[st["cur"]]
                n_rot = copy.deepcopy(st)
                n_rot["cur"] = nxt_user
                out.append(n_rot)

                # fail_cur: if u[cur].status == active and u[cur].failed < 2, increment alice or bob or carol
                for k in users:
                    if st["cur"] == k and st["u"][k]["status"] == "active" and st["u"][k]["failed"] < 2:
                        if drop_last_key and k == "carol":
                            continue
                        n = copy.deepcopy(st)
                        n["u"][k]["failed"] += 1
                        out.append(n)

                # lock_cur: if u[cur].failed == 2 and u[cur].status == active, lock that user
                for k in users:
                    if st["cur"] == k and st["u"][k]["failed"] == 2 and st["u"][k]["status"] == "active":
                        if drop_last_key and k == "carol":
                            continue
                        n = copy.deepcopy(st)
                        n["u"][k]["status"] = "locked"
                        out.append(n)

                # snapshot: pure symbolic read `next.seen_fail == u[cur].failed` and `next.seen_mem <-> members.has(cur)`
                if break_frame_on_read:
                    for bogus in (0, 1, 2):
                        n = copy.deepcopy(st)
                        n["seen_fail"] = st["u"][st["cur"]]["failed"]
                        n["seen_mem"] = st["cur"] in st["members"]
                        n["u"]["alice"]["failed"] = bogus
                        out.append(n)
                else:
                    n = copy.deepcopy(st)
                    n["seen_fail"] = st["u"][st["cur"]]["failed"]
                    n["seen_mem"] = st["cur"] in st["members"]
                    out.append(n)

                return out

            return step

        dsl_body = """
mode bmc
steps 5
type User = alice | bob | carol
enum cur = alice | bob | carol
int seen_fail 0..2
var seen_mem
init cur == alice and seen_fail == 0 and not seen_mem

map u : User -> {
    status: enum(active, locked) = active
    failed: int 0..2 = 0
}
set members of (alice, bob, carol) = {alice}

action rot_ab: cur == alice => next.cur == bob
action rot_bc: cur == bob => next.cur == carol
action rot_ca: cur == carol => next.cur == alice
action fail_k(k in u): when cur == k and u[cur].status == active and u[cur].failed < 2 inc u[k].failed
action lock_k(k in u): cur == k and u[cur].failed == 2 and u[cur].status == active => next.u[k].status == locked
action snap: true => (next.seen_fail == u[cur].failed) and (next.seen_mem <-> members.has(cur))
"""

        cases = [
            # Case 0: Carol can be locked in 5 steps (rot_ab, rot_bc, fail, fail, lock)
            (
                "forbid u[cur].status == locked and cur == carol",
                lambda s: s["u"][s["cur"]]["status"] == "locked" and s["cur"] == "carol",
                "VIOLATION",
                5,
            ),
            # Case 1: Carol cannot be locked AND captured in seen_fail==2 within 5 steps (needs 6)
            (
                "forbid u[cur].status == locked and cur == carol and seen_fail == 2",
                lambda s: s["u"][s["cur"]]["status"] == "locked" and s["cur"] == "carol" and s["seen_fail"] == 2,
                "VERIFIED",
                None,
            ),
            # Case 2: Bob is never in `members`, so capturing while cur==bob sets seen_mem=false; alice is in `members`
            (
                "forbid seen_mem and u[cur].failed == 2 and cur == alice",
                lambda s: s["seen_mem"] and s["u"][s["cur"]]["failed"] == 2 and s["cur"] == "alice",
                "VIOLATION",
                3,
            ),
            # Case 3: Pure framing invariant — bob's failure count stays 0 if we stay on alice (check across whole run: alice failed never jumps without fail_k)
            (
                "forbid u[alice].status == locked and u[alice].failed != 2",
                lambda s: s["u"]["alice"]["status"] == "locked" and s["u"]["alice"]["failed"] != 2,
                "VERIFIED",
                None,
            ),
        ]

        exact_step = make_stepper()
        for forbid_line, bad_fn, exp_verdict, exp_step in cases:
            o_verdict, o_step, o_states = PreExpansionSymbolicOracle.explore_safety(
                [init_state], exact_step, bad_fn, max_steps=5
            )
            self.assertEqual((o_verdict, o_step), (exp_verdict, exp_step), forbid_line)
            self.assertGreater(o_states, 10)
            rc, data = self._check_json(dsl_body + "\n" + forbid_line + "\n")
            self.assertEqual(data["status"], o_verdict, forbid_line)
            self.assertEqual(data["assurance"], "declarative+tv+explore")
            if o_verdict == "VIOLATION":
                self.assertEqual(rc, 1)
                self.assertEqual(len(data["witness"]["changes"]), o_step)
            else:
                self.assertEqual(rc, 0)

        # Fault injection 1: dropping last key (`carol`) flips Case 0 from VIOLATION -> VERIFIED!
        faulty_drop = make_stepper(drop_last_key=True)
        fv1, _, _ = PreExpansionSymbolicOracle.explore_safety(
            [init_state], faulty_drop, cases[0][1], max_steps=5
        )
        self.assertEqual(fv1, "VERIFIED")

        # Fault injection 2: breaking frame on symbolic read flips Case 3 from VERIFIED -> VIOLATION!
        faulty_frame = make_stepper(break_frame_on_read=True)
        fv2, _, _ = PreExpansionSymbolicOracle.explore_safety(
            [init_state], faulty_frame, cases[3][1], max_steps=5
        )
        self.assertEqual(fv2, "VIOLATION")


if __name__ == "__main__":
    unittest.main()
