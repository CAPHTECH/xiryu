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


if __name__ == "__main__":
    unittest.main()
