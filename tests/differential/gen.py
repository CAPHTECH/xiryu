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

Maps / sets (`maps=True`, tag `maps`; issue #119 Phase 1): declarations `map` / `set` with
bool / label / int values, int keys (negative ones too, written `m[07]`, `m[+7]`, `m[-0]`:
tag `keyspell`) and label keys (also `007 | 7`, two different cells), defaults (`= v`,
`= {a}`, `= {}`), indexed actions `action upd_0(k in m): ...` (tag `indexed`), whole-map
`unchanged(m)` / `havoc(m)` and cell `havoc(m[a])`, and with probes the invalid map forms
of the design (tag `invalid`). Without `maps=True` the generator draws exactly the same
random numbers as before, so existing seeds give the same specs.

Quantifiers (`maps=True, quants=True`, tag `quant`; issue #119 Phase 1b): `forall` / `exists` /
`count(q in m: ...) <op> c` in properties, `trans`, guards and effects (including the design 3.4
example `count(q in m: next.m[q]) >= 0`), nested quantifiers, and with probes the invalid
quantifier forms (tag `invalid`). Without `quants` the map specs are drawn exactly as before.
"""
from __future__ import annotations

import copy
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

    def clashes(self, name: str, unchanged: set) -> bool:
        """`havoc(name)` would conflict with one of the `unchanged(...)` names."""
        return name in unchanged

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
            lhs_ops = re.sub(r"\[[^\]]*\]", "", lhs)  # `-` inside a map key `m[-1]` is no operator
            if rhs.lstrip("-").isdigit() and lhs_core in dict(V.ints) and "+" not in lhs_ops and "-" not in lhs_ops:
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
    candidates = [nm for nm in V.names() if not V.clashes(nm, unch)]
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


def _build(rng: random.Random, probes: bool, mode: str | None, maps: bool = False,
           quants: bool = False, sym: bool = False) -> tuple[str, dict]:
    tags: set = set()
    mode = mode or rng.choice(MODES)
    V = None
    if maps:
        return _build_maps(rng, probes, mode, tags, quants, sym)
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
             includes: bool = True, maps: bool = False, quants: bool = False,
             sym: bool = False) -> tuple[str, dict]:
    """(text, meta). With `includes`, about INCLUDE_SHARE of the specs are multi-file:
    meta["files"] maps relative paths to file texts, `text` is `main.xry`; such a spec
    must be checked from files on disk (harness.classify(..., files=meta["files"])).
    With `maps`, every spec declares maps / sets (tag `maps`)."""
    for _ in range(8):
        text, meta = _build(rng, probes, mode, maps, quants, sym)
        if "invalid" in meta["tags"] or not _vacuous(text) or rng.random() < VACUOUS_KEEP:
            break
    if includes and rng.random() < INCLUDE_SHARE:
        text, meta = _include_tree(rng, text, meta, probes)
    return text, meta


def spec_at(seed: int, index: int, probes: bool = True, mode: str | None = None,
            includes: bool = True, maps: bool = False, quants: bool = False,
            sym: bool = False) -> tuple[str, dict]:
    text, meta = gen_spec(random.Random(seed * 1_000_003 + index), probes, mode, includes, maps, quants, sym)
    meta["index"] = index
    return text, meta


def gen_many(seed: int, count: int, probes: bool = True, mode: str | None = None, includes: bool = True,
             maps: bool = False, quants: bool = False, sym: bool = False):
    for i in range(count):
        yield spec_at(seed, i, probes, mode, includes, maps, quants, sym)


# ------------------------------------------------------------ finite maps / sets (issue #119)
_KEY_LABELS = (("alice", "bob"), ("alice", "bob", "carol"), ("007", "7"), ("a", "b"), ("x1", "007", "7"))
_KEY_RANGES = ((-1, 0), (-1, 1), (0, 1), (5, 6), (-2, -1), (0, 2), (7, 8))
_VAL_LABELS = (("idle", "busy"), ("idle", "busy", "done"))
_VAL_RANGES = ((0, 1), (-1, 1), (0, 2))
_MAP_NAMES = ("flag", "st", "cnt", "mem", "own")
BINDERS = ("k", "u", "who")


class _MapVars(_Vars):
    """Scalars plus 1-2 maps / sets. Every cell is also listed as a pseudo-variable (`flag[alice]`
    among the bools, `st[7]` among the enums, `cnt[-1]` among the ints), so the expression
    generator above writes cell reads, `next.` cells, cell comparisons, `unchanged(cell)` and
    `havoc(cell)`; names() also lists the whole maps (for `unchanged(m)` / `havoc(m)`)."""

    def __init__(self, rng: random.Random):
        self.enums, self.ints, self.bools = [], [], []
        self.maps: list[dict] = []
        for _ in range(rng.choice((1, 1, 2))):
            name = rng.choice([n for n in _MAP_NAMES if n not in [m["name"] for m in self.maps]])
            is_set = rng.random() < 0.25
            if rng.random() < 0.5:
                key_kind, keys = "label", list(rng.choice(_KEY_LABELS))
            else:
                lo, hi = rng.choice(_KEY_RANGES)
                key_kind, keys = "int", list(range(lo, hi + 1))
            r = rng.random()
            if is_set or r < 0.45:
                val_kind, vals = "bool", [False, True]
            elif r < 0.75:
                val_kind, vals = "enum", list(rng.choice(_VAL_LABELS))
            else:
                lo, hi = rng.choice(_VAL_RANGES)
                val_kind, vals = "int", list(range(lo, hi + 1))
            self.maps.append(dict(name=name, is_set=is_set, key_kind=key_kind, keys=keys,
                                  val_kind=val_kind, vals=vals, default=None))
        if len(self.maps) == 2 and rng.random() < 0.5:  # same key domain: `n[k]` with k bound to m
            self.maps[1]["keys"] = list(self.maps[0]["keys"])
            self.maps[1]["key_kind"] = self.maps[0]["key_kind"]
        self.scalar_bools = [f"b{i}" for i in range(rng.randint(0, 2))]
        self.scalar_enums = [("e", list(rng.choice(_VAL_LABELS)))] if rng.random() < 0.35 else []
        self.scalar_ints = [("n", list(range(0, rng.randint(2, 3))))] if rng.random() < 0.35 else []
        # the expression generator needs at least one bool (variable or cell)
        min_bools = 0 if any(m["val_kind"] == "bool" for m in self.maps) else 1
        if len(self.scalar_bools) < min_bools:
            self.scalar_bools = ["b0"]
        while self.n_states_total() > STATE_BUDGET:
            if len(self.scalar_bools) > min_bools:
                self.scalar_bools.pop()
            elif self.scalar_ints:
                self.scalar_ints.pop()
            elif self.scalar_enums:
                self.scalar_enums.pop()
            elif len(self.maps) > 1:
                self.maps.pop()
            else:
                self.maps[0]["keys"] = self.maps[0]["keys"][:2]
                self.maps[0]["vals"] = self.maps[0]["vals"][:2]
        for m in self.maps:
            r = rng.random()
            if r < 0.45:
                if m["is_set"]:
                    m["default"] = "{" + ", ".join(str(k) for k in rng.sample(m["keys"], rng.randint(0, len(m["keys"])))) + "}"
                elif m["val_kind"] == "bool":
                    m["default"] = rng.choice(("true", "false"))
                else:
                    m["default"] = str(rng.choice(m["vals"]))
        self._fill()

    def _fill(self, bind: tuple[str, str] | None = None):
        """(Re)build the pseudo-variable lists; with bind = (binder, map) the cells of maps whose
        key domain equals the bound map's are added as `n[binder]` too."""
        self.bools = list(self.scalar_bools)
        self.enums = list(self.scalar_enums)
        self.ints = list(self.scalar_ints)
        bound = next((m for m in self.maps if bind and m["name"] == bind[1]), None)
        for m in self.maps:
            cells = [f"{m['name']}[{k}]" for k in m["keys"]]
            if bound is not None and m["keys"] == bound["keys"] and m["key_kind"] == bound["key_kind"]:
                cells = [f"{m['name']}[{bind[0]}]"] * 2 + cells
            for c in cells:
                if m["val_kind"] == "bool":
                    self.bools.append(c)
                elif m["val_kind"] == "enum":
                    self.enums.append((c, m["vals"]))
                else:
                    self.ints.append((c, m["vals"]))

    def bound(self, binder: str, mname: str) -> "_MapVars":
        out = copy.copy(self)
        out._fill((binder, mname))
        return out

    def n_states_total(self) -> int:
        out = 2 ** len(self.scalar_bools)
        for _, vals in self.scalar_enums + self.scalar_ints:
            out *= len(vals)
        for m in self.maps:
            out *= len(m["vals"]) ** len(m["keys"])
        return out

    def names(self) -> list[str]:
        return self.bools + [n for n, _ in self.enums] + [n for n, _ in self.ints] + [m["name"] for m in self.maps]

    def clashes(self, name: str, unchanged: set) -> bool:
        base = name.split("[", 1)[0]
        return any(u == name or u.split("[", 1)[0] == base for u in unchanged)

    def decls(self) -> list[str]:
        out = [f"var {b}" for b in self.scalar_bools]
        out += [f"enum {n} = {' | '.join(v)}" for n, v in self.scalar_enums]
        out += [f"int {n} {v[0]}..{v[-1]}" for n, v in self.scalar_ints]
        for m in self.maps:
            keys = (f"{m['keys'][0]}..{m['keys'][-1]}" if m["key_kind"] == "int" else " | ".join(m["keys"]))
            dflt = f" = {m['default']}" if m["default"] is not None else ""
            if m["is_set"]:
                out.append(f"set {m['name']} : {keys}{dflt}")
                continue
            if m["val_kind"] == "bool":
                vals = "bool"
            elif m["val_kind"] == "enum":
                vals = " | ".join(m["vals"])
            else:
                vals = f"{m['vals'][0]}..{m['vals'][-1]}"
            out.append(f"map {m['name']} : {keys} -> {vals}{dflt}")
        return out


def _spell_keys(rng, line: str, V: _MapVars, tags: set) -> str:
    """Rewrite int keys `m[7]` as `m[07]` / `m[+7]` / `m[-0]` (all the same cell)."""
    for m in V.maps:
        if m["key_kind"] != "int":
            continue

        def sub(mo):
            k = int(mo.group(2))
            if rng.random() < 0.6:
                return mo.group(0)
            tags.add("keyspell")
            forms = [f"{'-' if k < 0 else ''}0{abs(k)}"]
            if k >= 0:
                forms.append(f"+{k}")
            if k == 0:
                forms += ["-0", "+00"]
            return f"{mo.group(1)}[{rng.choice(forms)}]"

        line = re.sub(rf"\b({m['name']})\[(-?\d+)\]", sub, line)
    return line


def _cell_update(rng, Vb: _MapVars, cell: str) -> str:
    """An effect atom that writes `cell` (`next.m[k]`, `not next.m[k]`, `next.m[k]==busy`,
    `next.m[k] == m[k] + 1`)."""
    for name, vals in Vb.enums:
        if name == cell:
            return f"next.{cell}{'==' if rng.random() < 0.8 else '!='}{rng.choice(vals)}"
    for name, vals in Vb.ints:
        if name == cell:
            return rng.choice((f"next.{cell} == {cell} + 1", f"next.{cell} == {vals[0]}",
                               f"next.{cell} != {cell}", f"next.{cell} <= {cell}"))
    return rng.choice((f"next.{cell}", f"not next.{cell}", f"next.{cell} != {cell}"))


def _map_body(rng, V: _MapVars, mode, lines, tags):
    plain: list[str] = []
    use_actions = rng.random() < 0.85
    if use_actions:
        tags.add("actions")
        for ai in range(rng.choice((0, 1, 1, 2))):
            aname = f"act_{ai}"
            plain.append(aname)
            guard = "true" if rng.random() < 0.25 else _lit(rng, V, False)
            eff = _next_atom(rng, V) if rng.random() < 0.5 else _expr(rng, V, True, 0, 2)
            if rng.random() < 0.15:
                m = rng.choice(V.maps)["name"]
                eff = f"({eff}) and {rng.choice(('unchanged', 'not unchanged'))}({m})"
                if "not unchanged" in eff:
                    tags.add("not-unchanged")
            eff = _maybe_add_havoc(rng, V, eff, tags)
            lines.append(f"action {aname}: {guard} => {eff}")
        for ii in range(rng.choice((1, 1, 2))):
            tags.add("indexed")
            m = rng.choice(V.maps)
            binder = rng.choice(BINDERS)
            Vb = V.bound(binder, m["name"])
            cell = f"{m['name']}[{binder}]"
            g = rng.random()
            if m["val_kind"] == "bool":
                guard = rng.choice((f"not {cell}", cell, "true", f"not {cell} and {_lit(rng, Vb, False)}"))
            else:
                guard = "true" if g < 0.4 else _lit(rng, Vb, False)
            r = rng.random()
            if r < 0.55:
                eff = _cell_update(rng, Vb, cell)
                if rng.random() < 0.35:
                    eff = f"{eff} and {_lit(rng, Vb, True)}"
            elif r < 0.7:
                eff = f"not unchanged({cell})"
                tags.add("not-unchanged")
            elif r < 0.8:
                eff = f"{_cell_update(rng, Vb, cell)} or {_lit(rng, Vb, True)}"
            else:
                eff = _expr(rng, Vb, True, 0, 2)
            eff = _maybe_add_havoc(rng, Vb, eff, tags)
            lines.append(f"action upd_{ii}({binder} in {m['name']}): {guard} => {eff}")
    for _ in range(rng.randint(0, 2)):
        lines.append(f"init {_expr(rng, V, False, 0, 2)}")
    if rng.random() < 0.25:
        rkw = "assume" if rng.random() < 0.5 else "rule"
        lines.append(f"{rkw} {_expr(rng, V, False, 1, 2)}")
    n_trans = (rng.choice((0, 0, 1)) if use_actions else rng.randint(1, 3))
    for _ in range(n_trans):
        if rng.random() < 0.2:
            m = rng.choice(V.maps)["name"]
            lines.append(f"trans {_lit(rng, V, False)} -> unchanged({m})")
        else:
            lines.append(f"trans {_trans_expr(rng, V)}")
    if mode in ("bmc", "induction"):
        for _ in range(rng.choice((1, 1, 2))):
            p_expr = _conj(rng, V, False) if rng.random() < 0.4 else _expr(rng, V, False, 1, 2)
            lines.append(f"{'invariant' if rng.random() < 0.4 else 'forbid'} {p_expr}")
    else:
        if rng.random() < 0.55:
            lines.append(f"eventually {_expr(rng, V, False, 0, 2)}")
        else:
            lines.append(f"always_eventually {_imp_sides(rng, V, False, False, 1)}")
        if rng.random() < 0.45:
            _fairness(rng, V, plain, lines, tags)  # indexed actions are never named in fairness


def _invalid_map(rng, lines, V: _MapVars, mode, tags):
    """One map form that design 3.1-3.6 makes a SPEC ERROR (both sides must reject)."""
    tags.add("invalid")
    prop = "forbid" if mode in ("bmc", "induction") else "eventually"
    m = V.maps[0]
    name = m["name"]
    k0 = m["keys"][0]
    k = rng.randint(0, 24)
    ins = lambda line: lines.insert(3, line)  # noqa: E731
    if k == 0:
        ins(f"map d_r : {rng.choice(('3..1', '0..-1', '-1..-2'))} -> bool")  # reversed range
    elif k == 1:
        ins(f"map d_w : {rng.choice(('0..1024', '-512..512', '1..1025'))} -> bool")  # 1025 keys
    elif k == 2:
        ins(rng.choice(("map d_i : 9223372036854775807..9223372036854775808 -> bool",
                        "map d_i : -9223372036854775809..-9223372036854775808 -> bool")))  # beyond i64
    elif k == 3:
        ins(rng.choice(("map d_d : a | b | a -> bool", "set d_d : 007 | 7 | 007")))  # duplicate label
    elif k == 4:
        ins("map d_n : " + " | ".join(f"l{i}" for i in range(1025)) + " -> bool")  # > 1024 labels
    elif k == 5:  # out-of-range / unknown constant key
        bad = (f"{m['keys'][-1] + 1}" if m["key_kind"] == "int" else rng.choice(("zed", "07", "+7")))
        lines.append(f"{prop} {name}[{bad}] {'== ' + str(m['vals'][0]).lower() if m['val_kind'] != 'bool' else ''}".rstrip())
    elif k == 6:  # label key equal to a declared variable name
        ins("var lbl")
        ins("map d_a : lbl | q -> bool")
        lines.append(f"{prop} d_a[lbl]")
    elif k == 7:  # bare map name as a value
        lines.append(f"{prop} {name}")
    elif k == 8:  # unchanged(m) and havoc(m[a])
        lines.append(f"action bad_uh: true => unchanged({name}) and havoc({name}[{k0}])")
    elif k == 9:  # havoc not in positive top-level conjunct position
        lines.append(f"action bad_hv: true => not havoc({name}[{k0}])")
    elif k == 10:  # binder = declared variable / map name
        other = rng.choice([nm for nm in [mm["name"] for mm in V.maps] + V.scalar_bools])
        lines.append(f"action bad_b({other} in {name}): true => true")
    elif k == 11:  # binder = key label of the bound map / enum value / reserved word
        ins("map d_l : alice | bob -> idle | busy")
        lines.append(f"action bad_b({rng.choice(('alice', 'busy', 'not', 'true', 'next'))} in d_l): true => true")
    elif k == 12:  # binder = an action name
        lines.append("action bad_c: true => true")
        lines.append(f"action bad_b(bad_c in {name}): true => true")
    elif k == 13:  # n[k] with a different key domain
        ins("map d_o : zz1 | zz2 -> bool")
        lines.append(f"action bad_x(k in {name}): true => next.d_o[k]")
    elif k == 14:  # duplicate parameter in a multi-parameter indexed action
        lines.append(f"action bad_dup(k in {name}, k in {name}): true => true")
    elif k == 15 and mode not in ("ltl", "ltl_complete"):  # fairness lines are an ltl-mode error anyway
        lines.append(f"action bad_dup(k in {name}, k in {name}): true => true")
    elif k == 15:  # bare fairness naming an indexed action (must be a(k), some a, or each a)
        lines.append(f"action fam(k in {name}): true => true")
        lines.append(f"{rng.choice(('fair', 'weak_fair', 'strong_fair'))} fam")
    elif k == 16:  # name clashes
        lines.append(rng.choice((f"var {name}", f"action {name}: true => true", f"set {name} : a | b")))
    elif k == 17:  # indexed action name clashes with a declaration
        lines.append(f"action {name}(k in {name}): true => true")
    elif k == 18:  # bad defaults
        ins(rng.choice(("set d_s : a | b = {c}", "set d_s : a | b = {a, a}", "map d_s : a | b -> bool = idle",
                        "map d_s : a | b -> 0..2 = 3", "set d_s : a | b = true", "map d_s : a | b -> bool = {a}")))
    elif k == 19:  # compound/empty/wrong-arity/float map key
        ins("int d_x 0..1")
        ins("map d_y : 0..1 -> bool")
        lines.append(f"{prop} {rng.choice(('d_y[d_x + 1]', 'd_y[]', 'd_y[0,1]', 'd_y[1.0]'))}")
    elif k == 20:  # indexing a scalar
        ins("var d_v")
        lines.append(f"{prop} d_v[0]")
    elif k == 21:  # reserved word / bad lexeme in a key or value list
        ins(rng.choice(("map d_k : true | b -> bool", "map d_k : a | b -> x | not", "map d_k : a-b | c -> bool",
                        "map d_k : 0 .. 1 -> bool", "map d_k : 0..1 -> -1 .. 1")))
    elif k == 22:  # out-of-range constant compared with an int-valued cell, or enum value not declared
        ins("map d_c : a | b -> 0..2")
        lines.append(f"{prop} {rng.choice(('d_c[a] == 3', '-1 == d_c[b]', 'd_c[a] == busy'))}")
    elif k == 23:  # unknown map in unchanged / havoc / next
        lines.append(f"action bad_u: true => {rng.choice(('unchanged(nomap)', 'havoc(nomap[a])', 'next.nomap[a]'))}")
    else:  # map value compared with a value of the wrong kind
        ins("map d_e : a | b -> idle | busy")
        ins("map d_f : a | b -> idle | done")
        lines.append(f"{prop} {rng.choice(('d_e[a] == d_f[a]', 'd_e[a] == 1', 'd_e[a] < d_e[b]'))}")


def _quant_cell_lit(rng, m: dict, binder: str, nxt: bool = False) -> str:
    """A literal over the cell `m[binder]` (`next.` when nxt)."""
    cell = f"{'next.' if nxt else ''}{m['name']}[{binder}]"
    if m["val_kind"] == "bool":
        return rng.choice((cell, f"not {cell}"))
    if m["val_kind"] == "enum":
        return f"{cell} {rng.choice(('==', '!='))} {rng.choice(m['vals'])}"
    return f"{cell} {rng.choice(('==', '!=', '<=', '>='))} {rng.choice(m['vals'])}"


def _quant(rng, V: _MapVars, nxt: bool, binder: str = "q") -> str:
    """One quantified formula over a map of V; with nxt, the body writes the map's cells."""
    m = rng.choice(V.maps)
    Vb = V.bound(binder, m["name"])
    kind = rng.choice(("forall", "exists", "count", "count"))
    if nxt:
        body = rng.choice((_cell_update(rng, Vb, f"{m['name']}[{binder}]"), _quant_cell_lit(rng, m, binder, True),
                           f"unchanged({m['name']}[{binder}])"))
    else:
        r = rng.random()
        if r < 0.45:
            body = _quant_cell_lit(rng, m, binder)
        elif r < 0.75:
            body = _lit(rng, Vb, False)
        elif r < 0.9 and len(V.maps) == 2:  # nested over the other map
            n = V.maps[1] if m is V.maps[0] else V.maps[0]
            inner = rng.choice(("forall", "exists"))
            body = (f"{inner}(r in {n['name']}: {_quant_cell_lit(rng, m, binder)} "
                    f"{rng.choice(('or', 'and', '->'))} {_quant_cell_lit(rng, n, 'r')})")
        else:
            body = f"{_quant_cell_lit(rng, m, binder)} {rng.choice(('and', 'or'))} {_lit(rng, Vb, False)}"
    q = f"{kind}({binder} in {m['name']}: {body})"
    if kind == "count":
        q += f" {rng.choice(('==', '!=', '<', '<=', '>', '>='))} {rng.randint(-1, len(m['keys']) + 1)}"
    return q


def _quant_lines(rng, V: _MapVars, mode, lines, tags):
    """Quantified lines added to a map spec (tag `quant`)."""
    tags.add("quant")
    if rng.random() < 0.7 or not any(l.startswith("action ") for l in lines):
        guard = "true" if rng.random() < 0.4 else _quant(rng, V, False)
        r = rng.random()
        if r < 0.2:  # design 3.4 example: every cell of m is free
            m = rng.choice(V.maps)
            eff = f"count(q in {m['name']}: next.{m['name']}[q]) >= 0"
            if m["val_kind"] != "bool":
                eff = f"count(q in {m['name']}: {_quant_cell_lit(rng, m, 'q', True)}) >= 0"
            tags.add("quant-frame")
        elif r < 0.3:
            m = rng.choice(V.maps)
            eff = f"{rng.choice(('', 'not '))}forall(q in {m['name']}: unchanged({m['name']}[q]))"
        else:
            eff = _quant(rng, V, True)
        lines.append(f"action qa_0: {guard} => {eff}")
    if rng.random() < 0.25:
        lines.append(f"trans {_quant(rng, V, False)} -> {_quant(rng, V, True)}")
    prop = "forbid" if mode in ("bmc", "induction") else "eventually"
    if rng.random() < 0.8:
        lines.append(f"{prop} {_quant(rng, V, False)}")
    if rng.random() < 0.3:
        lines.append(f"{rng.choice(('init', 'assume'))} {_quant(rng, V, False)}")


def _invalid_quant(rng, lines, V: _MapVars, mode, tags):
    """One quantifier form that design 3.4 / 3.8 makes a SPEC ERROR (both sides must reject)."""
    tags.add("invalid")
    prop = "forbid" if mode in ("bmc", "induction") else "eventually"
    m = V.maps[0]
    name = m["name"]
    ins = lambda line: lines.insert(3, line)  # noqa: E731
    k = rng.randint(0, 11)
    if k == 0:
        lines.append(f"action bad_qh: true => forall(q in {name}: havoc({name}[q]))")
    elif k == 1:
        lines.append(f"{prop} {rng.choice(('forall', 'exists'))}(q in {name}: q)")
    elif k == 2:
        lines.append(f"{prop} count(q in {name}: {name}[q] == q) >= 1")
    elif k == 3:  # binder collides with a declared name / map / reserved word / key label / enum value
        ins("map d_l : alice | bob -> idle | busy")
        b = rng.choice([name, "d_l", "true", "not", "alice", "busy"] + V.scalar_bools)
        lines.append(f"{prop} forall({b} in d_l: d_l[alice] == idle)")
    elif k == 4:
        lines.append(f"{prop} forall(q in {name}: exists(q in {name}: {_quant_cell_lit(rng, m, 'q')}))")
    elif k == 5:
        ins("var d_v")
        lines.append(f"{prop} forall(q in {rng.choice(('d_v', 'nomap'))}: true)")
    elif k == 6:
        lines.append(f"{prop} count(q in {name}: {_quant_cell_lit(rng, m, 'q')})")
    elif k == 7:
        lines.append(f"{prop} 1 <= count(q in {name}: {_quant_cell_lit(rng, m, 'q')})")
    elif k == 8:
        ins("map d_o : zz1 | zz2 -> bool")
        lines.append(f"{prop} forall(q in {name}: d_o[q])")
    elif k == 9:  # C(20, 10) = 184756 terms > 50000
        ins("set d_big : 0..19")
        lines.append(f"{prop} count(q in d_big: d_big[q]) {rng.choice(('==', '>=', '<', '!='))} 10")
    elif k == 10:  # nesting product 1024 * 1024 > 4096
        ins("set d_big : 0..1023")
        lines.append(f"{prop} forall(q in d_big: exists(r in d_big: d_big[q] and d_big[r]))")
    else:
        lines.append(f"{prop} count(q in {name}: {_quant_cell_lit(rng, m, 'q')}) >= {rng.choice(('x', '1.5', 'true'))}")


def _sym_read_atom(rng, m: dict, idx_var: str) -> str:
    cell = f"{m['name']}[{idx_var}]"
    if m["val_kind"] == "bool":
        return rng.choice((cell, f"not {cell}"))
    if m["val_kind"] == "enum":
        return f"{cell} {rng.choice(('==', '!='))} {rng.choice(m['vals'])}"
    r = rng.random()
    if r < 0.5:
        return f"{cell} {rng.choice(('==', '!=', '<=', '>='))} {rng.choice(m['vals'])}"
    return f"{cell} + 1 <= {m['vals'][-1] + 1}"


def _sym_lines(rng, V: _MapVars, mode, lines, tags):
    """Add symbolic index variable + symbolic map read expressions (Issue #119 Phase 3)."""
    tags.add("sym")
    m = V.maps[0]
    idx_var = "idx_s"
    if m["key_kind"] == "label":
        idx_dom = list(m["keys"])
        idx_decl = f"enum {idx_var} = {' | '.join(idx_dom)}"
    else:
        lo, hi = m["keys"][0], m["keys"][-1]
        if len(m["keys"]) >= 3 and rng.random() < 0.5:
            # strict subrange contained in [lo..hi]
            if rng.random() < 0.5:
                hi -= 1
            else:
                lo += 1
        idx_dom = list(range(lo, hi + 1))
        idx_decl = f"int {idx_var} {lo}..{hi}"
    # Insert index declaration right after header
    lines.insert(3, idx_decl)
    # Add an output variable of the same value kind when budget allows
    out_var = "out_s"
    if m["val_kind"] == "bool":
        lines.insert(4, f"var {out_var}")
    elif m["val_kind"] == "enum":
        lines.insert(4, f"enum {out_var} = {' | '.join(m['vals'])}")
    else:
        lines.insert(4, f"int {out_var} {m['vals'][0]}..{m['vals'][-1]}")

    cell = f"{m['name']}[{idx_var}]"
    k0 = m["keys"][0]
    # Action updating idx_s
    lines.append(f"action set_idx: true => next.{idx_var} == {rng.choice(idx_dom)}")
    # Action reading m[idx_s] into out_s or constant cell m[k0] (preserves framing of m!)
    eff_choice = rng.choice((
        f"next.{out_var} == {cell}",
        f"next.{m['name']}[{k0}] == {cell}",
        f"{_sym_read_atom(rng, m, idx_var)} -> next.{out_var} == {cell}",
    ))
    guard = "true" if rng.random() < 0.4 else _sym_read_atom(rng, m, idx_var)
    lines.append(f"action sym_rd: {guard} => {eff_choice}")
    if rng.random() < 0.4:
        lines.append(f"init {_sym_read_atom(rng, m, idx_var)}")
    prop = "forbid" if mode in ("bmc", "induction") else "eventually"
    lines.append(f"{prop} {_sym_read_atom(rng, m, idx_var)}")
    if mode in ("ltl", "ltl_complete") and rng.random() < 0.5:
        lines.append(f"fair {_sym_read_atom(rng, m, idx_var)}")


def _invalid_sym(rng, lines, V: _MapVars, mode, tags):
    """One symbolic indexing form that Phase 3 rejects as SPEC ERROR."""
    tags.add("invalid")
    prop = "forbid" if mode in ("bmc", "induction") else "eventually"
    m = V.maps[0]
    name = m["name"]
    k = rng.randint(0, 8)
    if k == 0:  # symbolic write next.m[idx_s]
        if m["val_kind"] == "bool":
            lines.append(f"action bad_sw: true => next.{name}[idx_s]")
        else:
            lines.append(f"action bad_sw: true => next.{name}[idx_s] == {m['vals'][0]}")
    elif k == 1:  # unchanged(m[idx_s])
        lines.append(f"action bad_su: true => unchanged({name}[idx_s])")
    elif k == 2:  # havoc(m[idx_s])
        lines.append(f"action bad_sh: true => havoc({name}[idx_s])")
    elif k == 3:  # primed index m[next.idx_s]
        lines.append(f"action bad_sp: true => {name}[next.idx_s]" + ("" if m["val_kind"] == "bool" else f" == {m['vals'][0]}"))
    elif k == 4:  # arithmetic index m[idx_s + 1]
        lines.append(f"{prop} {name}[idx_s + 1]" + ("" if m["val_kind"] == "bool" else f" == {m['vals'][0]}"))
    elif k == 5:  # unary minus index m[-idx_s]
        lines.append(f"{prop} {name}[-idx_s]" + ("" if m["val_kind"] == "bool" else f" == {m['vals'][0]}"))
    elif k == 6:  # bool variable used as index
        lines.insert(3, "var bad_bidx")
        lines.append(f"{prop} {name}[bad_bidx]" + ("" if m["val_kind"] == "bool" else f" == {m['vals'][0]}"))
    elif k == 7:  # mismatched enum domain
        lines.insert(3, "map bad_lm : p1 | p2 -> bool")
        lines.insert(4, "enum bad_le = p2 | p1")
        lines.append(f"{prop} bad_lm[bad_le]")
    else:  # out-of-range int index
        lines.insert(3, "map bad_im : 0..2 -> bool")
        lines.insert(4, "int bad_ii 0..3")
        lines.append(f"{prop} bad_im[bad_ii]")


def _build_maps(rng, probes, mode, tags, quants: bool = False, sym: bool = False) -> tuple[str, dict]:
    tags.add("maps")
    V = _MapVars(rng)
    if sym:
        # Leave headroom in STATE_BUDGET for the symbolic index var and output var.
        while V.n_states_total() > 32:
            min_b = 0 if any(m["val_kind"] == "bool" for m in V.maps) else 1
            if len(V.scalar_bools) > min_b:
                V.scalar_bools.pop()
            elif V.scalar_ints:
                V.scalar_ints.pop()
            elif V.scalar_enums:
                V.scalar_enums.pop()
            elif len(V.maps) > 1:
                V.maps.pop()
                if not any(m["val_kind"] == "bool" for m in V.maps) and not V.scalar_bools:
                    V.scalar_bools = ["b0"]
            else:
                V.maps[0]["keys"] = V.maps[0]["keys"][:2]
                V.maps[0]["vals"] = V.maps[0]["vals"][:2]
                V.maps[0]["default"] = None
                break
        V._fill()
    steps = rng.randint(0, 3) if mode == "bmc" else rng.randint(1, 3)
    lines = ["# generated", f"mode {mode}", f"steps {steps}"] + V.decls()
    n_decl = len(lines)
    _map_body(rng, V, mode, lines, tags)
    if quants:
        _quant_lines(rng, V, mode, lines, tags)
    lines = lines[:n_decl] + [_spell_keys(rng, l, V, tags) for l in lines[n_decl:]]
    if sym:
        _sym_lines(rng, V, mode, lines, tags)
    if probes and rng.random() < 0.2:
        if sym and rng.random() < 0.6:
            _invalid_sym(rng, lines, V, mode, tags)
        else:
            _invalid_map(rng, lines, V, mode, tags)
    elif quants and probes and rng.random() < 0.2:
        _invalid_quant(rng, lines, V, mode, tags)
    return "\n".join(lines) + "\n", {"mode": mode, "tags": sorted(tags)}
