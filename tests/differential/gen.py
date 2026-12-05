"""Seeded random generator of small `.xry` specs.

Covers every syntactic form listed in the DSL docs:
  directives: mode bmc|induction|ltl, steps, var, enum, int, init, rule, trans,
              forbid, eventually, always_eventually
  expressions: literal, `A or B`, `A and B -> C or D`, `not (A and B)`
  literals: x, not x, next.x, not next.x, e==v, e!=v, next.e==v (and int i==k)
Forms whose meaning the docs leave open (mixed and/or without parentheses,
chained ->, nested parentheses) are emitted only when `probes=True`, and the
spec is tagged so that disagreements are classified as doc ambiguity probes.

Declarations also cover signed / all-negative int ranges, names that the old
`name__value` mangling made collide (tag `collide`), and, tagged `invalid`,
duplicate enum members, redeclarations (also across kinds), empty enums /
ranges and reserved words as names (both sides must reject those).
"""
from __future__ import annotations

import random

MODES = ("bmc", "induction", "ltl")


class _Vars:
    """Declarations. `collide=True` adds spellings that the old `name__value` string
    mangling mapped to one CNF variable: enums `c = _x | y` and `c_ = x | z` (both
    `c___x`), a bool `c___x`, and a bool spelled like an expanded enum/int atom
    (`e__red` / `n__0`). int ranges may be signed or all negative."""

    def __init__(self, rng: random.Random, collide: bool = False):
        self.bools = [f"b{i}" for i in range(1 if collide else rng.randint(1, 4))]
        self.enums: list[tuple[str, list]] = []
        self.ints: list[tuple[str, list]] = []
        if rng.random() < 0.5:
            self.enums.append(("e", ["red", "green", "blue"][: rng.randint(2, 2 if collide else 3)]))
        if rng.random() < 0.4:
            lo = rng.randint(-3, 2)
            self.ints.append(("n", list(range(lo, lo + rng.randint(2, 3 if collide else 4)))))
        if collide:
            self.enums += [("c", ["_x", "y"]), ("c_", ["x", "z"])]
            self.bools.append("c___x")
            if self.enums[0][0] == "e":
                self.bools.append(f"e__{rng.choice(self.enums[0][1])}")
            elif self.ints and self.ints[0][1][0] >= 0:
                self.bools.append(f"n__{rng.choice(self.ints[0][1])}")

    def decls(self) -> list[str]:
        out = [f"var {b}" for b in self.bools]
        for name, vals in self.enums:
            out.append(f"enum {name} = {' | '.join(vals)}")
        for name, vals in self.ints:
            out.append(f"int {name} {vals[0]}..{vals[-1]}")
        return out


def _atom(rng, V: _Vars, allow_next: bool) -> str:
    nxt = "next." if allow_next and rng.random() < 0.5 else ""
    choices = ["bool"] * 3 + ["enum"] * (2 * len(V.enums)) + ["int"] * (2 * len(V.ints))
    kind = rng.choice(choices)
    if kind == "bool":
        return nxt + rng.choice(V.bools)
    name, vals = rng.choice(V.enums if kind == "enum" else V.ints)
    op = "==" if rng.random() < 0.75 else "!="
    return f"{nxt}{name}{op}{rng.choice(vals)}"


def _lit(rng, V, allow_next) -> str:
    a = _atom(rng, V, allow_next)
    return f"not {a}" if rng.random() < 0.35 else a


def _conj(rng, V, allow_next, n=None) -> str:
    return " and ".join(_lit(rng, V, allow_next) for _ in range(n or rng.randint(1, 3)))


def _disj(rng, V, allow_next, n=None) -> str:
    return " or ".join(_lit(rng, V, allow_next) for _ in range(n or rng.randint(1, 3)))


def _expr(rng, V, allow_next, probes: bool, tags: set) -> str:
    """Documented forms: literal, `A or B`, `A and B -> C or D`, `not (A and B)`.
    Undocumented-but-meaningful forms (tag `undoc`) are emitted with low probability:
    a bare conjunction, `not (A or B)`, mixed and/or, chained ->, parentheses."""
    if probes and rng.random() < 0.12:
        tags.add("undoc")
        k = rng.randint(0, 5)
        if k == 0:  # bare conjunction
            return _conj(rng, V, allow_next, rng.randint(2, 3))
        if k == 1:  # negated disjunction
            return f"not ({_disj(rng, V, allow_next, rng.randint(2, 3))})"
        tags.add("probe")
        if k == 2:  # mixed and/or (precedence undocumented)
            return f"{_lit(rng, V, allow_next)} and {_lit(rng, V, allow_next)} or {_lit(rng, V, allow_next)}"
        if k == 3:  # chained implication (associativity undocumented)
            return f"{_lit(rng, V, allow_next)} -> {_lit(rng, V, allow_next)} -> {_lit(rng, V, allow_next)}"
        if k == 4:  # parenthesised group in a conjunction
            return f"({_disj(rng, V, allow_next, 2)}) and {_lit(rng, V, allow_next)}"
        return f"not ({_conj(rng, V, allow_next, 1)} -> {_disj(rng, V, allow_next, 1)})"
    r = rng.random()
    if r < 0.2:
        return _lit(rng, V, allow_next)
    if r < 0.4:
        return _disj(rng, V, allow_next, rng.randint(2, 3))
    if r < 0.85:
        return f"{_conj(rng, V, allow_next)} -> {_disj(rng, V, allow_next)}"
    return f"not ({_conj(rng, V, allow_next, rng.randint(2, 3))})"


def _trans_expr(rng, V, probes, tags) -> str:
    # bias toward the idiomatic `cur -> next...` / `next... -> cur` shapes
    r = rng.random()
    if r < 0.4:
        return f"{_conj(rng, V, False)} -> {_disj(rng, V, True)}"
    if r < 0.6:
        lhs = " and ".join(f"next.{_atom(rng, V, False)}" if rng.random() < 0.8 else _lit(rng, V, True)
                           for _ in range(rng.randint(1, 2)))
        return f"{lhs} -> {_disj(rng, V, False)}"
    return _expr(rng, V, True, probes, tags)


def gen_spec(rng: random.Random, probes: bool = True, mode: str | None = None) -> tuple[str, dict]:
    tags: set = set()
    collide = rng.random() < 0.15
    V = _Vars(rng, collide)
    if collide:
        tags.add("collide")
    mode = mode or rng.choice(MODES)
    steps = rng.randint(0, 4) if mode == "bmc" else rng.randint(1, 4)
    structured = rng.random() < 0.4
    if structured and not V.ints:
        lo = rng.randint(-2, 0)
        V.ints.append(("n", list(range(lo, lo + rng.randint(2, 4)))))
    lines = [f"# generated", f"mode {mode}", f"steps {steps}"] + V.decls()
    if structured:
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
    for _ in range(rng.randint(0, 1 if structured else 3)):
        lines.append(f"init {_expr(rng, V, False, probes, tags)}")
    for _ in range(rng.choice((0, 0, 1, 1, 2))):
        lines.append(f"rule {_expr(rng, V, False, probes, tags)}")
    for _ in range(rng.randint(0, 2 if structured else 4)):
        lines.append(f"trans {_trans_expr(rng, V, probes, tags)}")
    if mode in ("bmc", "induction"):
        for _ in range(rng.choice((1, 1, 1, 2))):
            if structured and rng.random() < 0.6:
                extra = f" and {_conj(rng, V, False, 1)}" if rng.random() < 0.4 else ""
                lines.append(f"forbid n=={rng.choice(V.ints[0][1][1:])}{extra}")
            else:
                lines.append(f"forbid {_conj(rng, V, False)}")
    else:
        k = rng.random()
        if k < 0.45 or k >= 0.9:
            lines.append(f"eventually {_disj(rng, V, False, rng.randint(1, 2))}")
        if k >= 0.45:
            lines.append(f"always_eventually {_lit(rng, V, False)} -> {_disj(rng, V, False, rng.randint(1, 2))}")
    if probes and rng.random() < 0.04:
        # specs the docs make invalid; both sides must reject them
        tags.add("invalid")
        k = rng.randint(0, 9)
        if k == 0:
            lines.append(f"init next.{rng.choice(V.bools)}")
        elif k == 1:
            lines.append(f"rule {rng.choice(V.bools)} -> next.{rng.choice(V.bools)}")
        elif k == 2:
            lines.append(f"trans {rng.choice(V.bools)} -> next.not {rng.choice(V.bools)}")
        elif k == 3:  # property of another mode (docs: forbid for bmc/induction, eventually for ltl)
            lines.append(f"eventually {rng.choice(V.bools)}" if mode != "ltl" else f"forbid {rng.choice(V.bools)}")
        elif k == 4:
            lines[1] = "mode bcm"
        elif k == 5:  # no property at all
            lines = [l for l in lines if l.split()[0] not in ("forbid", "eventually", "always_eventually")]
        elif k == 6:  # duplicate enum member (would silently strengthen the model)
            lines.insert(3, "enum d = p | q | p")
        elif k == 7:  # redeclaration, also across kinds
            lines.insert(3, rng.choice([f"var {V.bools[0]}", f"enum {V.bools[0]} = p | q", f"int {V.bools[0]} 0..1"]))
        elif k == 8:  # empty enum / empty int range
            lines.insert(3, rng.choice(["enum d =", "enum d = p |", "int d 1..0", "int d -1..-2"]))
        else:  # reserved word as a name
            lines.insert(3, rng.choice(["var not", "var next", "enum or = p | q"]))
    return "\n".join(lines) + "\n", {"mode": mode, "tags": sorted(tags)}


def gen_many(seed: int, count: int, probes: bool = True, mode: str | None = None):
    rng = random.Random(seed)
    for i in range(count):
        text, meta = gen_spec(rng, probes, mode)
        meta["index"] = i
        yield text, meta
