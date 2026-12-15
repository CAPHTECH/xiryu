"""Finite maps and sets in `.xry` (Issue #119, Phase 1; docs/proposals/finite-data-structures.md).

A `map` / `set` is expanded into one ordinary variable per key (a *cell*, internal name
`@<decl>.<key>`), and an indexed action `a(k in m)` into one action per key (`@a<action>.<key>`).
Outputs show public names (`m[alice]`, `a(alice)`). These tests pin the parser rules (keys,
limits, names, frames, defaults), the size estimate, and the end-to-end verdicts and traces.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import requires_cadical, requires_kernel, result_line, run_cli, run_xiryu

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "xiryu-forge"))
import bmc_compiler as bc  # noqa: E402

I64_MAX = 2**63 - 1
I64_MIN = -(2**63)


def parse(text: str) -> bc.Spec:
    return bc.parse_spec(text)


def bmc(body: str, steps: int = 2) -> str:
    return f"mode bmc\nsteps {steps}\n{body}"


class DeclarationTest(unittest.TestCase):
    def test_cells_public_names_and_numbering(self):
        spec = parse(bmc(
            "var a\n"
            "map st : alice | bob -> idle | busy = idle\n"
            "int n 0..2\n"
            "set s : -1..1 = {0}\n"
            "map bal : 007 | 7 -> -2..2\n"
            "forbid a\n"
        ))
        names = [d.name for d in spec.decls]
        # Declaration numbers count every var/enum/int/map/set line, from 0.
        self.assertEqual(names, ["a", "@1.0", "@1.1", "n", "@3.0", "@3.1", "@3.2", "@4.0", "@4.1"])
        self.assertEqual(
            spec.public_names,
            {"@1.0": "st[alice]", "@1.1": "st[bob]", "@3.0": "s[-1]", "@3.1": "s[0]", "@3.2": "s[1]",
             "@4.0": "bal[007]", "@4.1": "bal[7]"},
        )
        kinds = {d.name: (d.kind, d.values) for d in spec.decls}
        self.assertEqual(kinds["@1.0"], ("enum", ("idle", "busy")))
        self.assertEqual(kinds["@3.0"], ("bool", ()))
        self.assertEqual(kinds["@4.1"], ("int", (-2, -1, 0, 1, 2)))
        self.assertEqual([m.name for m in spec.maps], ["st", "s", "bal"])
        self.assertTrue(spec.maps[1].is_set)

    def test_int_keys_are_normalized_label_keys_are_literal(self):
        spec = parse(bmc("map m : -1..8 -> bool\nmap l : 007 | 7 -> bool\nforbid m[007] and m[+7] and m[-0] and l[007]\n"))
        lits = {lit.atom[0] for lit in bc._walk_ast(spec.forbids[0]) if isinstance(lit, bc.LitNode)}
        # m[007] and m[+7] are both key 7 (index 8 of -1..8); m[-0] is key 0; l[007] is the label `007`.
        self.assertEqual(lits, {"@0.8", "@0.1", "@1.0"})
        spec2 = parse(bmc("map l : 007 | 7 -> bool\nforbid l[7] and not l[007]\n"))
        lits2 = sorted(lit.atom[0] for lit in bc._walk_ast(spec2.forbids[0]) if isinstance(lit, bc.LitNode))
        self.assertEqual(lits2, ["@0.0", "@0.1"])

    def test_key_range_boundaries(self):
        ok = [
            f"{I64_MAX}..{I64_MAX}",
            f"{I64_MIN}..{I64_MIN}",
            "-512..511",
            f"{I64_MAX - 1023}..{I64_MAX}",
            "-3..-1",
        ]
        for rng in ok:
            with self.subTest(rng=rng):
                spec = parse(bmc(f"map m : {rng} -> bool\nforbid false\n"))
                lo, hi = (int(x) for x in rng.split(".."))
                self.assertEqual(len(spec.maps[0].keys), hi - lo + 1)
        bad = {
            "-512..512": "1025 values",
            "3..1": "empty",
            f"{I64_MAX}..{I64_MAX + 1}": "64-bit",
            f"{I64_MIN - 1}..{I64_MIN}": "64-bit",
        }
        for rng, msg in bad.items():
            with self.subTest(rng=rng), self.assertRaisesRegex(bc.XrySpecError, msg):
                parse(bmc(f"map m : {rng} -> bool\nforbid false\n"))

    def test_declaration_errors(self):
        cases = {
            "map m : a | a -> bool\n": "duplicate key",
            "map m : a | b\n": "needs the form",
            "map m : a | b -> x | x\n": "duplicate value",
            "var m\nmap m : a -> bool\n": "already declared",
            "map m : a -> bool\nvar m\n": "already declared as a map",
            "map m : a -> bool\nset m : a\n": "already declared as a map",
            "map m : a | true -> bool\n": "reserved word",
            "map m : a -> bool = maybe\n": "must be `true` or `false`",
            "map m : a -> 0..3 = 4\n": "not a value of map",
            "map m : a -> x | y = z\n": "not a value of map",
            "set s : a | b = {c}\n": "not a key of map",
            "set s : a | b = {a, a}\n": "duplicate element",
            "set s : a | b = a\n": "literal",
            "map m : 0..63 -> 0..1023\n": "value-exclusivity",
        }
        for body, msg in cases.items():
            with self.subTest(body=body), self.assertRaisesRegex(bc.XrySpecError, msg):
                parse(bmc(body + "forbid false\n"))


class ExpressionTest(unittest.TestCase):
    def test_read_errors(self):
        cases = {
            "map m : a | b -> bool\nforbid m[c]\n": "not a key of map",
            "map m : 0..3 -> bool\nforbid m[4]\n": "out of range",
            "map m : 0..3 -> bool\nforbid m[x]\n": "not an integer key",
            "map m : a | b -> bool\nvar a\nforbid m[a]\n": "Ambiguous key",
            "map m : a | b -> bool\nforbid m\n": "needs a key",
            "var x\nforbid x[a]\n": "is not a map",
            "forbid y[a]\n": "Undeclared map",
            "map m : a -> bool\nforbid m[a b]\n": "Invalid map key",
            "map m : a -> bool\nforbid m[a][a]\n": "Unexpected character",
            "map m : a -> x | y\nforbid m[a]\n": "compare it with a value",
            "map s : a -> m | x\nmap m : a -> bool\nforbid s[a] == m\n": "Ambiguous identifier 'm'",
        }
        for body, msg in cases.items():
            with self.subTest(body=body), self.assertRaisesRegex(bc.XrySpecError, msg):
                parse(bmc(body))

    def test_errors_show_public_names(self):
        with self.assertRaises(bc.XrySpecError) as cm:
            parse(bmc("map m : a | b -> x | y\nforbid m[a]\n"))
        self.assertIn("m[a]", str(cm.exception))
        self.assertNotIn("@", str(cm.exception))

    def test_enum_int_cells_compare_like_variables(self):
        spec = parse(bmc(
            "map st : a | b -> idle | busy\nmap n : a | b -> 0..3\nenum e = idle | busy\n"
            "forbid st[a] == st[b] and st[a] == e and n[a] + n[b] >= 5 and st[b] != busy\n"
        ))
        self.assertEqual(len(spec.forbids), 1)

    def test_unchanged_and_havoc_conflict_and_frames(self):
        with self.assertRaisesRegex(bc.XrySpecError, r"Conflicting `unchanged` and `havoc` for variable 'm\[a\]'"):
            parse(bmc("map m : a | b -> bool\naction x: true => unchanged(m) and havoc(m[a])\nforbid false\n"))
        spec = parse(bmc(
            "map m : a | b | c -> bool\nvar f\n"
            "action w: true => havoc(m[b]) and (next.m[a] or next.f)\n"
            "action u: true => unchanged(m)\n"
            "trans next.m[c] -> m[c]\n"
            "forbid false\n"
        ))
        acts = {a.name: a for a in spec.actions}
        # N is the union over branches: m[a] and f are free, m[b] is havoc, only m[c] is framed.
        self.assertEqual(acts["w"].frame_vars, ("@0.2",))
        self.assertEqual(acts["u"].frame_vars, ("f",))
        # `trans` gets no automatic frame.
        self.assertFalse(any(isinstance(n, bc.LitNode) and n.atom[0] in ("@0.0", "@0.1", "f")
                             for n in bc._walk_ast(spec.transitions[0])))

    def test_defaults_are_literals_with_origins(self):
        spec = parse(bmc(
            "map b : x | y -> bool = true\nset s : 0..2 = {1}\nmap e : x | y -> p | q = q\n"
            "init b[x]\nforbid false\n"
        ))
        self.assertEqual(spec.init_origins[0], None)
        defaults = list(zip(spec.inits[1:], spec.init_origins[1:]))
        self.assertEqual(len(defaults), 2 + 3 + 2)
        lits = [(n.positive, n.atom) for n, _ in defaults]
        self.assertEqual(lits[:2], [(True, ("@0.0", None)), (True, ("@0.1", None))])
        # The set literal makes listed elements true and every other element false.
        self.assertEqual(lits[2:5], [(False, ("@1.0", None)), (True, ("@1.1", None)), (False, ("@1.2", None))])
        self.assertEqual(lits[5:], [(True, ("@2.0", "q")), (True, ("@2.1", "q"))])
        self.assertEqual({o[:2] for _, o in defaults}, {("default", "b"), ("default", "s"), ("default", "e")})


class IndexedActionTest(unittest.TestCase):
    def test_instances_names_and_frames(self):
        spec = parse(bmc(
            "var g\nmap m : a | b -> bool\nmap n : a | b -> 0..1\n"
            "action plain: true => next.g\n"
            "action set(k in m): not m[k] => next.m[k] and next.n[k] == 1\n"
            "forbid false\n"
        ))
        self.assertEqual([a.name for a in spec.actions], ["plain", "@a1.0", "@a1.1"])
        self.assertEqual(spec.public_names["@a1.0"], "set(a)")
        self.assertEqual(spec.action_origins["@a1.1"][:2], ("set", "b"))
        acts = {a.name: a for a in spec.actions}
        self.assertEqual(acts["@a1.0"].frame_vars, ("g", "@1.1", "@2.1"))
        self.assertEqual(acts["@a1.1"].frame_vars, ("g", "@1.0", "@2.0"))

    def test_int_key_instance_names(self):
        spec = parse(bmc("map m : -1..0 -> bool\naction t(i in m): true => next.m[i]\nforbid false\n"))
        self.assertEqual([spec.public_names[a.name] for a in spec.actions], ["t(-1)", "t(0)"])

    def test_parameter_and_header_errors(self):
        cases = {
            "var k\nmap m : a -> bool\naction x(k in m): true => true\n": "declared variable",
            "map m : a | k -> bool\naction x(k in m): true => true\n": "a key of map",
            "enum e = k | z\nmap m : a -> bool\naction x(k in m): true => true\n": "an enum value",
            "map v : a -> p | k\nmap m : a -> bool\naction x(k in m): true => true\n": "an enum value",
            "map m : a -> bool\naction x(not in m): true => true\n": "reserved word",
            "map m : a -> bool\naction y: true => true\naction x(y in m): true => true\n": "an action name",
            "map m : a -> bool\naction x(k in q): true => true\n": "not a declared map",
            "map m : a -> bool\naction x(k in m, j in m): true => true\n": "exactly one parameter",
            "map m : a -> bool\naction x(k): true => true\n": "`k in m`",
            "map m : a | b -> bool\nmap n : a | c -> bool\naction x(k in m): true => next.n[k]\n": "different keys",
            "map m : 0..1 -> bool\nmap n : 0..2 -> bool\naction x(k in m): true => next.n[k]\n": "different keys",
            "map m : a -> bool\naction x(k in m): true => true\naction x: true => true\n": "already declared",
        }
        for body, msg in cases.items():
            with self.subTest(body=body), self.assertRaisesRegex(bc.XrySpecError, msg):
                parse(bmc(body + "forbid false\n"))

    def test_same_key_domain_is_allowed(self):
        spec = parse(bmc("map m : a | b -> bool\nset n : a | b\naction x(k in m): true => next.n[k]\nforbid false\n"))
        self.assertEqual(len(spec.actions), 2)

    def test_fairness_on_indexed_action_is_rejected(self):
        base = "mode ltl\nsteps 2\nmap m : a | b -> bool\naction x(k in m): true => next.m[k]\neventually m[a]\n"
        for line in ("fair x", "weak_fair x", "strong_fair x", "fair x(a)"):
            with self.subTest(line=line), self.assertRaisesRegex(bc.XrySpecError, "indexed action 'x'"):
                parse(base + line + "\n")
        parse(base + "fair m[a]\n")  # state-expression fairness over cells stays allowed


class EstimateTest(unittest.TestCase):
    """Generation-size estimate (design §6), with the limit lowered so the examples stay small.
    The sizes are chosen from the test's own formula, on both sides of the limit (fault 9)."""

    @staticmethod
    def spec(cells: int, idle_cells: int) -> str:
        idle = f"map u : 0..{idle_cells - 1} -> bool\n" if idle_cells else ""
        return bmc(f"map m : 0..{cells - 1} -> bool\n{idle}action set(k in m): not m[k] => next.m[k]\nforbid false\n")

    @staticmethod
    def lower_bound(cells: int, idle_cells: int) -> int:
        # Frames: each of `cells` instances fixes the other cells-1 cells of m and all idle cells (2 clauses
        # per bool). Action exclusivity: C(cells, 2) + 1. Bodies are not counted: this is a lower bound.
        return cells * ((cells - 1) + idle_cells) * 2 + cells * (cells - 1) // 2 + 1

    def setUp(self):
        self.saved = bc.MAX_CLAUSES_PER_TRANSITION

    def tearDown(self):
        bc.MAX_CLAUSES_PER_TRANSITION = self.saved

    def test_both_sides_of_the_limit(self):
        cells, idle = 40, 80
        limit = self.lower_bound(cells, 0) * 2
        self.assertGreater(self.lower_bound(cells, idle), limit)  # the idle map alone crosses the limit
        bc.MAX_CLAUSES_PER_TRANSITION = limit
        parse(self.spec(cells, 0))
        with self.assertRaisesRegex(bc.XrySpecError, r"more than \d+ CNF clauses per transition.*F="):
            parse(self.spec(cells, idle))

    def test_small_limits_match_the_shared_fixture(self):
        # The same table is checked by xry_parser.rs (`map_estimate_small_limits_match_fixture`), so both
        # frontends accept exactly at the estimate (157), reject one below it, and stop at the same part.
        fixture = json.loads((Path(__file__).parent / "fixtures" / "map_clause_budget_limits.json").read_text())
        self.assertEqual([c[0] for c in fixture["cases"]][:2], [157, 156])
        for limit, message in fixture["cases"]:
            with self.subTest(limit=limit):
                bc.MAX_CLAUSES_PER_TRANSITION = limit
                if message is None:
                    parse(fixture["spec"])
                else:
                    with self.assertRaises(bc.XrySpecError) as cm:
                        parse(fixture["spec"])
                    self.assertEqual(str(cm.exception), message)

    def test_real_limit_both_sides(self):
        # Fault 9 at the real limit (250,000, #128): 256 cells updated by 256 instances fit; an untouched
        # 256-cell map crosses the limit only through its frames F (without F, A + B is about 33,000).
        # Pinned identically in xry_parser.rs (`map_estimate_real_limit_both_sides`).
        self.assertEqual(bc.MAX_CLAUSES_PER_TRANSITION, 250_000)
        self.assertLess(self.lower_bound(256, 0) + 2 * 256, 250_000)  # + 2 per instance for the bodies
        self.assertGreater(self.lower_bound(256, 256), 250_000)
        self.assertLess(256 * 255 // 2 + 1 + 2 * 256, 250_000)  # A + B alone stay under the limit
        parse(self.spec(256, 0))
        with self.assertRaises(bc.XrySpecError) as cm:
            parse(self.spec(256, 256))
        self.assertEqual(
            str(cm.exception),
            "the spec needs more than 250000 CNF clauses per transition, the limit for specs with maps (counted "
            "before stopping: S=0 value exclusivity, F=217686 frames, A=32641 action exclusivity, B=424 "
            "guards/effects/trans/rules)",
        )

    def test_real_limit_rejects_the_design_example(self):
        # 1024-cell map updated by 1024 instances plus an untouched 1024-cell map (design §8): since #128
        # action exclusivity alone (A = C(1024, 2) + 1) is over the limit, before any instance is parsed.
        with self.assertRaisesRegex(
            bc.XrySpecError, r"more than 250000 CNF clauses .*S=0 value exclusivity, F=0 frames, A=523777 action "
            r"exclusivity, B=0 "
        ):
            parse(self.spec(1024, 1024))

    def test_estimate_bounds_the_actual_clause_count(self):
        bc.MAX_CLAUSES_PER_TRANSITION = 10**9
        texts = [
            bmc("map m : a | b | c -> p | q | r\nvar f\nint n 0..3\n"
                "action t(k in m): m[k] == p or (f <-> (n >= 2)) => next.m[k] == q and (next.f <-> not f) "
                "and next.n + 1 == n\ntrans (f <-> m[a] == r) -> unchanged(n)\nrule n != 3 or not f\nforbid false\n"),
            bmc("map m : 0..4 -> bool\naction t(k in m): (m[k] <-> m[0]) <-> (m[1] -> m[2]) => "
                "(next.m[k] <-> not m[k]) and havoc(m[3])\nforbid false\n"),
        ]
        for text in texts:
            with self.subTest(text=text[:60]):
                spec = parse(text)
                _, _, clauses, _ = bc._build_base_system(1, spec, include_init=False)
                # Per-transition part: steps=1 minus the second copy of the per-state rules (steps=0).
                _, _, per_state, _ = bc._build_base_system(0, spec, include_init=False)
                actual = len(clauses) - len(per_state)
                est = self.estimate(spec)
                self.assertGreaterEqual(est, actual)

    @staticmethod
    def estimate(spec) -> int:
        decls = {d.name: d for d in spec.decls}
        parsed = []
        for a in spec.actions:
            body = a.effect.items[0] if a.frame_vars else a.effect  # the effect before its frame
            parsed.append((a.name, 0, None, a.guard, body, {d for d in decls if d not in a.frame_vars}))
        n_one_hot = sum(1 + len(d.values) * (len(d.values) - 1) // 2 for d in spec.decls if d.kind != "bool")
        c, exceeded = bc._transition_estimate(decls, parsed, spec.transitions, spec.rules[n_one_hot:], 10**12)
        assert not exceeded
        return sum(c.values())


class ResourceAndNamingTest(unittest.TestCase):
    """Rejections that must happen before the expansion is built, and names written as given."""

    def setUp(self):
        self.saved = bc.MAX_CLAUSES_PER_TRANSITION

    def tearDown(self):
        bc.MAX_CLAUSES_PER_TRANSITION = self.saved

    def counting(self, name: str):
        real = getattr(bc, name)
        calls = []

        def wrapper(*args, **kwargs):
            calls.append(1)
            return real(*args, **kwargs)

        setattr(bc, name, wrapper)
        self.addCleanup(setattr, bc, name, real)
        return calls

    def test_value_exclusivity_is_counted_before_it_is_built(self):
        calls = self.counting("_exactly_one")
        text = bmc("".join(f"map m{i} : a -> 0..1023\n" for i in range(8)) + "forbid false\n")
        with self.assertRaisesRegex(bc.XrySpecError, r"counted before stopping: S=4190216 "):
            parse(text)
        self.assertEqual(calls, [])

    def test_instances_stop_at_the_limit(self):
        bc.MAX_CLAUSES_PER_TRANSITION = 600_000
        calls = self.counting("_make_unchanged")
        text = bmc("set m : 0..1023\naction a(k in m): true => unchanged(m)\nforbid false\n")
        with self.assertRaisesRegex(bc.XrySpecError, "more than 600000 CNF clauses"):
            parse(text)
        self.assertLess(len(calls), 100)  # A alone is 523777; each instance adds about 6000 to B

    def test_deep_formula_is_a_spec_error_not_a_crash(self):
        # At the nesting limit (Issue #126) the estimate still saturates; deeper is a depth error.
        chain = lambda n: bmc("set m : a\naction a: true => " + " <-> ".join(["next.m[a]"] * n) + "\nforbid false\n", 1)
        with self.assertRaisesRegex(bc.XrySpecError, r"A=1 action exclusivity, B=250000 "):
            parse(chain(bc.MAX_EXPR_DEPTH))
        with self.assertRaisesRegex(bc.XryLimitError, r"^line 4: Expression nesting depth 1050 exceeds the limit of 100 "):
            parse(chain(1050))

    def test_long_integer_keys_do_not_depend_on_int_limits(self):
        spec = parse(bmc("set m : 0..1\nforbid m[" + "0" * 4301 + "1]\n"))
        self.assertEqual(spec.public_names["@0.1"], "m[1]")
        with self.assertRaisesRegex(bc.XrySpecError, "is out of range for map 'm'"):
            parse(bmc("set m : 0..1\nforbid m[" + "9" * 5000 + "]\n"))
        with self.assertRaisesRegex(bc.XrySpecError, r"key range endpoint 9{5000} does not fit"):
            parse(bmc("set m : 0.." + "9" * 5000 + "\nforbid false\n"))
        self.assertEqual(parse(bmc("map m : a -> 0..2 = 0002\nforbid false\n")).inits[0].atom, ("@0.0", 2))

    def test_internal_names_are_rejected_as_written(self):
        for text in (bmc("set m : a\nforbid @0.0\n"), bmc("var x\nforbid @0.0\n"),
                     bmc("set m : a\naction @a0.0: true => true\nforbid false\n")):
            with self.subTest(text=text), self.assertRaisesRegex(bc.XrySpecError, r"'@a?0\.0' is an internal name"):
                parse(text)

    def test_map_token_head_must_be_ascii(self):
        with self.assertRaisesRegex(bc.XrySpecError, r"Unexpected token starting at 'é\[0\]'"):
            parse(bmc("set m : 0..1\nforbid é[0]\n"))

    def test_declares_maps(self):
        self.assertTrue(bc.declares_maps("var x\n  set s : a # c\n"))
        self.assertTrue(bc.declares_maps("map m : a -> bool\r\n"))
        self.assertFalse(bc.declares_maps("var x\n# map m : a -> bool\nvar mapping\n"))

    def test_domain_translator_output_with_maps_is_a_spec_error(self):
        import types

        import domain_engine

        tr = types.SimpleNamespace(translate=lambda _t: bmc("set m : a\nforbid m[a]\n"))
        status, detail, xry, _ = domain_engine._run_pipeline_full(tr, "x")
        self.assertEqual((status, xry), ("SPEC ERROR", None))
        self.assertIn("does not support yet (Issue #119)", detail)

    def test_domain_batch_reports_maps_as_a_spec_error(self):
        # The parallel batch path must not turn the refusal into a DOMAIN MISMATCH against the reference.
        import types

        import domain_engine

        snap = types.SimpleNamespace(
            name="fake", trans_mod=types.SimpleNamespace(translate=lambda _t: bmc("set m : a\nforbid m[a]\n"))
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "s.txt"
            p.write_text("x")
            for timeout in (1.0, 30.0):
                with self.subTest(timeout=timeout):
                    [(_, res, err)] = domain_engine._verify_specs_batch_parallel(snap, [p], None, timeout, None, False)
                    self.assertIsNone(res)
                    self.assertIsInstance(err, bc.XrySpecError)
                    self.assertIn(bc.DOMAIN_MAPS_UNSUPPORTED, str(err))

    def test_annotation_errors_on_maps_and_indexed_actions(self):
        """Map, set and template names stay unusable as ids; `id` / `values` are not inheritable
        (named targets), so no two cells or instances can ever share an id."""
        import annotation_reader

        base = "set m : a = {}\naction flip(k in m): true => next.m[k]\n"
        cases = {
            bmc(base + "#: id: flip\nforbid m[a]\n"): "flip",
            bmc(base + "#: id: m\nforbid m[a]\n"): "'m'",
            bmc("#: id: flags\n" + base + "forbid m[a]\n"): "`id` is not allowed on named `set` (var)",
            bmc("#: id: f\nmap n : a | b -> bool\nforbid n[a]\n"): "`id` is not allowed on named `map` (var)",
            bmc("set m : a\n#: id: go\naction flip(k in m): true => next.m[k]\nforbid m[a]\n"):
                "`id` is not allowed on named `action` (action)",
            bmc("#: values: idle=I busy=B\nmap st : a -> idle | busy\nforbid st[a] == busy\n"):
                "`values` is not allowed on `map`",
            bmc("#: role: x\n" + base + "forbid m[a]\n"): "reserved",
        }
        for text, needle in cases.items():
            with self.subTest(needle=needle), self.assertRaises(annotation_reader.AnnotationError) as cm:
                annotation_reader.read_xry_annotations(text)
            self.assertIn(needle, str(cm.exception))

    def test_map_and_set_stay_valid_annotation_ids_without_maps(self):
        import annotation_reader

        for word in ("map", "set"):
            with self.subTest(word=word):
                annotation_reader.read_xry_annotations(bmc(f"var x\n#: id: {word}\nforbid x\n"))


class AnnotationInheritanceTest(unittest.TestCase):
    """`#:` on a `map` / `set` line is inherited by every cell, on an indexed-action template by
    every instance (design §5 row `#: 注釈`). Expected values are written out by hand per public
    name from the unexpanded spec below; the product's tables are used only to translate the
    reader's internal keys, never to build the expectation."""

    SPEC = (
        "mode bmc\nsteps 2\n"
        "#: Lock table.\n#: src: locks.py:10\n#: x.conformance.role: internal\n"
        "map locked : alice | bob | carol -> bool = false\n"
        "#: Seen slots.\n#: ref: R1\n"
        "set seen : 1..2\n"
        "set plain : a\n"
        "#: Busy flag.\n"
        "var busy\n"
        "#: Take a lock.\n#: src: locks.py:20\n#: x.conformance.role: env\n"
        "action lock(k in locked): not locked[k] => next.locked[k]\n"
        "action unlock(k in locked): locked[k] => not next.locked[k]\n"
        "#: Mark a slot.\n#: src: seen.py:5\n"
        "action mark(i in seen): not seen[i] => next.seen[i]\n"
        "#: Tick.\n#: x.conformance.role: input\n"
        "action tick: true => next.busy\n"
        "forbid locked[alice] and locked[bob]\n"
    )
    # public name -> (label, ref, src, role, line of the annotated declaration)
    LOCKED = ("Lock table.", (), ("locks.py:10",), "internal", 6)
    SEEN = ("Seen slots.", ("R1",), (), None, 9)
    VARS = {
        "locked[alice]": LOCKED, "locked[bob]": LOCKED, "locked[carol]": LOCKED,
        "seen[1]": SEEN, "seen[2]": SEEN,
        "busy": ("Busy flag.", (), (), None, 12),
    }
    LOCK = ("Take a lock.", (), ("locks.py:20",), "env", 16)
    MARK = ("Mark a slot.", (), ("seen.py:5",), None, 20)
    ACTIONS = {
        "lock(alice)": LOCK, "lock(bob)": LOCK, "lock(carol)": LOCK,
        "mark(1)": MARK, "mark(2)": MARK,
        "tick": ("Tick.", (), (), "input", 23),
    }

    @staticmethod
    def _view(table, public_names):
        return {
            public_names.get(k, k): (a.doc_label, a.ref, a.src, (a.ext or {}).get("x.conformance.role"), a.line)
            for k, a in table.items()
        }

    def test_cells_and_instances_inherit(self):
        import annotation_reader

        anns = annotation_reader.read_xry_annotations(self.SPEC)
        pub = parse(self.SPEC).public_names
        self.assertEqual(self._view(anns.by_var, pub), self.VARS)
        self.assertEqual(self._view(anns.by_action, pub), self.ACTIONS)
        # The keys are internal names (no public name, no template / map name).
        self.assertTrue(all(k.startswith("@") for k in anns.by_var if k != "busy"))
        self.assertTrue(all(k.startswith("@a") for k in anns.by_action if k != "tick"))
        # The declaration itself is still found by location, under its own name.
        self.assertEqual(anns.by_loc[(None, 6)].target_name, "locked")
        self.assertEqual(anns.by_loc[(None, 16)].target_name, "lock")
        self.assertEqual(anns.by_id, {})

    def test_conformance_role_is_inherited_not_defaulted(self):
        """Without inheritance every instance would silently get the default role `input`."""
        import conformance

        spec = parse(self.SPEC)
        roles = conformance._read_roles(spec, self.SPEC, None, None)
        shown = {spec.public_names.get(a, a): r for a, r in roles.items()}
        self.assertEqual(shown, {
            "lock(alice)": "env", "lock(bob)": "env", "lock(carol)": "env",
            "unlock(alice)": "input", "unlock(bob)": "input", "unlock(carol)": "input",
            "mark(1)": "input", "mark(2)": "input", "tick": "input",
        })

    def test_specs_without_maps_are_unchanged(self):
        import annotation_reader

        text = bmc("#: Flag.\nvar x\n#: Go.\n#: src: a.py:1\naction go: true => next.x\nforbid x\n")
        anns = annotation_reader.read_xry_annotations(text)
        self.assertEqual(set(anns.by_var), {"x"})
        self.assertEqual(set(anns.by_action), {"go"})
        self.assertEqual(anns.by_action["go"].src, ("a.py:1",))
        self.assertEqual(anns.by_action["go"].target_name, "go")


@requires_cadical
@requires_kernel
class EndToEndTest(unittest.TestCase):
    def check(self, text: str, *extra: str):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "spec.xry"
            p.write_text(text)
            return run_cli("check", *extra, str(p))

    LOCKS = (
        "mode bmc\nsteps 4\nmap locked : alice | bob | carol -> bool = false\nvar busy\ninit not busy\n"
        "action lock(k in locked): not locked[k] and not busy => next.locked[k] and next.busy\n"
        "action unlock(k in locked): locked[k] => not next.locked[k] and not next.busy\n"
        "forbid locked[alice] and locked[bob]\n"
    )

    def test_verified_and_violation_with_public_trace(self):
        r = self.check(self.LOCKS)
        self.assertEqual(result_line(r.stdout), "VERIFIED", r.stdout + r.stderr)
        bad = self.LOCKS.replace(" and not busy =>", " =>").replace(" and next.busy\n", "\n")
        r = self.check(bad, "--full-trace")
        self.assertEqual(result_line(r.stdout), "VIOLATION", r.stdout + r.stderr)
        self.assertIn("locked[alice]", r.stdout)
        self.assertNotIn("@", r.stdout)
        r = self.check(bad, "--json")
        rec = json.loads(r.stdout)["results"][0]
        self.assertEqual(rec["status"], "VIOLATION")
        self.assertEqual(set(rec["trace"]["initial"]), {"locked[alice]", "locked[bob]", "locked[carol]", "busy"})
        self.assertNotIn("@", r.stdout)

    def test_default_contradicting_init_is_vacuous(self):
        r = self.check(bmc("map m : a | b -> bool = false\ninit m[a]\nforbid m[b]\n"))
        self.assertEqual(result_line(r.stdout), "VACUOUS", r.stdout + r.stderr)

    def test_not_unchanged_requires_a_change(self):
        # The only action must change m[a]; from m[a] false it becomes true, so the forbid is reachable.
        text = bmc("map m : a | b -> bool = false\naction t: true => not unchanged(m[a])\nforbid m[a]\n", 1)
        self.assertEqual(result_line(self.check(text).stdout), "VIOLATION")
        # Without the negation m[a] is held, so it stays false.
        text = bmc("map m : a | b -> bool = false\naction t: true => unchanged(m[a])\nforbid m[a]\n", 1)
        self.assertEqual(result_line(self.check(text).stdout), "VERIFIED")

    def test_frame_holds_other_cells(self):
        text = bmc("set s : 0..2 = {}\naction add(k in s): true => next.s[k]\nforbid s[0] and s[2]\n", 1)
        self.assertEqual(result_line(self.check(text).stdout), "VERIFIED")
        text = bmc("set s : 0..2 = {}\naction add(k in s): true => next.s[k]\nforbid s[0] and s[2]\n", 2)
        self.assertEqual(result_line(self.check(text).stdout), "VIOLATION")

    def test_label_keys_007_and_7_are_distinct_cells(self):
        text = bmc("map m : 007 | 7 -> bool = false\naction t: true => next.m[7]\nforbid m[007]\n", 3)
        self.assertEqual(result_line(self.check(text).stdout), "VERIFIED")

    def test_trace_check_round_trip_in_public_names(self):
        bad = self.LOCKS.replace(" and not busy =>", " =>").replace(" and next.busy\n", "\n")
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.xry"
            spec.write_text(bad)
            cex = Path(tmp) / "cex.txt"
            cex.write_text(run_cli("check", str(spec)).stdout)
            r = run_xiryu("trace", "check", str(spec), "--from-cex", str(cex))
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("PROPERTY_VIOLATED", r.stdout)
            rec = json.loads(run_cli("check", "--json", str(spec)).stdout)["results"][0]
            self.assertEqual([v["kind"] for v in rec["violated"]], ["forbid"])
            cells = ("alice", "bob", "carol")

            def state(*on):
                return {**{f"locked[{c}]": c in on for c in cells}, "busy": False}

            steps = [{"state": state()}, {"state": state("alice"), "action": "lock(alice)"},
                     {"state": state("alice", "bob")}]
            tj = Path(tmp) / "t.json"
            tj.write_text(json.dumps({"steps": steps}))
            r = run_xiryu("trace", "check", "--json", str(spec), str(tj))
            rep = json.loads(r.stdout)
            self.assertEqual(rep["status"], "PROPERTY_VIOLATED", r.stdout + r.stderr)
            self.assertEqual([s["action"] for s in rep["steps"]], [None, "lock(alice)", "lock(bob)"])
            self.assertEqual(rep["steps"][2]["inferred"], True)
            # A wrong explicit action: the diagnostic names the instance publicly.
            steps[2]["action"] = "lock(carol)"
            tj.write_text(json.dumps({"steps": steps}))
            r = run_xiryu("trace", "check", str(spec), str(tj))
            self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
            self.assertIn("`lock(carol)` effect", r.stdout)
            # Internal names are not names of the spec, for states and actions alike.
            steps[2]["action"] = "@a0.2"
            tj.write_text(json.dumps({"steps": steps}))
            r = run_xiryu("trace", "check", str(spec), str(tj))
            self.assertEqual(r.returncode, 2)
            self.assertIn("undeclared action '@a0.2'", r.stderr)
            del steps[2]["action"]
            steps[0]["state"]["@0.0"] = steps[0]["state"].pop("locked[alice]")
            tj.write_text(json.dumps({"steps": steps}))
            r = run_xiryu("trace", "check", str(spec), str(tj))
            self.assertEqual(r.returncode, 2)
            self.assertIn("undeclared variable '@0.0'", r.stderr)

    def test_commands_without_map_support_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.xry"
            spec.write_text(self.LOCKS)
            lcov = Path(tmp) / "a.lcov"
            lcov.write_text(f"SF:{Path(tmp) / 'a.py'}\nDA:1,1\nend_of_record\n")
            obs = Path(tmp) / "obs.toml"
            obs.write_text("")
            trace = Path(tmp) / "t.json"
            trace.write_text('{"steps": []}')
            s = str(spec)
            for name, argv in {
                "trace refine --concurrent": ["trace", "refine", "--concurrent", s, str(obs), str(trace)],
            }.items():
                with self.subTest(command=name):
                    r = run_cli(*argv)
                    self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                    self.assertIn(f"`xiryu {name}` does not support `map` / `set` declarations yet", r.stdout + r.stderr)

    def test_internal_name_in_cex_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.xry"
            spec.write_text(bmc("set m : a\nforbid m[a]\n", 1))
            cex = Path(tmp) / "cex.txt"
            cex.write_text("Counterexample Trace:\nStep 0: @0.0\n")
            r = run_xiryu("trace", "check", str(spec), "--from-cex", str(cex))
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("[xiryu] ERROR: '@0.0' is an internal name", r.stdout + r.stderr)
            self.assertNotIn("m[a]", r.stdout + r.stderr)

    def test_spec_error_exit_code(self):
        r = self.check(bmc("map m : a -> bool\nforbid m[b]\n"))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
