"""Issue #119 Phase 2 tests: DSFL map/set/rel, generalized pools, standalone struct, named types,
per-field framing, Path A vs Path B equivalence (1-step DRAT TV + explicit explore),
independent pre-expansion oracle checks, and display-name preservation across CLI subcommands."""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from collections import deque
from pathlib import Path

from helpers import REPO

XIRYU_BIN = REPO / "xiryu-forge-rs" / "target" / "release" / "xiryu"
FORGE_DIR = REPO / "xiryu-forge"
if str(FORGE_DIR) not in sys.path:
    sys.path.insert(0, str(FORGE_DIR))

import annotation_reader as ar
import declarative_schema as ds


BASE_MAPS_SCHEMA = """
[domain]
name = "maps_phase2_schema"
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
max_maps = 8
max_map_cells = 128
max_structs = 8
max_types = 16

[[examples]]
name = "safe_per_field_frame"
expect = "VERIFIED"
spec = \"\"\"
mode induction
steps 1
type User = alice | bob
type UserRec = struct {
    status: enum(active, locked) = active
    failed: int 0..3 = 0
}
map u : User -> UserRec
action lock(k in u): u[k].status == active => next.u[k].status == locked
forbid u[alice].failed != 0
\"\"\"

[[examples]]
name = "unsafe_lock_breaks_active"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
steps 2
type User = alice | bob
type UserRec = struct {
    status: enum(active, locked) = active
    failed: int 0..3 = 0
}
map u : User -> UserRec
action lock(k in u): u[k].status == active => next.u[k].status == locked
forbid u[alice].status == locked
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


class IndependentPreExpansionOracle:
    """Tiny, completely independent pre-expansion state-machine oracle using native Python
    dicts/sets/records to cross-check Phase 2 DSFL lowering semantics (proposal §7.2)."""

    @staticmethod
    def bfs_safety(init_states, step_fn, bad_fn, max_steps: int) -> tuple[str, int | None]:
        """Return ('VERIFIED', None) or ('VIOLATION', min_step) within max_steps."""
        seen = set()
        q = deque()
        for st in init_states:
            key = IndependentPreExpansionOracle._freeze(st)
            if key not in seen:
                seen.add(key)
                q.append((st, 0))
        while q:
            st, depth = q.popleft()
            if bad_fn(st):
                return ("VIOLATION", depth)
            if depth >= max_steps:
                continue
            for nxt in step_fn(st):
                key = IndependentPreExpansionOracle._freeze(nxt)
                if key not in seen:
                    seen.add(key)
                    q.append((nxt, depth + 1))
        return ("VERIFIED", None)

    @staticmethod
    def _freeze(obj):
        if isinstance(obj, dict):
            return tuple((k, IndependentPreExpansionOracle._freeze(v)) for k, v in sorted(obj.items()))
        if isinstance(obj, set):
            return frozenset(obj)
        if isinstance(obj, list):
            return tuple(IndependentPreExpansionOracle._freeze(x) for x in obj)
        return obj


class DeclarativePhase2MapsStructsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.schema_path = _write(self.tmp, "maps_schema.toml", BASE_MAPS_SCHEMA)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _check_json(self, spec_text: str, schema_path: Path | None = None) -> tuple[int, dict]:
        sp = _write(self.tmp, "spec.dsl", spec_text)
        res = _run_xiryu(["check", "--domain", str(schema_path or self.schema_path), "--json", str(sp)])
        self.assertIn(res.returncode, (0, 1), f"unexpected exit {res.returncode}\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}")
        payload = json.loads(res.stdout)
        return res.returncode, payload["results"][0]

    def test_domain_check_gate_passes_with_maps_enabled(self) -> None:
        res = _run_xiryu(["domain", "check", str(self.schema_path)])
        self.assertEqual(res.returncode, 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}")
        self.assertIn("PASS", res.stdout)

    def test_per_field_frame_record_map_and_standalone_struct(self) -> None:
        # Updating `u[k].status` MUST keep `u[k].failed` and all other keys fixed;
        # updating `cfg.tls` MUST keep `cfg.level` fixed (proved inductively with 1-step DRAT TV + explore!).
        spec = """
mode induction
steps 1
type User = alice | bob
type Status = enum(active, locked)
type UserRec = struct {
    status: Status = active
    failed: int 0..3 = 0
}
struct cfg {
    tls: bool = true
    level: enum(low, high) = low
}
map u : User -> UserRec

action lock(k in u): u[k].status == active => next.u[k].status == locked
action disable_tls: when cfg.tls clear cfg.tls

forbid u[alice].failed != 0 or u[bob].failed != 0 or cfg.level != low
"""
        rc, data = self._check_json(spec)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

    def test_per_field_frame_detects_actual_mutation_and_prints_display_names(self) -> None:
        spec = """
mode bmc
steps 4
type User = alice | bob
type UserRec = struct {
    status: enum(active, locked) = active
    failed: int 0..3 = 0
}
struct cfg {
    tls: bool = true
    level: enum(low, high) = low
}
map u : User -> UserRec

action fail_login(k in u): when u[k].status == active and u[k].failed < 2 inc u[k].failed
action lock_user(k in u): u[k].failed == 2 and u[k].status == active => next.u[k].status == locked
action downgrade: when cfg.tls clear cfg.tls

forbid u[alice].status == locked and not cfg.tls
"""
        sp = _write(self.tmp, "viol.dsl", spec)
        res_txt = _run_xiryu(["check", "--domain", str(self.schema_path), str(sp)])
        self.assertEqual(res_txt.returncode, 1, res_txt.stdout + res_txt.stderr)
        self.assertIn("[xiryu] Result: VIOLATION", res_txt.stdout)
        self.assertIn("[xiryu] Assurance: declarative+tv+explore", res_txt.stdout)
        self.assertIn("u[alice].status", res_txt.stdout)
        self.assertIn("u[alice].failed", res_txt.stdout)
        self.assertIn("cfg.level", res_txt.stdout)
        self.assertNotIn("mp_0_", res_txt.stdout)
        self.assertNotIn("st_0_", res_txt.stdout)

        rc, data = self._check_json(spec)
        self.assertEqual(rc, 1)
        self.assertEqual(data["status"], "VIOLATION")
        self.assertEqual(data["assurance"], "declarative+tv+explore")
        # Step 0 must contain public display names, never raw internal `mp_`/`st_` names
        step0 = data["witness"]["initial"]
        self.assertEqual(step0["u[alice].status"], "active")
        self.assertEqual(step0["u[alice].failed"], 0)
        self.assertEqual(step0["cfg.level"], "low")
        self.assertIn("cfg.tls", step0["true"])
        for k in step0:
            self.assertFalse(k.startswith("mp_"), f"raw internal name leaked: {k}")
            self.assertFalse(k.startswith("st_"), f"raw internal name leaked: {k}")

    def test_set_insert_remove_has_empty_full_and_per_key_frame(self) -> None:
        spec_safe = """
mode induction
steps 1
set members of (alice, bob, carol) = {alice}

action add_bob: when not members.has(bob) insert members bob
action drop_carol: when members.has(carol) remove members carol

# alice is never removed, so members is never empty and alice remains present
forbid members.empty or not members.has(alice)
"""
        rc, data = self._check_json(spec_safe)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

        # Simultaneous insert + remove on DISTINCT keys works and reaches full set if allowed
        spec_swap = """
mode bmc
steps 2
set members of (alice, bob) = {alice}

action swap_to_bob: when members.has(alice) remove members alice insert members bob
action add_both: when members.has(bob) insert members alice

forbid members.full
"""
        rc, data = self._check_json(spec_swap)
        self.assertEqual(rc, 1)
        self.assertEqual(data["status"], "VIOLATION")
        self.assertEqual(data["assurance"], "declarative+tv+explore")
        last = data["witness"]["changes"][-1]["set"]
        self.assertIn("members[alice]", last["true"])
        self.assertIn("members[bob]", last["true"])

    def test_multi_arg_map_rel_signed_int_keys_and_structural_type_matching(self) -> None:
        spec = """
mode induction
steps 1
type User = alice | bob
type Account = alice | bob
type Doc = doc1 | doc2
type Slot = -1..1

rel perm : User, Doc = false
map mirror : Account, Doc -> bool = false
map holder : Slot -> enum(none, alice, bob) = none

# Auxiliary 1-key sets to bind u and d (testing structural match across User/Account!)
set User_map of User
set Doc_map of Doc

action grant(u in User_map, d in Doc_map): when not perm[u, d] set perm[u, d], mirror[u, d]
action assign_neg: holder[-1] == none => next.holder[-1] == alice

forbid perm != mirror or holder[0] != none or holder[1] != none
"""
        rc, data = self._check_json(spec)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

    def test_generalized_label_and_signed_int_pools(self) -> None:
        spec = """
mode ltl_complete
steps 8
type Node = primary | backup
pool nodes Node {
    active: bool = false
    load: int -1..2 = 0
}
pool slots -1..0 {
    ready: bool = false
}

action activate(n in nodes): when not n.active set n.active
action ready_slot(s in slots): when not s.ready set s.ready
action idle: true => true

weak_fair activate
weak_fair ready_slot

eventually forall(n in nodes: n.active) and slots[-1].ready and slots[0].ready
"""
        rc, data = self._check_json(spec)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

    def test_contextual_struct_coexists_with_workflow_records(self) -> None:
        wf_schema = """
[domain]
name = "wf_with_struct"
extends = "workflow"
default_mode = "bmc"
allowed_modes = ["bmc", "induction"]
default_steps = 4

[features]
maps = true
users = true
roles = true
"""
        wf_path = _write(self.tmp, "wf_struct.toml", wf_schema)
        spec = """
mode bmc
horizon 3
states draft, approved
initial draft
roles author, reviewer
user alice: author
user bob: reviewer
records submitter, approver
struct policy {
    strict: bool = true
    tier: enum(std, vip) = std
}

transition approve: draft -> approved by reviewer when policy.strict record approver
forbid state == approved and not policy.strict
"""
        rc, data = self._check_json(spec, schema_path=wf_path)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

    def test_independent_pre_expansion_oracle_and_fault_injection(self) -> None:
        """Proposal §7.2: verify small Phase 2 DSFL examples against an independent native-Python
        pre-expansion dict/set/record oracle, plus verify fault injection catches a broken frame."""
        users = ("alice", "bob")
        init_state = {
            "u": {k: {"status": "active", "failed": 0} for k in users},
            "flagged": set(),
            "cfg": {"strict": True, "tier": "low"},
        }

        def make_stepper(drop_failed_frame: bool = False):
            def step(st):
                out = []
                for k in users:
                    if st["u"][k]["status"] == "active" and st["u"][k]["failed"] < 2:
                        nxt = copy.deepcopy(st)
                        nxt["u"][k]["failed"] += 1
                        out.append(nxt)
                for k in users:
                    if st["u"][k]["failed"] == 2 and st["u"][k]["status"] == "active":
                        if drop_failed_frame:
                            for bogus_failed in (0, 1, 2):
                                nxt = copy.deepcopy(st)
                                nxt["u"][k]["status"] = "locked"
                                nxt["u"][k]["failed"] = bogus_failed
                                nxt["flagged"].add(k)
                                out.append(nxt)
                        else:
                            nxt = copy.deepcopy(st)
                            nxt["u"][k]["status"] = "locked"
                            nxt["flagged"].add(k)
                            out.append(nxt)
                if st["cfg"]["strict"]:
                    nxt = copy.deepcopy(st)
                    nxt["cfg"]["strict"] = False
                    out.append(nxt)
                return out
            return step

        dsl_body = """
mode bmc
steps 4
type User = alice | bob
type UserRec = struct {
    status: enum(active, locked) = active
    failed: int 0..2 = 0
}
map u : User -> UserRec
set flagged of (alice, bob)
struct cfg {
    strict: bool = true
    tier: enum(low, high) = low
}
action fail(k in u): when u[k].status == active and u[k].failed < 2 inc u[k].failed
action lock(k in u): when u[k].failed == 2 and u[k].status == active insert flagged k do next.u[k].status == locked
action relax: when cfg.strict clear cfg.strict
"""
        cases = [
            (
                "forbid u[alice].status == locked and u[alice].failed != 2",
                lambda s: s["u"]["alice"]["status"] == "locked" and s["u"]["alice"]["failed"] != 2,
                "VERIFIED",
                None,
            ),
            (
                "forbid cfg.tier != low",
                lambda s: s["cfg"]["tier"] != "low",
                "VERIFIED",
                None,
            ),
            (
                "forbid u[alice].status == locked and flagged.has(alice)",
                lambda s: s["u"]["alice"]["status"] == "locked" and ("alice" in s["flagged"]),
                "VIOLATION",
                3,
            ),
            (
                "forbid u[alice].status == locked and u[bob].failed == 1 and not cfg.strict",
                lambda s: s["u"]["alice"]["status"] == "locked" and s["u"]["bob"]["failed"] == 1 and not s["cfg"]["strict"],
                "VERIFIED",  # needs 5 steps (2 fail + 1 lock + 1 fail + 1 relax), bound is 4!
                None,
            ),
        ]

        exact_step = make_stepper(drop_failed_frame=False)
        for forbid_line, bad_fn, expected_verdict, expected_step in cases:
            oracle_verdict, oracle_step = IndependentPreExpansionOracle.bfs_safety(
                [init_state], exact_step, bad_fn, max_steps=4
            )
            self.assertEqual((oracle_verdict, oracle_step), (expected_verdict, expected_step))
            rc, data = self._check_json(dsl_body + "\n" + forbid_line + "\n")
            self.assertEqual(data["status"], oracle_verdict, forbid_line)
            self.assertEqual(data["assurance"], "declarative+tv+explore")
            if oracle_verdict == "VIOLATION":
                self.assertEqual(rc, 1)
                self.assertEqual(len(data["witness"]["changes"]), oracle_step)
            else:
                self.assertEqual(rc, 0)

        # Fault injection check: dropping per-field frame on `failed` flips case 0 to VIOLATION!
        buggy_step = make_stepper(drop_failed_frame=True)
        faulty_verdict, _ = IndependentPreExpansionOracle.bfs_safety(
            [init_state], buggy_step, cases[0][1], max_steps=4
        )
        self.assertEqual(faulty_verdict, "VIOLATION")

    def test_meta_structure_refine_diff_trace_and_annotations_with_display_names(self) -> None:
        # 1. `meta --domain` cleanly skips multi-line struct/map/pool blocks and catches guard mutations
        spec_meta = _write(
            self.tmp,
            "meta_spec.dsl",
            """
mode bmc
steps 2
type User = alice | bob
struct cfg {
    tls: bool = true
    level: enum(low, high) = low
}
map u : User -> {
    status: enum(active, locked) = active
    failed: int 0..2 = 0
}
action disable_tls: when cfg.tls and u[alice].status == active and u[bob].status == active clear cfg.tls # meta:allow-redundant:all
action lock(k in u): when cfg.tls do next.u[k].status == locked
forbid u[alice].failed != 0
forbid u[alice].status == locked and not cfg.tls
""",
        )
        res_meta = _run_xiryu(["meta", "--domain", str(self.schema_path), str(spec_meta)])
        self.assertEqual(res_meta.returncode, 0, f"stdout:\n{res_meta.stdout}\nstderr:\n{res_meta.stderr}")
        self.assertIn("PASS (caught)", res_meta.stdout)

        # 2. `structure --domain` with `--symmetry` on record-valued map, generalized pool, and struct fields
        spec_sym = _write(
            self.tmp,
            "sym_spec.dsl",
            """
mode induction
steps 1
type User = alice | bob
map u : User -> {
    status: enum(active, locked) = active
    failed: int 0..1 = 0
}
pool workers {alice, bob} {
    ready: bool = false
}
struct cfg {
    a: bool = false
    b: bool = false
}
action lock(k in u): when u[k].status == active do next.u[k].status == locked
action wake(w in workers): when not w.ready set w.ready
action flip_a: when not cfg.a set cfg.a
action flip_b: when not cfg.b set cfg.b
forbid u[alice].failed > 1
""",
        )
        res_struct = _run_xiryu(
            [
                "structure",
                "--domain",
                str(self.schema_path),
                "--checks",
                "determinism",
                "--symmetry",
                "u[alice]:u[bob],workers[alice]:workers[bob],cfg.a:cfg.b",
                str(spec_sym),
            ]
        )
        self.assertEqual(res_struct.returncode, 0, f"stdout:\n{res_struct.stdout}\nstderr:\n{res_struct.stderr}")
        self.assertIn("SYMMETRIC", res_struct.stdout)

        # 3. `refine --domain` referencing display names in map.txt
        design = _write(
            self.tmp,
            "design.dsl",
            """
mode bmc
steps 2
struct cfg {
    tls: bool = true
    level: enum(low, high) = low
}
set members of (alice, bob) = {alice}
action add_bob: when cfg.tls and not members.has(bob) insert members bob
forbid not cfg.tls
""",
        )
        req = _write(
            self.tmp,
            "req.dsl",
            """
mode bmc
steps 2
var both
init not both
action reach_both: when not both set both
forbid false
""",
        )
        ref_map = _write(self.tmp, "map.txt", "both := members.has(alice) and members.has(bob)\n")
        res_ref = _run_xiryu(["refine", "--domain", str(self.schema_path), str(design), str(req), str(ref_map)])
        self.assertEqual(res_ref.returncode, 0, f"stdout:\n{res_ref.stdout}\nstderr:\n{res_ref.stderr}")
        self.assertIn("REFINES", res_ref.stdout)

        # 4. `diff --domain` shows public display names in distinguishing witness
        spec_a = _write(
            self.tmp,
            "diff_a.dsl",
            """
mode bmc
steps 2
struct cfg {
    tls: bool = true
}
map holder : -1..0 -> enum(none, alice) = none
action take: holder[-1] == none => next.holder[-1] == alice
forbid false
""",
        )
        spec_b = _write(
            self.tmp,
            "diff_b.dsl",
            """
mode bmc
steps 2
struct cfg {
    tls: bool = true
}
map holder : -1..0 -> enum(none, alice) = none
action take: false => next.holder[-1] == alice
forbid false
""",
        )
        res_diff = _run_xiryu(["diff", "--domain", str(self.schema_path), str(spec_a), str(spec_b)])
        self.assertEqual(res_diff.returncode, 1, f"stdout:\n{res_diff.stdout}\nstderr:\n{res_diff.stderr}")
        self.assertIn("holder[-1]", res_diff.stdout)
        self.assertNotIn("mp_0_", res_diff.stdout)

        # 5. `trace refine --domain` with obs.toml referencing display names
        trace_spec = _write(
            self.tmp,
            "trace_spec.dsl",
            """
mode bmc
steps 3
struct cfg {
    tls: bool = true
}
set members of (alice, bob) = {alice}
action add_bob: when cfg.tls and not members.has(bob) insert members bob
forbid not cfg.tls
""",
        )
        obs = _write(
            self.tmp,
            "obs.toml",
            """
schema = "xiryu-obs/v1"

[map]
"cfg.tls" = "$.tls"
"members[alice]" = "$.alice"
"members[bob]" = "$.bob"
""",
        )
        trace_json = _write(
            self.tmp,
            "trace.json",
            json.dumps(
                {
                    "steps": [
                        {"state": {"tls": True, "alice": True, "bob": False}},
                        {"state": {"tls": True, "alice": True, "bob": True}},
                    ]
                }
            ),
        )
        res_tr = _run_xiryu(
            ["trace", "refine", "--domain", str(self.schema_path), str(trace_spec), str(obs), str(trace_json)]
        )
        self.assertEqual(res_tr.returncode, 0, f"stdout:\n{res_tr.stdout}\nstderr:\n{res_tr.stderr}")
        self.assertIn("CONFORMS", res_tr.stdout)

        # 6. `#:` annotations on map / set / rel / struct / generalized pool (Rust + Python)
        ann_spec_text = """
mode induction
steps 1
#: TLS configuration record
struct cfg {
    tls: bool = true
}
#: Active member set
set members of (alice, bob) = {alice}
#: User status map
map u : alice | bob -> {
    active: bool = true
}
#: User-doc relation
rel perm : alice | bob, doc1 | doc2 = false
forbid not cfg.tls and members.empty and not u[alice].active and perm[alice, doc1]
"""
        ann_spec = _write(self.tmp, "ann.dsl", ann_spec_text)
        res_tc = _run_xiryu(["check", "--domain", str(self.schema_path), str(ann_spec)])
        self.assertEqual(res_tc.returncode, 0, f"stdout:\n{res_tc.stdout}\nstderr:\n{res_tc.stderr}")
        self.assertIn("[xiryu] Result: VERIFIED", res_tc.stdout)
        schema_obj = ds.load_declarative_schema(self.schema_path)
        py_ann = ar.read_dsl_annotations(ann_spec_text, schema_obj, base_dir=self.tmp, source_name="ann.dsl")
        for cname in ("cfg", "members", "u", "perm"):
            self.assertIn(cname, py_ann.by_var)
            self.assertEqual(py_ann.by_var[cname].target_kind, "container")

    def test_negative_and_fail_closed_errors(self) -> None:
        # 1. `features.maps = false` (cluster template) rejects Phase 2 constructs
        for bad_spec in [
            "mode induction\nsteps 1\nmap m : 0..1 -> bool = false\nforbid m[0]\n",
            "mode induction\nsteps 1\nset s of (a, b)\nforbid s.has(a)\n",
            "mode induction\nsteps 1\nrel r : a | b, c | d = false\nforbid r[a, c]\n",
            "mode induction\nsteps 1\nstruct cfg { ok: bool = true }\nforbid cfg.ok\n",
            "mode induction\nsteps 1\ntype T = a | b\nvar x\nforbid x\n",
            "mode induction\nsteps 1\npool p {a, b} { ok: bool = true }\nforbid p[a].ok\n",
        ]:
            sp = _write(self.tmp, "bad_disabled.dsl", bad_spec)
            res = _run_xiryu(["check", "--domain", "cluster", str(sp)])
            self.assertEqual(res.returncode, 2, f"expected exit 2 for:\n{bad_spec}\ngot:\n{res.stdout}\n{res.stderr}")

        # 2. Semantic/type/domain/limit errors with `features.maps = true`
        error_cases = [
            # out-of-domain key
            ("out of domain", "mode induction\nsteps 1\nmap m : 0..1 -> bool = false\nforbid m[2]\n"),
            # arity mismatch
            ("expects 2 key", "mode induction\nsteps 1\nrel r : a | b, c | d = false\nforbid r[a]\n"),
            # unknown struct field
            ("unknown field", "mode induction\nsteps 1\nstruct cfg { ok: bool = true }\nforbid cfg.nope\n"),
            # incompatible map comparison
            ("different key domains", "mode induction\nsteps 1\nmap a : 0..1 -> bool = false\nmap b : 0..2 -> bool = false\nforbid a == b\n"),
            # incompatible bound var comparison
            ("incompatible key domains", "mode induction\nsteps 1\nmap a : 0..1 -> bool = false\nmap b : 0..2 -> bool = false\nforbid forall(x in a: forall(y in b: x == y))\n"),
            # bare havoc on struct / map
            ("cannot target container/pool/map/struct", "mode induction\nsteps 1\nstruct cfg { ok: bool = true }\naction a: havoc cfg\nforbid cfg.ok\n"),
            ("cannot target container/pool/map/struct", "mode induction\nsteps 1\nmap m : 0..1 -> bool = false\naction a: havoc m\nforbid m[0]\n"),
            # conflicting insert + remove on same set key
            ("multiple times", "mode induction\nsteps 1\nset s of (a, b)\naction bad: insert s a remove s a\nforbid s.has(a)\n"),
            # max_map_cells exceeded (schema limit is 128; 20 * 10 = 200 > 128)
            ("max_map_cells", "mode induction\nsteps 1\nrel big : 0..19, 0..9 = false\nforbid big[0, 0]\n"),
        ]
        for expected_substr, bad_spec in error_cases:
            sp = _write(self.tmp, "bad_phase2.dsl", bad_spec)
            res = _run_xiryu(["check", "--domain", str(self.schema_path), str(sp)])
            self.assertEqual(res.returncode, 2, f"expected exit 2 for {expected_substr}: {res.stdout}\n{res.stderr}")
            combined = (res.stdout + res.stderr).lower()
            self.assertIn(expected_substr.lower(), combined, f"missing {expected_substr!r} in:\n{combined}")

    def test_count_i64_extreme_bounds_no_wraparound(self) -> None:
        # Regression for #64.1 (P0 soundness): count(...) > i64::MAX must not wrap k + 1 to i64::MIN.
        spec_gt_max = """
mode bmc
steps 1
map m : a | b -> bool = false
forbid count(k in m: m[k]) > 9223372036854775807
"""
        rc, data = self._check_json(spec_gt_max)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

        # Negated guard with reachable `bad` MUST report VIOLATION (not false VERIFIED!).
        spec_bad_reachable = """
mode bmc
steps 1
var bad
init not bad
map m : a | b -> bool = false
action trigger: when not bad set bad
forbid bad and not (count(k in m: m[k]) > 9223372036854775807)
"""
        rc, data = self._check_json(spec_bad_reachable)
        self.assertEqual(rc, 1)
        self.assertEqual(data["status"], "VIOLATION")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

        # Extreme i64::MIN / flipped comparisons as well.
        spec_extremes = """
mode bmc
steps 1
map m : a | b -> bool = false
forbid count(k in m: m[k]) < -9223372036854775808
forbid not (count(k in m: m[k]) >= -9223372036854775808)
forbid 9223372036854775807 < count(k in m: m[k])
forbid -9223372036854775808 > count(k in m: m[k])
"""
        rc, data = self._check_json(spec_extremes)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")

    def test_param_cartesian_and_nested_quantifier_dos_limits(self) -> None:
        # Regression for #64.2 (P1 DoS/Overflow): huge Cartesian product / nested quantifiers fail immediately.
        big_schema = """
[domain]
name = "maps_big_limit_schema"
extends = "cluster"
default_mode = "bmc"
allowed_modes = ["bmc", "induction"]
default_steps = 1

[features]
maps = true
pools = true
stutter = false

[limits]
max_steps = 4
max_maps = 8
max_map_cells = 256
max_transitions = 128
"""
        big_schema_path = _write(self.tmp, "big_maps_schema.toml", big_schema)

        dos_action = """
mode bmc
steps 1
map m : 0..255 -> bool = false
action boom(a in m, b in m, c in m): true => true
forbid m[0]
"""
        sp_act = _write(self.tmp, "dos_action.dsl", dos_action)
        res_act = _run_xiryu(["check", "--domain", str(big_schema_path), str(sp_act)])
        self.assertEqual(res_act.returncode, 2, res_act.stdout + res_act.stderr)
        self.assertIn("max_transitions", (res_act.stdout + res_act.stderr).lower())

        wf_big_schema = """
[domain]
name = "wf_big_limit_schema"
extends = "workflow"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 1

[features]
maps = true
users = false
roles = false

[limits]
max_steps = 4
max_maps = 8
max_map_cells = 256
max_transitions = 128
"""
        wf_big_path = _write(self.tmp, "wf_big_schema.toml", wf_big_schema)
        dos_tr = """
mode bmc
horizon 1
states s0, s1
initial s0
map m : 0..255 -> bool = false
transition boom(a in m, b in m, c in m): s0 -> s1
forbid state == s1
"""
        sp_tr = _write(self.tmp, "dos_tr.dsl", dos_tr)
        res_tr = _run_xiryu(["check", "--domain", str(wf_big_path), str(sp_tr)])
        self.assertEqual(res_tr.returncode, 2, res_tr.stdout + res_tr.stderr)
        self.assertIn("max_transitions", (res_tr.stdout + res_tr.stderr).lower())

        dos_quant = """
mode bmc
steps 1
map m : 0..255 -> bool = false
forbid forall(a in m: forall(b in m: forall(c in m: m[a] or m[b] or m[c])))
"""
        sp_quant = _write(self.tmp, "dos_quant.dsl", dos_quant)
        res_quant = _run_xiryu(["check", "--domain", str(big_schema_path), str(sp_quant)])
        self.assertEqual(res_quant.returncode, 2, res_quant.stdout + res_quant.stderr)
        self.assertIn("key combinations", (res_quant.stdout + res_quant.stderr).lower())

        # Deep nesting (> 16) over a 1-key map must also fail immediately with LIMIT ERROR.
        nested = "m[0]"
        for i in range(17):
            nested = f"forall(v{i} in m: {nested})"
        dos_depth = f"mode bmc\nsteps 1\nmap m : 0..0 -> bool = false\nforbid {nested}\n"
        sp_depth = _write(self.tmp, "dos_depth.dsl", dos_depth)
        res_depth = _run_xiryu(["check", "--domain", str(big_schema_path), str(sp_depth)])
        self.assertEqual(res_depth.returncode, 2, res_depth.stdout + res_depth.stderr)
        self.assertIn("16 deep", (res_depth.stdout + res_depth.stderr).lower())

    def test_multiline_map_key_domain_and_record_body_scanners(self) -> None:
        # Regression for #64.3 (P1): multi-line `{ ... } -> { ... }` map must not close on first `}`
        # in decl_meta.rs, annotations.rs, or annotation_reader.py (including comment braces).
        spec_text = """
mode bmc
steps 1
#: user map
map u : {
    alice, bob # } comment brace must be ignored
} -> {
    forbid : bool = false
    ok : bool = true
}
action flip(k in u): when not u[k].ok set u[k].forbid
#: real forbid
forbid u[alice].forbid
"""
        sp = _write(self.tmp, "multiline_map.dsl", spec_text)
        res_chk = _run_xiryu(["check", "--domain", str(self.schema_path), "--json", str(sp)])
        self.assertEqual(res_chk.returncode, 0, res_chk.stdout + res_chk.stderr)
        payload = json.loads(res_chk.stdout)["results"][0]
        self.assertEqual(payload["status"], "VERIFIED")

        # `xiryu meta --check-properties --traceability` must see only the real `forbid` (F1),
        # NOT `forbid : bool = false`!
        res_meta = _run_xiryu(
            ["meta", "--domain", str(self.schema_path), "--check-properties", "--traceability", str(sp)]
        )
        self.assertEqual(res_meta.returncode, 0, res_meta.stdout + res_meta.stderr)
        self.assertNotIn("forbid : bool = false", res_meta.stdout)
        self.assertNotIn("F2", res_meta.stdout)
        self.assertIn("F1 (forbid: forbid u[alice].forbid)", res_meta.stdout)

        # Also verify Rust `annotations.rs` attaches `"real forbid"` to F1 (index 0) on violation in `--json`!
        viol_ann_text = """
mode bmc
steps 1
#: user map
map u : {
    alice, bob # } comment brace must be ignored
} -> {
    forbid : bool = false
    ok : bool = true
}
action flip(k in u): when u[k].ok set u[k].forbid
#: real forbid
forbid u[alice].forbid
"""
        sp_va = _write(self.tmp, "multiline_map_viol.dsl", viol_ann_text)
        res_va = _run_xiryu(["check", "--domain", str(self.schema_path), "--json", str(sp_va)])
        self.assertEqual(res_va.returncode, 1, res_va.stdout + res_va.stderr)
        va_payload = json.loads(res_va.stdout)["results"][0]
        self.assertEqual(va_payload["status"], "VIOLATION")

        # Python annotation reader must map the real forbid to index 0 and `u` to container.
        schema_obj = ds.load_declarative_schema(self.schema_path)
        py_ann = ar.read_dsl_annotations(spec_text, schema_obj, base_dir=self.tmp, source_name="multiline_map.dsl")
        self.assertIn("u", py_ann.by_var)
        self.assertEqual(py_ann.by_var["u"].doc_label, "user map")
        self.assertIn(("forbid", 0), py_ann.by_property)
        self.assertNotIn(("forbid", 1), py_ann.by_property)
        self.assertEqual(py_ann.by_property[("forbid", 0)].doc_label, "real forbid")

        # `#:` inside the record body after `} -> {` MUST be rejected in both Rust (`annotations.rs`
        # via `xiryu judgment`) and Python (`annotation_reader.py`).
        bad_ann_text = """
mode bmc
steps 1
map u : {
    alice, bob
} -> {
    #: illegal inside record body
    forbid : bool = false
    ok : bool = true
}
forbid u[alice].forbid
"""
        sp_bad = _write(self.tmp, "bad_multiline_ann.dsl", bad_ann_text)
        j_store = self.tmp / "judgments.json"
        res_dec = _run_xiryu(
            [
                "judgment",
                "--store",
                str(j_store),
                "--decide",
                "j1",
                "--create",
                "--outcome",
                "forbidden",
                "--expr",
                "u[alice].forbid",
                "--decided-by",
                "alice",
                "--rationale",
                "regression test",
            ]
        )
        self.assertEqual(res_dec.returncode, 0, res_dec.stdout + res_dec.stderr)
        res_good_j = _run_xiryu(
            ["judgment", "--domain", str(self.schema_path), "--store", str(j_store), str(sp)]
        )
        self.assertEqual(res_good_j.returncode, 0, res_good_j.stdout + res_good_j.stderr)
        res_bad = _run_xiryu(
            ["judgment", "--domain", str(self.schema_path), "--store", str(j_store), str(sp_bad)]
        )
        self.assertEqual(res_bad.returncode, 2, res_bad.stdout + res_bad.stderr)
        self.assertIn("not allowed inside", (res_bad.stdout + res_bad.stderr).lower())
        with self.assertRaises(ar.AnnotationError):
            ar.read_dsl_annotations(bad_ann_text, schema_obj, base_dir=self.tmp, source_name="bad_multiline_ann.dsl")

    def test_next_paren_whole_map_equality(self) -> None:
        # Regression for #64.5 (P2): `next(m1) == m2` and `next(m1) != m2` must parse like `next.m1 == m2`.
        spec_eq = """
mode induction
steps 1
map m1 : a | b -> bool = false
map m2 : a | b -> bool = false
action sync: true => next(m1) == m2
forbid m1 != m2
"""
        rc, data = self._check_json(spec_eq)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

        spec_neq = """
mode bmc
steps 1
map m1 : a | b -> bool = false
map m2 : a | b -> bool = false
action diverge: true => next(m1) != m2
forbid m1 != m2
"""
        rc, data = self._check_json(spec_neq)
        self.assertEqual(rc, 1)
        self.assertEqual(data["status"], "VIOLATION")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

    def test_i64_min_keys_and_constants(self) -> None:
        # Regression for #64.6 (P2): `-9223372036854775808` (i64::MIN) keys and int constants.
        spec_viol = """
mode bmc
steps 1
map m : -9223372036854775808..-9223372036854775807 -> bool = false
int x -9223372036854775808..-9223372036854775807
init x == -9223372036854775808
action flip: when not m[-9223372036854775808] and x == -9223372036854775808 set m[-9223372036854775808]
forbid m[-9223372036854775808]
"""
        rc, data = self._check_json(spec_viol)
        self.assertEqual(rc, 1)
        self.assertEqual(data["status"], "VIOLATION")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

        spec_safe = """
mode bmc
steps 1
map m : -9223372036854775808..-9223372036854775807 -> bool = false
action flip: when not m[-9223372036854775808] set m[-9223372036854775808]
forbid m[-9223372036854775807]
"""
        rc, data = self._check_json(spec_safe)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

    def test_type_decl_rejects_cycles_unknown_reserved_and_collisions(self) -> None:
        # Regression for #64.7 (P2): type decl validation.
        bad_cases = [
            ("cannot reference itself", "mode bmc\nsteps 1\ntype A = A\nvar x\nforbid x\n"),
            ("unknown type", "mode bmc\nsteps 1\ntype A = Missing\nvar x\nforbid x\n"),
            ("reserved", "mode bmc\nsteps 1\ntype bool = a | b\nvar x\nforbid x\n"),
            ("reserved", "mode bmc\nsteps 1\ntype map = a | b\nvar x\nforbid x\n"),
            ("collides", "mode bmc\nsteps 1\ntype foo = a | b\nvar foo\nforbid foo\n"),
        ]
        for expected_substr, spec in bad_cases:
            sp = _write(self.tmp, "bad_type.dsl", spec)
            res = _run_xiryu(["check", "--domain", str(self.schema_path), str(sp)])
            self.assertEqual(res.returncode, 2, f"expected exit 2 for:\n{spec}\ngot:\n{res.stdout}\n{res.stderr}")
            self.assertIn(expected_substr, (res.stdout + res.stderr).lower())

        # Positive check: wrapped single-key domain `{only}` and valid alias `type B = A`.
        good_spec = """
mode induction
steps 1
type Only = {only}
type Alias = Only
map m : Alias -> bool = false
forbid m[only]
"""
        rc, data = self._check_json(good_spec)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")

    def test_param_transition_at_user_fairness_and_no_internal_name_leaks(self) -> None:
        # Regression for #64.8 (P2): `weak_fair go(a)@bob`, no `go__k0` / `__st_0__f0` / `__mp_0__k0` / `mp_0_k0` leaks.
        wf_schema = """
[domain]
name = "wf_fair_maps"
extends = "workflow"
default_mode = "ltl_complete"
allowed_modes = ["bmc", "ltl", "ltl_complete"]
default_steps = 4

[features]
maps = true
users = true
roles = true
stutter = true
"""
        wf_path = _write(self.tmp, "wf_fair_maps.toml", wf_schema)
        spec_fair_ok = """
mode ltl_complete
horizon 4
states s0, s1
initial s0
roles r1
user bob: r1
map m : a | b -> bool = false
transition go(k in m) : s0 -> s1 by r1 set m[k]
weak_fair go(a)@bob
eventually state == s1
"""
        rc, data = self._check_json(spec_fair_ok, schema_path=wf_path)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "VERIFIED")
        self.assertEqual(data["assurance"], "declarative+tv+explore")

        # `weak_fair go@bob` must suggest `go(a)@bob` and NEVER leak `go__k0@bob`.
        spec_fair_err = """
mode ltl_complete
horizon 4
states s0, s1
initial s0
roles r1
user bob: r1
map m : a | b -> bool = false
transition go(k in m) : s0 -> s1 by r1 set m[k]
weak_fair go@bob
eventually state == s1
"""
        sp_fe = _write(self.tmp, "fair_err.dsl", spec_fair_err)
        res_fe = _run_xiryu(["check", "--domain", str(wf_path), str(sp_fe)])
        self.assertEqual(res_fe.returncode, 2, res_fe.stdout + res_fe.stderr)
        combined_fe = res_fe.stdout + res_fe.stderr
        self.assertIn("go(a)@bob", combined_fe)
        self.assertNotIn("go__k0", combined_fe)

        # DSFL error messages must print public display names, never `__st_0__f0`, `__mp_0__k0`, `mp_0_k0`.
        leak_cases = [
            (
                "cfg.tls",
                "__st_",
                "mode bmc\nsteps 1\nstruct cfg {\n    tls: bool = true\n}\naction flip: true => next.cfg.tls == false\nforbid cfg.tls\n",
            ),
            (
                "s[k]",
                "mp_0_",
                "mode bmc\nsteps 1\nset s of (k, m)\naction bad: insert s k do next.s[k]\nforbid s.has(k)\n",
            ),
            (
                "s[k]",
                "__mp_",
                "mode bmc\nsteps 1\nset s of (k, m)\naction bad: insert s k havoc s[k]\nforbid s.has(k)\n",
            ),
            (
                "cfg.tls",
                "__st_",
                "mode bmc\nsteps 1\nstruct cfg {\n    tls: bool = true\n}\nforbid 1 + cfg.tls == 2\n",
            ),
        ]
        for expected_pub, forbidden_priv, bad_spec in leak_cases:
            sp_l = _write(self.tmp, "leak_case.dsl", bad_spec)
            res_l = _run_xiryu(["check", "--domain", str(self.schema_path), str(sp_l)])
            self.assertEqual(res_l.returncode, 2, f"expected exit 2 for:\n{bad_spec}\ngot:\n{res_l.stdout}\n{res_l.stderr}")
            combined_l = res_l.stdout + res_l.stderr
            self.assertIn(expected_pub, combined_l)
            self.assertNotIn(forbidden_priv, combined_l)


if __name__ == "__main__":
    unittest.main()
