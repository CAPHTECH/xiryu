"""Quantifiers over finite maps and sets in `.xry` (Issue #119, Phase 1b;
docs/proposals/finite-data-structures.md §3.4, §3.8).

`forall(k in m: body)`, `exists(k in m: body)` and `count(k in m: body) <op> c` re-parse the body once per
key of `m`. Every expected value below is computed by the test itself from the unexpanded text (a direct
count / all / any over the keys), never from the product's tables. tests/differential compares the
product's expansion with the independent reference oracle on generated specs.
"""
import itertools
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import requires_cadical, requires_kernel, result_line, run_cli, run_xiryu

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "xiryu-forge"))
import bmc_compiler as bc  # noqa: E402

OPS = {"==": lambda a, b: a == b, "!=": lambda a, b: a != b, "<": lambda a, b: a < b,
       "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}


def bmc(body: str, steps: int = 2) -> str:
    return f"mode bmc\nsteps {steps}\n{body}"


def parse(text: str) -> bc.Spec:
    return bc.parse_spec(text)


def ev(node, cur: dict, nxt: dict | None = None) -> bool:
    """Truth of a parsed AST over bool cells (cur / next values by internal cell name)."""
    if isinstance(node, bc.BoolConst):
        return node.value
    if isinstance(node, bc.LitNode):
        name, val = node.atom
        v = (nxt if node.is_next else cur)[name]
        v = v if val is None else v == val
        return v if node.positive else not v
    if isinstance(node, bc.NotNode):
        return not ev(node.sub, cur, nxt)
    if isinstance(node, bc.AndNode):
        return all(ev(x, cur, nxt) for x in node.items)
    if isinstance(node, bc.OrNode):
        return any(ev(x, cur, nxt) for x in node.items)
    if isinstance(node, bc.ImpNode):
        return not ev(node.lhs, cur, nxt) or ev(node.rhs, cur, nxt)
    if isinstance(node, bc.IffNode):
        return (ev(node.lhs, cur, nxt) == ev(node.rhs, cur, nxt)) != node.negated
    raise TypeError(node)


class SemanticsTest(unittest.TestCase):
    """The parsed formula, evaluated on every assignment of the cells, equals the quantifier computed
    directly over the keys."""

    KEYS = ("a", "b", "c", "d")

    def states(self, spec):
        cells = [c for mi in spec.maps for c in mi.cells]
        for bits in itertools.product((False, True), repeat=len(cells)):
            yield dict(zip(cells, bits))

    def test_count_every_operator_and_threshold(self):
        n = len(self.KEYS)
        for op in OPS:
            for c in range(-1, n + 2):
                text = bmc(f"set s : {' | '.join(self.KEYS)}\nforbid count(k in s: s[k]) {op} {c}\n")
                spec = parse(text)
                cells = spec.maps[0].cells
                for st in self.states(spec):
                    with self.subTest(op=op, c=c, st=st):
                        want = OPS[op](sum(st[x] for x in cells), c)
                        self.assertEqual(ev(spec.forbids[0], st), want)

    def test_count_over_a_compound_body_with_constant_copies(self):
        # A body that is constant for no key, and one that is `true` / `false` for every key.
        text = bmc("set s : 0..3\nset t : 0..3\nforbid count(k in s: s[k] and not t[k]) == 2\n")
        spec = parse(text)
        s, t = spec.maps[0].cells, spec.maps[1].cells
        for st in self.states(spec):
            want = sum(st[s[i]] and not st[t[i]] for i in range(4)) == 2
            self.assertEqual(ev(spec.forbids[0], st), want)
        for body, value in (("true", 3), ("false", 0), ("not false", 3)):
            for op in OPS:
                for c in (-1, 0, 2, 3, 4):
                    f = parse(bmc(f"set s : 0..2\nforbid count(k in s: {body}) {op} {c}\n")).forbids[0]
                    self.assertEqual(f, bc.BoolConst(OPS[op](value, c)), (body, op, c))

    def test_forall_exists_and_nesting(self):
        text = bmc("set s : a | b | c\nmap n : a | b | c -> bool\n"
                   "forbid forall(k in s: s[k] -> n[k])\nforbid exists(k in s: s[k] and not n[k])\n"
                   "forbid forall(k in s: exists(j in n: s[k] or n[j]))\n")
        spec = parse(text)
        s, n = spec.maps[0].cells, spec.maps[1].cells
        for st in self.states(spec):
            got = [ev(f, st) for f in spec.forbids]
            want = [all(not st[s[i]] or st[n[i]] for i in range(3)),
                    any(st[s[i]] and not st[n[i]] for i in range(3)),
                    all(any(st[s[i]] or st[n[j]] for j in range(3)) for i in range(3))]
            self.assertEqual(got, want, st)

    def test_enum_and_int_cells_and_the_action_parameter(self):
        text = bmc("map st : a | b -> idle | busy\nmap c : a | b -> 0..2\n"
                   "action go(k in st): count(j in st: st[j] == busy) < 2 and forall(j in c: c[j] <= c[k]) "
                   "=> next.st[k] == busy\nforbid false\n")
        spec = parse(text)
        st_cells, c_cells = spec.maps[0].cells, spec.maps[1].cells
        for k, act in enumerate(spec.actions):
            for sv in itertools.product(("idle", "busy"), repeat=2):
                for cv in itertools.product(range(3), repeat=2):
                    cur = {**dict(zip(st_cells, sv)), **dict(zip(c_cells, cv))}
                    want = sv.count("busy") < 2 and all(cv[j] <= cv[k] for j in range(2))
                    self.assertEqual(ev(act.guard, cur), want, (k, sv, cv))


class FrameTest(unittest.TestCase):
    """Design §3.4 rule 1: N / U / H are collected from every copy of the body, before `count` drops terms."""

    def test_count_ge_zero_frees_every_cell(self):
        spec = parse(bmc("map m : a | b -> bool = false\nvar x\naction t: true => count(k in m: next.m[k]) >= 0\n"
                         "forbid m[a]\n", 1))
        self.assertEqual(spec.actions[0].frame_vars, ("x",))

    def test_any_quantified_write_frees_the_cells_it_names(self):
        for eff in ("exists(k in m: next.m[k])", "forall(k in m: next.m[k] or true)", "count(k in m: next.m[k]) < 9",
                    "not forall(k in m: unchanged(m[k]))"):
            with self.subTest(eff=eff):
                spec = parse(bmc(f"map m : a | b -> bool\nset s : 0..1\naction t: true => {eff}\nforbid false\n"))
                self.assertEqual(spec.actions[0].frame_vars, ("@1.0", "@1.1"))

    def test_quantifier_inside_an_indexed_action(self):
        spec = parse(bmc("set s : 0..2\nset t : 0..2\naction go(k in s): true => next.s[k] and "
                         "count(j in t: next.t[j]) >= 0\nforbid false\n"))
        self.assertEqual([a.frame_vars for a in spec.actions], [("@0.1", "@0.2"), ("@0.0", "@0.2"), ("@0.0", "@0.1")])

    def test_unchanged_havoc_conflict_through_a_quantifier(self):
        with self.assertRaisesRegex(bc.XrySpecError, "Conflicting `unchanged` and `havoc` for variable 'm\\[a\\]'"):
            parse(bmc("set m : a | b\naction t: true => forall(k in m: unchanged(m[k])) and havoc(m[a])\nforbid false\n"))


class ErrorTest(unittest.TestCase):
    BASE = ("map m : a | b -> bool\nmap n : 0..1 -> bool\nenum e = idle | busy\nvar x\nint ni 0..3\n"
            "action t: true => {}\nforbid x\n")
    CASES = {
        "forall(k in x: true)": "`forall(k in x: ...)` ranges over 'x', which is not a declared map or set",
        "forall(k in zz: true)": "`forall(k in zz: ...)` ranges over 'zz', which is not a declared map or set",
        "forall(a in m: true)": "Bound variable 'a' of `forall` is a key of map 'm'; choose another name",
        "exists(x in m: true)": "Bound variable 'x' of `exists` is a declared variable or map; choose another name",
        "exists(n in m: true)": "Bound variable 'n' of `exists` is a declared variable or map; choose another name",
        "forall(idle in m: true)": "Bound variable 'idle' of `forall` is an enum value; choose another name",
        "forall(true in m: true)": "Bound variable 'true' of `forall` is a reserved word; choose another name",
        "forall(k in m: exists(k in n: true))":
            "Bound variable 'k' of `exists` is already bound by an enclosing quantifier or the action's parameter",
        "forall(k in m: k)": "Bound variable 'k' of `forall` can only be used as a map key (`m[k]`)",
        "forall(k in m: m[k] == k)": "Bound variable 'k' of `forall` can only be used as a map key",
        "forall(j in m: forall(k in m: m[k] <-> next.j))": "Bound variable 'j' of `forall` can only be used",
        "forall(k in m: unchanged(k))": "Bound variable 'k' of `forall` can only be used",
        "forall(k in m: n[k])": "Bound variable 'k' ranges over the keys of map 'm'; map 'n' has different keys",
        "forall(k in m: havoc(m[k]))": "`havoc(...)` is not allowed inside `forall(...)`; write it outside",
        "count(k in m: m[k])": "`count(k in m: ...)` must be compared with an integer constant",
        "count(k in m: m[k]) >= x": "`count(k in m: ...)` must be compared with an integer constant",
        "count(k in m: m[k]) == -x": "`count(k in m: ...)` must be compared with an integer constant",
        "1 <= count(k in m: m[k])": "`count(...)` cannot be used in an integer expression",
        "forall(k in m: m[k]": "Expected `)`, got end of line",
        "forall(k in m: )": "Empty expression",
        "forall(k in m m[k])": "Key 'k' in 'm[k]' is not a key of map 'm'",
        "x: y": "Unexpected character ':' in expression 'x: y'",
        "ni == count(k in m: m[k])": "`count(...)` cannot be used in an integer expression",
    }

    def test_messages(self):
        for expr, msg in self.CASES.items():
            with self.subTest(expr=expr), self.assertRaises(bc.XrySpecError) as cm:
                parse(bmc(self.BASE.format(expr)))
            self.assertIn(msg, str(cm.exception))

    def test_guard_havoc_keeps_the_existing_message(self):
        with self.assertRaisesRegex(bc.XrySpecError, r"`havoc\(...\)` is only allowed in an `action` effect"):
            parse(bmc("set m : a\naction t: forall(k in m: havoc(m[k])) => true\nforbid false\n"))

    def test_errors_inside_a_body_show_public_names(self):
        with self.assertRaises(bc.XrySpecError) as cm:
            parse(bmc("map c : a | b -> 0..2\nforbid forall(k in c: c[k] == 7)\n"))
        self.assertIn("'c[a]==7'", str(cm.exception))
        self.assertNotIn("@", str(cm.exception))

    def test_limits(self):
        # Nesting: 64 * 64 = 4096 keys is allowed, 1024 * 1024 is not.
        parse(bmc("set s : 0..63\nforbid forall(k in s: exists(j in s: s[k] and s[j]))\n"))
        with self.assertRaisesRegex(bc.XrySpecError, "Nested quantifiers range over more than 4096 key combinations "
                                                     r"\(at `exists\(j in s: ...\)`\)"):
            parse(bmc("set s : 0..1023\nforbid forall(k in s: exists(j in s: s[k] and s[j]))\n"))
        # count: C(20, 10) = 184756 terms > 50000; C(20, 3) = 1140 is fine.
        parse(bmc("set s : 0..19\nforbid count(k in s: s[k]) == 3\n"))
        for op in ("==", ">=", "<", "!="):
            with self.subTest(op=op), self.assertRaisesRegex(
                    bc.XrySpecError, r"`count\(...\)` threshold 1[01] of 20 exceeds the combinatorial expansion "
                                     r"limit \(50000 terms\)"):
                parse(bmc(f"set s : 0..19\nforbid count(k in s: s[k]) {op} 10\n"))
        # Expansion per expression: C(316, 314) = 49770 terms of 314 cells each.
        with self.assertRaisesRegex(bc.XrySpecError, "Quantifiers in `forbid` expand to more than 4000000 terms"):
            parse(bmc("set w : 0..315\nforbid count(k in w: w[k]) >= 314\n"))

    def test_clause_estimate_counts_the_expansion(self):
        # One count == 5 of 12 cells: 2 * C(12, 5..6) terms. The bodies alone exceed a lowered limit.
        saved = bc.MAX_CLAUSES_PER_TRANSITION
        self.addCleanup(setattr, bc, "MAX_CLAUSES_PER_TRANSITION", saved)
        text = bmc("set s : 0..11\naction t: count(k in s: s[k]) == 5 => count(k in s: next.s[k]) == 6\nforbid false\n")
        bc.MAX_CLAUSES_PER_TRANSITION = 5_000
        with self.assertRaisesRegex(bc.XrySpecError, r"more than 5000 CNF clauses per transition.*B=\d+"):
            parse(text)
        bc.MAX_CLAUSES_PER_TRANSITION = 10**9
        spec = parse(text)
        _, _, clauses, _ = bc._build_base_system(1, spec, include_init=False)
        _, _, per_state, _ = bc._build_base_system(0, spec, include_init=False)
        actual = len(clauses) - len(per_state)
        self.assertGreater(actual, 5_000)
        decls = {d.name: d for d in spec.decls}
        a = spec.actions[0]
        body = a.effect.items[0] if a.frame_vars else a.effect
        c, exceeded = bc._transition_estimate(decls, [(a.name, 0, None, a.guard, body, set(decls) - set(a.frame_vars))],
                                              spec.transitions, spec.rules, 10**12)
        self.assertFalse(exceeded)
        self.assertGreaterEqual(sum(c.values()), actual)


class ReviewFindingsTest(unittest.TestCase):
    """Codex review of 879f115: nested expansion size, quantifier depth, fairness over a quantifier."""

    EXPANSION = "Quantifiers in `forbid` expand to more than 4000000 terms"

    def test_nested_count_is_charged_for_its_nested_size(self):
        # Sizes in tokens, by hand: count(j in s: s[j]) >= 6 over 12 keys is C(11, 5) * 12 = 5544 per copy of
        # the outer body; the outer `>= m` term set holds C(11, m - 1) * 12 copies of it.
        nested = bmc("set s : 0..11\nforbid count(i in s: count(j in s: s[j]) >= 6) >= {}\n", 1)
        parse(nested.format(3))  # 55 * 12 * 5544 = 3,659,040
        with self.assertRaisesRegex(bc.XrySpecError, self.EXPANSION):
            parse(nested.format(4))  # 165 * 12 * 5544 = 10,977,120
        with self.assertRaisesRegex(bc.XrySpecError, self.EXPANSION):
            parse(nested.format(6))  # the review's case: 924 * 6 * 924 * 6 literal occurrences

    def test_siblings_share_the_cap(self):
        # count(k in w: w[k]) >= 2 over 316 keys is 315 * 316 = 99,540; 40 of them (+ 39 `and`) fit, 41 do not.
        def spec(n):
            return bmc("set w : 0..315\nforbid " + " and ".join(["count(k in w: w[k]) >= 2"] * n) + "\n", 1)

        parse(spec(40))
        with self.assertRaisesRegex(bc.XrySpecError, self.EXPANSION):
            parse(spec(41))

    @staticmethod
    def nested(depth: int, tail: str = "") -> str:
        return bmc("set s : a\nforbid " + "".join(f"forall(i{i} in s: " for i in range(depth)) + "s[a]"
                   + ")" * depth + "\n" + tail, 1)

    def test_quantifier_depth(self):
        spec = parse(self.nested(16))
        self.assertEqual(spec.forbids[0], bc.LitNode(True, False, ("@0.0", None)))
        with self.assertRaises(bc.XrySpecError) as cm:
            parse(self.nested(17))
        self.assertEqual(str(cm.exception), "line 4: Quantifiers are nested more than 16 deep (at `forall(i16 in s: ...)`)")
        # 150 levels: the expression-depth limit (#126) rejects it first, before any recursion.
        with self.assertRaisesRegex(bc.XryLimitError, "Expression nesting depth 151 exceeds the limit of 100"):
            parse(self.nested(150, "forbid missing\n"))

    def test_fairness_over_a_quantifier_next_to_an_action_of_that_name(self):
        base = ("mode ltl\nsteps 2\nset m : a | b\naction exists(k in m): true => next.m[k]\n"
                "eventually m[a]\n")
        for line in ("fair exists(j in m: m[j])", "fair exists (j in m: m[j])", "fair (exists(j in m: m[j]))",
                     "weak_fair exists(j in m: m[j]) -> m[a]", "strong_fair exists(j in m: m[j]) -> m[b]"):
            with self.subTest(line=line):
                spec = parse(base + line + "\n")
                self.assertEqual(len(spec.justices) + len(spec.compassions), 1)
        for line in ("fair exists", "fair exists(a)", "fair exists(j in m m[j])", "weak_fair exists"):
            with self.subTest(line=line), self.assertRaisesRegex(
                    bc.XrySpecError, "on indexed action 'exists' is not supported yet"):
                parse(base + line + "\n")


# Issue #126 adds a general expression-depth limit (`MAX_EXPR_DEPTH`); until it is merged, deep parentheses
# inside quantifier bodies still exhaust Python's stack. The test below turns into a normal test once it is.
_EXPR_DEPTH_MERGED = hasattr(bc, "MAX_EXPR_DEPTH")


def _until_expr_depth_limit(test):
    return test if _EXPR_DEPTH_MERGED else unittest.expectedFailure(test)


def order_spec(extra: int, quant_first: bool) -> str:
    """Codex review 2: an expression of exactly 4,000,000 expanded tokens (+ `extra`), in two orders.
    count(j in w: ...) >= 2 over 100 keys of 404-token bodies is 99 * 100 * 404 = 3,999,600; 199 `and true`
    add 398; `and forall(i in s: true)` adds 2. extra=1 turns one `true` into `not true`."""
    # A flat `and` chain keeps the expression depth (#126) small: 2 + 201 * 2 = 404 tokens per body.
    big = "count(j in w: not w[j]" + " and w[j]" * 201 + ") >= 2"
    tail = " and true" * (199 - extra) + " and not true" * extra
    q = "forall(i in s: true)"
    expr = (q + " and " + big + tail) if quant_first else (big + tail + " and " + q)
    return bmc("set s : a\nset w : 0..99\nforbid " + expr + "\n", 1)


class ReviewRound2Test(unittest.TestCase):
    """Codex review of 6ed24cf."""

    EXPANSION = "Quantifiers in `forbid` expand to more than 4000000 terms"

    def test_cap_does_not_depend_on_order(self):
        for first in (False, True):
            with self.subTest(quant_first=first):
                parse(order_spec(0, first))
                with self.assertRaisesRegex(bc.XrySpecError, self.EXPANSION):
                    parse(order_spec(1, first))

    def test_copies_are_charged_before_a_constant_count_is_folded(self):
        # Design choice (a): the cap bounds the expansion work. Each inner count is 99 * 100 * 204 = 2,019,600;
        # its two copies exceed the cap although `>= 0` makes the result constant.
        spec = bmc("set s : 0..99\nset t : a | b\nforbid count(u in t: count(i in s: {}) >= 2) >= 0\n", 1)
        with self.assertRaisesRegex(bc.XrySpecError, self.EXPANSION):
            parse(spec.format("not s[i]" + " and s[i]" * 101))  # 204 tokens
        self.assertEqual(parse(spec.format("s[i]" + " and s[i]" * 50)).forbids[0], bc.BoolConst(True))

    def test_equality_checks_both_thresholds_before_building(self):
        # == 6 of 12 copies of 400 tokens: at least 6 and at least 7 are 462 * 12 * 400 = 2,217,600 each.
        calls = []
        orig = bc._ExprParser._at_least

        def spy(self, bs, ws, m):
            calls.append(m)
            return orig(self, bs, ws, m)

        spec = bmc("set s : 0..11\nforbid count(i in s: not s[i]" + " and s[i]" * 199 + ") == 6\n", 1)  # 400 tokens
        with mock.patch.object(bc._ExprParser, "_at_least", spy):
            with self.assertRaisesRegex(bc.XrySpecError, self.EXPANSION):
                parse(spec)
            self.assertEqual(calls, [])
            parse(spec.replace("== 6", "== 1"))  # 12 * 400 + 11 * 12 * 400 fits
            self.assertEqual(calls, [1, 2])

    def test_clause_estimate_counts_quantified_formulas_at_its_own_limit(self):
        # Separate from the 4,000,000-token expansion cap: with #128's 250,000-clause estimate, one action
        # `count == 7 => count == 8` over 16 keys (well under the expansion cap) is over the estimate, in B.
        self.assertEqual(bc.MAX_CLAUSES_PER_TRANSITION, 250_000)
        text = bmc("set m : 0..{}\naction a: count(k in m: m[k]) == 7 => count(k in m: next.m[k]) == 8\n"
                   "forbid false\n", 1)
        with self.assertRaisesRegex(bc.XrySpecError, r"more than 250000 CNF clauses per transition.*B=\d+"):
            parse(text.format(15))
        parse(text.format(13))

    @_until_expr_depth_limit
    def test_deep_parentheses_inside_quantifiers_are_a_spec_error(self):
        # 16 quantifiers with 10 parentheses each: within the quantifier depth limit, rejected by the
        # expression-depth limit (#126), never a RecursionError.
        expr = "".join(f"forall(i{i} in s: " + "(" * 10 for i in range(16)) + "s[a]" + ")" * (11 * 16)
        with self.assertRaises(bc.XrySpecError):
            parse(bmc("set s : a\nforbid " + expr + "\n", 1))


def folded_work_spec(keys: int, siblings: bool = False) -> str:
    """Codex review 3: a `count(...) >= 0` over copies that are `count(j in s: s[j]) >= 8` folds to `true`,
    but building its copies is the work. Over 17 keys each copy is C(17, 8) * 8 = 194,480 tokens and the
    middle count 17 * 194,480 = 3,306,160; two of them (two `forall` copies, or two siblings) are 6,612,320.
    Over 16 keys: 16 * C(16, 8) * 8 = 1,647,360, two of them 3,294,720."""
    mid = "count(i in s: count(j in s: s[j]) >= 8) >= 0"
    expr = f"{mid} and {mid}" if siblings else f"forall(u in t: {mid})"
    return bmc(f"set s : 1..{keys}\nset t : a | b\nforbid {expr}\n", 1)


class ReviewRound3Test(unittest.TestCase):
    """Codex review of 1b01e89."""

    EXPANSION = "Quantifiers in `forbid` expand to more than 4000000 terms"

    def test_folded_counts_are_charged_for_the_whole_formula(self):
        for siblings in (False, True):
            with self.subTest(siblings=siblings):
                with self.assertRaisesRegex(bc.XrySpecError, self.EXPANSION):
                    parse(folded_work_spec(17, siblings))
                self.assertEqual(parse(folded_work_spec(16, siblings)).forbids[0],
                                 bc.AndNode((bc.BoolConst(True), bc.BoolConst(True))))


class ContextualKeywordTest(unittest.TestCase):
    def test_variables_named_like_keywords_keep_working(self):
        text = bmc("var count\nvar forall\nint exists 0..3\nvar in\nset s : a | b\n"
                   "init not count and not forall and exists == 0 and not in\n"
                   "action t: not count => next.count and next.exists == exists + 1 and next.in\n"
                   "forbid count and forall or exists > 2 or (count) and in\n")
        spec = parse(text)
        self.assertEqual([d.name for d in spec.decls][:4], ["count", "forall", "exists", "in"])
        # ... and the keyword is still a quantifier when the header follows.
        spec = parse(text.replace("forbid ", "forbid count(k in s: s[k]) == 2 or forall(k in s: s[k]) or "))
        self.assertIsInstance(spec.forbids[0], bc.OrNode)
        with self.assertRaisesRegex(bc.XrySpecError, "Undeclared variable 'forall'"):
            parse(bmc("set s : a\nforbid forall\n"))


@requires_cadical
@requires_kernel
class EndToEndTest(unittest.TestCase):
    def check(self, text: str, *extra: str):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "spec.xry"
            p.write_text(text)
            return run_cli("check", *extra, str(p))

    # Design §3.4 example: from all-false, an action whose effect is `count(k in m: next.m[k]) >= 0`
    # leaves every cell free, so `forbid m[a]` is violable in one step.
    REVIEW_EXAMPLE = bmc("map m : a | b -> bool = false\naction t: true => count(k in m: next.m[k]) >= 0\n"
                         "forbid m[a]\n", 1)

    def test_review_example_is_a_violation(self):
        r = self.check(self.REVIEW_EXAMPLE, "--json")
        rec = json.loads(r.stdout)["results"][0]
        self.assertEqual(rec["status"], "VIOLATION", r.stdout + r.stderr)
        self.assertNotIn("@", r.stdout)
        # Writing the cells explicitly is the same; keeping them gives VERIFIED.
        self.assertEqual(result_line(self.check(self.REVIEW_EXAMPLE.replace(
            "count(k in m: next.m[k]) >= 0", "next.m[a] or not next.m[a]")).stdout), "VIOLATION")
        self.assertEqual(result_line(self.check(self.REVIEW_EXAMPLE.replace(
            "count(k in m: next.m[k]) >= 0", "true")).stdout), "VERIFIED")

    LOCKS = bmc("map locked : alice | bob | carol -> bool = false\n"
                "action lock(k in locked): count(j in locked: locked[j]) <= {cap} => next.locked[k]\n"
                "action unlock(k in locked): locked[k] => not next.locked[k]\n"
                "invariant count(j in locked: locked[j]) <= 1\n", 4)

    def test_count_guard_verdicts_and_trace_check_round_trip(self):
        self.assertEqual(result_line(self.check(self.LOCKS.format(cap=0)).stdout), "VERIFIED")
        bad = self.LOCKS.format(cap=1)
        r = self.check(bad, "--json")
        rec = json.loads(r.stdout)["results"][0]
        self.assertEqual(rec["status"], "VIOLATION", r.stdout + r.stderr)
        self.assertEqual(set(rec["trace"]["initial"]), {"locked[alice]", "locked[bob]", "locked[carol]"})
        self.assertNotIn("@", r.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.xry"
            spec.write_text(bad)
            cex = Path(tmp) / "cex.txt"
            cex.write_text(run_cli("check", str(spec)).stdout)
            r = run_xiryu("trace", "check", str(spec), "--from-cex", str(cex))
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("PROPERTY_VIOLATED", r.stdout)

            def state(*on):
                return {f"locked[{c}]": c in on for c in ("alice", "bob", "carol")}

            steps = [{"state": state()}, {"state": state("bob"), "action": "lock(bob)"},
                     {"state": state("bob", "carol")}]
            tj = Path(tmp) / "t.json"
            tj.write_text(json.dumps({"steps": steps}))
            rep = json.loads(run_xiryu("trace", "check", "--json", str(spec), str(tj)).stdout)
            self.assertEqual(rep["status"], "PROPERTY_VIOLATED")
            self.assertEqual([s["action"] for s in rep["steps"]], [None, "lock(bob)", "lock(carol)"])
            # With the guard `count <= 0`, the second lock is not a step of the spec.
            spec.write_text(self.LOCKS.format(cap=0))
            r = run_xiryu("trace", "check", str(spec), str(tj))
            self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
            self.assertNotIn("@", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
