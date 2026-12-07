"""Seeded random generator of small `.xry` specs.

Covers every syntactic form listed in the DSL docs:
  directives: mode bmc|induction|ltl|ltl_complete, steps, var, enum, int, init, rule,
              trans, action, forbid, eventually, always_eventually, fair, weak_fair,
              strong_fair
  expressions: a recursive generator (`_expr`) over literals, `true`/`false`,
              `unchanged(...)`, `not`, `and`, `or`, `->`, `<->`, n-ary chains, nested
              and redundant parentheses and unparenthesised mixed operators (the
              documented precedence not > and > or > -> > <->, `->` right-assoc, `<->`
              left-assoc decides their meaning). It is used in every expression position:
              init, rule, trans, action guards and effects, forbid, eventually,
              always_eventually (also `a -> b -> c`, split at the top-level `->`), and
              fairness (`fair <expr>`, `weak_fair/strong_fair <enabled> -> <taken>`).
  literals: x, not x, next.x, not next.x, e==v, e!=v, next.e==v (and int i==k)

Spec families
  random      random declarations and expressions; actions in ~40% (with extra `trans`
              lines in half of those)
  structured  depth-sensitive counter skeleton (bad states at exact depths)
  graph       ltl / ltl_complete only: ring and hub-and-spoke graphs over `enum p`
              whose fair counterexamples are figure-8 cycles with >= 2 fairness
              obligations (they exercise the product monitor / fairness-phase bits of
              the ltl_complete simple-path check), optionally with an escape state `Z`
              whose self-loop is a fair run that satisfies the property, so that the
              fair-run (non-vacuity) check passes at small bounds

Vacuity: a spec whose init + rules are contradictory, or (ltl / ltl_complete) that has no
fair lasso with exactly `steps` transitions, is VACUOUS. Such specs are kept only with
probability VACUOUS_KEEP per attempt (otherwise a new spec is drawn), so that both
VACUOUS paths stay covered without wasting most of the run on them. The check uses the
reference semantics (reference.py), never the compiler.

Declarations also cover signed / all-negative int ranges, names that the old
`name__value` mangling made collide (tag `collide`), and, tagged `invalid`,
duplicate enum members, redeclarations (also across kinds), empty enums / ranges,
reserved words as names or enum values, control / line-separator characters, and
directives in the wrong mode (both sides must reject those). Tag `crlf`: a valid
spec written with CRLF line ends.

Every spec i of gen_many(seed, ...) is drawn from its own RNG, so specs can be generated
in worker processes (`spec_at`).
"""
from __future__ import annotations

import posixpath
import random
import re

import reference as ref

MODES = ("bmc", "induction", "ltl", "ltl_complete")
VACUOUS_KEEP = 0.1
_RANK = {"atom": 0, "and": 1, "or": 2, "->": 3, "<->": 4}


INT_NAMES = ("n", "m", "k")
STATE_BUDGET = 256       # explicit states of the reference model (it is O(states^2))
INT_CMP_CAP = 4096       # documented MAX_INT_CMP_PRODUCT; generated comparisons stay within it


class _Vars:
    """Declarations. `collide=True` adds spellings that the old `name__value` string
    mangling mapped to one CNF variable: enums `c = _x | y` and `c_ = x | z` (both
    `c___x`), a bool `c___x`, and a bool spelled like an expanded enum/int atom
    (`e__red` / `n__0`). There are 0-3 int variables (`n`, `m`, `k`) with small, possibly
    signed or all-negative ranges; the number of bools is cut so that the explicit state
    space stays within STATE_BUDGET."""

    def __init__(self, rng: random.Random, collide: bool = False):
        self.enums: list[tuple[str, list]] = []
        self.ints: list[tuple[str, list]] = []
        if rng.random() < 0.5:
            vals_e = ["red", "green", "blue"][: rng.randint(2, 2 if collide else 3)]
            self.enums.append(("e", vals_e))
            if not collide and rng.random() < 0.45:
                self.enums.append(("e2", list(vals_e)))
        if rng.random() < 0.55:
            n_ints = 1 if collide else rng.choice((1, 1, 2, 2, 3))
            for name in INT_NAMES[:n_ints]:
                lo = rng.randint(-4, 2)
                size = rng.randint(2, (3 if collide else 5) if n_ints == 1 else (4 if n_ints == 2 else 3))
                self.ints.append((name, list(range(lo, lo + size))))
        n_bools = 1 if collide else rng.randint(1, 4)
        while n_bools > 1 and self.n_states(n_bools) > STATE_BUDGET:
            n_bools -= 1
        self.bools = [f"b{i}" for i in range(n_bools)]
        if collide:
            self.enums += [("c", ["_x", "y"]), ("c_", ["x", "z"])]
            self.bools.append("c___x")
            if self.enums[0][0] == "e":
                self.bools.append(f"e__{rng.choice(self.enums[0][1])}")
            elif self.ints and self.ints[0][1][0] >= 0:
                self.bools.append(f"n__{rng.choice(self.ints[0][1])}")

    def n_states(self, n_bools: int) -> int:
        out = 2 ** n_bools
        for _, vals in self.enums + self.ints:
            out *= len(vals)
        return out

    def names(self) -> list[str]:
        return self.bools + [n for n, _ in self.enums] + [n for n, _ in self.ints]

    def decls(self) -> list[str]:
        out = [f"var {b}" for b in self.bools]
        for name, vals in self.enums:
            out.append(f"enum {name} = {' | '.join(vals)}")
        for name, vals in self.ints:
            out.append(f"int {name} {vals[0]}..{vals[-1]}")
        return out


# ------------------------------------------------------------ bounded-int arithmetic
def _int_const(rng) -> tuple[str, int]:
    c = rng.randint(-3, 4)
    return (f"-{-c}" if c < 0 else str(c)), c


def _int_expr(rng, V: _Vars, nxt: bool, depth: int, keys: set, terms: int | None = None) -> str:
    """Sum/difference of 1-3 terms (left-assoc). A term is an int variable (`next.` too if
    `nxt`), a constant (negative ones are written `-2`) or a parenthesised sub-expression.
    `keys` collects the (is_next, name) variables used."""
    parts = []
    for i in range(terms or rng.choice((1, 1, 1, 2, 2, 3))):
        r = rng.random()
        if depth > 0 and r < 0.15:
            sub = _int_expr(rng, V, nxt, depth - 1, keys, rng.choice((1, 2, 2)))
            term = f"({sub})" if rng.random() < 0.9 else f"(({sub}))"
        elif r < 0.65 or not parts:
            name = rng.choice(V.ints)[0]
            is_next = nxt and rng.random() < 0.4
            keys.add((is_next, name))
            term = ("next." if is_next else "") + name
        else:
            term = _int_const(rng)[0]
        if parts:
            parts.append(rng.choice(("+", "-")))
        parts.append(term)
    return " ".join(parts)


def _cmp_product(V: _Vars, keys: set) -> int:
    sizes = dict(V.ints)
    out = 1
    for _, name in keys:
        out *= len(sizes[name])
    return out


def _int_cmp(rng, V: _Vars, nxt: bool, lead_next: bool = False, op: str | None = None) -> str:
    """A bounded-integer comparison. `lead_next`: the text starts with `next.<int var>`
    (for call sites that build effects such as `next.n == m - n + 1`). Forms:
    var OP const, var OP var, expr OP expr (both sides arbitrary +/-), constants on
    either side; the multi-variable product stays within INT_CMP_CAP."""
    op_fixed = op
    for _ in range(20):
        keys: set = set()
        op = op_fixed or rng.choice(("==", "==", "!=", "!=", "<", "<=", ">", ">="))
        name, vals = rng.choice(V.ints)
        r = rng.random()
        if lead_next or (nxt and r < 0.25):
            # `next.v OP f(...)`: functional updates (the == / != two-variable shortcut when f
            # has one other variable) and general relations
            keys.add((True, name))
            lhs = f"next.{name}"
            rhs = _int_expr(rng, V, nxt and rng.random() < 0.3, 1, keys)
        elif r < 0.45:
            # `v OP c`; direct bare-var vs out-of-range constant is a spec error -> stay inside `vals`
            is_next = nxt and rng.random() < 0.3
            keys.add((is_next, name))
            lhs = ("next." if is_next else "") + name
            c = rng.choice(vals)
            rhs = f"-{-c}" if c < 0 else str(c)
            if rng.random() < 0.25:  # constant on the left: `2 > n`, `-1 == n`
                lhs, rhs = rhs, lhs
        else:
            lhs = _int_expr(rng, V, nxt, 1, keys)
            rhs = _int_expr(rng, V, nxt, 1, keys) if rng.random() < 0.6 else _int_const(rng)[0]
            lhs_core = lhs.strip("() ").replace("next.", "")
            if rhs.lstrip("-").isdigit() and lhs_core in dict(V.ints) and "+" not in lhs and "-" not in lhs:
                c = rng.choice(dict(V.ints)[lhs_core])
                rhs = f"-{-c}" if c < 0 else str(c)
        if keys and _cmp_product(V, keys) <= INT_CMP_CAP:
            return f"{lhs} {op} {rhs}"
    name, vals = V.ints[0]
    return f"{'next.' if lead_next else ''}{name} >= {vals[0]}"


def _atom(rng, V: _Vars, allow_next: bool) -> str:
    same_enum_pairs = [
        (n1, n2)
        for i, (n1, v1) in enumerate(V.enums)
        for j, (n2, v2) in enumerate(V.enums)
        if v1 == v2 and (i != j or allow_next)
    ]
    choices = (
        ["bool"] * 3
        + ["bool_eq"] * (2 if len(V.bools) >= 2 or (V.bools and allow_next) else 0)
        + ["enum"] * (2 * len(V.enums))
        + ["enum_eq"] * (2 if same_enum_pairs else 0)
        + ["int"] * (3 if V.ints else 0)
    )
    kind = rng.choice(choices)
    if kind == "int":
        return _int_cmp(rng, V, allow_next)
    if kind == "bool_eq":
        b1 = rng.choice(V.bools)
        b2 = rng.choice(V.bools)
        n1 = "next." if allow_next and rng.random() < 0.5 else ""
        n2 = "next." if allow_next and rng.random() < 0.5 else ""
        op = "==" if rng.random() < 0.55 else "!="
        sep = " " if rng.random() < 0.7 else ""
        return f"{n1}{b1}{sep}{op}{sep}{n2}{b2}"
    if kind == "enum_eq":
        e1, e2 = rng.choice(same_enum_pairs)
        n1 = "next." if allow_next and rng.random() < 0.5 else ""
        n2 = "next." if allow_next and rng.random() < 0.5 else ""
        op = "==" if rng.random() < 0.55 else "!="
        sep = " " if rng.random() < 0.7 else ""
        return f"{n1}{e1}{sep}{op}{sep}{n2}{e2}"
    nxt = "next." if allow_next and rng.random() < 0.5 else ""
    if kind == "bool":
        return nxt + rng.choice(V.bools)
    name, vals = rng.choice(V.enums)
    op = "==" if rng.random() < 0.75 else "!="
    return f"{nxt}{name}{op}{rng.choice(vals)}"


def _next_atom(rng, V: _Vars) -> str:
    """An atom about the next state that starts with `next.` (effects such as
    `next.b0`, `next.e==red`, `next.n == n + m - 1`)."""
    if V.ints and rng.random() < 0.4:
        return _int_cmp(rng, V, True, lead_next=True)
    return "next." + _atom(rng, V, False) if not V.ints else "next." + _bool_or_enum_atom(rng, V)


def _bool_or_enum_atom(rng, V: _Vars) -> str:
    if V.enums and rng.random() < 0.4:
        name, vals = rng.choice(V.enums)
        return f"{name}{'==' if rng.random() < 0.75 else '!='}{rng.choice(vals)}"
    return rng.choice(V.bools)


def _lit(rng, V, allow_next) -> str:
    a = _atom(rng, V, allow_next)
    return f"not {a}" if rng.random() < 0.35 else a


def _conj(rng, V, allow_next, n=None) -> str:
    return " and ".join(_lit(rng, V, allow_next) for _ in range(n or rng.randint(1, 3)))


def _disj(rng, V, allow_next, n=None) -> str:
    return " or ".join(_lit(rng, V, allow_next) for _ in range(n or rng.randint(1, 3)))


def _unchanged(rng, V) -> str:
    names = V.names()
    return f"unchanged({', '.join(rng.sample(names, k=rng.randint(1, min(2, len(names)))))})"


def _leaf(rng, V, nxt) -> str:
    r = rng.random()
    if r < 0.06:
        return rng.choice(("true", "false"))
    if nxt and r < 0.15:
        return _unchanged(rng, V)
    return _lit(rng, V, nxt)


def _expr2(rng, V, nxt: bool, depth: int) -> tuple[str, str]:
    """Random expression and its loosest top-level (unparenthesised) operator."""
    if depth <= 0 or rng.random() < 0.2:
        return _leaf(rng, V, nxt), "atom"
    r = rng.random()
    if r < 0.14:
        sub, top = _expr2(rng, V, nxt, depth - 1)
        if top == "atom" and rng.random() < 0.4:
            return f"not {sub}", "atom"  # `not x`, `not not x`, `not true`, `not unchanged(..)`
        return f"not ({sub})", "atom"
    op = rng.choice(("and", "and", "or", "or", "->", "<->"))
    parts, top = [], op
    for _ in range(2 if rng.random() < 0.7 else 3):
        sub, stop = _expr2(rng, V, nxt, depth - 1)
        if stop != "atom" and rng.random() < 0.55:
            sub, stop = f"({sub})", "atom"
        elif rng.random() < 0.04:
            sub, stop = f"(({sub}))" if rng.random() < 0.5 else f"({sub})", "atom"
        if _RANK[stop] > _RANK[top]:
            top = stop
        parts.append(sub)
    return f" {op} ".join(parts), top


def _expr(rng, V, nxt: bool, lo: int = 0, hi: int = 2) -> str:
    return _expr2(rng, V, nxt, rng.randint(lo, hi))[0]


def _imp_sides(rng, V, nxt_left: bool, nxt_right: bool, hi: int = 2) -> str:
    """`<lhs> -> <rhs>` whose top-level operator is the written `->` (always_eventually,
    weak_fair/strong_fair). An unparenthesised `->` on the left is kept sometimes:
    `a -> b -> c` is a -> (b -> c), so the split happens at the first `->`."""
    lhs, ltop = _expr2(rng, V, nxt_left, rng.randint(0, hi))
    rhs, rtop = _expr2(rng, V, nxt_right, rng.randint(0, hi))
    if ltop == "<->" or (ltop == "->" and rng.random() < 0.7):
        lhs = f"({lhs})"
    if rtop == "<->":
        rhs = f"({rhs})"
    return f"{lhs} -> {rhs}"


def _trans_expr(rng, V) -> str:
    # bias toward the idiomatic `cur -> next...` / `next... -> cur` shapes
    r = rng.random()
    if r < 0.25:
        return f"{_conj(rng, V, False)} -> {_disj(rng, V, True)}"
    if r < 0.35:
        lhs = " and ".join(_next_atom(rng, V) if rng.random() < 0.8 else _lit(rng, V, True)
                           for _ in range(rng.randint(1, 2)))
        return f"{lhs} -> {_disj(rng, V, False)}"
    if r < 0.55:
        return f"{_expr(rng, V, False, 0, 2)} -> {_expr(rng, V, True, 1, 2)}"
    return _expr(rng, V, True, 1, 3)


def _fairness(rng, V, action_names, lines, tags):
    for _ in range(rng.choice((1, 1, 1, 2, 2, 3))):
        tags.add("fair")
        fkw = rng.choice(["fair", "weak_fair", "strong_fair"])
        if action_names and rng.random() < 0.5:
            lines.append(f"{fkw} {rng.choice(action_names)}")
        elif fkw == "fair":
            lines.append(f"fair {_expr(rng, V, True, 0, 2)}")
        else:
            lines.append(f"{fkw} {_imp_sides(rng, V, False, True, 1)}")


def _trailing_comment(rng, tags: set) -> str:
    if rng.random() >= 0.18:
        return ""
    tags.add("comment")
    return rng.choice((" # note", " # a == b -> c", "\t# forbid: x => y", " #"))


def _maybe_add_havoc(rng, V: _Vars, eff: str, tags: set) -> str:
    if rng.random() >= 0.3:
        return eff
    # Avoid variables mentioned in `unchanged(...)` inside `eff` (that conflict is a spec error).
    unch = set()
    for m in re.finditer(r"\bunchanged\(([^)]*)\)", eff):
        for piece in m.group(1).split(","):
            unch.add(piece.strip())
    candidates = [nm for nm in V.names() if nm not in unch]
    if not candidates:
        return eff
    tags.add("havoc")
    chosen = rng.sample(candidates, k=rng.randint(1, min(2, len(candidates))))
    h = f"havoc({', '.join(chosen)})"
    r = rng.random()
    if r < 0.25:
        return h
    if r < 0.65:
        return f"({eff}) and {h}"
    return f"{h} and ({eff})"


def _random_body(rng, V, mode, steps, lines, tags):
    use_actions = rng.random() < 0.45
    action_names = []
    if use_actions:
        tags.add("actions")
        for ai in range(rng.choice((1, 2, 2, 3, 3))):
            aname = f"act_{ai}"
            action_names.append(aname)
            g = rng.random()
            guard = "true" if g < 0.2 else (_lit(rng, V, False) if g < 0.45 else _expr(rng, V, False, 1, 2))
            if V.ints and rng.random() < 0.45:
                # integer update(s): `next.n == m - n + 1 and next.m != n`, optionally with a bool
                eff = " and ".join(
                    _int_cmp(rng, V, True, lead_next=True, op=rng.choice(("==", "==", "==", "!=", "<=", ">")))
                    for _ in range(rng.choice((1, 1, 2))))
                if rng.random() < 0.3:
                    eff = f"{eff} and {_lit(rng, V, True)}"
            elif rng.random() < 0.3:
                eff = _next_atom(rng, V)
                if rng.random() < 0.4:
                    eff = f"{eff} and {_next_atom(rng, V)}"
            else:
                eff = _expr(rng, V, True, 0, 3)
            eff = _maybe_add_havoc(rng, V, eff, tags)
            lines.append(f"action {aname}: {guard} => {eff}" + _trailing_comment(rng, tags))
    for _ in range(rng.randint(0, 2)):
        lines.append(f"init {_expr(rng, V, False, 0, 2)}" + _trailing_comment(rng, tags))
    for _ in range(rng.choice((0, 0, 1, 1, 2))):
        rkw = "assume" if rng.random() < 0.5 else "rule"
        if rkw == "assume":
            tags.add("assume")
        lines.append(f"{rkw} {_expr(rng, V, False, 1, 2)}" + _trailing_comment(rng, tags))
    n_trans = rng.choice((0, 1, 1, 2)) if use_actions and rng.random() < 0.5 else (0 if use_actions else rng.randint(0, 4))
    for _ in range(n_trans):
        lines.append(f"trans {_trans_expr(rng, V)}" + _trailing_comment(rng, tags))
    if mode in ("bmc", "induction"):
        for _ in range(rng.choice((1, 1, 1, 2))):
            p_expr = _conj(rng, V, False) if rng.random() < 0.3 else _expr(rng, V, False, 1, 3)
            if rng.random() < 0.45:
                tags.add("invariant")
                lines.append(f"invariant {p_expr}" + _trailing_comment(rng, tags))
            else:
                lines.append(f"forbid {p_expr}" + _trailing_comment(rng, tags))
    else:
        k = rng.random()
        if k < 0.45 or k >= 0.9:
            lines.append(f"eventually {_disj(rng, V, False) if rng.random() < 0.3 else _expr(rng, V, False, 1, 2)}"
                         + _trailing_comment(rng, tags))
        if k >= 0.45:
            lines.append(f"always_eventually {_imp_sides(rng, V, False, False, 2)}" + _trailing_comment(rng, tags))
        if rng.random() < 0.45:
            _fairness(rng, V, action_names, lines, tags)


def _structured_body(rng, V, mode, lines, tags):
    # depth-sensitive skeleton: counter from lo, increments (optionally stuttering),
    # monotone latches; makes bad states appear at exact depths.
    tags.add("structured")
    vals = V.ints[0][1]
    lines.append(f"init n=={vals[0]}")
    stutter = rng.random() < 0.5
    for a, b in zip(vals, vals[1:]):
        rhs = f"next.n=={a} or next.n=={b}" if stutter else f"next.n=={b}"
        lines.append(f"trans n=={a} -> {rhs}")
    if rng.random() < 0.7:
        lines.append(f"trans n=={vals[-1]} -> next.n=={vals[-1]}")
    for b in V.bools:
        r = rng.random()
        if r < 0.3:
            lines.append(f"trans {b} -> next.{b}")
        elif r < 0.5:
            lines.append(f"init not {b}")
        elif r < 0.65:
            # never rises: true only if it already was (not 1-inductive for `forbid b`
            # without the safe-prefix assumption of the inductive step)
            lines.append(f"trans next.{b} -> {b}")
            if mode == "induction" and rng.random() < 0.5:
                lines.append(f"init not {b}")
                lines.append(f"forbid {b}")
    if rng.random() < 0.5:
        lines.append(f"init {_expr(rng, V, False, 0, 2)}")
    if rng.random() < 0.3:
        lines.append(f"trans {_expr(rng, V, True, 1, 2)}")
    if mode in ("bmc", "induction"):
        for _ in range(rng.choice((1, 1, 1, 2))):
            if rng.random() < 0.6:
                extra = f" and {_expr(rng, V, False, 0, 1)}" if rng.random() < 0.4 else ""
                lines.append(f"forbid n=={rng.choice(vals[1:])}{extra}")
            else:
                lines.append(f"forbid {_expr(rng, V, False, 0, 2)}")
    else:
        if rng.random() < 0.5:
            lines.append(f"eventually n=={rng.choice(vals)} or {_expr(rng, V, False, 0, 1)}")
        else:
            lines.append(f"always_eventually {_imp_sides(rng, V, False, False, 1)}")
        if rng.random() < 0.3:
            _fairness(rng, V, [], lines, tags)


def _arith_body(rng, V, mode, lines, tags):
    """Integer machine: actions whose effects are integer updates (`next.n == n - m + 1`,
    `next.m != n`, `next.k <= k + 1`), integer guards, initial values and integer
    properties. Reachability then depends on the encoding of the updates: out-of-range
    results (no wrap-around), the two-variable ==/!= shortcut, the general multi-variable
    lowering and the automatic frame of variables written only inside arithmetic."""
    tags.add("arith")
    init = []
    for name, vals in V.ints:
        if rng.random() < 0.8:
            c = rng.choice(vals)
            init.append(f"{name} == {c}" if rng.random() < 0.7 else f"{name} <= {c}")
    if rng.random() < 0.5:
        init.append(_lit(rng, V, False))
    if init:
        lines.append("init " + " and ".join(init))
    names = []
    for ai in range(rng.randint(2, 4)):
        aname = f"a{ai}"
        names.append(aname)
        g = rng.random()
        guard = "true" if g < 0.15 else (_int_cmp(rng, V, False) if g < 0.7 else _expr(rng, V, False, 0, 1))
        targets = rng.sample(V.ints, k=rng.randint(1, min(2, len(V.ints))))
        effs = []
        for name, _ in targets:
            keys = {(True, name)}
            rhs = _int_expr(rng, V, False, 1, keys)
            op = rng.choice(("==", "==", "==", "==", "!=", "<=", ">"))
            effs.append(f"next.{name} {op} {rhs}")
        if rng.random() < 0.3:
            effs.append(_lit(rng, V, True))
        lines.append(f"action {aname}: {guard} => {_maybe_add_havoc(rng, V, ' and '.join(effs), tags)}")
    if rng.random() < 0.4:
        rkw = "assume" if rng.random() < 0.5 else "rule"
        if rkw == "assume":
            tags.add("assume")
        lines.append(f"{rkw} {_int_cmp(rng, V, False)}")
    if mode in ("bmc", "induction"):
        for _ in range(rng.choice((1, 1, 2))):
            p_expr = _int_cmp(rng, V, False) + (f" and {_lit(rng, V, False)}" if rng.random() < 0.2 else "")
            if rng.random() < 0.4:
                tags.add("invariant")
                lines.append(f"invariant {p_expr}")
            else:
                lines.append(f"forbid {p_expr}")
    else:
        if rng.random() < 0.5:
            lines.append(f"eventually {_int_cmp(rng, V, False)}")
        else:
            lines.append(f"always_eventually {_int_cmp(rng, V, False)} -> {_int_cmp(rng, V, False)}")
        if rng.random() < 0.5:
            _fairness(rng, V, names, lines, tags)


def _figure8_spec(rng, mode, tags) -> list[str]:
    """Hub H with k spokes A_i (H -> A_i -> H), a stem S_0 .. H and an escape state Z with
    a fair self-loop that satisfies the property. Every fair counterexample must visit
    several spokes, i.e. it is a figure-8 through H of 2*(#spokes required) transitions,
    so no fair counterexample lasso fits small bounds, and the longest simple path of
    system states (stem + 2) is shorter than the longest simple path of the product
    (system state x monitor x fairness phase). Bounds around that window separate a
    correct ltl_complete check (INCONCLUSIVE) from one that drops the product bits
    (VERIFIED although the property is violated)."""
    tags.update(("graph", "figure8", "fair"))
    k = rng.randint(2, 3)
    stem = rng.randint(0, 2)
    spokes = [f"A{i}" for i in range(k)]
    P = [f"S{i}" for i in range(stem)] + ["H"] + spokes + ["Z"]
    need = rng.sample(spokes, rng.randint(2, k))
    steps = stem + rng.randint(1, 2 * len(need) + 1)
    lines = ["# generated", f"mode {mode}", f"steps {steps}", "enum p = " + " | ".join(P), "var g"]
    lines.append(f"init p=={P[0]}" + (" or p==Z" if rng.random() < 0.3 else "") + (" and not g" if rng.random() < 0.7 else ""))
    for i in range(stem):
        lines.append(f"action s{i}: p==S{i} => next.p=={P[i + 1]}")
    for i, a in enumerate(spokes):
        lines.append(f"action go{i}: p==H => next.p=={a}")
        lines.append(f"action ret{i}: p=={a} => next.p==H" + rng.choice(["", "", "", " and next.g"]))
    lines.append("action toz: p==H => next.p==Z")
    lines.append("action zz: p==Z => true")
    for a in need:
        i = spokes.index(a)
        lines.append(rng.choice([f"fair p=={a} or p==Z", f"fair (p=={a} or p==Z)", f"strong_fair go{i}",
                                 f"strong_fair p==H -> next.p=={a}", f"weak_fair ret{i}"]))
    if rng.random() < 0.3:
        lines.append(rng.choice(["weak_fair toz", "fair p!=H or true", "strong_fair p==Z -> p==Z"]))
    goal = rng.choice(["p==Z", "p==Z", "g or p==Z"])
    if rng.random() < 0.5:
        lines.append(f"eventually {goal}")
    else:
        lines.append(f"always_eventually {rng.choice(['p==H', 'p!=Z', 'true'])} -> {goal}")
    return lines


def _graph_spec(rng, mode, tags) -> list[str]:
    """Ring / hub-and-spoke state graphs (enum p, var g) with >= 2 fairness constraints."""
    if mode == "ltl_complete" and rng.random() < 0.4 or rng.random() < 0.1:
        return _figure8_spec(rng, mode, tags)
    tags.add("graph")
    steps = rng.randint(1, 8)
    escape = rng.random() < 0.6
    acts: list[tuple[str, str]] = []  # (name, guard)
    body: list[str] = []

    def act(name, guard, eff):
        acts.append((name, guard))
        body.append(f"action {name}: {guard} => {eff}")

    if rng.random() < 0.5:
        n = rng.randint(3, 5)
        P = [f"P{i}" for i in range(n)]
        spokes = P[1:]
        hub = P[0]
        for i in range(n):
            if rng.random() < 0.85:
                act(f"r{i}", f"p=={P[i]}", f"next.p=={P[(i + 1) % n]}" + rng.choice(["", "", " and next.g", " and not next.g"]))
        for i in range(rng.randint(1, n)):
            guard = f"p=={rng.choice(P)}" + rng.choice(["", "", " and g", " and not g"])
            act(f"e{i}", guard, f"next.p=={rng.choice(P)}" + rng.choice(["", "", " and next.g", " and not next.g"]))
        start = P[0]
    else:
        k = rng.randint(2, 3)
        stem = rng.randint(0, 2)
        hub = "H"
        spokes = [f"A{i}" for i in range(k)]
        P = [f"S{i}" for i in range(stem)] + [hub] + spokes
        for i in range(stem):
            act(f"s{i}", f"p==S{i}", f"next.p=={P[i + 1]}")
        for i, a in enumerate(spokes):
            act(f"go{i}", "p==H", f"next.p=={a}")
            act(f"ret{i}", f"p=={a}", "next.p==H" + rng.choice(["", "", " and next.g"]))
        if rng.random() < 0.3:
            act("sg", f"p=={spokes[0]}", "next.g")
        start = P[0]
    if escape:
        P = P + ["Z"]
        act("toz", f"p=={hub}", "next.p==Z")
        act("zz", "p==Z", "true")
    lines = ["# generated", f"mode {mode}", f"steps {steps}", "enum p = " + " | ".join(P), "var g"]
    init = f"p=={start}" if not escape or rng.random() < 0.6 else f"(p=={start} or p==Z)"
    lines.append(f"init {init}" + (" and not g" if rng.random() < 0.8 else ""))
    lines += body
    names = [a for a, _ in acts]
    for _ in range(rng.choice((2, 2, 3, 3, 4))):
        tags.add("fair")
        q = rng.random()
        s = rng.choice(spokes)
        if escape:
            # constraints that the `zz` self-loop on Z satisfies
            if q < 0.35:
                body_f = f"fair p=={s} or p==Z"
            elif q < 0.55:
                body_f = f"weak_fair {rng.choice([a for a in names if a != 'zz'])}"
            elif q < 0.8:
                body_f = f"strong_fair {rng.choice([a for a in names if a != 'zz'])}"
            else:
                body_f = f"strong_fair p=={hub} -> next.p=={s}"
        else:
            if q < 0.35:
                body_f = f"fair p=={s}"
            elif q < 0.5:
                body_f = f"fair {rng.choice(names)}"
            elif q < 0.65:
                body_f = f"weak_fair {rng.choice(names)}"
            elif q < 0.85:
                body_f = f"strong_fair {rng.choice(names)}"
            else:
                body_f = f"strong_fair p=={hub} -> next.p=={s}"
        lines.append(body_f)
    goals = ["g", "p==Z", "(g or p==Z)"] if escape else ["g", f"p=={rng.choice(P)}", f"(g or p=={rng.choice(P)})"]
    for _ in range(rng.choice((1, 1, 2))):
        if rng.random() < 0.45:
            lines.append(f"eventually {rng.choice(goals)}")
        else:
            lines.append(f"always_eventually p=={hub} -> {rng.choice(goals + ['not g'])}")
    return lines


_CTRL = ["\x00", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x7f", "\x85", " ", " "]


def _invalid(rng, lines, V, mode, tags):
    # specs the docs make invalid; both sides must reject them
    tags.add("invalid")
    prop = "forbid" if mode in ("bmc", "induction") else "eventually"
    k = rng.randint(0, 21)
    b0 = V.bools[0] if V else "g"
    if k == 0:
        lines.append(f"init next.{b0}")
    elif k == 1:
        lines.append(f"rule {b0} -> next.{b0}")
    elif k == 2:
        lines.append(f"trans {b0} -> next.not {b0}")
    elif k == 3:  # property of another mode (docs: forbid/invariant for bmc/induction, eventually for ltl)
        lines.append(f"eventually {b0}" if mode in ("bmc", "induction") else rng.choice((f"forbid {b0}", f"invariant {b0}")))
    elif k == 4:
        lines[1] = "mode bcm"
    elif k == 5:  # no property at all
        lines[:] = [l for l in lines if l.split()[0] not in ("forbid", "invariant", "eventually", "always_eventually")]
    elif k == 6:  # duplicate enum member (would silently strengthen the model)
        lines.insert(3, "enum d = p | q | p")
    elif k == 7:  # redeclaration, also across kinds
        lines.insert(3, rng.choice([f"var {b0}", f"enum {b0} = p | q", f"int {b0} 0..1"]))
    elif k == 8:  # empty enum / empty int range
        lines.insert(3, rng.choice(["enum d =", "enum d = p |", "int d 1..0", "int d -1..-2"]))
    elif k == 9:
        lines.insert(3, rng.choice(["var not", "var next", "enum or = p | q", "var unchanged", "var havoc"]))
    elif k == 10:
        if mode in ("bmc", "induction"):
            lines.append(f"fair {b0}")
        else:
            lines.append(f"init unchanged({b0})")
    elif k == 11:
        lines.append(f"action bad_act: {b0} -> next.{b0}")
    elif k == 12:  # reserved word as an enum value
        kw = rng.choice(sorted(ref.KEYWORDS))
        lines.insert(3, rng.choice([f"enum d = p | {kw}", f"enum d = {kw} | q", f"enum d = {kw}"]))
    elif k == 13:  # a live directive hidden behind a control / separator character in a comment
        lines.insert(3, f"# note{rng.choice(_CTRL)}{prop} {b0}")
    elif k == 14:  # control character inside a directive line
        i = rng.randrange(1, len(lines))
        pos = rng.randrange(0, len(lines[i]))  # not at the end: a CR there would be a line end
        lines[i] = lines[i][:pos] + rng.choice(_CTRL + ["\r"]) + lines[i][pos:]
    elif k == 15:  # a lone CR in the middle of a line (only a CR right before LF is a line end)
        lines.append(f"init {b0}\r{prop} {b0}")
    elif k == 16:  # havoc in non-top-level-conjunct position inside action effect
        bad_eff = rng.choice((f"not havoc({b0})", f"next.{b0} or havoc({b0})", f"havoc({b0}) -> next.{b0}"))
        lines.append(f"action bad_hav: true => {bad_eff}")
    elif k == 17:  # havoc outside action effect
        lines.append(rng.choice((f"init havoc({b0})", f"assume havoc({b0})", f"trans havoc({b0})", f"action bad_hg: havoc({b0}) => next.{b0}")))
    elif k == 18:  # conflicting unchanged + havoc in action effect
        lines.append(f"action bad_uh: true => unchanged({b0}) and havoc({b0})")
    elif k == 19:  # assume with next. or empty assume/invariant
        lines.append(rng.choice((f"assume next.{b0}", "assume # empty", f"{prop} # empty")))
    elif k == 20:  # mismatched enum domain or cross-kind comparison
        if rng.random() < 0.5:
            lines.insert(3, "enum d_m1 = x | y")
            lines.insert(4, "enum d_m2 = x | z")
            lines.append(f"{prop} d_m1 == d_m2")
        else:
            lines.insert(3, "enum d_m1 = x | y")
            lines.append(f"{prop} {b0} == d_m1")
    else:  # out-of-range direct int comparison (both LHS and RHS constant forms)
        lines.insert(3, "int d_oob 0..1")
        lines.append(rng.choice((f"{prop} 2 == d_oob", f"{prop} d_oob < -1", f"{prop} -1 <= d_oob")))


def _build(rng: random.Random, probes: bool, mode: str | None) -> tuple[str, dict]:
    tags: set = set()
    mode = mode or rng.choice(MODES)
    V = None
    if mode in ("ltl", "ltl_complete") and rng.random() < (0.4 if mode == "ltl_complete" else 0.25):
        lines = _graph_spec(rng, mode, tags)
    else:
        collide = rng.random() < 0.15
        V = _Vars(rng, collide)
        if collide:
            tags.add("collide")
        steps = rng.randint(0, 4) if mode == "bmc" else rng.randint(1, 4)
        structured = rng.random() < 0.3
        arith = not structured and V.ints and rng.random() < 0.3
        if structured and not V.ints:
            lo = rng.randint(-2, 0)
            V.ints.append(("n", list(range(lo, lo + rng.randint(2, 4)))))
        lines = ["# generated", f"mode {mode}", f"steps {steps}"] + V.decls()
        if structured:
            _structured_body(rng, V, mode, lines, tags)
        elif arith:
            _arith_body(rng, V, mode, lines, tags)
        else:
            _random_body(rng, V, mode, steps, lines, tags)
    if probes and rng.random() < 0.05:
        _invalid(rng, lines, V, mode, tags)
    sep = "\n"
    if "invalid" not in tags and rng.random() < 0.03:
        tags.add("crlf")
        sep = "\r\n"
    return sep.join(lines) + sep, {"mode": mode, "tags": sorted(tags)}


def _vacuous(text: str) -> bool:
    spec = ref.parse_spec(text)
    rv = ref.verdicts(spec)
    return rv["vacuous"] or (spec.mode in ("ltl", "ltl_complete") and not rv["fair_run"])


INCLUDE_SHARE = 0.12
_INC_DIRS = ("", "", "lib/", "sub/", "sub/deep/")


def _inc_path(frm: str, to: str, rng) -> str:
    """`include` argument of file `to` as written in file `frm` (relative to frm's directory)."""
    r = posixpath.relpath(to, posixpath.dirname(frm) or ".")
    return "./" + r if not r.startswith("..") and rng.random() < 0.15 else r


def _include_tree(rng, text: str, meta: dict, probes: bool) -> tuple[str, dict]:
    """Split a generated spec over a tree of files: `main.xry` plus files in sub-directories,
    nested includes (`sub/f2.xry` includes `../lib/f3.xry`), repeated / diamond includes of
    files that are already complete (deduplicated by the documented semantics), and empty
    files. The depth-first expansion of the tree is exactly the original line sequence, so
    the semantics equal the single-file spec. Tagged `include`; with probes, sometimes made
    invalid (cycle, self-include, missing file, empty or commented `include` argument,
    a second `steps` in an included file)."""
    tags = set(meta["tags"]) | {"include"}
    lines = text.split("\n")[:-1]
    cr = "\r" if "crlf" in tags else ""
    files: dict[str, list[str]] = {"main.xry": []}
    parent: dict[str, str] = {}
    stack, done = ["main.xry"], []
    count = 0
    force_at = rng.randrange(len(lines))

    def include(frm: str, to: str):
        note = " # include note" if "invalid" not in tags and rng.random() < 0.25 else ""
        if note:
            tags.add("comment")
        files[frm].append(f"include {_inc_path(frm, to, rng)}{note}{cr}")

    def new_file() -> str:
        nonlocal count
        count += 1
        path = f"{rng.choice(_INC_DIRS)}f{count}.xry"
        files[path] = []
        parent[path] = stack[-1]
        include(stack[-1], path)
        return path

    for i, line in enumerate(lines):
        r = rng.random()
        if (r < 0.2 and len(files) < 8) or (i == force_at and len(files) == 1):
            stack.append(new_file())
        elif r < 0.35 and len(stack) > 1:
            done.append(stack.pop())
        if rng.random() < 0.03:  # an empty / comment-only file
            e = new_file()
            files[e] = rng.choice(([], ["# nothing here" + cr], ["", "  "]))
            done.append(e)
        if done and rng.random() < 0.1:  # diamond / repeated include: expands to nothing
            include(stack[-1], rng.choice(done))
        files[stack[-1]].append(line)
    while len(stack) > 1:
        done.append(stack.pop())
    if probes and "invalid" not in tags and rng.random() < 0.15:
        tags.add("invalid")
        sub = [f for f in files if f != "main.xry" and parent.get(f)]
        k = rng.randint(0, 5)
        if k == 0 and sub:  # cycle: a file includes one of its includers (or itself)
            f = rng.choice(sub)
            anc = [f]
            while anc[-1] in parent:
                anc.append(parent[anc[-1]])
            include(f, rng.choice(anc))
        elif k == 1:
            files[rng.choice(list(files))].append(f"include {rng.choice(_INC_DIRS)}missing.xry{cr}")
        elif k == 2:
            files[rng.choice(list(files))].append(rng.choice(("include", "include   ")) + cr)
        elif k == 3:
            f = rng.choice(list(files))
            if rng.random() < 0.7:
                # `#` inside include path without preceding whitespace must be rejected
                base_p = _inc_path(f, rng.choice(sub), rng) if sub else "x.xry"
                files[f].append(f"include {base_p}#frag.xry{cr}")
            else:
                files[f].append(f"include   # empty before comment{cr}")
        else:  # `steps` / `mode` at most once in the whole include tree
            f = rng.choice(sub) if sub else "main.xry"
            files[f].append((f"steps {rng.randint(0, 3)}" if k == 4 else f"mode {meta['mode']}") + cr)
    out = {path: "".join(l + "\n" for l in ls) for path, ls in files.items()}
    meta = dict(meta, tags=sorted(tags), files=out)
    return out["main.xry"], meta


def gen_spec(rng: random.Random, probes: bool = True, mode: str | None = None,
             includes: bool = True) -> tuple[str, dict]:
    """(text, meta). With `includes`, about INCLUDE_SHARE of the specs are multi-file:
    meta["files"] maps relative paths to file texts, `text` is `main.xry`; such a spec
    must be checked from files on disk (harness.classify(..., files=meta["files"]))."""
    for _ in range(8):
        text, meta = _build(rng, probes, mode)
        if "invalid" in meta["tags"] or not _vacuous(text) or rng.random() < VACUOUS_KEEP:
            break
    if includes and rng.random() < INCLUDE_SHARE:
        text, meta = _include_tree(rng, text, meta, probes)
    return text, meta


def spec_at(seed: int, index: int, probes: bool = True, mode: str | None = None,
            includes: bool = True) -> tuple[str, dict]:
    text, meta = gen_spec(random.Random(seed * 1_000_003 + index), probes, mode, includes)
    meta["index"] = index
    return text, meta


def gen_many(seed: int, count: int, probes: bool = True, mode: str | None = None, includes: bool = True):
    for i in range(count):
        yield spec_at(seed, i, probes, mode, includes)
