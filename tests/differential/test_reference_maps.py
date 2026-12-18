"""Self-tests of the map / set extension of the reference oracle (issue #119, Phase 1), and
the comparison of the oracle with the product's expansion (design 7.2 item 1).

  python3 -m unittest discover -s tests/differential -p test_reference_maps.py -v

Expected values below are computed by hand from docs/proposals/finite-data-structures.md
(3.1-3.6), not by running any implementation. The Product* classes skip, with the reason,
while the product Spec has no `public_names` (the product side is written in parallel).
"""
from __future__ import annotations

import collections
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import gen  # noqa: E402
import harness  # noqa: E402
import product_enum  # noqa: E402
import reference as ref  # noqa: E402


def bools2(name, a, b, ka="a", kb="b"):
    return ref.freeze({f"{name}[{ka}]": a, f"{name}[{kb}]": b})


def reject(tc: unittest.TestCase, text: str):
    with tc.assertRaises(ref.SpecError, msg=text):
        ref.verdicts(ref.parse_spec(text))


HDR = "mode bmc\nsteps 1\n"

# ---------------------------------------------------------------- hand-computed specs
NOT_UNCHANGED = HDR + "map m : a | b -> 0..2 = 0\naction bump: true => not unchanged(m[a])\nforbid m[b] == 1\n"
UNION_BRANCHES = HDR + "map m : a | b -> bool = false\naction f: true => next.m[a] or next.m[b]\nforbid m[a] and m[b]\n"
INDEXED_NEG = ("mode bmc\nsteps 2\nmap st : -1..0 -> idle | busy = idle\n"
               "action go(k in st): st[k] == idle => next.st[k] == busy\nforbid st[-1] == busy and st[0] == busy\n")
HAVOC_CELL = HDR + "map m : 0..1 -> bool = false\nvar x\ninit not x\naction h: true => havoc(m[1])\nforbid m[0]\n"
TRANS_NO_FRAME = HDR + "map m : a | b -> bool\ntrans next.m[a]\nforbid not m[b]\n"
NOT_UNCHANGED_MAP = HDR + "map m : a | b -> bool\naction c: true => not unchanged(m)\nforbid m[a]\n"
SERVE = ("mode bmc\nsteps 2\nmap req : a | b -> bool = true\nset done : a | b = {}\n"
         "action serve(k in req): req[k] and not done[k] => next.done[k] and not next.req[k]\n"
         "forbid done[a] and req[a]\n")
LTL_FAIR_B = ("mode ltl\nsteps 2\nmap m : a | b -> bool = false\n"
              "action on(k in m): not m[k] => next.m[k]\naction idle: true => true\n"
              "fair m[b]\neventually m[b]\n")
LTL_FAIR_A = LTL_FAIR_B.replace("fair m[b]", "fair m[a]")
CORPUS = [NOT_UNCHANGED, UNION_BRANCHES, INDEXED_NEG, HAVOC_CELL, TRANS_NO_FRAME, NOT_UNCHANGED_MAP, SERVE,
          LTL_FAIR_B, LTL_FAIR_A,
          HDR + "map m : 6..7 -> bool\ninit m[007] and not m[+6]\naction t: true => next.m[07] != m[7]\nforbid m[06]\n",
          HDR + "map m : 007 | 7 -> bool\ninit m[007] and not m[7]\naction t: true => next.m[7]\nforbid m[007] and m[7]\n",
          HDR + "set s : -1..1 = {-1, +1}\nmap c : -1..1 -> -1..1 = 0\naction inc(k in s): s[k] => next.c[k] == c[k] + 1\n"
                "action off(k in c): c[k] > 0 => not next.s[k]\ninvariant c[-1] <= 1\n"]


class Declarations(unittest.TestCase):
    def test_design_examples_parse(self):
        sp = ref.parse_spec(HDR + "map locked : 0..3 -> bool\n"
                            "map status : alice | bob | carol -> idle | busy | done = idle\n"
                            "map balance : alice | bob -> -5..10 = 0\n"
                            "set members : alice | bob | carol = {alice}\nforbid locked[3]\n")
        self.assertEqual(sp.maps["locked"].keys, (0, 1, 2, 3))
        self.assertEqual(sp.maps["status"].values, ("idle", "busy", "done"))
        self.assertEqual(sp.maps["balance"].values, tuple(range(-5, 11)))
        self.assertTrue(sp.maps["members"].is_set)
        self.assertEqual([p for p, _ in ref.public_names(sp)][:5],
                         ["locked[0]", "locked[1]", "locked[2]", "locked[3]", "status[alice]"])

    def test_key_range_boundaries(self):
        ok = ["9223372036854775807..9223372036854775807", "-9223372036854775808..-9223372036854775808",
              "-512..511", "9223372036854774784..9223372036854775807", "-3..-1", "0..0"]
        bad = ["0..1024", "-512..512", "9223372036854774783..9223372036854775807", "3..1", "0..-1",
               "9223372036854775807..9223372036854775808", "-9223372036854775809..-9223372036854775808",
               "0 .. 1", "+0..1", "0..1.5"]
        for r in ok:
            lo = r.split("..")[0]
            with self.subTest(r=r):
                sp = ref.parse_spec(HDR + f"map m : {r} -> bool\nforbid m[{lo}]\n")
                self.assertEqual(sp.maps["m"].keys[0], int(lo))
        for r in bad:
            with self.subTest(r=r):
                reject(self, HDR + f"map m : {r} -> bool\nforbid true\n")

    def test_label_lists(self):
        labels = " | ".join(f"l{i}" for i in range(1024))
        self.assertEqual(len(ref.parse_spec(HDR + f"set s : {labels}\nforbid s[l1023]\n").maps["s"].keys), 1024)
        reject(self, HDR + f"set s : {labels} | l1024\nforbid true\n")
        reject(self, HDR + "map m : a | b | a -> bool\nforbid true\n")
        reject(self, HDR + "set s : a | true\nforbid true\n")
        reject(self, HDR + "set s : a | b-c\nforbid true\n")
        reject(self, HDR + "map m : a | b -> x | x\nforbid true\n")
        reject(self, HDR + "map m : a | b -> 3..1\nforbid true\n")

    def test_defaults(self):
        ok = ["set s : a | b = {}", "set s : a | b = {b, a}", "map s : a | b -> bool = true",
              "map s : a | b -> p | q = q", "map s : a | b -> -2..2 = -2", "set s : 0..2 = {+2, 01}"]
        bad = ["set s : a | b = {c}", "set s : a | b = {a, a}", "set s : 0..2 = {1, 01}", "set s : a | b = true",
               "map s : a | b -> bool = {a}", "map s : a | b -> bool = 1", "map s : a | b -> p | q = r",
               "map s : a | b -> 0..2 = 3", "map s : a | b -> 0..2 = +1"]
        for d in ok:
            with self.subTest(d=d):
                ref.parse_spec(HDR + d + "\nforbid false\n")
        for d in bad:
            with self.subTest(d=d):
                reject(self, HDR + d + "\nforbid false\n")

    def test_name_clashes(self):
        for extra in ("var m", "enum m = p | q", "int m 0..1", "set m : x", "map m : x -> bool",
                      "action m: true => true", "action m(k in m): true => true"):
            with self.subTest(extra=extra):
                reject(self, HDR + "map m : a | b -> bool\n" + extra + "\nforbid m[a]\n")
        reject(self, HDR + "map not : a -> bool\nforbid true\n")


class Initial(unittest.TestCase):
    def test_no_default_is_nondeterministic(self):
        x = ref.explore(HDR + "map m : a | b -> bool\nforbid false\n")
        self.assertEqual(x.inits, {bools2("m", a, b) for a in (False, True) for b in (False, True)})

    def test_default_conjoined_with_init(self):
        x = ref.explore(HDR + "map m : a | b -> 0..2 = 1\ninit m[a] == 1\nforbid false\n")
        self.assertEqual(x.inits, {ref.freeze({"m[a]": 1, "m[b]": 1})})
        x = ref.explore(HDR + "map m : a | b -> 0..2 = 1\ninit m[a] == 2\nforbid false\n")
        self.assertEqual(x.inits, frozenset())
        self.assertTrue(x.verdicts["vacuous"])

    def test_default_value_is_a_constant(self):  # M13
        x = ref.explore(HDR + "enum e = p | q\nmap st : a -> e | x = e\nforbid false\n")
        self.assertEqual({dict(s)["st[a]"] for s in x.inits}, {"e"})
        reject(self, HDR + "enum e = p | q\nmap st : a -> e | x\nforbid st[a] == e\n")

    def test_set_literal_unlisted_false(self):
        x = ref.explore(HDR + "set s : a | b | c = {b}\nforbid false\n")
        self.assertEqual(x.inits, {ref.freeze({"s[a]": False, "s[b]": True, "s[c]": False})})
        x = ref.explore(HDR + "set s : -1..0 = {}\nforbid false\n")
        self.assertEqual(x.inits, {ref.freeze({"s[-1]": False, "s[0]": False})})


class KeyIdentity(unittest.TestCase):
    def test_int_keys_normalized(self):
        x = ref.explore(HDR + "map m : 6..7 -> bool\ninit m[007] and not m[+6]\nforbid m[06]\n")
        self.assertEqual(x.inits, {ref.freeze({"m[6]": False, "m[7]": True})})
        x = ref.explore(HDR + "map m : -1..0 -> bool\ninit m[-0] and not m[-01]\nforbid false\n")
        self.assertEqual(x.inits, {ref.freeze({"m[-1]": False, "m[0]": True})})

    def test_label_keys_literal(self):
        x = ref.explore(HDR + "map m : 007 | 7 -> bool\ninit m[007] and not m[7]\nforbid false\n")
        self.assertEqual(x.inits, {ref.freeze({"m[007]": True, "m[7]": False})})
        for k in ("07", "+7", "0007"):
            with self.subTest(k=k):
                reject(self, HDR + f"map m : 007 | 7 -> bool\nforbid m[{k}]\n")

    def test_bad_keys(self):
        for line in ("forbid m[8]", "forbid m[5]", "forbid m[a]", "forbid m[]", "forbid m[6,7]", "forbid m [6]",
                     "forbid m[ 6 7 ]", "forbid m[1_000]", "forbid m[0x6]"):
            with self.subTest(line=line):
                reject(self, HDR + "map m : 6..7 -> bool\n" + line + "\n")

    def test_long_integer_keys(self):  # compared by value, without Python's int() digit limit
        ref.parse_spec(HDR + "set m : 0..1\nforbid m[" + "0" * 4301 + "1]\n")
        reject(self, HDR + "set m : 0..1\nforbid m[" + "9" * 5000 + "]\n")
        reject(self, HDR + "set m : 0.." + "9" * 5000 + "\nforbid false\n")

    def test_whitespace_inside_brackets(self):  # M1: `m[ 6 ]` is `m[6]`
        x = ref.explore(HDR + "map m : 6..7 -> bool\ninit m[ 6 ] and not m[ 7]\nforbid false\n")
        y = ref.explore(HDR + "map m : 6..7 -> bool\ninit m[6] and not m[7]\nforbid false\n")
        self.assertEqual(x.inits, y.inits)

    def test_label_equal_to_variable_name_is_ambiguous(self):
        reject(self, HDR + "var lbl\nmap m : lbl | q -> bool\nforbid m[lbl]\n")
        reject(self, HDR + "map n : a -> bool\nmap m : n | q -> bool\nforbid m[n]\n")
        ref.parse_spec(HDR + "var lbl\nmap m : lbl | q -> bool\nforbid m[q]\n")  # M6: unused label is fine


class Expressions(unittest.TestCase):
    def test_value_kinds(self):
        base = HDR + "map st : a | b -> idle | busy\nmap c : a | b -> 0..2\nmap f : a | b -> bool\nenum e = idle | busy\nint n 0..3\nvar x\n"
        for p in ("st[a] == busy", "st[a] != st[b]", "st[a] == e", "e == st[b]", "c[a] + 1 == n", "c[a] < c[b]",
                  "-c[a] <= 0", "f[a] == x", "f[a] != f[b]", "not f[a]", "f[a] <-> x"):
            with self.subTest(p=p):
                ref.parse_spec(base + f"forbid {p}\n")
        for p in ("st", "f", "c + 1 == 2", "st[a] == c[a]", "st[a] < st[b]", "c[a] == 3", "-1 == c[b]",
                  "st[a] == done", "f[a] == st[a]", "st[a]", "c[a]", "x[a]", "unknown[a]", "f[a] == f"):
            with self.subTest(p=p):
                reject(self, base + f"forbid {p}\n")
        reject(self, HDR + "map st : a | b -> idle | busy\nmap other : a | b -> idle | done\nforbid st[a] == other[a]\n")

    def test_map_name_as_value_is_ambiguous(self):
        reject(self, HDR + "map st : a | b -> idle | m\nmap m : a -> bool\nforbid st[a] == m\n")

    def test_next_outside_trans(self):
        reject(self, HDR + "map m : a -> bool\ninit next.m[a]\nforbid m[a]\n")


class Frame(unittest.TestCase):
    def test_not_unchanged_requires_change(self):
        x = ref.explore(NOT_UNCHANGED)
        want = {(ref.freeze({"m[a]": a, "m[b]": b}), "bump", ref.freeze({"m[a]": a2, "m[b]": b}))
                for a in range(3) for b in range(3) for a2 in range(3) if a2 != a}
        self.assertEqual(x.transitions, want)
        self.assertEqual(len(want), 18)
        self.assertFalse(x.verdicts["bmc_prefix"])

    def test_not_unchanged_whole_map(self):
        x = ref.explore(NOT_UNCHANGED_MAP)
        allst = [bools2("m", a, b) for a in (False, True) for b in (False, True)]
        self.assertEqual(x.transitions, {(s, "c", t) for s in allst for t in allst if s != t})

    def test_next_in_any_branch_is_free(self):
        x = ref.explore(UNION_BRANCHES)
        ff = bools2("m", False, False)
        self.assertEqual(x.inits, {ff})
        succ = {t for s, _, t in x.transitions if s == ff}
        self.assertEqual(succ, {bools2("m", True, False), bools2("m", False, True), bools2("m", True, True)})
        self.assertEqual(len(x.transitions), 12)
        self.assertEqual(x.verdicts["first_bad_depth"], 1)

    def test_havoc_cell_frees_only_that_cell(self):
        x = ref.explore(HAVOC_CELL)
        self.assertEqual(len(x.states), 8)
        for s, lbl, t in x.transitions:
            sd, td = dict(s), dict(t)
            self.assertEqual((sd["m[0]"], sd["x"]), (td["m[0]"], td["x"]))
        self.assertEqual(len(x.transitions), 16)
        self.assertFalse(x.verdicts["exact"])

    def test_unchanged_map_in_trans(self):
        x = ref.explore(HAVOC_CELL.replace("forbid m[0]", "trans unchanged(m)\nforbid m[0]"))
        self.assertEqual(x.transitions, {(s, "h", s) for s in x.states})

    def test_trans_has_no_frame(self):
        x = ref.explore(TRANS_NO_FRAME)
        allst = [bools2("m", a, b) for a in (False, True) for b in (False, True)]
        self.assertEqual(x.transitions, {(s, None, t) for s in allst for t in allst if dict(t)["m[a]"]})

    def test_plain_action_frames_every_cell(self):
        x = ref.explore(HDR + "map m : a | b -> bool\nvar y\naction t: true => next.y\nforbid y\n")
        for s, _, t in x.transitions:
            self.assertEqual((dict(s)["m[a]"], dict(s)["m[b]"]), (dict(t)["m[a]"], dict(t)["m[b]"]))
        self.assertEqual(len(x.transitions), 8)

    def test_unchanged_havoc_conflicts(self):
        base = HDR + "map m : a | b -> bool\n"
        for eff in ("unchanged(m) and havoc(m[a])", "unchanged(m[a]) and havoc(m)", "unchanged(m[a]) and havoc(m[a])"):
            with self.subTest(eff=eff):
                reject(self, base + f"action t: true => {eff}\nforbid m[a]\n")
        ref.parse_spec(base + "action t: true => unchanged(m[b]) and havoc(m[a])\nforbid m[a]\n")
        # per instance (M8): the instance k = a conflicts
        reject(self, base + "action t(k in m): true => unchanged(m[k]) and havoc(m[a])\nforbid m[a]\n")
        for eff in ("not havoc(m[a])", "next.m[b] or havoc(m[a])", "havoc(m[a]) -> next.m[b]"):
            with self.subTest(eff=eff):
                reject(self, base + f"action t: true => {eff}\nforbid m[a]\n")
        reject(self, base + "trans havoc(m)\nforbid m[a]\n")


class IndexedActions(unittest.TestCase):
    def test_instances_and_labels(self):
        x = ref.explore(INDEXED_NEG)
        ii, bi, ib, bb = (ref.freeze({"st[-1]": p, "st[0]": q}) for p, q in
                          (("idle", "idle"), ("busy", "idle"), ("idle", "busy"), ("busy", "busy")))
        self.assertEqual(x.transitions, {(ii, "go(-1)", bi), (ii, "go(0)", ib), (bi, "go(0)", bb), (ib, "go(-1)", bb)})
        self.assertEqual(x.inits, {ii})
        self.assertEqual(x.verdicts["first_bad_depth"], 2)
        self.assertEqual(ref.parse_spec(INDEXED_NEG).indexed, {"go": ("go(-1)", "go(0)")})

    def test_same_key_domain_other_map(self):
        x = ref.explore(SERVE, space="reachable")
        init = ref.freeze({"req[a]": True, "req[b]": True, "done[a]": False, "done[b]": False})
        self.assertEqual(x.inits, {init})
        self.assertIn((init, "serve(a)", ref.freeze({"req[a]": False, "req[b]": True, "done[a]": True, "done[b]": False})),
                      x.transitions)
        self.assertEqual(len(x.states), 4)
        self.assertEqual(len(x.transitions), 4)
        self.assertFalse(x.verdicts["exact"])

    def test_binder_rules(self):
        base = HDR + "var x\nenum e = p | q\nmap m : alice | bob -> idle | busy\nmap n : alice | bob -> bool\nmap o : 0..1 -> bool\n"
        for hdr in ("x in m", "m in m", "n in m", "alice in m", "idle in n", "p in m", "not in m", "true in m",
                    "next in m", "other in m", "k in x", "k in nomap"):
            with self.subTest(hdr=hdr):
                reject(self, base + f"action t({hdr}): true => true\naction other: true => true\nforbid x\n")
        reject(self, base + "action t(k in m, k in m): true => true\nforbid x\n")
        reject(self, base + "action t(): true => true\nforbid x\n")
        reject(self, base + "action t(k in m): true => next.o[k]\nforbid x\n")  # different key domain
        reject(self, base + "action t(k in m): k == alice => true\nforbid x\n")  # bare binder
        ref.parse_spec(base + "action t(k in m): n[k] => next.m[k] == busy and not next.n[k]\nforbid x\n")
        ref.parse_spec(base + "action t(bob in o): o[bob] => true\nforbid x\n")  # labels of OTHER maps are fine

    def test_unused_binder_still_expands(self):
        sp = ref.parse_spec(HDR + "map m : a | b | c -> bool\naction t(k in m): true => true\nforbid m[a]\n")
        self.assertEqual([a.name for a in sp.actions], ["t(a)", "t(b)", "t(c)"])


class Fairness(unittest.TestCase):
    def test_indexed_action_in_fairness_requires_explicit_form(self):
        for kw in ("fair", "weak_fair", "strong_fair"):
            with self.subTest(kw=kw):
                reject(self, LTL_FAIR_B.replace("fair m[b]", f"{kw} on"))
        for line in ("fair on(a)", "weak_fair on(a)", "strong_fair on(b)",
                     "fair some on", "weak_fair some on", "strong_fair some on",
                     "fair each on", "weak_fair each on", "strong_fair each on"):
            ref.parse_spec(LTL_FAIR_B.replace("fair m[b]", line))
        ref.parse_spec(LTL_FAIR_B.replace("fair m[b]", "weak_fair idle"))

    def test_state_fairness_over_cells(self):
        x = ref.explore(LTL_FAIR_B)
        self.assertEqual((x.verdicts["exact"], x.verdicts["bounded_eq"], x.verdicts["fair_run"]), (False, False, True))
        y = ref.explore(LTL_FAIR_A)
        self.assertEqual((y.verdicts["exact"], y.verdicts["bounded_eq"]), (True, True))
        self.assertEqual(len(x.justice_edges), 1)
        self.assertTrue(all(dict(s)["m[b]"] for s, _, _ in x.justice_edges[0]))


class PublicForms(unittest.TestCase):
    def test_decode_trace_public_names(self):
        sp = ref.parse_spec(INDEXED_NEG)
        st = ref.decode_trace(sp, [{"st[-1]": "idle", "st[0]": "busy"}])
        self.assertEqual(st, [{"st": ref.FrozenMap([(-1, "idle"), (0, "busy")])}])
        for row in ({"st[-1]": "idle"}, {"st[-1]": "idle", "st[0]": "nope"}, {"st[-1]": "idle", "st[00]": "busy"},
                    {"st": "idle", "st[0]": "busy"}):
            with self.subTest(row=row), self.assertRaises(ValueError):
                ref.decode_trace(sp, [row])

    def test_validate_trace_with_cells(self):
        sp = ref.parse_spec(INDEXED_NEG)
        tr = [{"st[-1]": "idle", "st[0]": "idle"}, {"st[-1]": "busy", "st[0]": "idle"}, {"st[-1]": "busy", "st[0]": "busy"}]
        self.assertTrue(ref.validate_trace(sp, "base_case", tr, None)[0])
        bad = [tr[0], {"st[-1]": "busy", "st[0]": "busy"}]
        self.assertFalse(ref.validate_trace(sp, "base_case", bad, None)[0])

    def test_per_property_verdicts(self):
        x = ref.explore(HDR + "map m : a | b -> bool = false\naction t(k in m): true => next.m[k]\n"
                        "forbid m[a]\ninvariant not m[a] or not m[b]\n")
        self.assertEqual([(p["kind"], p["index"], p["bmc_prefix"]) for p in x.properties],
                         [("forbid", 0, True), ("forbid", 1, False)])
        self.assertEqual(len(x.property_states[0]), 2)


class Generator(unittest.TestCase):
    def test_map_specs_valid_and_probes_rejected(self):
        cats = collections.Counter()
        tags = collections.Counter()
        for text, meta in gen.gen_many(4, 150, maps=True):
            tags.update(meta["tags"])
            files = meta.get("files")
            try:
                if files:
                    with harness.materialize(files) as main:
                        sp = ref.parse_spec(text, base_dir=main.parent, source_name=main.name)
                else:
                    sp = ref.parse_spec(text)
                ref.verdicts(sp)
                cats["accepted-invalid" if "invalid" in meta["tags"] else "ok"] += 1
            except ref.SpecError:
                cats["rejected" if "invalid" in meta["tags"] else "GEN-invalid"] += 1
        self.assertEqual(cats["GEN-invalid"], 0, cats)
        self.assertEqual(cats["accepted-invalid"], 0, cats)
        self.assertGreater(cats["rejected"], 10)
        self.assertGreater(cats["ok"], 80)
        for t in ("maps", "indexed", "keyspell", "havoc", "not-unchanged"):
            self.assertGreater(tags[t], 0, t)

    def test_default_generation_has_no_maps(self):
        for text, meta in gen.gen_many(20261205, 60):
            self.assertNotIn("maps", meta["tags"])
            self.assertFalse(any(l.startswith(("map ", "set ")) for l in text.splitlines()))

    def test_sym_specs_valid_and_probes_rejected(self):
        cats = collections.Counter()
        for text, meta in gen.gen_many(31, 80, includes=False, maps=True, sym=True):
            try:
                sp = ref.parse_spec(text)
                ref.verdicts(sp)
                cats["accepted-invalid" if "invalid" in meta["tags"] else "ok"] += 1
            except ref.SpecError:
                cats["rejected" if "invalid" in meta["tags"] else "GEN-invalid"] += 1
        self.assertEqual(cats["GEN-invalid"], 0, cats)
        self.assertEqual(cats["accepted-invalid"], 0, cats)
        self.assertGreater(cats["rejected"], 5)
        self.assertGreater(cats["ok"], 50)


class ProductEnumeratorSelfCheck(unittest.TestCase):
    """product_enum evaluates the product's expanded Spec generically; on specs WITHOUT maps
    (no renaming needed) it must agree with the reference exactly. This calibrates the
    enumerator itself before it is trusted for map specs."""

    def test_agrees_on_specs_without_maps(self):
        harness.setup_env()
        import bmc_compiler

        bad = []
        for text, meta in gen.gen_many(77, 40, probes=False, includes=False):
            exp = ref.explore(text)
            diffs = product_enum.compare(exp, product_enum.explore_product(text, bmc_compiler))
            if diffs:
                bad.append((meta["index"], diffs[:1]))
        self.assertEqual(bad, [])


def _product():
    harness.setup_env()
    import bmc_compiler

    return bmc_compiler, product_enum.unavailable_reason(bmc_compiler)


class ProductExpansion(unittest.TestCase):
    """Design 7.2 item 1: the product's expansion of each map spec has exactly the initial states,
    labelled transitions, property states and verdicts the reference computes without
    expanding."""

    @classmethod
    def setUpClass(cls):
        cls.bc, why = _product()
        if why:
            raise AssertionError(f"the product must support maps (Issue #119): {why}")

    def _check(self, text):
        try:
            exp = ref.explore(text)
        except ref.SpecError:
            with self.assertRaises(ValueError, msg=f"product accepts a spec the reference rejects:\n{text}"):
                self.bc.parse_spec(text)
            return
        diffs = product_enum.compare(exp, product_enum.explore_product(text, self.bc))
        self.assertEqual(diffs, [], text)

    def test_corpus(self):
        for text in CORPUS:
            with self.subTest(text=text):
                self._check(text)

    def test_generated(self):
        for text, meta in gen.gen_many(9, 80, probes=True, includes=False, maps=True):
            with self.subTest(index=meta["index"]):
                self._check(text)

    def test_generated_symbolic(self):
        for text, meta in gen.gen_many(19, 80, probes=True, includes=False, maps=True, sym=True):
            with self.subTest(index=meta["index"]):
                self._check(text)


class ProductPipeline(unittest.TestCase):
    """Full pipeline (CaDiCaL + kernel) vs the reference on generated map specs; traces are
    translated to public names with Spec.public_names (harness.to_public)."""

    @classmethod
    def setUpClass(cls):
        _, why = _product()
        if why:
            raise AssertionError(f"the product must support maps (Issue #119): {why}")
        cls.runner = harness.setup_env()

    def test_random_maps(self):
        bad = []
        cats = collections.Counter()
        for text, meta in gen.gen_many(20261214, 120, maps=True):
            cat, why, _ = harness.classify(text, self.runner, meta["tags"], meta.get("files"))
            cats[cat] += 1
            if cat.startswith("MISMATCH") or cat.startswith("GEN"):
                bad.append((meta["index"], cat, why, text))
        print(f"\n  maps seed=20261214 count=120 {dict(cats)}", file=sys.stderr)
        self.assertEqual(bad, [], f"{len(bad)} mismatches; first: {bad[:1]}")

    def test_random_maps_symbolic(self):
        bad = []
        cats = collections.Counter()
        for text, meta in gen.gen_many(20261218, 60, maps=True, sym=True):
            cat, why, _ = harness.classify(text, self.runner, meta["tags"], meta.get("files"))
            cats[cat] += 1
            if cat.startswith("MISMATCH") or cat.startswith("GEN"):
                bad.append((meta["index"], cat, why, text))
        print(f"\n  sym-maps seed=20261218 count=60 {dict(cats)}", file=sys.stderr)
        self.assertEqual(bad, [], f"{len(bad)} mismatches; first: {bad[:1]}")


if __name__ == "__main__":
    unittest.main()
