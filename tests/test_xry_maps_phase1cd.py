"""Tests for Issue #119 Phase 1c (multi-arg maps/rels, multi-arg indexed actions,
bound-variable comparisons, whole-map equality) and Phase 1d (indexed-action fairness:
`a(k)`, `some a`, `each a` across `fair`, `weak_fair`, `strong_fair`).

Includes independent small-example oracle verification (design §7.2) comparing the
unexpanded dict-based reference oracle against the Rust product's expanded `Spec`,
plus fault injection confirming the oracle detects expansion errors.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO = TESTS_DIR.parent
for p in (str(TESTS_DIR), str(REPO / "xiryu-forge"), str(TESTS_DIR / "differential")):
    if p not in sys.path:
        sys.path.insert(0, p)

import annotation_reader as ar  # noqa: E402
import bmc_compiler as bc  # noqa: E402
import product_enum  # noqa: E402
import reference as ref  # noqa: E402
from helpers import requires_cadical, requires_kernel, result_line, run_cli, run_xiryu  # noqa: E402


def parse(text: str, **kw) -> bc.Spec:
    return bc.parse_spec(text, **kw)


def bmc(body: str, steps: int = 2) -> str:
    return f"mode bmc\nsteps {steps}\n{body}"


class MultiArgMapAndRelTest(unittest.TestCase):
    def test_multi_arg_map_rel_internal_and_public_names(self):
        spec = parse(bmc(
            "map perm : alice | bob, doc1 | doc2 -> bool = false\n"
            "rel owns : alice | bob, doc1 | doc2 = false\n"
            "map grid : -1..0, 0..1 -> 0..2 = 0\n"
            "map cube : a | b, 0..1, x | y -> bool = false\n"
            "forbid perm[alice, doc1] and owns[bob, doc2] and grid[-0, +1] == 2 and cube[b, 1, y]\n"
        ))
        perm, owns, grid, cube = spec.maps
        self.assertEqual(perm.key_kind, "tuple")
        self.assertEqual(perm.cells, ("@0.0.0", "@0.0.1", "@0.1.0", "@0.1.1"))
        self.assertEqual([spec.public_names[c] for c in perm.cells],
                         ["perm[alice,doc1]", "perm[alice,doc2]", "perm[bob,doc1]", "perm[bob,doc2]"])
        self.assertFalse(owns.is_set)
        self.assertEqual(owns.cells, ("@1.0.0", "@1.0.1", "@1.1.0", "@1.1.1"))
        self.assertEqual(spec.public_names["@1.1.0"], "owns[bob,doc1]")
        self.assertEqual([spec.public_names[c] for c in grid.cells],
                         ["grid[-1,0]", "grid[-1,1]", "grid[0,0]", "grid[0,1]"])
        self.assertEqual(len(cube.cells), 8)
        self.assertEqual(cube.cells[-1], "@3.1.1.1")
        self.assertEqual(spec.public_names["@3.1.1.1"], "cube[b,1,y]")
        # Multi-arg internal names written in a spec are rejected as written.
        with self.assertRaisesRegex(bc.XrySpecError, "'@0.0.1' is an internal name"):
            parse(bmc("rel r : a | b, c | d\nforbid @0.0.1\n"))

    def test_multi_arg_declaration_and_index_errors(self):
        cases = {
            "rel r : a | b, c | d -> bool\nforbid false\n": "`rel` needs the form",
            "rel r : a | b = {a}\nforbid false\n": "default of bool map 'r' must be `true` or `false`",
            "set s : a | b, c | d\nforbid false\n": "`set` takes a single key domain",
            "rel r : a | b, c | d\nforbid r[a]\n": "expects 2 key\\(s\\), got 1",
            "rel r : a | b, c | d\nforbid r[a, c, d]\n": "expects 2 key\\(s\\), got 3",
            "rel r : a | b, c | d\nforbid r[a, ]\n": "Invalid map key",
            "rel r : a | b, c | d\nforbid r[, c]\n": "Invalid map key",
            "rel r : a | b, 0..1\nforbid r[a, 2]\n": "out of range",
            "rel r : a | b, 0..1\nforbid r[0, a]\n": "not a key of map",
            "rel r : a | b, c | d\nforbid forall(k in r: true)\n": "multi-argument map",
            "rel r : a | b, c | d\naction f(k in r): true => true\nforbid false\n": "multi-argument map",
            "rel r : a | b, c | d\naction f: true => unchanged(r) and havoc(r[a, c])\nforbid false\n": "Conflicting `unchanged` and `havoc`",
            # Multi-arg exclusivity / cell cap checked before materializing cells.
            "map big : 0..511, 0..511 -> bool\nforbid false\n": "exceed 250000 cells",
        }
        for body, msg in cases.items():
            with self.subTest(body=body), self.assertRaisesRegex(bc.XrySpecError, msg):
                parse(bmc(body))

    def test_asymmetric_relation_preserves_axis_order(self):
        # Design §4.3: same key domain on both axes (Node, Node) must keep (a,b) distinct from (b,a).
        spec_txt = bmc(
            "rel edge : n0 | n1 | n2, n0 | n1 | n2 = false\n"
            "action add01: not edge[n0, n1] => next.edge[n0, n1]\n"
            "forbid edge[n1, n0]\n",
            steps=2,
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "asym.xry"
            p.write_text(spec_txt, encoding="utf-8")
            r = run_xiryu("check", str(p))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("VERIFIED", result_line(r.stdout))
            p2 = Path(tmp) / "asym_viol.xry"
            p2.write_text(spec_txt.replace("forbid edge[n1, n0]", "forbid edge[n0, n1]"), encoding="utf-8")
            r2 = run_xiryu("check", str(p2))
            self.assertEqual(r2.returncode, 1, r2.stdout + r2.stderr)
            self.assertIn("edge[n0,n1]", r2.stdout)


class MultiArgActionAndBoundCmpTest(unittest.TestCase):
    def test_multi_arg_action_and_bound_var_comparisons(self):
        spec_txt = bmc(
            "map status : alice | bob | carol -> idle | busy\n"
            "init status[alice] == busy and status[bob] == idle and status[carol] == idle\n"
            "action move(u in status, v in status): u != v and status[u] == busy and status[v] == idle => "
            "next.status[u] == idle and next.status[v] == busy\n"
            "invariant count(k in status: status[k] == busy) == 1\n",
            steps=3,
        )
        spec = parse(spec_txt)
        self.assertEqual(len(spec.actions), 9)
        self.assertEqual(spec.public_names["@a0.0.1"], "move(alice,bob)")
        self.assertEqual(spec.action_origins["@a0.0.1"][:2], ("move", ("alice", "bob")))
        self.assertEqual(spec.action_origins["@a0.0.1"][4], ("u", "v"))
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "move.xry"
            p.write_text(spec_txt, encoding="utf-8")
            r = run_xiryu("check", str(p))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("VERIFIED", result_line(r.stdout))

    def test_bound_var_cmp_in_quantifiers_and_mixed_action(self):
        spec_txt = bmc(
            "set held : a | b | c = {}\n"
            "action take(u in held): forall(v in held: v != u -> not held[v]) => next.held[u]\n"
            "action drop(u in held): held[u] => not next.held[u]\n"
            "invariant forall(u in held: forall(v in held: u != v -> not (held[u] and held[v])))\n",
            steps=3,
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "mutex.xry"
            p.write_text(spec_txt, encoding="utf-8")
            r = run_xiryu("check", str(p))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("VERIFIED", result_line(r.stdout))

    def test_bound_var_cmp_errors(self):
        base = "set m : a | b\nset n : a | c\nset k_int : 0..1\nset k_lbl : 0 | 1\n"
        cases = {
            "action f(u in m, v in n): u == v => true\nforbid false\n": "key domains do not match",
            "action f(u in k_int, v in k_lbl): u != v => true\nforbid false\n": "key domains do not match",
            "action f(u in m, v in m): u < v => true\nforbid false\n": "can only be used as a map key",
            "action f(u in m): u == a => true\nforbid false\n": "can only be used as a map key",
            "action f(u in m, v in m): true => next.u == v\nforbid false\n": "can only be used as a map key",
            "action f(u in m, v in m): true => u == next.v\nforbid false\n": "can only be used as a map key",
            "forbid forall(u in m: forall(v in n: u == v))\n": "key domains do not match",
            "forbid forall(u in m: u < u)\n": "can only be used as a map key",
            "action f(u in m, u in m): true => true\nforbid false\n": "Duplicate parameter",
            "map big : 0..32 -> bool\naction mv(u in big, v in big): u != v => true\nforbid false\n": "at most 1024",
        }
        for body, msg in cases.items():
            with self.subTest(body=body), self.assertRaisesRegex(bc.XrySpecError, msg):
                parse(bmc(base + body))


class WholeMapEqualityTest(unittest.TestCase):
    def test_whole_map_equality_and_frames_all_types(self):
        # Bool, set==bool map, enum, int, multi-arg rel; copy frees target & frames source;
        # `next.m != m` frees all cells of m so a change is reachable.
        spec_txt = bmc(
            "map a : x | y -> 0..2 = 0\n"
            "map b : x | y -> 0..2 = 1\n"
            "set s : x | y = {x}\n"
            "map mb : x | y -> bool = false\n"
            "rel r1 : x | y, 0..1 = false\n"
            "rel r2 : x | y, 0..1 = false\n"
            "action copy_int: true => next.b == a\n"
            "action copy_bool: true => next.mb == s\n"
            "action flip_r2: true => next.r2 != r1\n"
            "forbid b == a and mb == s and r2 != r1\n",
            steps=3,
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "eq.xry"
            p.write_text(spec_txt, encoding="utf-8")
            r = run_xiryu("check", str(p))
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("VIOLATION", result_line(r.stdout))

    def test_whole_map_next_neq_frees_cells(self):
        # If `next.m != m` forgot to add m's cells to `next_vars`, auto-frame would freeze m and
        # falsely report VERIFIED!
        spec_txt = bmc(
            "map m : a | b -> bool = false\n"
            "action bump: true => next.m != m\n"
            "forbid m[a]\n",
            steps=1,
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "neq.xry"
            p.write_text(spec_txt, encoding="utf-8")
            r = run_xiryu("check", str(p))
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("VIOLATION", result_line(r.stdout))

    def test_whole_map_equality_errors(self):
        base = (
            "map a : x | y -> bool\n"
            "map b : x | z -> bool\n"
            "map c : x | y -> 0..1\n"
            "map d : x | y -> 0..2\n"
            "map e1 : x | y -> p | q\n"
            "map e2 : x | y -> q | p\n"
            "rel r : x | y, x | y\n"
            "var v\n"
        )
        cases = {
            "forbid a == b\n": "key domains do not match",
            "forbid a == r\n": "key domains do not match",
            "forbid a == c\n": "value domains do not match",
            "forbid c == d\n": "value domains do not match",
            "forbid e1 == e2\n": "value domains do not match",
            "forbid a == v\n": "Cannot compare map 'a' with bool 'v'",
            "forbid a == true\n": "Reserved word 'true'",
            "forbid a < c\n": "Ordered comparison `<` is only supported on `int` variables, not map 'a'",
            "forbid next.a == a\n": "`next.` is only allowed",
        }
        for body, msg in cases.items():
            with self.subTest(body=body), self.assertRaisesRegex(bc.XrySpecError, msg):
                parse(bmc(base + body))


class IndexedFairnessPhase1dTest(unittest.TestCase):
    def _check(self, text: str) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "f.xry"
            p.write_text(text, encoding="utf-8")
            r = run_xiryu("check", str(p))
            return r.returncode, r.stdout + r.stderr

    def test_fair_instance_vs_some_vs_each(self):
        # Two workers a, b; `on(k)` sets m[k] (always enabled, repeatable).
        # Property: eventually m[b].
        base = (
            "mode ltl_complete\n"
            "steps 4\n"
            "map m : a | b -> bool = false\n"
            "action on(k in m): true => next.m[k]\n"
            "eventually m[b]\n"
        )
        # `fair on(a)` allows looping on on(a) forever -> m[b] never true -> VIOLATION (1)
        rc, out = self._check(base + "fair on(a)\n")
        self.assertEqual(rc, 1, out)
        # `fair some on` allows looping on on(a) forever -> VIOLATION (1)
        rc, out = self._check(base + "fair some on\n")
        self.assertEqual(rc, 1, out)
        # `fair on(b)` forces on(b) infinitely often -> m[b] becomes true -> VERIFIED (0)
        rc, out = self._check(base + "fair on(b)\n")
        self.assertEqual(rc, 0, out)
        # `fair each on` forces both on(a) and on(b) -> VERIFIED (0)
        rc, out = self._check(base + "fair each on\n")
        self.assertEqual(rc, 0, out)

    def test_weak_vs_strong_fair_each_and_some(self):
        # `tick` toggles `gate`; `work(k)` is only enabled when `gate` is true (intermittently enabled!).
        # Looping `tick` -> `work(a)` -> `tick` -> ... has `work(b)` infinitely often enabled (whenever
        # gate=true), NOT continuously enabled:
        # - `weak_fair each work`: does NOT rule out starving b -> VIOLATION (1)
        # - `strong_fair each work`: rules out starving b -> VERIFIED (0)
        # - `strong_fair some work`: satisfied by firing `work(a)` -> VIOLATION (1)
        # - `strong_fair work(b)`: rules out starving b -> VERIFIED (0)
        base = (
            "mode ltl\n"
            "steps 8\n"
            "var gate\n"
            "init not gate\n"
            "map done : a | b -> bool = false\n"
            "action tick: true => next.gate != gate\n"
            "action work(k in done): gate => next.done[k] and not next.gate\n"
            "eventually done[b]\n"
        )
        rc_wf, out_wf = self._check(base + "weak_fair each work\n")
        self.assertEqual(rc_wf, 1, out_wf)
        rc_sf_some, out_sf_some = self._check(base + "strong_fair some work\n")
        self.assertEqual(rc_sf_some, 1, out_sf_some)
        rc_sf_each, out_sf_each = self._check(base + "strong_fair each work\n")
        self.assertEqual(rc_sf_each, 0, out_sf_each)
        rc_sf_b, out_sf_b = self._check(base + "strong_fair work(b)\n")
        self.assertEqual(rc_sf_b, 0, out_sf_b)

    def test_fair_each_with_disabled_instance_is_vacuous_required_3_6(self):
        # Design §3.6 required test 1: `move(u, v)` has disabled instances `u == v` (guard `false`).
        # `fair each move` demands every instance fire infinitely often -> VACUOUS (exit 3)!
        # `weak_fair each move` and `strong_fair each move` ignore disabled instances -> NOT vacuous!
        base = (
            "mode ltl\n"
            "steps 3\n"
            "map m : a | b -> bool\n"
            "init m[a] and not m[b]\n"
            "action move(u in m, v in m): u != v and m[u] and not m[v] => not next.m[u] and next.m[v]\n"
            "eventually m[b]\n"
        )
        rc_vac, out_vac = self._check(base + "fair each move\n")
        self.assertEqual(rc_vac, 3, out_vac)
        self.assertIn("VACUOUS", result_line(out_vac))

        rc_wf, out_wf = self._check(base + "weak_fair each move\n")
        self.assertEqual(rc_wf, 0, out_wf)
        self.assertIn("VERIFIED", result_line(out_wf))

        rc_sf, out_sf = self._check(base + "strong_fair each move\n")
        self.assertEqual(rc_sf, 0, out_sf)
        self.assertIn("VERIFIED", result_line(out_sf))

        # Specific multi-arg instance fairness works too (`fair move(a, b)`).
        rc_one, out_one = self._check(base + "fair move(a, b)\n")
        self.assertEqual(rc_one, 0, out_one)

    def test_fair_each_masking_caught_by_meta_required_3_6(self):
        # Design §3.6 required test 2: a normal fair loop exists (NOT vacuous!), while a violating
        # loop repeats only `work(a)`. Adding `fair each work` excludes the violating loop so `check`
        # returns VERIFIED, and `xiryu meta` deletes `fair each work` and reports that removing it
        # breaks VERIFIED (showing the fairness assumption mattered).
        spec_txt = (
            "mode ltl_complete\n"
            "steps 4\n"
            "map served : a | b -> bool = false\n"
            "action work(k in served): true => next.served[k]\n"
            "fair each work\n"
            "eventually served[b]\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "mask.xry"
            p.write_text(spec_txt, encoding="utf-8")
            r = run_xiryu("check", str(p))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("VERIFIED", result_line(r.stdout))

            m = run_xiryu("meta", str(p))
            self.assertEqual(m.returncode, 0, m.stdout + m.stderr)
            self.assertIn("fair each work", m.stdout)
            self.assertIn("PASS (caught)", m.stdout)

    def test_fairness_key_normalization_and_errors(self):
        base_int = (
            "mode ltl\nsteps 2\nmap m : 6..7 -> bool = false\n"
            "action set(k in m): true => next.m[k]\neventually m[7]\n"
        )
        # Integer key normalization: `set(007)` / `set(+7)` resolves to `set(7)`.
        sp = parse(base_int + "fair set(007)\n")
        self.assertEqual(sp.public_names[sp.justices[0].name], "set(7)")

        base_lbl = (
            "mode ltl\nsteps 2\nmap m : 007 | 7 -> bool = false\n"
            "action set(k in m): true => next.m[k]\neventually m[7]\n"
        )
        sp_l = parse(base_lbl + "fair set(007)\n")
        self.assertEqual(sp_l.public_names[sp_l.justices[0].name], "set(007)")

        # Errors
        bad = [
            (base_int + "fair set\n", "must be explicit"),
            (base_int + "weak_fair set\n", "must be explicit"),
            (base_int + "strong_fair set\n", "must be explicit"),
            (base_int + "fair set(8)\n", "out of range"),
            (base_int + "fair set(6, 7)\n", "expects 1 key"),
            (base_int + "fair set()\n", "expects 1 key"),
            (base_int + "fair some bogus\n", "Unknown indexed action"),
            (base_int + "action plain: true => true\nfair some plain\n", "not an indexed action"),
            (base_int + "action plain: true => true\nfair each plain\n", "not an indexed action"),
            (base_int + "action plain: true => true\nfair plain(6)\n", "not an indexed action"),
        ]
        for text, msg in bad:
            with self.subTest(text=text), self.assertRaisesRegex(bc.XrySpecError, msg):
                parse(text)


class CliIntegrationPhase1cdTest(unittest.TestCase):
    def test_annotations_and_conformance_export_contracts_for_rel_and_multi_arg_action(self):
        spec_txt = (
            "mode bmc\n"
            "steps 2\n"
            "set users : alice | bob = {alice}\n"
            "set docs : d1 | d2 = {}\n"
            "#: Ownership relation\n"
            "#: ref: REQ-OWN\n"
            "rel owns : alice | bob, d1 | d2 = false\n"
            "#: Grant access\n"
            "#: x.conformance.role: env\n"
            "action grant(u in users, d in docs): not owns[u, d] => next.owns[u, d]\n"
            "forbid owns[alice, d1] and owns[bob, d2]\n"
        )
        spec = parse(spec_txt)
        ann = ar.read_xry_annotations(spec_txt)
        for cell in spec.maps[2].cells:
            self.assertIn(cell, ann.by_var)
            self.assertEqual(ann.by_var[cell].doc_label, "Ownership relation")
        for inst in spec.action_origins:
            self.assertIn(inst, ann.by_action)
            self.assertEqual(ann.by_action[inst].doc_label, "Grant access")
            self.assertEqual(ann.by_action[inst].ext.get("x.conformance.role"), "env")

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "s.xry"
            path.write_text(spec_txt, encoding="utf-8")
            contracts = json.loads(run_xiryu("conformance", str(path), "--export-contracts", "-").stdout)
        by_name = {a["name"]: a for a in contracts["actions"]}
        self.assertEqual(set(by_name), {"grant(alice,d1)", "grant(alice,d2)", "grant(bob,d1)", "grant(bob,d2)"})
        self.assertEqual(by_name["grant(alice,d2)"]["role"], "env")
        self.assertEqual(by_name["grant(alice,d2)"]["binding"], {"u": "alice", "d": "d2"})
        self.assertEqual(by_name["grant(alice,d2)"]["template"], "grant")
        self.assertEqual(by_name["grant(alice,d2)"]["writes"], ["owns[alice,d2]"])

    def test_trace_check_structure_and_refine_with_multi_arg_maps(self):
        spec_txt = bmc(
            "set users : a | b = {a}\n"
            "set docs : d1 | d2 = {}\n"
            "rel owns : a | b, d1 | d2 = false\n"
            "action grant(u in users, d in docs): not owns[u, d] => next.owns[u, d]\n"
            "forbid owns[a, d1]\n",
            steps=1,
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rel.xry"
            p.write_text(spec_txt, encoding="utf-8")
            # 1. check --json has only public names in state/action fields
            chk = run_xiryu("check", "--json", str(p))
            self.assertEqual(chk.returncode, 1, chk.stdout + chk.stderr)
            doc = json.loads(chk.stdout)
            trace = doc["results"][0]["trace"]
            self.assertEqual(
                set(trace["initial"]),
                {"users[a]", "users[b]", "docs[d1]", "docs[d2]",
                 "owns[a,d1]", "owns[a,d2]", "owns[b,d1]", "owns[b,d2]"},
            )
            for k in trace["initial"]:
                self.assertNotIn("@", k)
            self.assertTrue(trace["changes"][-1]["owns[a,d1]"])
            self.assertNotIn("@", chk.stdout)

            # 1b. trace check --from-cex round-trip
            chk_txt = run_xiryu("check", str(p))
            self.assertEqual(chk_txt.returncode, 1)
            cex_file = Path(tmp) / "cex.txt"
            cex_file.write_text(chk_txt.stdout, encoding="utf-8")
            fc = run_xiryu("trace", "check", str(p), "--from-cex", str(cex_file))
            self.assertEqual(fc.returncode, 1, fc.stdout + fc.stderr)
            self.assertIn("PROPERTY_VIOLATED", fc.stdout)

            # 2. trace check round-trip in JSON with multi-arg public names
            tf = Path(tmp) / "trace.json"
            tf.write_text(json.dumps({
                "steps": [
                    {"state": {"users[a]": True, "users[b]": False, "docs[d1]": False, "docs[d2]": False,
                               "owns[a,d1]": False, "owns[a,d2]": False, "owns[b,d1]": False, "owns[b,d2]": False}},
                    {"action": "grant(a,d1)",
                     "state": {"users[a]": True, "users[b]": False, "docs[d1]": False, "docs[d2]": False,
                               "owns[a,d1]": True, "owns[a,d2]": False, "owns[b,d1]": False, "owns[b,d2]": False}},
                ]
            }), encoding="utf-8")
            tc = run_xiryu("trace", "check", str(p), str(tf))
            self.assertEqual(tc.returncode, 1, tc.stdout + tc.stderr)
            self.assertIn("PROPERTY_VIOLATED", tc.stdout)

            # 3. structure --actions and --symmetry with commas inside brackets/parens
            st = run_xiryu("structure", str(p), "--checks", "commutativity",
                           "--actions", "grant(a,d1),grant(b,d2)",
                           "--symmetry", "owns[b,d1]:owns[b,d2]")
            self.assertEqual(st.returncode, 0, st.stdout + st.stderr)
            self.assertIn("grant(a,d1)", st.stdout)
            self.assertIn("grant(b,d2)", st.stdout)
            self.assertIn("SYMMETRIC: owns[b,d1]:owns[b,d2]", st.stdout)

            # 4. refine with multi-arg cell on LHS and RHS
            req = Path(tmp) / "req.xry"
            req.write_text(
                "mode bmc\nsteps 1\nrel r : a | b, d1 | d2 = false\n"
                "action any: true => havoc(r)\nforbid false\n",
                encoding="utf-8",
            )
            mp = Path(tmp) / "map.txt"
            mp.write_text(
                "r[a, d1] := owns[a, d1]\n"
                "r[a, d2] := owns[a, d2]\n"
                "r[b, d1] := owns[b, d1]\n"
                "r[b, d2] := owns[b, d2]\n",
                encoding="utf-8",
            )
            rf = run_xiryu("refine", str(p), str(req), str(mp))
            self.assertEqual(rf.returncode, 0, rf.stdout + rf.stderr)
            self.assertIn("REFINES", rf.stdout)

    def test_trace_refine_and_attest_with_multi_arg_rel_and_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "acl.py"
            src.write_text("def grant(u, d):\n    return True\n", encoding="utf-8")
            spec_p = root / "acl.xry"
            spec_p.write_text(
                "mode bmc\nsteps 2\n"
                "set users : a | b = {a}\n"
                "set docs : d1 | d2 = {}\n"
                "rel owns : a | b, d1 | d2 = false\n"
                "#: src: acl.py:2\n"
                "action grant(u in users, d in docs): not owns[u, d] => next.owns[u, d]\n"
                "forbid owns[a, d1] and owns[b, d2]\n",
                encoding="utf-8",
            )
            obs_p = root / "obs.toml"
            obs_p.write_text(
                'schema = "xiryu-obs/v1"\n'
                '[map]\n'
                '"users[a]" = "$.ua"\n'
                '"users[b]" = "$.ub"\n'
                '"docs[d1]" = "$.d1"\n'
                '"docs[d2]" = "$.d2"\n'
                '"owns[a,d1]" = "$.o_ad1"\n'
                '"owns[a,d2]" = "$.o_ad2"\n'
                '"owns[b,d1]" = "$.o_bd1"\n'
                '"owns[b,d2]" = "$.o_bd2"\n',
                encoding="utf-8",
            )
            trace_p = root / "tr.json"
            trace_p.write_text(json.dumps({
                "steps": [
                    {"state": {"ua": True, "ub": False, "d1": False, "d2": False,
                               "o_ad1": False, "o_ad2": False, "o_bd1": False, "o_bd2": False}},
                    {"action": "grant(a,d1)",
                     "state": {"ua": True, "ub": False, "d1": False, "d2": False,
                               "o_ad1": True, "o_ad2": False, "o_bd1": False, "o_bd2": False}},
                ]
            }), encoding="utf-8")
            lcov_hit = root / "hit.info"
            lcov_hit.write_text(f"SF:{src}\nDA:2,1\nend_of_record\n", encoding="utf-8")
            lcov_miss = root / "miss.info"
            lcov_miss.write_text(f"SF:{src}\nDA:2,0\nend_of_record\n", encoding="utf-8")

            tr = run_xiryu("trace", "refine", "--json", str(spec_p), str(obs_p), str(trace_p))
            self.assertEqual(tr.returncode, 0, tr.stdout + tr.stderr)
            doc = json.loads(tr.stdout)
            self.assertEqual(doc["status"], "CONFORMS")
            self.assertEqual(doc["traces"][0]["steps"][1]["explanations"], ["grant(a,d1)"])
            self.assertEqual(doc["traces"][0]["steps"][1]["internal"]["explanations"], ["@a0.0.0"])

            att_ok = run_xiryu("trace", "attest", str(spec_p), str(obs_p), str(trace_p),
                               "--lcov", str(lcov_hit), "--src-root", str(root))
            self.assertEqual(att_ok.returncode, 0, att_ok.stdout + att_ok.stderr)
            self.assertIn("ATTESTED", att_ok.stdout)

            att_miss = run_xiryu("trace", "attest", str(spec_p), str(obs_p), str(trace_p),
                                 "--lcov", str(lcov_miss), "--src-root", str(root))
            self.assertEqual(att_miss.returncode, 4, att_miss.stdout + att_miss.stderr)
            self.assertIn("UNATTESTED_SOURCE_EXECUTION", att_miss.stdout)


class IndependentOraclePhase1cdTest(unittest.TestCase):
    """Design §7.2: compare unexpanded dict-based `reference.explore` against the Rust
    product's expanded `Spec` via `product_enum.explore_product` on small Phase 1c/1d specs."""

    ORACLE_SPECS = [
        # Asymmetric 2-arg relation + 2-arg action + bound-var inequality
        (
            "asymmetric_rel_and_multi_arg_action",
            "mode bmc\nsteps 2\n"
            "set nodes : a | b = {}\n"
            "rel edge : a | b, a | b = false\n"
            "action connect(u in nodes, v in nodes): u != v and not edge[u, v] => next.edge[u, v]\n"
            "forbid edge[a, b] and edge[b, a]\n",
        ),
        # Whole-map equality / inequality with next. frames (bool + int + rel)
        (
            "whole_map_eq_and_neq_frames",
            "mode bmc\nsteps 2\n"
            "map m : a | b -> 0..1 = 0\n"
            "map n : a | b -> 0..1 = 1\n"
            "action copy: true => next.n == m\n"
            "action mutate: true => next.m != m\n"
            "forbid m == n\n",
        ),
        # Nested quantifiers + action parameter bound-var comparison + count
        (
            "bound_cmp_in_action_and_quantifiers",
            "mode bmc\nsteps 2\n"
            "set s : a | b | c = {}\n"
            "action take(u in s): forall(v in s: v != u -> not s[v]) => next.s[u]\n"
            "action drop(u in s): s[u] => not next.s[u]\n"
            "invariant forall(u in s: forall(v in s: u != v -> not (s[u] and s[v])))\n",
        ),
        # Phase 1d: fair a(k)
        (
            "fair_single_instance",
            "mode ltl_complete\nsteps 2\n"
            "map m : a | b -> bool = false\n"
            "action on(k in m): true => next.m[k]\n"
            "fair on(b)\n"
            "eventually m[b]\n",
        ),
        # Phase 1d: fair some a
        (
            "fair_some",
            "mode ltl_complete\nsteps 2\n"
            "map m : a | b -> bool = false\n"
            "action on(k in m): true => next.m[k]\n"
            "fair some on\n"
            "eventually m[b]\n",
        ),
        # Phase 1d: fair each a (normal)
        (
            "fair_each",
            "mode ltl_complete\nsteps 2\n"
            "map m : a | b -> bool = false\n"
            "action on(k in m): true => next.m[k]\n"
            "fair each on\n"
            "eventually m[b]\n",
        ),
        # Phase 1d: fair each a with disabled instance -> VACUOUS
        (
            "fair_each_vacuous",
            "mode ltl\nsteps 2\n"
            "map m : a | b -> bool\n"
            "init m[a] and not m[b]\n"
            "action mv(u in m, v in m): u != v and m[u] and not m[v] => not next.m[u] and next.m[v]\n"
            "fair each mv\n"
            "eventually m[b]\n",
        ),
        # Phase 1d: weak_fair some / weak_fair each / weak_fair a(k)
        (
            "weak_fair_each_with_disabled",
            "mode ltl_complete\nsteps 2\n"
            "map m : a | b -> bool\n"
            "init m[a] and not m[b]\n"
            "action mv(u in m, v in m): u != v and m[u] and not m[v] => not next.m[u] and next.m[v]\n"
            "weak_fair each mv\n"
            "eventually m[b]\n",
        ),
        (
            "weak_fair_some",
            "mode ltl_complete\nsteps 2\n"
            "map m : a | b -> bool = false\n"
            "action on(k in m): not m[k] => next.m[k]\n"
            "action idle: true => true\n"
            "weak_fair some on\n"
            "eventually m[a] or m[b]\n",
        ),
        # Phase 1d: strong_fair each vs weak_fair each on intermittent guard
        (
            "strong_fair_each_intermittent",
            "mode ltl_complete\nsteps 3\n"
            "var gate\ninit not gate\n"
            "map done : a | b -> bool = false\n"
            "action tick: true => next.gate != gate\n"
            "action work(k in done): gate => next.done[k] and not next.gate\n"
            "strong_fair each work\n"
            "eventually done[b]\n",
        ),
        (
            "strong_fair_some_intermittent",
            "mode ltl_complete\nsteps 3\n"
            "var gate\ninit not gate\n"
            "map done : a | b -> bool = false\n"
            "action tick: true => next.gate != gate\n"
            "action work(k in done): gate => next.done[k] and not next.gate\n"
            "strong_fair some work\n"
            "eventually done[a] or done[b]\n",
        ),
        (
            "strong_fair_instance",
            "mode ltl_complete\nsteps 3\n"
            "var gate\ninit not gate\n"
            "map done : a | b -> bool = false\n"
            "action tick: true => next.gate != gate\n"
            "action work(k in done): gate => next.done[k] and not next.gate\n"
            "strong_fair work(b)\n"
            "eventually done[b]\n",
        ),
    ]

    def test_oracle_matches_product_expansion(self):
        for label, spec_txt in self.ORACLE_SPECS:
            with self.subTest(spec=label):
                expected = ref.explore(spec_txt)
                actual = product_enum.explore_product(spec_txt, bc)
                diffs = product_enum.compare(expected, actual)
                self.assertEqual(diffs, [], f"{label}: {diffs}")

    def test_oracle_fault_injection_catches_swapped_axes_and_some_vs_each(self):
        # Fault 1: swapped axes in a 2-arg relation (`edge[u, v]` vs `edge[v, u]`).
        good = (
            "mode bmc\nsteps 1\nset n : a | b\nrel e : a | b, a | b = false\n"
            "action add(u in n, v in n): u != v => next.e[u, v]\nforbid e[a, b]\n"
        )
        swapped = good.replace("next.e[u, v]", "next.e[v, u]")
        self.assertTrue(product_enum.compare(ref.explore(good), product_enum.explore_product(swapped, bc)))

        # Fault 2: `fair some` vs `fair each` must diverge in the oracle comparison.
        f_each = (
            "mode ltl_complete\nsteps 2\nmap m : a | b -> bool = false\n"
            "action on(k in m): true => next.m[k]\nfair each on\neventually m[b]\n"
        )
        f_some = f_each.replace("fair each on", "fair some on")
        self.assertTrue(product_enum.compare(ref.explore(f_each), product_enum.explore_product(f_some, bc)))


if __name__ == "__main__":
    unittest.main()
