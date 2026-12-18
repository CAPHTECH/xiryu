"""Independent reference semantics for the xiryu `.xry` DSL (stdlib only).

Written from docs/dsl-reference.en.md and skills/xiryu/references/xry-dsl.md
(plus the examples), WITHOUT consulting xiryu-forge/bmc_compiler.py. Later additions
(LF-only line splitting with forbidden control characters, reserved words as enum
values, the ltl fair-run vacuity check) implement the documented rules; nothing is
imported or copied from the compiler. The expression tokenizer is a regex scanner over
the documented lexical forms (the compiler uses a hand-written character loop).

The evaluator is explicit-state: it enumerates every assignment of the
declared variables, keeps those satisfying all `rule`s, builds the labeled
transition relation from all `trans` and `action` lines, and answers each
mode by graph search (including Emerson-Lei / Streett fair-SCC search for
fair LTL).

Semantic decisions (D*) where the docs are silent are listed in AMBIGUITIES
and are reported by the differential runner rather than silently assumed.

Finite maps / sets (issue #119, Phase 1 of docs/proposals/finite-data-structures.md
sections 3.1-3.7, 6, 7.2 and 8) were added from that design document only, again
without reading bmc_compiler.py / xry_parser.rs. A map is NOT flattened into product
variables: in a state, a map name is bound to a FrozenMap {key: value}; `m[k]` reads
that dict, `unchanged(m)` compares whole dicts, the automatic frame of an action is a
set of cells (Cell(map, key)) plus plain variables. Decisions on points the design
leaves open are the M* entries of AMBIGUITIES.

Public names (design 3.7): a state in public form is a flat dict {"x": 3, "m[7]": True,
"s[alice]": "busy"}; an instance of an indexed action is labelled "lock(alice)" /
"lock(-1)". `explore(text)` returns, in public names, the initial states, the labelled
transition relation and per-property verdicts (design 7.2 item 1); see its docstring.
"""
from __future__ import annotations

import itertools
import math
import re
from dataclasses import dataclass, field
from pathlib import Path


def _dec(text: str) -> int:
    """A decimal literal's value without Python's int() digit limit (Issue #119 long keys).

    Anything longer than 19 significant digits is outside i64 and every domain, so its exact
    value is replaced by a value of the same sign beyond i64."""
    neg = text.startswith("-")
    digits = text.lstrip("+-").lstrip("0") or "0"
    if len(digits) > 19:
        return -(2**64) if neg else 2**64
    return -int(digits) if neg else int(digits)

AMBIGUITIES = {
    "D1-precedence": "Now documented (docs/dsl-reference.en.md, Expressions): not > and > or > -> > <->; "
                     "`->` right-associative, `<->` left-associative. The alternative parses (`prec`, "
                     "`imp` arguments of parse_spec) remain only as a diagnostic.",
    "D2-bmc-deadlock": "BMC 'violation within N steps': does a bad state reached at t<N count if "
                       "the run cannot be extended to N transitions (deadlock)? Reference computes "
                       "both: prefix reachability (primary; README says 'safety up to K steps') and "
                       "full-length-path semantics (what the original compiler implemented).",
    "D3-induction-result": "k-induction is incomplete: a failing inductive step on a safe system is "
                           "reported by the pipeline as VIOLATION. Reference judges `induction` "
                           "against exact reachability and classifies step-only failures separately.",
    "D4-ltl-bound": "LTL is checked by bounded lasso search of depth `steps`; the docs do not say "
                    "whether LIVENESS VERIFIED is bounded. Reference computes the exact answer and "
                    "the bounded-lasso answer for both loop conventions (T(s_N,s_l) and s_N==s_l).",
    "D5-ltl-deadlock": "Finite (deadlocking) runs are not infinite executions; the reference counts "
                       "only infinite paths as liveness counterexamples.",
    "D6-enum-exactly-one": "'one-hot encoded with mutual exclusion' is read as exactly-one value per "
                           "enum/int at every step.",
    "D7-multi-property": "Multiple forbid/eventually/always_eventually lines are independent "
                         "properties; the spec is violated if any one is.",
    "D8-next-outside-trans": "`next.` in init/rule/forbid/eventually is undefined in the docs; the "
                             "reference rejects it.",
    "D10-mode-property": "Docs scope forbid to bmc/induction and eventually/always_eventually to ltl/ltl_complete; "
                         "the reference rejects a property used in the wrong mode instead of ignoring it.",
    "D11-no-property": "A spec without any property is rejected (the compiler used to answer "
                       "VERIFIED, e.g. for an empty file). Missing `steps` defaults to 0 as in the code.",
    "D9-next-not": "`next.not x` is undocumented (doc form is `not next.x`); the reference rejects it.",
    # ---- finite maps / sets (design doc docs/proposals/finite-data-structures.md, Phase 1)
    "M1-cell-lexeme": "No whitespace between the name and `[` (`m [k]` is rejected); whitespace inside the "
                      "brackets is allowed (`m[ k ]` is `m[k]`, as documented in xry-dsl.md). Int keys are `[+-]?[0-9]+` (ASCII digits only; `1_000` and "
                      "`0x1` are not int keys).",
    "M2-decl-lexeme": "Key / value ranges use the lexeme of the existing `int` declaration: `-?[0-9]+..-?[0-9]+` "
                      "without spaces around `..` and without `+`. Spaces around `:`, `->`, `=`, `|` are free.",
    "M3-value-range-i64": "Both endpoints of key AND value ranges must fit in a signed 64-bit integer (the "
                          "product applies the rule to both; the design states it for keys).",
    "M4-single-label": "A key list without `..` is a label list even if it looks numeric (`map m: 7 -> bool` has "
                       "the single label key `7`). `-> bool` is the bool type; any other value list is labels.",
    "M5-set-literal": "`set s: K = {a, a}` (duplicate element) and an unknown element are SPEC ERRORs; int "
                      "elements are normalized like keys (`{+1, 01}` is a duplicate). Only `{...}` is a set "
                      "default; a map default is one value (`true`/`false`, a label, an int literal `-?[0-9]+`).",
    "M6-ambiguous-label": "The label/variable ambiguity is checked where `m[k]` is USED (as the issue states): "
                          "a constant label key equal to ANY declared name (var / enum / int / map / set) is a "
                          "SPEC ERROR; a declaration whose label equals a variable name is accepted while unused.",
    "M7-binder-scope": "Binder-name collisions are checked against the whole spec (all declarations, all action "
                       "names, all enum values of enum declarations and of label-valued maps), independent of line "
                       "order. Bound variables may appear only as a map index (`m[k]`, `n[k]`); a bare `k` is an "
                       "undeclared variable. The binder wins over a literal label in `n[k]` (and then n's key "
                       "domain must equal m's).",
    "M8-instance-conflict": "unchanged/havoc conflicts (U and H share a cell) are checked per instance of an "
                            "indexed action after substituting the key; one conflicting instance is a SPEC ERROR.",
    "M9-bare-map-value": "A map name used where a value or variable is expected (bare literal, either side of "
                         "==/!=, arithmetic) is a SPEC ERROR, including `s[a] == m` where `m` is both a value of "
                         "s and a map name.",
    "M10-out-of-range-cell": "Direct comparison of an int-valued cell with an out-of-range constant (`c[a] == 9`) "
                             "is a SPEC ERROR, as for a bare int variable (dsl-reference: 'bare int variable').",
    "M11-indexed-unused-binder": "An indexed action whose guard/effect never uses the binder still expands to one "
                                 "instance per key (instances differ only in their label).",
    "M13-default-is-ast": "A default value is a constant by construction (design 3.2: built as AST literals, not "
                          "text), so `map st : a -> e | x = e` next to `enum e = ...` is accepted although the "
                          "written comparison `st[a] == e` would be ambiguous.",
    # ---- quantifiers (design 3.4 rule 1, 3.8; Phase 1b)
    "Q1-quantifier-scope": "`forall(k in m: B)` / `exists(...)` / `count(k in m: B) <op> <int>` are quantifiers only "
                           "with that header; `:` is otherwise not a token of the documented syntax. Each is "
                           "evaluated over m's keys (all / any / number of true copies, compared with the "
                           "constant); no combinatorial formula is built here.",
    "Q2-quantifier-binder": "A binder may not be a keyword, a declared name (variable / map / set), a label key of "
                            "the quantified map, an enum value (of enum declarations and label-valued maps), or a "
                            "name already bound (enclosing quantifier or the action's parameter). Action names are "
                            "not checked (they are not expression names). A bare binder is an undeclared variable.",
    "Q3-quantifier-limits": "Nested quantifiers: product of key counts along a chain <= 4096. `count`: a threshold m "
                            "with 1 < m < n (n = non-constant copies, after constant copies are counted) and "
                            "C(n, m) > 50000 is a SPEC ERROR, as in DSFL (design 3.8). The per-expression "
                            "expansion size cap of the product (4,000,000, counted in the product's tokens) is "
                            "not modelled (never reached by the generator). Quantifiers nest at most 16 deep.",
    "Q4-quantifier-frame": "The frame of an action is computed from every copy of every quantifier body (design 3.4 "
                           "rule 1): `count(k in m: next.m[k]) >= 0` frees every cell of m. `havoc` inside a "
                           "quantifier is a SPEC ERROR; `unchanged` is allowed where `next.` is.",
    "Q5-constant-copies": "For the 50000-term limit, a `count` copy is constant when it is `true` / `false` under any "
                          "number of `not`s, an integer comparison with no variable or with one variable and the same "
                          "outcome over its whole domain, a one-key `forall` / `exists` of a constant copy, or a "
                          "nested `count` "
                          "whose comparison has the same outcome for every possible number of true copies. A "
                          "`forall` / `exists` over two or more keys, or an and/or/->/<-> of constants, is not "
                          "folded (counts as non-constant), as in the product's expansion. A comparison over two "
                          "or more variables is never folded here; the product folds some of those that hold for "
                          "every value (not modelled).",
    "M12-fair-instance": "Phase 1d: `fair a(k)`, `fair some a`, `fair each a` (and weak_fair / strong_fair "
                         "variants) are supported explicitly; bare `fair a` on an indexed action stays a SPEC ERROR.",
}


class SpecError(Exception):
    pass


class FrozenMap(dict):
    """Value of a map in a state: {key: value}, immutable and hashable."""

    __slots__ = ()

    def __hash__(self):
        return hash(frozenset(self.items()))

    def _ro(self, *a, **k):
        raise TypeError("FrozenMap is immutable")

    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = _ro  # type: ignore[assignment]

    def __repr__(self):
        return f"FrozenMap({dict.__repr__(self)})"


I64_MIN, I64_MAX = -(2 ** 63), 2 ** 63 - 1


KEYWORDS = {"not", "and", "or", "next", "unchanged", "havoc", "true", "false"}
MODES = ("bmc", "induction", "ltl", "ltl_complete")
MAX_DOMAIN_VALUES = 1024
MAX_INT_CMP_PRODUCT = 4096
MAX_SYM_INDEX_PRODUCT = 4096
IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
LINE_RE = re.compile(r"^(\w+)\s*(.*)$")


# ---------------------------------------------------------------- AST
@dataclass(frozen=True)
class RawKey:
    """Key text of `m[k]` as written, before it is resolved against the map's key domain."""
    text: str


@dataclass(frozen=True)
class SymKey:
    """Symbolic index variable `x` on one axis of a map read `m[x]` (Issue #119 Phase 3)."""
    var: str


@dataclass(frozen=True)
class Cell:
    """`m[k]`. Before resolution key is a RawKey; after it is the normalized key (int for int-range
    keys, the literal label string for label keys, SymKey for a symbolic index variable, or a tuple
    of those for multi-argument maps)."""
    map: str
    key: object


@dataclass(frozen=True)
class MapDecl:
    name: str
    is_set: bool
    key_kind: str  # "int" | "label" | "tuple"
    keys: tuple
    val_kind: str  # "bool" | "enum" | "int"
    values: tuple
    default: object = None  # None | ("value", v) | ("set", frozenset of keys)
    key_domains: tuple = ()  # ((axis_kind, axis_keys), ...)

    @property
    def arity(self) -> int:
        return len(self.key_domains) if self.key_domains else 1

    @property
    def key_set(self) -> frozenset:
        return frozenset(self.keys)


@dataclass(frozen=True)
class Pred:
    """Already-compiled predicate f(cur, nxt, act) -> bool (used to run the graph algorithms on a
    state graph that was not built from a reference Spec, e.g. the product's expanded Spec)."""
    fn: object


@dataclass(frozen=True)
class BoolConst:
    value: bool


@dataclass(frozen=True)
class Lit:
    nxt: bool
    var: object  # str (variable) | Cell
    op: str | None  # None for bool vars, "==" / "!=" for comparison
    val: object  # None | str (value or variable name) | Cell
    val_nxt: bool = False
    const: bool = False  # val is a value by construction (map defaults), never a variable name


@dataclass(frozen=True)
class ActionTaken:
    name: str


@dataclass(frozen=True)
class Unchanged:
    vars: tuple  # of str (variable or map name) | Cell


@dataclass(frozen=True)
class Havoc:
    vars: tuple  # of str (variable or map name) | Cell


@dataclass(frozen=True)
class Not:
    e: object


@dataclass(frozen=True)
class And:
    a: object
    b: object


@dataclass(frozen=True)
class Or:
    a: object
    b: object


@dataclass(frozen=True)
class Imp:
    a: object
    b: object


@dataclass(frozen=True)
class Iff:
    a: object
    b: object


@dataclass(frozen=True)
class IntConst:
    value: int


@dataclass(frozen=True)
class IntVar:
    nxt: bool
    var: object  # str | Cell


@dataclass(frozen=True)
class IntBinOp:
    op: str  # "+" | "-"
    a: object
    b: object


@dataclass(frozen=True)
class IntCmp:
    op: str  # "==" | "!=" | "<" | "<=" | ">" | ">="
    a: object
    b: object


@dataclass(frozen=True)
class Quant:
    """`forall` / `exists` / `count` as parsed (body unresolved); op / c only for count."""
    kind: str
    var: str
    map: str
    body: object
    op: str | None = None
    c: int | None = None


@dataclass(frozen=True)
class QuantR:
    """A resolved quantifier: one body per key of the map, in key order."""
    kind: str
    bodies: tuple
    op: str | None = None
    c: int | None = None


@dataclass(frozen=True)
class Action:
    name: str
    guard: object
    effect: object
    frame_vars: tuple  # of str (plain variable) | Cell (map cell)


def _int_uses_next(e) -> bool:
    if isinstance(e, IntConst):
        return False
    if isinstance(e, IntVar):
        return e.nxt
    return _int_uses_next(e.a) or _int_uses_next(e.b)


def _walk_int(e):
    yield e
    if isinstance(e, IntBinOp):
        yield from _walk_int(e.a)
        yield from _walk_int(e.b)


def uses_next(e) -> bool:
    if isinstance(e, (BoolConst, ActionTaken, Pred)):
        return False
    if isinstance(e, (Unchanged, Havoc)):
        return True
    if isinstance(e, Lit):
        return e.nxt or e.val_nxt
    if isinstance(e, IntCmp):
        return _int_uses_next(e.a) or _int_uses_next(e.b)
    if isinstance(e, Not):
        return uses_next(e.e)
    if isinstance(e, Quant):
        return uses_next(e.body)
    if isinstance(e, QuantR):
        return any(uses_next(b) for b in e.bodies)
    return uses_next(e.a) or uses_next(e.b)


def _walk(e):
    yield e
    if isinstance(e, Not):
        yield from _walk(e.e)
    elif isinstance(e, (And, Or, Imp, Iff)):
        yield from _walk(e.a)
        yield from _walk(e.b)
    elif isinstance(e, Quant):
        yield from _walk(e.body)
    elif isinstance(e, QuantR):
        for b in e.bodies:
            yield from _walk(b)


# ---------------------------------------------------------------- parser
_TOKEN_RE = re.compile(
    r"\s*(?:(?P<op><->|->|==|!=|<=|>=|[(),+\-<>:])"
    r"|(?P<cell>(?:next\.)?[A-Za-z_][A-Za-z0-9_]*\[[^\]]*\])"
    r"|(?P<word>[\w.]+))"
)
_CELL_RE = re.compile(rf"(next\.)?({IDENT})\[([^\]]*)\]")
_KEY_PART_RE = re.compile(r"[+-]?[A-Za-z0-9_]+")


def _ref_tok(tok: str):
    """(is_next, ref) for `x`, `next.x`, `m[k]`, `m[k1,k2]`, `next.m[k1,k2]`; None for anything else."""
    m = re.fullmatch(rf"(next\.)?({IDENT})", tok)
    if m:
        return bool(m.group(1)), m.group(2)
    m = _CELL_RE.fullmatch(tok)
    if m:
        parts = [p.strip() for p in m.group(3).split(",")]
        if not parts or any(not _KEY_PART_RE.fullmatch(p) for p in parts):
            raise SpecError(f"invalid map key in {tok!r}")
        return bool(m.group(1)), Cell(m.group(2), RawKey(",".join(parts)))
    return None
_CMP_OPS = ("==", "!=", "<", "<=", ">", ">=")
_NON_VAL = {"(", ")", ",", "+", "-", "<", ">", "<=", ">=", "==", "!=", "->", "<->", "and", "or", "not"}


def _tokenize(s: str) -> list[str]:
    toks: list[str] = []
    pos = 0
    end = len(s.rstrip())
    while pos < end:
        m = _TOKEN_RE.match(s, pos)
        if m is None or m.end() == pos:
            rest = s[pos:].lstrip()
            if rest.startswith("#"):
                break
            raise SpecError(f"unexpected character at {rest!r}")
        toks.append(m.group("op") or m.group("cell") or m.group("word"))
        pos = m.end()
    return toks


class _P:
    """prec: 'std' (and binds tighter than or), 'flat' (and/or equal, left-assoc),
    'or' (or binds tighter than and). imp: 'right' | 'left' associativity of ->."""

    def __init__(self, toks: list[str], prec: str = "std", imp: str = "right"):
        self.t = toks
        self.i = 0
        self.prec = prec
        self.imp_assoc = imp

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else None

    def take(self, want=None):
        tok = self.peek()
        if tok is None or (want is not None and tok != want):
            raise SpecError(f"expected {want or 'token'}, got {tok!r}")
        self.i += 1
        return tok

    def iff(self):
        a = self.imp()
        while self.peek() == "<->":
            self.take()
            a = Iff(a, self.imp())
        return a

    def imp(self):
        a = self.binop()
        if self.imp_assoc == "left":
            while self.peek() == "->":
                self.take()
                a = Imp(a, self.binop())
            return a
        if self.peek() == "->":
            self.take()
            return Imp(a, self.imp())
        return a

    def binop(self):
        if self.prec == "flat":
            a = self.unary()
            while self.peek() in ("and", "or"):
                op = self.take()
                a = (And if op == "and" else Or)(a, self.unary())
            return a
        outer, inner = ("or", "and") if self.prec == "std" else ("and", "or")
        a = self._level(inner)
        while self.peek() == outer:
            self.take()
            a = (Or if outer == "or" else And)(a, self._level(inner))
        return a

    def _level(self, op):
        a = self.unary()
        while self.peek() == op:
            self.take()
            a = (Or if op == "or" else And)(a, self.unary())
        return a

    def int_expr(self):
        a = self.int_term()
        while self.peek() in ("+", "-"):
            op = self.take()
            a = IntBinOp(op, a, self.int_term())
        return a

    def _at_quant(self) -> bool:
        t = self.t[self.i:self.i + 6]
        return (len(t) == 6 and t[0] in ("forall", "exists", "count") and t[1] == "(" and re.fullmatch(IDENT, t[2])
                is not None and t[3] == "in" and re.fullmatch(IDENT, t[4]) is not None and t[5] == ":")

    def quant(self):
        kind = self.take()
        self.take("(")
        var = self.take()
        self.take("in")
        mname = self.take()
        self.take(":")
        body = self.iff()
        self.take(")")
        if kind != "count":
            return Quant(kind, var, mname, body)
        op = self.take()
        if op not in _CMP_OPS:
            raise SpecError("count(...) needs a comparison with an integer constant")
        neg = self.peek() == "-"
        if neg:
            self.take()
        c = self.take()
        if not (c.isascii() and c.isdigit()):
            raise SpecError("count(...) needs a comparison with an integer constant")
        return Quant(kind, var, mname, body, op, -_dec(c) if neg else _dec(c))

    def int_term(self):
        tok = self.peek()
        if self._at_quant():
            raise SpecError("a quantifier is not an integer term")
        if tok == "(":
            self.take("(")
            e = self.int_expr()
            self.take(")")
            return e
        if tok == "-":
            self.take("-")
            sub = self.int_term()
            return IntConst(-sub.value) if isinstance(sub, IntConst) else IntBinOp("-", IntConst(0), sub)
        tok = self.take()
        if tok.isascii() and tok.isdigit():
            return IntConst(int(tok))
        r = _ref_tok(tok)
        if r is None:
            raise SpecError(f"bad int token {tok!r}")
        nxt, var = r
        if isinstance(var, str) and var in KEYWORDS:
            raise SpecError(f"keyword {var!r} in int expr")
        return IntVar(nxt, var)

    def unary(self):
        tok = self.peek()
        if self._at_quant():
            return self.quant()
        if tok == "not":
            self.take()
            return Not(self.unary())
        if tok == "(":
            saved = self.i
            try:
                lhs = self.int_expr()
                if self.peek() in _CMP_OPS:
                    op = self.take()
                    rhs = self.int_expr()
                    return IntCmp(op, lhs, rhs)
            except SpecError:
                pass
            self.i = saved
            self.take()
            e = self.iff()
            self.take(")")
            return e
        if tok == "true":
            self.take()
            return BoolConst(True)
        if tok == "false":
            self.take()
            return BoolConst(False)
        if tok in ("unchanged", "havoc"):
            fn = self.take()
            self.take("(")
            if self.peek() == ")":
                raise SpecError(f"empty {fn}()")
            names = []
            while True:
                v = self.take()
                r = _ref_tok(v)
                if r is None or r[0] or (isinstance(r[1], str) and r[1] in KEYWORDS):
                    raise SpecError(f"bad var in {fn}(): {v!r}")
                names.append(r[1])
                if self.peek() == ",":
                    self.take(",")
                    if self.peek() == ")":
                        raise SpecError(f"trailing comma in {fn}()")
                else:
                    break
            self.take(")")
            return Unchanged(tuple(names)) if fn == "unchanged" else Havoc(tuple(names))
        if tok == "-" or (tok is not None and tok.isascii() and tok.isdigit()):
            lhs = self.int_expr()
            if self.peek() not in _CMP_OPS:
                raise SpecError(f"expected comparison after integer expression")
            op = self.take()
            rhs = self.int_expr()
            return IntCmp(op, lhs, rhs)
        # Could be an int expression starting with `[next.]var` or a plain literal / var-or-enum comparison
        saved = self.i
        tok = self.take()
        if tok == "next.not" or tok.startswith("next.not."):
            raise SpecError(f"bad literal {tok!r} (write `not next.x`)")
        r_lhs = _ref_tok(tok)
        if r_lhs is None:
            raise SpecError(f"bad literal {tok!r}")
        nxt, var = r_lhs
        if isinstance(var, str) and var in KEYWORDS:
            raise SpecError(f"bad literal {tok!r} (keyword used as variable)")
        if self.peek() in ("+", "-", "<", "<=", ">", ">="):
            self.i = saved
            lhs = self.int_expr()
            if self.peek() not in _CMP_OPS:
                raise SpecError(f"expected comparison after integer expression")
            op = self.take()
            rhs = self.int_expr()
            return IntCmp(op, lhs, rhs)
        if self.peek() in ("==", "!="):
            op = self.take()
            rhs_tok = self.peek()
            if rhs_tok is None:
                raise SpecError(f"expected value after {tok}{op}")
            if rhs_tok == "-":
                self.take("-")
                after_neg = self.peek()
                if (
                    after_neg is not None
                    and after_neg.isascii()
                    and after_neg.isdigit()
                    and self.t[self.i + 1:self.i + 2] not in (["+"], ["-"])
                ):
                    digits = self.take()
                    return Lit(nxt, var, op, f"-{digits}", False)
                self.i = saved
                lhs = self.int_expr()
                op = self.take()
                rhs = self.int_expr()
                return IntCmp(op, lhs, rhs)
            if rhs_tok in ("(", "+") or self.t[self.i + 1:self.i + 2] in (["+"], ["-"]):
                self.i = saved
                lhs = self.int_expr()
                op = self.take()
                rhs = self.int_expr()
                return IntCmp(op, lhs, rhs)
            val_tok = self.take()
            if val_tok in _NON_VAL:
                raise SpecError(f"bad value {val_tok!r}")
            r_val = _ref_tok(val_tok)
            if r_val is not None and isinstance(r_val[1], Cell):
                return Lit(nxt, var, op, r_val[1], r_val[0])
            if val_tok.startswith("next."):
                rvar = val_tok[5:]
                if not re.fullmatch(IDENT, rvar) or rvar in KEYWORDS:
                    raise SpecError(f"bad variable {val_tok!r}")
                return Lit(nxt, var, op, rvar, True)
            if not re.fullmatch(r"[A-Za-z0-9_]+", val_tok):
                raise SpecError(f"bad value {val_tok!r}")
            return Lit(nxt, var, op, val_tok, False)
        return Lit(nxt, var, None, None, False)


def parse_expr(s: str, prec: str = "std", imp: str = "right"):
    p = _P(_tokenize(s), prec, imp)
    if p.peek() is None:
        raise SpecError("empty expression")
    e = p.iff()
    if p.peek() is not None:
        raise SpecError(f"trailing tokens at {p.peek()!r}")
    return e


@dataclass
class Spec:
    mode: str = "bmc"
    steps: int | None = None
    domains: dict = field(default_factory=dict)  # name -> tuple of values
    kinds: dict = field(default_factory=dict)  # name -> "bool" | "enum" | "int"
    order: list = field(default_factory=list)
    inits: list = field(default_factory=list)
    rules: list = field(default_factory=list)
    trans: list = field(default_factory=list)
    forbids: list = field(default_factory=list)
    eventually: list = field(default_factory=list)
    always_eventually: list = field(default_factory=list)  # (trigger, goal)
    actions: list = field(default_factory=list)
    justices: list = field(default_factory=list)
    compassions: list = field(default_factory=list)
    maps: dict = field(default_factory=dict)  # name -> MapDecl (spec.kinds[name] == "map")
    indexed: dict = field(default_factory=dict)  # indexed action name -> tuple of instance labels


# ---------------------------------------------------------------- maps: references and atoms
def _kind_of(spec: Spec, ref) -> str | None:
    """Value kind ("bool" | "enum" | "int") of a variable or cell; "map" for a bare map name."""
    if isinstance(ref, Cell):
        return spec.maps[ref.map].val_kind
    return spec.kinds.get(ref)


def _dom_of(spec: Spec, ref) -> tuple:
    if isinstance(ref, Cell):
        return spec.maps[ref.map].values
    return spec.domains[ref]


def _atoms_of(spec: Spec, ref) -> list:
    """Frame atoms named by a reference: a map name stands for all of its cells."""
    if isinstance(ref, Cell):
        return [ref]
    if spec.kinds.get(ref) == "map":
        md = spec.maps[ref]
        return [Cell(ref, k) for k in md.keys]
    return [ref]


def all_atoms(spec: Spec) -> list:
    """Every plain variable and every map cell, in declaration (and key) order."""
    out: list = []
    for n in spec.order:
        out.extend(_atoms_of(spec, n))
    return out


def _is_sym_cell(ref) -> bool:
    if not isinstance(ref, Cell):
        return False
    if isinstance(ref.key, SymKey):
        return True
    return isinstance(ref.key, tuple) and any(isinstance(p, SymKey) for p in ref.key)


def _sym_vars_of_ref(ref, out: list[str]) -> None:
    if not isinstance(ref, Cell):
        return
    parts = ref.key if isinstance(ref.key, tuple) else (ref.key,)
    for p in parts:
        if isinstance(p, SymKey) and p.var not in out:
            out.append(p.var)


def _check_sym_product(spec: Spec, sym_vars: list[str]) -> None:
    prod = 1
    for v in sym_vars:
        prod *= len(spec.domains[v])
        if prod > MAX_SYM_INDEX_PRODUCT:
            raise SpecError(f"symbolic map indexing spans more than {MAX_SYM_INDEX_PRODUCT} index combinations")


def _getter(ref, nxt: bool):
    if isinstance(ref, Cell):
        m, k = ref.map, ref.key
        if isinstance(k, SymKey):
            assert not nxt
            v = k.var
            return lambda c, n: c[m][c[v]]
        if isinstance(k, tuple) and any(isinstance(p, SymKey) for p in k):
            assert not nxt
            parts = tuple((True, p.var) if isinstance(p, SymKey) else (False, p) for p in k)
            return lambda c, n: c[m][tuple(c[val] if is_sym else val for is_sym, val in parts)]
        return (lambda c, n: n[m][k]) if nxt else (lambda c, n: c[m][k])
    return (lambda c, n: n[ref]) if nxt else (lambda c, n: c[ref])


def key_text(key) -> str:
    """Public spelling of a normalized key (decimal for int keys, label otherwise; comma-joined for tuples)."""
    if isinstance(key, SymKey):
        return key.var
    if isinstance(key, tuple):
        return ",".join(key_text(x) for x in key)
    return str(key)


def public_name(ref) -> str:
    if isinstance(ref, Cell):
        return f"{ref.map}[{key_text(ref.key)}]"
    return ref


def _check_havoc_placement(root, *, allow_top: bool, top: bool = True) -> None:
    if isinstance(root, Havoc):
        if not allow_top:
            raise SpecError("havoc() is only allowed in an action effect")
        if not top:
            raise SpecError("havoc() may only appear as a positive top-level conjunct of an action effect")
        return
    if isinstance(root, And):
        _check_havoc_placement(root.a, allow_top=allow_top, top=top)
        _check_havoc_placement(root.b, allow_top=allow_top, top=top)
    elif isinstance(root, Not):
        _check_havoc_placement(root.e, allow_top=allow_top, top=False)
    elif isinstance(root, (Or, Imp, Iff)):
        _check_havoc_placement(root.a, allow_top=allow_top, top=False)
        _check_havoc_placement(root.b, allow_top=allow_top, top=False)
    elif isinstance(root, Quant):
        if any(isinstance(n, Havoc) for n in _walk(root.body)):
            raise SpecError("havoc() inside a quantifier")


def _check_value_ref(spec: Spec, name: str, what: str) -> str:
    """Kind of a variable named on the right of ==/!= (never a map)."""
    if not re.fullmatch(IDENT, name) or name in KEYWORDS:
        raise SpecError(f"value {name!r} not in domain of {what!r}")
    if name not in spec.kinds:
        raise SpecError(f"undeclared variable {name!r}")
    kind = spec.kinds[name]
    if kind == "map":
        raise SpecError(f"map {name!r} used as a value (write {name}[<key>])")
    return kind


def _check_expr(spec: Spec, root):
    unch_atoms: set = set()
    havoc_atoms: set = set()
    for node in _walk(root):
        if isinstance(node, Lit):
            if isinstance(node.var, str):
                if node.var not in spec.kinds:
                    raise SpecError(f"undeclared variable {node.var!r}")
                if spec.kinds[node.var] == "map":
                    if node.op in ("==", "!=") and isinstance(node.val, str) and spec.kinds.get(node.val) == "map":
                        ml, mr = spec.maps[node.var], spec.maps[node.val]
                        if ml.key_domains != mr.key_domains:
                            raise SpecError(f"map key domain mismatch between {node.var!r} and {node.val!r}")
                        if ml.val_kind != mr.val_kind or ml.values != mr.values:
                            raise SpecError(f"map value domain mismatch between {node.var!r} and {node.val!r}")
                        continue
                    raise SpecError(f"map {node.var!r} used as a value (write {node.var}[<key>])")
            kind = _kind_of(spec, node.var)
            what = public_name(node.var)
            sym_vars: list[str] = []
            _sym_vars_of_ref(node.var, sym_vars)
            _sym_vars_of_ref(node.val, sym_vars)
            if sym_vars:
                _check_sym_product(spec, sym_vars)
            if isinstance(node.val, Cell):
                if node.op is None:
                    raise SpecError("internal: cell rhs without operator")
                rkind = _kind_of(spec, node.val)
                if rkind != kind:
                    raise SpecError(f"cannot compare {kind} {what!r} with {rkind} {public_name(node.val)!r}")
                if kind == "enum" and _dom_of(spec, node.val) != _dom_of(spec, node.var):
                    raise SpecError(f"enum domain mismatch between {what!r} and {public_name(node.val)!r}")
                continue
            if kind == "bool":
                if node.op is not None:
                    assert node.val is not None
                    if not re.fullmatch(IDENT, node.val) or node.val in KEYWORDS:
                        raise SpecError(f"bad boolean comparison rhs {node.val!r}")
                    rkind = _check_value_ref(spec, node.val, what)
                    if rkind != "bool":
                        raise SpecError(f"cannot compare bool {what!r} with {rkind} {node.val!r}")
            elif kind == "enum":
                if node.op is None:
                    raise SpecError(f"bare enum var {what!r} used as literal")
                assert node.val is not None
                dom = _dom_of(spec, node.var)
                if node.const and node.val in dom:
                    pass
                elif not node.val_nxt and node.val in dom:
                    if spec.kinds.get(node.val) == "enum":
                        raise SpecError(f"ambiguous enum identifier {node.val!r}")
                    if spec.kinds.get(node.val) == "map":
                        raise SpecError(f"ambiguous identifier {node.val!r}: value of {what!r} and a map name")
                else:
                    rkind = _check_value_ref(spec, node.val, what)
                    if rkind != "enum":
                        raise SpecError(f"cannot compare enum {what!r} with {rkind} {node.val!r}")
                    if spec.domains[node.val] != dom:
                        raise SpecError(f"enum domain mismatch between {what!r} and {node.val!r}")
            else:
                if node.op is None:
                    raise SpecError(f"bare int var {what!r} used as literal")
                assert node.val is not None
                dom = _dom_of(spec, node.var)
                if not node.val_nxt and re.fullmatch(r"-?\d+", node.val):
                    if int(node.val) not in dom:
                        raise SpecError(f"value {node.val!r} not in domain of {what!r}")
                else:
                    rkind = _check_value_ref(spec, node.val, what)
                    if rkind != "int":
                        raise SpecError(f"cannot compare int {what!r} with {rkind} {node.val!r}")
        elif isinstance(node, IntCmp):
            seen_iv: list = []
            sym_vars: list[str] = []
            for side in (node.a, node.b):
                for iv in _walk_int(side):
                    if isinstance(iv, IntVar):
                        if isinstance(iv.var, str):
                            if iv.var not in spec.kinds:
                                raise SpecError(f"undeclared variable {iv.var!r}")
                            if spec.kinds[iv.var] == "map":
                                raise SpecError(f"map {iv.var!r} used as a value (write {iv.var}[<key>])")
                        ikind = _kind_of(spec, iv.var)
                        if ikind != "int":
                            raise SpecError(f"arithmetic/ordered comparison on {ikind} {public_name(iv.var)!r}")
                        _sym_vars_of_ref(iv.var, sym_vars)
                        key = (iv.nxt, iv.var)
                        if key not in seen_iv:
                            seen_iv.append(key)
            if sym_vars:
                _check_sym_product(spec, sym_vars)
            if isinstance(node.a, IntVar) and isinstance(node.b, IntConst):
                if node.b.value not in _dom_of(spec, node.a.var):
                    raise SpecError(f"out-of-range int comparison on {public_name(node.a.var)!r}: {node.b.value}")
            elif isinstance(node.b, IntVar) and isinstance(node.a, IntConst):
                if node.a.value not in _dom_of(spec, node.b.var):
                    raise SpecError(f"out-of-range int comparison on {public_name(node.b.var)!r}: {node.a.value}")
            if len(seen_iv) > 2 or (
                len(seen_iv) == 2
                and not (
                    node.op in ("==", "!=")
                    and (
                        (isinstance(node.a, IntVar) and (node.a.nxt, node.a.var) not in [(iv.nxt, iv.var) for iv in _walk_int(node.b) if isinstance(iv, IntVar)])
                        or (isinstance(node.b, IntVar) and (node.b.nxt, node.b.var) not in [(iv.nxt, iv.var) for iv in _walk_int(node.a) if isinstance(iv, IntVar)])
                    )
                )
            ):
                prod = 1
                for _, vn in seen_iv:
                    prod *= len(_dom_of(spec, vn))
                    if prod > MAX_INT_CMP_PRODUCT:
                        raise SpecError(f"int comparison product > {MAX_INT_CMP_PRODUCT}")
        elif isinstance(node, (Unchanged, Havoc)):
            fn = "unchanged" if isinstance(node, Unchanged) else "havoc"
            for v in node.vars:
                if isinstance(v, str) and v not in spec.kinds:
                    raise SpecError(f"undeclared variable {v!r} in {fn}()")
                (unch_atoms if fn == "unchanged" else havoc_atoms).update(_atoms_of(spec, v))
    clash = unch_atoms & havoc_atoms
    if clash:
        raise SpecError(f"conflicting unchanged() and havoc() on {sorted(public_name(a) for a in clash)[0]!r}")


# ---------------------------------------------------------------- maps: declarations and keys
_INT_KEY_RE = re.compile(r"[+-]?[0-9]+")
_LABEL_RE = re.compile(r"[A-Za-z0-9_]+")
_RANGE_RE = re.compile(r"(-?[0-9]+)\.\.(-?[0-9]+)")


def _parse_labels(text: str, what: str) -> tuple:
    vals = [v.strip() for v in text.split("|")]
    if len(vals) > MAX_DOMAIN_VALUES:
        raise SpecError(f"{what} has {len(vals)} labels (at most {MAX_DOMAIN_VALUES})")
    if not vals or any(not _LABEL_RE.fullmatch(v) for v in vals):
        raise SpecError(f"bad {what} {text!r}")
    if len(set(vals)) != len(vals):
        raise SpecError(f"duplicate label in {what} {text!r}")
    if KEYWORDS & set(vals):
        raise SpecError(f"reserved word as label in {what} {text!r}")
    return tuple(vals)


def _parse_key_domain(text: str) -> tuple[str, tuple]:
    m = _RANGE_RE.fullmatch(text)
    if m:
        lo, hi = _dec(m.group(1)), _dec(m.group(2))
        if not (I64_MIN <= lo <= I64_MAX and I64_MIN <= hi <= I64_MAX):
            raise SpecError(f"key range {text!r}: endpoint outside i64")
        width = hi - lo + 1
        if width < 1:
            raise SpecError(f"key range {text!r} is empty (reversed)")
        if width > MAX_DOMAIN_VALUES:
            raise SpecError(f"key range {text!r} has {width} keys (at most {MAX_DOMAIN_VALUES})")
        return "int", tuple(range(lo, hi + 1))
    if ".." in text:
        raise SpecError(f"bad key range {text!r}")
    return "label", _parse_labels(text, "key list")


def _parse_value_domain(text: str) -> tuple[str, tuple]:
    if text == "bool":
        return "bool", (False, True)
    m = _RANGE_RE.fullmatch(text)
    if m:
        lo, hi = _dec(m.group(1)), _dec(m.group(2))
        if not (-(2**63) <= lo < 2**63 and -(2**63) <= hi < 2**63):
            raise SpecError(f"value range {text!r} endpoint outside signed 64 bits")
        if lo > hi:
            raise SpecError(f"empty value range {text!r}")
        if hi - lo + 1 > MAX_DOMAIN_VALUES:
            raise SpecError(f"value range {text!r} has more than {MAX_DOMAIN_VALUES} values")
        return "int", tuple(range(lo, hi + 1))
    if ".." in text:
        raise SpecError(f"bad value range {text!r}")
    return "enum", _parse_labels(text, "value list")


def _norm_key(key_kind: str, keys: frozenset, text: str, mname: str):
    if key_kind == "int":
        if not _INT_KEY_RE.fullmatch(text):
            raise SpecError(f"{mname}[{text}]: key of an int-keyed map must be an integer constant")
        k = _dec(text)
        if k not in keys:
            raise SpecError(f"{mname}[{text}]: key out of range")
        return k
    if text not in keys:
        raise SpecError(f"{mname}[{text}]: unknown key")
    return text


def _parse_map_decl(kw: str, rest: str) -> MapDecl:
    if kw == "map":
        mm = re.fullmatch(rf"({IDENT})\s*:\s*(.*?)\s*->\s*(.*?)\s*(?:=\s*(.*?))?", rest)
        if not mm:
            raise SpecError(f"bad map declaration {rest!r}")
        name, keys_t, vals_t, dflt = mm.group(1), mm.group(2), mm.group(3), mm.group(4)
        val_kind, values = _parse_value_domain(vals_t)
    else:
        if "->" in rest:
            raise SpecError(f"bad {kw} declaration {rest!r}")
        mm = re.fullmatch(rf"({IDENT})\s*:\s*(.*?)\s*(?:=\s*(.*?))?", rest)
        if not mm:
            raise SpecError(f"bad {kw} declaration {rest!r}")
        name, keys_t, dflt = mm.group(1), mm.group(2), mm.group(3)
        val_kind, values = "bool", (False, True)
    if name in KEYWORDS:
        raise SpecError(f"reserved word {name!r} as map name")
    axis_texts = [p.strip() for p in keys_t.split(",")]
    if not axis_texts or any(not p for p in axis_texts):
        raise SpecError(f"bad key domain {keys_t!r}")
    if kw == "set" and len(axis_texts) != 1:
        raise SpecError(f"set {name!r} takes a single key domain")
    key_domains = tuple(_parse_key_domain(p) for p in axis_texts)
    if len(key_domains) == 1:
        key_kind, keys = key_domains[0]
    else:
        key_kind = "tuple"
        keys = tuple(itertools.product(*(ax_keys for _, ax_keys in key_domains)))
    default = None
    if dflt is not None:
        if kw == "set":
            sm = re.fullmatch(r"\{(.*)\}", dflt)
            if not sm:
                raise SpecError(f"set default must be {{...}}: {dflt!r}")
            body = sm.group(1).strip()
            elems: list = []
            if body:
                kset = frozenset(keys)
                for piece in body.split(","):
                    k = _norm_key(key_kind, kset, piece.strip(), name)
                    if k in elems:
                        raise SpecError(f"duplicate element {piece.strip()!r} in set literal")
                    elems.append(k)
            default = ("set", frozenset(elems))
        else:
            if val_kind == "bool":
                if dflt not in ("true", "false"):
                    raise SpecError(f"bad bool default {dflt!r}")
                default = ("value", dflt == "true")
            elif val_kind == "int":
                if not re.fullmatch(r"-?[0-9]+", dflt) or _dec(dflt) not in values:
                    raise SpecError(f"default {dflt!r} not in value range")
                default = ("value", _dec(dflt))
            else:
                if dflt not in values:
                    raise SpecError(f"default {dflt!r} not a declared value")
                default = ("value", dflt)
    return MapDecl(name, kw == "set", key_kind, keys, val_kind, values, default, key_domains)


def _default_init(md: MapDecl):
    """Initial condition of a default, built directly as AST literals (design 3.2)."""
    lits = []
    for k in md.keys:
        c = Cell(md.name, k)
        if md.default[0] == "set":
            v = k in md.default[1]
        else:
            v = md.default[1]
        if md.val_kind == "bool":
            lits.append(Lit(False, c, None, None) if v else Not(Lit(False, c, None, None)))
        else:
            lits.append(Lit(False, c, "==", str(v), False, True))
    out = lits[0]
    for x in lits[1:]:
        out = And(out, x)
    return out


MAX_QUANT_PRODUCT = 4096
MAX_QUANT_DEPTH = 16
MAX_COUNT_TERMS = 50_000


_CMP = {"==": lambda a, b: a == b, "!=": lambda a, b: a != b, "<": lambda a, b: a < b,
        "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}


def _int_vars(x, out: set) -> set:
    if isinstance(x, IntVar):
        out.add(x)
    elif isinstance(x, IntBinOp):
        _int_vars(x.a, out)
        _int_vars(x.b, out)
    return out


def _int_value(x, env: dict) -> int:
    if isinstance(x, IntConst):
        return x.value
    if isinstance(x, IntVar):
        return env[x]
    a, b = _int_value(x.a, env), _int_value(x.b, env)
    return a + b if x.op == "+" else a - b


def _const_int_cmp(spec: Spec, e: IntCmp):
    """The value of an integer comparison that is the same for every value of its variables, when it
    has at most one (Q5), else None."""
    vs = _int_vars(e.a, set()) | _int_vars(e.b, set())
    if len(vs) > 1:
        return None
    if not vs:
        envs = [{}]
    else:
        (v,) = vs
        if _is_sym_cell(v.var):
            return None
        dom = spec.maps[v.var.map].values if isinstance(v.var, Cell) else spec.domains[v.var]
        envs = [{v: x} for x in dom]
    outcomes = {_CMP[e.op](_int_value(e.a, env), _int_value(e.b, env)) for env in envs}
    return outcomes.pop() if len(outcomes) == 1 else None


def _const_value(e, spec: Spec):
    """The value of a copy that is a constant, else None (Q5): a truth value under any number of `not`s,
    an integer comparison with no variable (or one, constant over its domain), a one-key `forall` /
    `exists` of a constant, or a `count` whose comparison holds for every number of true copies it can
    have (or for none)."""
    neg = False
    while isinstance(e, Not):
        neg, e = not neg, e.e
    if isinstance(e, BoolConst):
        return e.value != neg
    if isinstance(e, IntCmp):
        v = _const_int_cmp(spec, e)
        return None if v is None else v != neg
    if isinstance(e, QuantR):
        if e.kind != "count":
            v = _const_value(e.bodies[0], spec) if len(e.bodies) == 1 else None
        else:
            consts = [_const_value(b, spec) for b in e.bodies]
            lo = sum(1 for x in consts if x is True)
            hi = lo + sum(1 for x in consts if x is None)
            outcomes = {_CMP[e.op](x, e.c) for x in range(lo, hi + 1)}
            v = outcomes.pop() if len(outcomes) == 1 else None
        return None if v is None else v != neg
    return None


def _check_count_size(spec: Spec, bodies: tuple, op: str, c: int) -> None:
    """Design 3.8: `count` is expanded as in DSFL; an expansion of more than 50000 terms is a
    SPEC ERROR. Only the thresholds m with 1 < m < n build a combinatorial disjunction."""
    consts = [_const_value(b, spec) for b in bodies]
    n = sum(1 for v in consts if v is None)
    k = c - sum(1 for v in consts if v is True)
    if op == "<":
        op, k = "<=", k - 1
    ms = {">=": [k], ">": [k + 1], "<=": [k + 1] if 0 < k < n else [],
          "==": [k, k + 1] if 0 < k < n else [], "!=": [k, k + 1] if 0 < k < n else []}[op]
    for m in ms:
        if 1 < m < n and math.comb(n, m) > MAX_COUNT_TERMS:
            raise SpecError(f"count threshold {m} of {n}: more than {MAX_COUNT_TERMS} terms")


def _resolve(spec: Spec, e, bind=None, prod: int = 1, depth: int = 0):
    """Replace every RawKey by the normalized key and expand quantifiers. bind = {binder: (bound
    map, key)}: the parameter of an indexed-action instance and the enclosing quantifiers."""
    bind = bind or {}

    def ref(r):
        if isinstance(r, Cell) and isinstance(r.key, RawKey):
            return Cell(r.map, _resolve_key(spec, r.map, r.key.text, bind))
        if isinstance(r, str) and r in bind:
            raise SpecError(f"bound variable {r!r} can only be used as a map key or compared with another bound variable")
        return r

    def rint(x):
        if isinstance(x, IntVar):
            rv = ref(x.var)
            if x.nxt and _is_sym_cell(rv):
                raise SpecError(f"symbolic write next.{public_name(rv)} is not supported")
            return IntVar(x.nxt, rv)
        if isinstance(x, IntBinOp):
            return IntBinOp(x.op, rint(x.a), rint(x.b))
        return x

    if isinstance(e, Lit):
        if isinstance(e.var, str) and e.var in bind:
            if e.nxt or e.val_nxt or e.op not in ("==", "!=") or not (isinstance(e.val, str) and e.val in bind):
                raise SpecError(f"bound variable {e.var!r} can only be used as a map key or compared with ==/!= against another bound variable")
            bm_l, kl = spec.maps[bind[e.var][0]], bind[e.var][1]
            bm_r, kr = spec.maps[bind[e.val][0]], bind[e.val][1]
            if bm_l.key_domains != bm_r.key_domains:
                raise SpecError(f"cannot compare bound variables {e.var!r} and {e.val!r}: key domains differ")
            return BoolConst((kl == kr) == (e.op == "=="))
        rvar = ref(e.var)
        rval = ref(e.val)
        if e.nxt and _is_sym_cell(rvar):
            raise SpecError(f"symbolic write next.{public_name(rvar)} is not supported")
        if e.val_nxt and _is_sym_cell(rval):
            raise SpecError(f"symbolic write next.{public_name(rval)} is not supported")
        return Lit(e.nxt, rvar, e.op, rval, e.val_nxt, e.const)
    if isinstance(e, IntCmp):
        return IntCmp(e.op, rint(e.a), rint(e.b))
    if isinstance(e, Unchanged):
        vs = tuple(ref(v) for v in e.vars)
        for v in vs:
            if _is_sym_cell(v):
                raise SpecError(f"symbolic index {public_name(v)!r} is not allowed in unchanged()")
        return Unchanged(vs)
    if isinstance(e, Havoc):
        vs = tuple(ref(v) for v in e.vars)
        for v in vs:
            if _is_sym_cell(v):
                raise SpecError(f"symbolic index {public_name(v)!r} is not allowed in havoc()")
        return Havoc(vs)
    if isinstance(e, Not):
        return Not(_resolve(spec, e.e, bind, prod, depth))
    if isinstance(e, (And, Or, Imp, Iff)):
        return type(e)(_resolve(spec, e.a, bind, prod, depth), _resolve(spec, e.b, bind, prod, depth))
    if isinstance(e, Quant):
        md = spec.maps.get(e.map)
        if md is None:
            raise SpecError(f"{e.kind}({e.var} in {e.map}): not a declared map/set")
        if md.arity != 1:
            raise SpecError(f"{e.kind}({e.var} in {e.map}): multi-argument map requires 1-key map per axis")
        enum_values = {v for n, k in spec.kinds.items() if k == "enum" for v in spec.domains[n]}
        enum_values |= {v for m in spec.maps.values() if m.val_kind == "enum" for v in m.values}
        if (e.var in KEYWORDS or e.var in spec.kinds or (md.key_kind == "label" and e.var in md.key_set)
                or e.var in enum_values or e.var in bind):
            raise SpecError(f"{e.kind}: binder {e.var!r} collides")
        prod *= len(md.keys)
        if prod > MAX_QUANT_PRODUCT:
            raise SpecError(f"nested quantifiers over more than {MAX_QUANT_PRODUCT} keys")
        if depth >= MAX_QUANT_DEPTH:
            raise SpecError(f"quantifiers nested more than {MAX_QUANT_DEPTH} deep")
        bodies = tuple(_resolve(spec, e.body, {**bind, e.var: (e.map, k)}, prod, depth + 1) for k in md.keys)
        if e.kind == "count":
            _check_count_size(spec, bodies, e.op, e.c)
        return QuantR(e.kind, bodies, e.op, e.c)
    return e


def _resolve_axis_key(
    spec: Spec,
    mname: str,
    axis_kind: str,
    axis_keys: tuple,
    text: str,
    bind,
    check_ambig: bool = True,
    allow_sym: bool = True,
):
    if bind and text in bind:
        bmap, bkey = bind[text]
        bm = spec.maps[bmap]
        if (axis_kind, axis_keys) != bm.key_domains[0]:
            raise SpecError(f"{mname}[{text}]: {text!r} is bound to {bmap!r}, whose key domain differs from {mname!r}")
        return bkey
    if axis_kind == "label":
        if text in axis_keys:
            if check_ambig and text in spec.kinds:
                raise SpecError(f"{mname}[{text}]: key {text!r} is also a declared name (ambiguous)")
            return text
        if allow_sym and text in spec.kinds:
            kind = spec.kinds[text]
            if kind == "enum":
                if spec.domains[text] != axis_keys:
                    raise SpecError(f"{mname}[{text}]: enum {text!r} values do not match map key domain")
                return SymKey(text)
            raise SpecError(f"{mname}[{text}]: cannot index label map with {kind} {text!r}")
        raise SpecError(f"{mname}[{text}]: unknown key")
    if _INT_KEY_RE.fullmatch(text):
        return _norm_key(axis_kind, frozenset(axis_keys), text, mname)
    if allow_sym and text in spec.kinds:
        kind = spec.kinds[text]
        if kind == "int":
            dom = spec.domains[text]
            if dom[0] < axis_keys[0] or dom[-1] > axis_keys[-1]:
                raise SpecError(f"{mname}[{text}]: int {text!r} range out of map key range")
            return SymKey(text)
        raise SpecError(f"{mname}[{text}]: cannot index int map with {kind} {text!r}")
    return _norm_key(axis_kind, frozenset(axis_keys), text, mname)


def _resolve_key(spec: Spec, mname: str, text: str, bind):
    md = spec.maps.get(mname)
    if md is None:
        if mname in spec.kinds:
            raise SpecError(f"{mname!r} is not a map/set and cannot be indexed")
        raise SpecError(f"undeclared map {mname!r}")
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != md.arity:
        raise SpecError(f"{mname} expects {md.arity} key(s), got {len(parts)}")
    resolved = tuple(
        _resolve_axis_key(spec, mname, ak, aks, part, bind)
        for (ak, aks), part in zip(md.key_domains, parts)
    )
    return resolved[0] if md.arity == 1 else resolved


def _expand_includes(text: str, base_dir: Path | None, source_name: str | None) -> list[str]:
    root_base = base_dir.resolve() if base_dir is not None else None
    active: list[Path] = []
    if root_base is not None and source_name is not None:
        active.append((root_base / source_name).resolve())
    seen_done: set[Path] = set()

    def walk(src: str, cur_dir: Path | None) -> list[str]:
        out: list[str] = []
        for raw in spec_lines(src):
            s = raw.lstrip()
            if s == "include" or s.startswith(("include ", "include\t", "include#")):
                if s.startswith("include#"):
                    raise SpecError(f"bad include {raw!r}")
                after = s[7:]
                h_idx = after.find("#")
                if h_idx >= 0:
                    if h_idx > 0 and after[h_idx - 1].isspace():
                        after = after[:h_idx]
                    else:
                        raise SpecError(f"bad include {raw!r}")
                arg = after.strip()
                if not arg:
                    raise SpecError(f"bad include {raw!r}")
                if cur_dir is None:
                    raise SpecError("include requires file-backed spec")
                target = (cur_dir / arg).resolve()
                if target in active:
                    raise SpecError(f"circular include {arg!r}")
                if target in seen_done:
                    continue
                try:
                    inc_text = target.read_bytes().decode("utf-8")
                except (OSError, UnicodeDecodeError) as e:
                    raise SpecError(f"cannot include {arg!r}: {e}") from e
                active.append(target)
                try:
                    out.extend(walk(inc_text, target.parent))
                finally:
                    active.pop()
                seen_done.add(target)
            else:
                out.append(raw)
        return out

    return walk(text, base_dir)


# Characters a spec line may not contain: C0 controls except tab, DEL, NEL and the
# Unicode line/paragraph separators (they would let an editor show one line where a
# line-splitting reader sees two).
_FORBIDDEN_CHARS = re.compile("[\x00-\x08\x0a-\x1f\x7f\x85\u2028\u2029]")


def spec_lines(text: str) -> list[str]:
    """Lines are separated by LF only; one CR right before the LF (or at the end of the
    text) belongs to the line break. Every other control character is an error."""
    out = []
    for piece in text.split("\n"):
        if piece[-1:] == "\r":
            piece = piece[:-1]
        bad = _FORBIDDEN_CHARS.search(piece)
        if bad:
            raise SpecError(f"forbidden character U+{ord(bad.group()):04X}")
        out.append(piece)
    return out


def parse_spec(
    text: str,
    prec: str = "std",
    imp: str = "right",
    base_dir: Path | None = None,
    source_name: str | None = None,
) -> Spec:
    spec = Spec()
    seen_mode = False
    actions_raw: list[tuple[str, object, str, str]] = []  # (name, (binder, map) | None, guard, effect)
    fair_raw: list[tuple[str, str]] = []

    for raw in _expand_includes(text, base_dir, source_name):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        m = LINE_RE.match(line)
        if not m:
            raise SpecError(f"bad line {raw!r}")
        kw, rest = m.group(1), m.group(2).strip()
        if kw == "mode":
            if rest not in MODES:
                raise SpecError(f"unknown mode {rest!r}")
            if seen_mode:
                raise SpecError("duplicate mode")
            seen_mode = True
            spec.mode = rest
        elif kw == "steps":
            if not re.fullmatch(r"\d+", rest):
                raise SpecError(f"bad steps {rest!r}")
            if spec.steps is not None:  # docs: `steps` at most once in the whole include tree
                raise SpecError("duplicate steps")
            spec.steps = int(rest)
        elif kw in ("var", "enum", "int"):
            if kw == "var":
                name, dom = rest, (False, True)
                if not re.fullmatch(IDENT, name):
                    raise SpecError(f"bad var name {name!r}")
            elif kw == "enum":
                mm = re.fullmatch(rf"({IDENT})\s*=\s*(.+)", rest)
                if not mm:
                    raise SpecError(f"bad enum {rest!r}")
                name = mm.group(1)
                vals = [v.strip() for v in mm.group(2).split("|")]
                if len(vals) > MAX_DOMAIN_VALUES:
                    raise SpecError(f"enum {name!r} has {len(vals)} values (at most {MAX_DOMAIN_VALUES})")
                if not vals or any(not re.fullmatch(r"[A-Za-z0-9_]+", v) for v in vals) or len(set(vals)) != len(vals):
                    raise SpecError(f"bad enum values {rest!r}")
                if KEYWORDS & set(vals):
                    raise SpecError(f"reserved word as enum value in {rest!r}")
                dom = tuple(vals)
            else:
                mm = re.fullmatch(rf"({IDENT})\s+(-?\d+)\.\.(-?\d+)", rest)
                if not mm:
                    raise SpecError(f"bad int {rest!r}")
                lo_raw, hi_raw = mm.group(2), mm.group(3)
                if len(lo_raw.lstrip("-")) > 4300 or len(hi_raw.lstrip("-")) > 4300:
                    raise SpecError("int endpoint exceeds the 4300-digit limit")
                name, lo, hi = mm.group(1), int(lo_raw), int(hi_raw)
                if lo > hi:
                    raise SpecError("empty int range")
                if hi - lo + 1 > MAX_DOMAIN_VALUES:
                    raise SpecError(f"int {name!r} has more than {MAX_DOMAIN_VALUES} values")
                if not (-(1 << 63) <= lo <= (1 << 63) - 1 and -(1 << 63) <= hi <= (1 << 63) - 1):
                    raise SpecError("int range endpoint does not fit in a signed 64-bit integer")
                dom = tuple(range(lo, hi + 1))
            if name in spec.kinds or name in KEYWORDS:
                raise SpecError(f"bad/duplicate declaration {name!r}")
            spec.kinds[name] = "bool" if kw == "var" else kw
            spec.domains[name] = dom
            spec.order.append(name)
        elif kw in ("map", "set", "rel"):
            md = _parse_map_decl(kw, rest)
            if md.name in spec.kinds:
                raise SpecError(f"bad/duplicate declaration {md.name!r}")
            spec.kinds[md.name] = "map"
            spec.maps[md.name] = md
            spec.order.append(md.name)
        elif kw == "action":
            if ":" not in rest or "=>" not in rest:
                raise SpecError(f"bad action {rest!r}")
            aname, body = rest.split(":", 1)
            aname = aname.strip()
            params_parsed = None
            hm = re.fullmatch(rf"({IDENT})\s*\((.*)\)", aname)
            if hm:
                aname = hm.group(1)
                raw_params = [x.strip() for x in hm.group(2).split(",")]
                parsed_list = []
                seen_p = set()
                for rp in raw_params:
                    pm = re.fullmatch(rf"({IDENT})\s+in\s+({IDENT})", rp)
                    if not pm:
                        raise SpecError(f"bad action parameter {rp!r} (write `k in <map>`)")
                    p_name, m_name = pm.group(1), pm.group(2)
                    if p_name in seen_p:
                        raise SpecError(f"duplicate parameter {p_name!r} in action {aname!r}")
                    seen_p.add(p_name)
                    parsed_list.append((p_name, m_name))
                params_parsed = tuple(parsed_list)
            if not re.fullmatch(IDENT, aname) or aname in KEYWORDS:
                raise SpecError(f"bad action name {aname!r}")
            if "=>" not in body:
                raise SpecError(f"bad action {rest!r}")
            g_str, e_str = body.split("=>", 1)
            actions_raw.append((aname, params_parsed, g_str.strip(), e_str.strip()))
        elif kw in ("fair", "weak_fair", "strong_fair"):
            fair_raw.append((kw, rest))
        elif kw in ("init", "rule", "assume", "trans", "forbid", "invariant", "eventually", "always_eventually"):
            e = parse_expr(rest, prec, imp)
            _check_havoc_placement(e, allow_top=False)
            if kw == "trans":
                spec.trans.append(e)
            else:
                if uses_next(e):
                    raise SpecError(f"`next.` outside trans: {raw!r}")
                if kw == "always_eventually":
                    if not isinstance(e, Imp):
                        raise SpecError("always_eventually needs `<trig> -> <goal>`")
                    spec.always_eventually.append((e.a, e.b))
                elif kw == "invariant":
                    spec.forbids.append(Not(e))
                else:
                    getattr(spec, {"init": "inits", "rule": "rules", "assume": "rules",
                                   "forbid": "forbids", "eventually": "eventually"}[kw]).append(e)
        else:
            raise SpecError(f"unknown directive {kw!r}")

    if spec.steps is None:
        spec.steps = 0
    if spec.mode in ("bmc", "induction"):
        if spec.eventually or spec.always_eventually:
            raise SpecError("eventually/always_eventually are ltl-mode properties")
        if fair_raw:
            raise SpecError("fair/weak_fair/strong_fair are ltl-mode directives")
        if not spec.forbids:
            raise SpecError("no property (forbid / eventually / always_eventually): nothing to verify")
    else:
        if spec.forbids:
            raise SpecError("forbid is a bmc/induction property")
        if spec.steps < 1:
            raise SpecError(f"steps must be >= 1 for {spec.mode}")
        if not (spec.eventually or spec.always_eventually):
            raise SpecError("no property (forbid / eventually / always_eventually): nothing to verify")

    for md in spec.maps.values():
        if md.default is not None:
            spec.inits.append(_default_init(md))

    action_names: set[str] = set()
    for aname, _p, _g, _e in actions_raw:
        if aname in spec.kinds or aname in action_names:
            raise SpecError(f"duplicate/colliding action {aname!r}")
        action_names.add(aname)
    enum_values: set = set()
    for n, k in spec.kinds.items():
        if k == "enum":
            enum_values.update(spec.domains[n])
    for md in spec.maps.values():
        if md.val_kind == "enum":
            enum_values.update(md.values)

    def modified_atoms(eff) -> set:
        modified: set = set()
        for node in _walk(eff):
            if isinstance(node, Lit):
                if node.nxt:
                    modified.update(_atoms_of(spec, node.var))
                if node.val_nxt and node.val is not None:
                    modified.update(_atoms_of(spec, node.val))
            elif isinstance(node, IntCmp):
                for side in (node.a, node.b):
                    for iv in _walk_int(side):
                        if isinstance(iv, IntVar) and iv.nxt:
                            modified.update(_atoms_of(spec, iv.var))
            elif isinstance(node, (Unchanged, Havoc)):
                for v in node.vars:
                    modified.update(_atoms_of(spec, v))
        return modified

    atoms = all_atoms(spec)
    actions_map: dict[str, Action] = {}
    plain_actions: dict[str, Action] = {}
    indexed_params: dict[str, tuple] = {}
    for aname, params_parsed, g_str, e_str in actions_raw:
        g = parse_expr(g_str, prec, imp)
        _check_havoc_placement(g, allow_top=False)
        if uses_next(g):
            raise SpecError(f"`next.` in action guard {aname!r}")
        eff = parse_expr(e_str, prec, imp)
        _check_havoc_placement(eff, allow_top=True)
        if params_parsed is None:
            instances = [(aname, None)]
        else:
            axis_lists = []
            decl_prod = 1
            for binder, mname in params_parsed:
                if binder in KEYWORDS or binder in spec.kinds or binder in action_names:
                    raise SpecError(f"action {aname!r}: binder {binder!r} collides with a declared name")
                if mname not in spec.maps:
                    raise SpecError(f"action {aname!r}: {mname!r} is not a declared map/set")
                md = spec.maps[mname]
                if md.arity != 1:
                    raise SpecError(f"action {aname!r}: {mname!r} is multi-argument; range over a 1-key map")
                if md.key_kind == "label" and binder in md.key_set:
                    raise SpecError(f"action {aname!r}: binder {binder!r} is a key of {mname!r}")
                if binder in enum_values:
                    raise SpecError(f"action {aname!r}: binder {binder!r} is an enum value")
                decl_prod *= len(md.keys)
                axis_lists.append((binder, mname, md.keys))
            if decl_prod > MAX_DOMAIN_VALUES:
                raise SpecError(f"indexed action {aname!r} exceeds {MAX_DOMAIN_VALUES} instances")
            instances = []
            for combo in itertools.product(*(ks for _, _, ks in axis_lists)):
                lbl = f"{aname}({','.join(key_text(k) for k in combo)})"
                bind = {binder: (mname, k) for (binder, mname, _), k in zip(axis_lists, combo)}
                instances.append((lbl, bind))
            spec.indexed[aname] = tuple(lbl for lbl, _ in instances)
            indexed_params[aname] = params_parsed
        for label, bind in instances:
            gi = _resolve(spec, g, bind)
            ei = _resolve(spec, eff, bind)
            modified = modified_atoms(ei)
            frame = tuple(a for a in atoms if a not in modified)
            act = Action(label, gi, ei, frame)
            actions_map[label] = act
            if bind is None:
                plain_actions[label] = act
            spec.actions.append(act)

    def _or_all(items):
        out = items[0]
        for x in items[1:]:
            out = Or(out, x)
        return out

    def _resolve_indexed_fair(kw: str, arg: str):
        # Quantifier expressions like `fair exists(k in m: ...)` take precedence.
        hm = re.fullmatch(rf"({IDENT})\s*\((.*)\)", arg)
        if hm and hm.group(1) in ("forall", "exists", "count") and ":" in hm.group(2):
            return None
        words = arg.split()
        if len(words) == 2 and words[0] in ("some", "each") and re.fullmatch(IDENT, words[1]):
            quant, target = words[0], words[1]
            if target in spec.indexed:
                return (quant, [actions_map[lbl] for lbl in spec.indexed[target]])
            if target in plain_actions:
                raise SpecError(f"{kw} {quant} {target}: not an indexed action")
            raise SpecError(f"unknown indexed action {target!r} in {kw} {quant}")
        if re.fullmatch(IDENT, arg) and arg in spec.indexed:
            raise SpecError(f"{kw} {arg}: fairness on an indexed action must be explicit (`{kw} {arg}(<key>)`, `{kw} some {arg}`, or `{kw} each {arg}`)")
        if hm:
            iname, inner = hm.group(1), hm.group(2)
            if iname in spec.indexed:
                params = indexed_params[iname]
                raw_keys = [] if not inner.strip() else [p.strip() for p in inner.split(",")]
                if len(raw_keys) != len(params):
                    raise SpecError(f"{kw} {arg}: indexed action {iname!r} expects {len(params)} key(s), got {len(raw_keys)}")
                norm_ks = []
                for rk, (_, mname) in zip(raw_keys, params):
                    if not _KEY_PART_RE.fullmatch(rk):
                        raise SpecError(f"invalid key {rk!r} in {arg!r}")
                    md = spec.maps[mname]
                    norm_ks.append(_resolve_axis_key(spec, mname, md.key_domains[0][0], md.key_domains[0][1], rk, None, check_ambig=False, allow_sym=False))
                lbl = f"{iname}({','.join(key_text(k) for k in norm_ks)})"
                return ("one", [actions_map[lbl]])
            if iname in plain_actions:
                raise SpecError(f"action {iname!r} is not an indexed action")
        return None

    for kw, arg in fair_raw:
        idx_target = _resolve_indexed_fair(kw, arg)
        if idx_target is not None:
            mode_f, acts = idx_target
            if kw == "fair":
                if mode_f == "some":
                    spec.justices.append(_or_all([ActionTaken(a.name) for a in acts]))
                else:
                    for a in acts:
                        spec.justices.append(ActionTaken(a.name))
            elif kw == "weak_fair":
                if mode_f == "some":
                    spec.justices.append(Or(Not(_or_all([a.guard for a in acts])), _or_all([ActionTaken(a.name) for a in acts])))
                else:
                    for a in acts:
                        spec.justices.append(Or(Not(a.guard), ActionTaken(a.name)))
            else:
                if mode_f == "some":
                    spec.compassions.append((_or_all([a.guard for a in acts]), _or_all([ActionTaken(a.name) for a in acts])))
                else:
                    for a in acts:
                        spec.compassions.append((a.guard, ActionTaken(a.name)))
            continue
        is_ident = bool(re.fullmatch(IDENT, arg)) and arg not in KEYWORDS
        if kw == "fair":
            if is_ident and arg in plain_actions:
                spec.justices.append(ActionTaken(arg))
            elif is_ident and arg not in spec.kinds:
                raise SpecError(f"undeclared var/action {arg!r} in fair")
            else:
                fe = parse_expr(arg, prec, imp)
                _check_havoc_placement(fe, allow_top=False)
                spec.justices.append(fe)
        elif kw == "weak_fair":
            if is_ident and arg in plain_actions:
                act = plain_actions[arg]
                spec.justices.append(Or(Not(act.guard), ActionTaken(arg)))
            elif is_ident:
                raise SpecError(f"unknown action {arg!r} in weak_fair")
            else:
                e = parse_expr(arg, prec, imp)
                _check_havoc_placement(e, allow_top=False)
                if not isinstance(e, Imp):
                    raise SpecError("weak_fair needs action or `<enabled> -> <taken>`")
                spec.justices.append(Or(Not(e.a), e.b))
        elif kw == "strong_fair":
            if is_ident and arg in plain_actions:
                act = plain_actions[arg]
                spec.compassions.append((act.guard, ActionTaken(arg)))
            elif is_ident:
                raise SpecError(f"unknown action {arg!r} in strong_fair")
            else:
                e = parse_expr(arg, prec, imp)
                _check_havoc_placement(e, allow_top=False)
                if not isinstance(e, Imp):
                    raise SpecError("strong_fair needs action or `<enabled> -> <taken>`")
                spec.compassions.append((e.a, e.b))

    res = lambda e: _resolve(spec, e)  # noqa: E731
    spec.inits = [res(e) for e in spec.inits]
    spec.rules = [res(e) for e in spec.rules]
    spec.trans = [res(e) for e in spec.trans]
    spec.forbids = [res(e) for e in spec.forbids]
    spec.eventually = [res(e) for e in spec.eventually]
    spec.always_eventually = [(res(a), res(b)) for a, b in spec.always_eventually]
    spec.justices = [res(e) for e in spec.justices]
    spec.compassions = [(res(a), res(b)) for a, b in spec.compassions]
    all_exprs = list(itertools.chain(
        spec.inits, spec.rules, spec.trans, spec.forbids, spec.eventually,
        *(spec.always_eventually), spec.justices, *(spec.compassions),
    ))
    for act in spec.actions:
        all_exprs.extend((act.guard, act.effect))
    for e in all_exprs:
        _check_expr(spec, e)
    return spec


# ---------------------------------------------------------------- evaluation
def _compile_int(e):
    if isinstance(e, IntConst):
        v = e.value
        return lambda c, n: v
    if isinstance(e, IntVar):
        return _getter(e.var, e.nxt)
    fa, fb = _compile_int(e.a), _compile_int(e.b)
    if e.op == "+":
        return lambda c, n: fa(c, n) + fb(c, n)
    return lambda c, n: fa(c, n) - fb(c, n)


def _compile(spec: Spec, e):
    """Return f(cur, nxt, act=None) -> bool where cur/nxt are dicts name->value (a map name is
    bound to a FrozenMap key->value)."""
    if isinstance(e, Pred):
        return e.fn
    if isinstance(e, BoolConst):
        val = e.value
        return lambda c, n, a=None: val
    if isinstance(e, ActionTaken):
        target = e.name
        return lambda c, n, a=None: a == target
    if isinstance(e, Havoc):
        return lambda c, n, a=None: True
    if isinstance(e, Unchanged):
        if not any(isinstance(v, Cell) for v in e.vars):
            vs = e.vars  # plain variables and whole maps (FrozenMap equality)
            return lambda c, n, a=None: all(c[v] == n[v] for v in vs)
        gs = [(_getter(v, False), _getter(v, True)) for v in e.vars]
        return lambda c, n, a=None: all(gc(c, n) == gn(c, n) for gc, gn in gs)
    if isinstance(e, IntCmp):
        fa, fb = _compile_int(e.a), _compile_int(e.b)
        op = e.op
        if op == "==":
            return lambda c, n, a=None: fa(c, n) == fb(c, n)
        if op == "!=":
            return lambda c, n, a=None: fa(c, n) != fb(c, n)
        if op == "<":
            return lambda c, n, a=None: fa(c, n) < fb(c, n)
        if op == "<=":
            return lambda c, n, a=None: fa(c, n) <= fb(c, n)
        if op == ">":
            return lambda c, n, a=None: fa(c, n) > fb(c, n)
        return lambda c, n, a=None: fa(c, n) >= fb(c, n)
    if isinstance(e, Lit):
        get = _getter(e.var, e.nxt)
        if e.op is None:
            return lambda c, n, a=None: get(c, n)
        assert e.val is not None
        kind = _kind_of(spec, e.var)
        is_var_rhs = (
            e.val_nxt
            or isinstance(e.val, Cell)
            or kind in ("bool", "map")
            or (kind == "enum" and e.val not in _dom_of(spec, e.var))
            or (kind == "int" and not re.fullmatch(r"-?\d+", e.val))
        )
        if is_var_rhs:
            rget = _getter(e.val, e.val_nxt)
            if e.op == "==":
                return lambda c, n, a=None: get(c, n) == rget(c, n)
            return lambda c, n, a=None: get(c, n) != rget(c, n)
        val = int(e.val) if kind == "int" else e.val
        if e.op == "==":
            return lambda c, n, a=None: get(c, n) == val
        return lambda c, n, a=None: get(c, n) != val
    if isinstance(e, Not):
        f = _compile(spec, e.e)
        return lambda c, n, a=None: not f(c, n, a)
    if isinstance(e, QuantR):
        fs = [_compile(spec, b) for b in e.bodies]
        if e.kind == "forall":
            return lambda c, n, a=None: all(f(c, n, a) for f in fs)
        if e.kind == "exists":
            return lambda c, n, a=None: any(f(c, n, a) for f in fs)
        cmp = {"==": lambda x, y: x == y, "!=": lambda x, y: x != y, "<": lambda x, y: x < y,
               "<=": lambda x, y: x <= y, ">": lambda x, y: x > y, ">=": lambda x, y: x >= y}[e.op]
        target = e.c
        return lambda c, n, a=None: cmp(sum(1 for f in fs if f(c, n, a)), target)
    fa, fb = _compile(spec, e.a), _compile(spec, e.b)
    if isinstance(e, And):
        return lambda c, n, a=None: fa(c, n, a) and fb(c, n, a)
    if isinstance(e, Or):
        return lambda c, n, a=None: fa(c, n, a) or fb(c, n, a)
    if isinstance(e, Imp):
        return lambda c, n, a=None: (not fa(c, n, a)) or fb(c, n, a)
    return lambda c, n, a=None: fa(c, n, a) == fb(c, n, a)


def state_domain(spec: Spec, name: str) -> list:
    """Values of one state component: the declared domain, or for a map every FrozenMap
    (key -> value) over its keys (|values| ** |keys| of them)."""
    if spec.kinds[name] != "map":
        return spec.domains[name]
    md = spec.maps[name]
    return [FrozenMap(zip(md.keys, vals)) for vals in itertools.product(md.values, repeat=len(md.keys))]


def _frame_check(frame_vars):
    """f(cur, nxt) -> bool: every frame atom (plain variable or cell) keeps its value."""
    plain = [v for v in frame_vars if not isinstance(v, Cell)]
    cells = [(v.map, v.key) for v in frame_vars if isinstance(v, Cell)]
    if not cells:
        return lambda c, n: all(c[v] == n[v] for v in plain)
    return lambda c, n: all(c[v] == n[v] for v in plain) and all(c[m][k] == n[m][k] for m, k in cells)


def _bits(m: int):
    while m:
        low = m & -m
        yield low.bit_length() - 1
        m ^= low


class Model:
    """Explicit-state model. States are indexed; sets are int bitmasks."""

    def __init__(self, spec: Spec):
        self.spec = spec
        names = spec.order
        self.states = [dict(zip(names, vals)) for vals in itertools.product(*(state_domain(spec, n) for n in names))]
        M = len(self.states)
        self.M = M
        rules = [_compile(spec, e) for e in spec.rules]
        inits = [_compile(spec, e) for e in spec.inits]
        trans = [_compile(spec, e) for e in spec.trans]
        actions = [
            (act.name, _compile(spec, act.guard), _compile(spec, act.effect), _frame_check(act.frame_vars))
            for act in spec.actions
        ]
        self.V = 0
        self.I = 0
        for i, s in enumerate(self.states):
            if all(f(s, s) for f in rules):
                self.V |= 1 << i
                if all(f(s, s) for f in inits):
                    self.I |= 1 << i
        vlist = list(_bits(self.V))
        self.succ = [0] * M
        self.edges: list[list[tuple[str | None, int]]] = [[] for _ in range(M)]
        for i in vlist:
            si = self.states[i]
            m = 0
            if actions:
                for aname, gf, ef, frame in actions:
                    if not gf(si, si):
                        continue
                    for j in vlist:
                        sj = self.states[j]
                        if (
                            frame(si, sj)
                            and ef(si, sj, aname)
                            and all(f(si, sj, aname) for f in trans)
                        ):
                            self.edges[i].append((aname, j))
                            m |= 1 << j
            else:
                for j in vlist:
                    sj = self.states[j]
                    if all(f(si, sj, None) for f in trans):
                        self.edges[i].append((None, j))
                        m |= 1 << j
            self.succ[i] = m
        self.index = {tuple(s[n] for n in names): i for i, s in enumerate(self.states)}

    @classmethod
    def from_graph(cls, spec: Spec, states: list, valid: list[int], init: list[int],
                   edges: list[list[tuple[object, int]]]) -> "Model":
        """A Model over an explicitly given state graph (states: opaque dicts; edges[i]: list of
        (label, j)). `spec` supplies mode / steps and the properties / fairness as Pred nodes."""
        self = cls.__new__(cls)
        self.spec = spec
        self.states = states
        self.M = len(states)
        self.V = 0
        for i in valid:
            self.V |= 1 << i
        self.I = 0
        for i in init:
            self.I |= 1 << i
        self.edges = edges
        self.succ = [0] * self.M
        for i, es in enumerate(edges):
            for _, j in es:
                self.succ[i] |= 1 << j
        self.index = {}
        return self

    def pred_mask(self, e) -> int:
        f = _compile(self.spec, e)
        m = 0
        for i in _bits(self.V):
            s = self.states[i]
            if f(s, s):
                m |= 1 << i
        return m

    def post(self, mask: int, within: int | None = None) -> int:
        out = 0
        for i in _bits(mask):
            out |= self.succ[i]
        return out if within is None else out & within

    def pre(self, mask: int) -> int:
        out = 0
        for i in _bits(self.V):
            if self.succ[i] & mask:
                out |= 1 << i
        return out

    def reach(self, start: int, within: int | None = None) -> int:
        within = self.V if within is None else within
        r = start & within
        frontier = r
        while frontier:
            nxt = self.post(frontier, within) & ~r
            r |= nxt
            frontier = nxt
        return r

    def layers(self, start: int, n: int, within: int | None = None) -> list[int]:
        within = self.V if within is None else within
        out = [start & within]
        for _ in range(n):
            out.append(self.post(out[-1], within))
        return out

    def gfp_infinite(self, S: int) -> int:
        """States in S from which an infinite fair path staying in S exists."""
        S &= self.V
        if not self.spec.justices and not self.spec.compassions:
            X = S
            while True:
                Y = 0
                for i in _bits(X):
                    if self.succ[i] & X:
                        Y |= 1 << i
                if Y == X:
                    return X
                X = Y

        justices = [_compile(self.spec, j) for j in self.spec.justices]
        compassions = [(_compile(self.spec, e), _compile(self.spec, t)) for e, t in self.spec.compassions]

        # Build edge list inside S: (u, act_name, v)
        s_edges: dict[int, list[tuple[str | None, int]]] = {}
        for u in _bits(S):
            s_edges[u] = [(act, v) for act, v in self.edges[u] if (S >> v) & 1]

        fair_verts = 0

        def tarjan(nodes: list[int], adj: dict[int, list[tuple[str | None, int]]]) -> list[list[int]]:
            index = 0
            indices: dict[int, int] = {}
            lowlink: dict[int, int] = {}
            on_stack: set[int] = set()
            stack: list[int] = []
            sccs: list[list[int]] = []

            for start in nodes:
                if start in indices:
                    continue
                call_stack = [(start, 0, True)]
                while call_stack:
                    v, ei, entering = call_stack.pop()
                    if entering:
                        indices[v] = lowlink[v] = index
                        index += 1
                        stack.append(v)
                        on_stack.add(v)
                    else:
                        _, w = adj[v][ei - 1]
                        lowlink[v] = min(lowlink[v], lowlink[w])
                    edges_v = adj[v]
                    while ei < len(edges_v):
                        _, w = edges_v[ei]
                        ei += 1
                        if w not in indices:
                            call_stack.append((v, ei, False))
                            call_stack.append((w, 0, True))
                            break
                        elif w in on_stack:
                            lowlink[v] = min(lowlink[v], indices[w])
                    else:
                        if lowlink[v] == indices[v]:
                            comp = []
                            while True:
                                w = stack.pop()
                                on_stack.remove(w)
                                comp.append(w)
                                if w == v:
                                    break
                            sccs.append(comp)
            return sccs

        def check_scc(comp: list[int], adj: dict[int, list[tuple[str | None, int]]]) -> None:
            nonlocal fair_verts
            cset = set(comp)
            sub_adj = {u: [(act, v) for act, v in adj[u] if v in cset] for u in comp}
            # Must be non-trivial
            if len(comp) == 1 and not sub_adj[comp[0]]:
                return
            # Check justices
            for jf in justices:
                if not any(jf(self.states[u], self.states[v], act) for u in comp for act, v in sub_adj[u]):
                    return
            # Check compassions; if E occurs without T, drop E edges and recurse
            for ef, tf in compassions:
                has_t = any(tf(self.states[u], self.states[v], act) for u in comp for act, v in sub_adj[u])
                if has_t:
                    continue
                has_e = any(ef(self.states[u], self.states[v], act) for u in comp for act, v in sub_adj[u])
                if has_e:
                    pruned = {
                        u: [(act, v) for act, v in sub_adj[u] if not ef(self.states[u], self.states[v], act)]
                        for u in comp
                    }
                    for sub in tarjan(comp, pruned):
                        check_scc(sub, pruned)
                    return
            for u in comp:
                fair_verts |= 1 << u

        for scc in tarjan(list(_bits(S)), s_edges):
            check_scc(scc, s_edges)

        # Backward reachability to fair_verts within S
        r = fair_verts
        while True:
            nxt = r
            for u in _bits(S & ~r):
                if self.succ[u] & r:
                    nxt |= 1 << u
            if nxt == r:
                return r
            r = nxt

    def closed_walk(self, v: int, c: int, S: int) -> bool:
        layer = 1 << v
        for _ in range(c):
            layer = self.post(layer, S)
        return bool(layer >> v & 1)

    def closed_walk_through(self, v: int, c: int, S: int, A: int) -> bool:
        """Closed walk of exact length c from v within S visiting an A-state at offset 1..c-1."""
        plain, flag = 1 << v, 0
        for k in range(1, c + 1):
            p2 = self.post(plain, S)
            f2 = self.post(flag, S)
            if k < c:
                f2 |= p2 & A
            plain, flag = p2, f2
        return bool(flag >> v & 1)


def _bad_mask(model: Model, spec: Spec) -> int:
    bad = 0
    for e in spec.forbids:
        bad |= model.pred_mask(e)
    return bad


def safety_verdicts(model: Model, steps: int) -> dict:
    spec = model.spec
    bad = _bad_mask(model, spec)
    F = model.layers(model.I, steps)
    B = [0] * (steps + 1)
    B[steps] = model.V
    for t in range(steps - 1, -1, -1):
        B[t] = model.pre(B[t + 1]) & model.V
    reach_all = model.reach(model.I)
    out = {
        "bmc_prefix": any(F[t] & bad for t in range(steps + 1)),
        "bmc_fullpath": any(F[t] & B[t] & bad for t in range(steps + 1)),
        "exact": bool(reach_all & bad),
        "bad_mask": bad,
        "first_bad_depth": next((t for t in range(steps + 1) if F[t] & bad), None),
    }
    for kt in (steps, steps + 1):
        S = model.V & ~bad
        cur = S
        for _ in range(kt - 1):
            cur = model.post(cur, S)
        out[f"step_fail_k{kt}"] = bool(model.post(cur) & bad) if kt >= 1 else bool(bad & model.V)
    return out


def _lasso_eventually(model: Model, goal: int, N: int) -> bool:
    """Bounded lasso, positions 0..N, loop edge T(s_N, s_l): all positions satisfy not goal."""
    if N < 0:
        return False
    S = model.V & ~goal
    P = model.layers(model.I, N, S)
    for l in range(N + 1):
        c = N - l + 1
        for v in _bits(P[l]):
            if model.closed_walk(v, c, S):
                return True
    return False


def _lasso_always_eventually(model: Model, trig: int, goal: int, N: int) -> bool:
    if N < 0:
        return False
    S = model.V & ~goal
    R = model.layers(model.I, N)
    for i in range(N + 1):
        U = R[i] & trig & S
        if not U:
            continue
        P = model.layers(U, N - i, S)
        for l in range(i, N + 1):
            c = N - l + 1
            for v in _bits(P[l - i]):
                if model.closed_walk(v, c, S):
                    return True
    for l in range(N):
        c = N - l + 1
        for v in _bits(R[l] & S):
            if model.closed_walk_through(v, c, S, trig):
                return True
    return False


def _fair_closed_walk(model: Model, start_v: int, c: int, S: int,
                      justices, compassions, trig_mask: int | None = None) -> bool:
    """Check if a fair closed walk of length c >= 1 exists from start_v within S.
    If trig_mask is not None, at least one vertex in the walk must satisfy trig_mask."""
    all_j = (1 << len(justices)) - 1
    init_trig = True if trig_mask is None else bool((trig_mask >> start_v) & 1)
    dp = {(start_v, 0, 0, 0, init_trig)}
    for step in range(c):
        nxt_dp = set()
        for u, jm, em, tm, seen_tr in dp:
            su = model.states[u]
            for act, v in model.edges[u]:
                if not ((S >> v) & 1):
                    continue
                sv = model.states[v]
                jm2 = jm
                for idx, jf in enumerate(justices):
                    if jf(su, sv, act):
                        jm2 |= 1 << idx
                em2, tm2 = em, tm
                for idx, (ef, tf) in enumerate(compassions):
                    if ef(su, sv, act):
                        em2 |= 1 << idx
                    if tf(su, sv, act):
                        tm2 |= 1 << idx
                tr2 = seen_tr or (trig_mask is not None and step < c - 1 and bool((trig_mask >> v) & 1))
                nxt_dp.add((v, jm2, em2, tm2, tr2))
        dp = nxt_dp
        if not dp:
            return False
    return any(
        u == start_v and jm == all_j and (em & ~tm) == 0 and seen_tr
        for u, jm, em, tm, seen_tr in dp
    )


def _fair_lasso_eq(model: Model, goal: int, N: int, trig: int | None = None) -> bool:
    """Bounded fair lasso with s_N == s_l (l < N) at bound N."""
    justices = [_compile(model.spec, j) for j in model.spec.justices]
    compassions = [(_compile(model.spec, e), _compile(model.spec, t)) for e, t in model.spec.compassions]
    S = model.V & ~goal
    if trig is None:
        P = model.layers(model.I, N, S)
        for l in range(N):
            c = N - l
            for v in _bits(P[l]):
                if _fair_closed_walk(model, v, c, S, justices, compassions):
                    return True
        return False
    R = model.layers(model.I, N)
    # Trigger at i <= l
    for i in range(N):
        U = R[i] & trig & S
        if not U:
            continue
        P = model.layers(U, N - i, S)
        for l in range(i, N):
            c = N - l
            for v in _bits(P[l - i]):
                if _fair_closed_walk(model, v, c, S, justices, compassions):
                    return True
    # Trigger inside loop (i >= l)
    for l in range(N):
        c = N - l
        for v in _bits(R[l] & S):
            if _fair_closed_walk(model, v, c, S, justices, compassions, trig_mask=trig):
                return True
    return False


def ltl_verdicts(model: Model, steps: int) -> dict:
    spec = model.spec
    exact = False
    bt = False
    be = False
    has_fair = bool(spec.justices or spec.compassions)
    reach_all = model.reach(model.I)
    for e in spec.eventually:
        goal = model.pred_mask(e)
        X = model.gfp_infinite(model.V & ~goal)
        exact |= bool(model.I & X)
        if has_fair:
            be |= _fair_lasso_eq(model, goal, steps)
        else:
            bt |= _lasso_eventually(model, goal, steps)
            be |= _lasso_eventually(model, goal, steps - 1)
    for a, b in spec.always_eventually:
        trig, goal = model.pred_mask(a), model.pred_mask(b)
        X = model.gfp_infinite(model.V & ~goal)
        exact |= bool(reach_all & trig & X)
        if has_fair:
            be |= _fair_lasso_eq(model, goal, steps, trig=trig)
        else:
            bt |= _lasso_always_eventually(model, trig, goal, steps)
            be |= _lasso_always_eventually(model, trig, goal, steps - 1)
    # Fair-run (non-vacuity) check of ltl / ltl_complete: some fair lasso with exactly
    # `steps` transitions (s_N == s_l, fairness over the loop) starts in an initial state,
    # ignoring the properties. Without one, "no violating lasso" would hold vacuously.
    fair_run = _fair_lasso_eq(model, 0, steps)
    return {"exact": exact, "bounded_trans": bt, "bounded_eq": be, "fair_run": fair_run}


def verdicts(spec: Spec) -> dict:
    return model_verdicts(Model(spec))


def model_verdicts(model: Model) -> dict:
    spec = model.spec
    if spec.mode in ("bmc", "induction"):
        v = safety_verdicts(model, spec.steps)
    else:
        v = ltl_verdicts(model, spec.steps)
    v["vacuous"] = model.I == 0
    v["model"] = model
    return v


def _props(spec: Spec) -> list[tuple[str, int, dict]]:
    """(kind, index, replacement fields of a spec that keeps only this property)."""
    if spec.mode in ("bmc", "induction"):
        return [("forbid", i, {"forbids": [f]}) for i, f in enumerate(spec.forbids)]
    out = [("eventually", i, {"eventually": [e], "always_eventually": []}) for i, e in enumerate(spec.eventually)]
    out += [("always_eventually", i, {"eventually": [], "always_eventually": [p]})
            for i, p in enumerate(spec.always_eventually)]
    return out


def property_verdicts(model: Model) -> list[dict]:
    """Verdicts of each property alone, in order (forbid / invariant lines in bmc / induction;
    eventually lines then always_eventually lines in ltl / ltl_complete). Keys as in
    verdicts() without `model` / `bad_mask`, plus `kind` and `index`."""
    import copy
    import dataclasses

    out = []
    for kind, idx, repl in _props(model.spec):
        m2 = copy.copy(model)
        m2.spec = dataclasses.replace(model.spec, **repl)
        v = model_verdicts(m2)
        v.pop("model", None)
        v.pop("bad_mask", None)
        out.append(dict(v, kind=kind, index=idx))
    return out


@dataclass
class Exploration:
    """Expected values of design 7.2 item 1, all in public names.

    space        "full": every state satisfying the `rule`/`assume` lines (pre-states of all
                 transitions); "reachable": only states reachable from an initial state
    states       frozenset of frozen public states of the space
    inits        frozenset of frozen public initial states
    transitions  frozenset of (pre, label, post); label is the public action name
                 ("lock(alice)", "go") or None for a spec without actions
    verdicts     mode-level verdicts of verdicts() (booleans / first_bad_depth only)
    properties   property_verdicts()
    property_states  per property: frozenset of states (in the space) satisfying the forbid /
                 eventually goal, or (trigger states, goal states) for always_eventually
    justice_edges    per justice: frozenset of transitions satisfying it
    compassion_edges per compassion: (enabled transitions, taken transitions)
    """
    space: str
    states: frozenset
    inits: frozenset
    transitions: frozenset
    verdicts: dict
    properties: list
    property_states: list
    justice_edges: list
    compassion_edges: list


def explore_model(model: Model, pub_state, pub_label, space: str = "full") -> Exploration:
    """Exploration of any Model (reference-built or Model.from_graph); pub_state(i) is the frozen
    public form of state i and pub_label(label) the public action label."""
    if space not in ("full", "reachable"):
        raise ValueError(f"space must be 'full' or 'reachable', not {space!r}")
    spec = model.spec
    S = model.V if space == "full" else model.reach(model.I)
    idx = list(_bits(S))
    frozen = {i: pub_state(i) for i in idx}
    trans = set()
    for i in idx:
        for lbl, j in model.edges[i]:
            if j not in frozen:
                frozen[j] = pub_state(j)
            trans.add((frozen[i], pub_label(lbl), frozen[j]))
    v = model_verdicts(model)
    v.pop("model", None)
    v.pop("bad_mask", None)

    def states_of(e) -> frozenset:
        m = model.pred_mask(e) & S
        return frozenset(frozen[i] for i in _bits(m))

    pstates: list = []
    for kind, _, repl in _props(spec):
        if kind == "forbid":
            pstates.append(states_of(repl["forbids"][0]))
        elif kind == "eventually":
            pstates.append(states_of(repl["eventually"][0]))
        else:
            a, b = repl["always_eventually"][0]
            pstates.append((states_of(a), states_of(b)))

    def edges_of(e) -> frozenset:
        f = _compile(spec, e)
        out = set()
        for i in idx:
            for lbl, j in model.edges[i]:
                if f(model.states[i], model.states[j], lbl):
                    out.add((frozen[i], pub_label(lbl), frozen[j]))
        return frozenset(out)

    return Exploration(
        space=space,
        states=frozenset(frozen[i] for i in idx),
        inits=frozenset(frozen[i] for i in _bits(model.I & S)),
        transitions=frozenset(trans),
        verdicts=v,
        properties=property_verdicts(model),
        property_states=pstates,
        justice_edges=[edges_of(j) for j in spec.justices],
        compassion_edges=[(edges_of(e), edges_of(t)) for e, t in spec.compassions],
    )


def explore(text: str, space: str = "full", base_dir: Path | None = None,
            source_name: str | None = None) -> Exploration:
    """Initial states, labelled transitions and per-property verdicts of a `.xry` text,
    computed by the reference (maps kept as dicts, never expanded), in public names.
    Raises SpecError for an invalid spec."""
    spec = parse_spec(text, base_dir=base_dir, source_name=source_name)
    model = Model(spec)
    return explore_model(model, lambda i: freeze(public_state(spec, model.states[i])), lambda lbl: lbl, space)


# ---------------------------------------------------------------- trace validation
def public_names(spec: Spec) -> list[tuple[str, object]]:
    """[(public name, ref)] of every state component: plain variables by name, every map cell
    as `m[key]` (keys in declaration order)."""
    return [(public_name(a), a) for a in all_atoms(spec)]


def public_state(spec: Spec, state: dict) -> dict:
    """Flat public form of a reference state: {"x": 3, "m[7]": True, "s[alice]": "busy"}."""
    out = {}
    for a in all_atoms(spec):
        out[public_name(a)] = state[a.map][a.key] if isinstance(a, Cell) else state[a]
    return out


def freeze(public: dict) -> tuple:
    """Hashable form of a public state (sorted (name, value) pairs)."""
    return tuple(sorted(public.items()))


def decode_trace(spec: Spec, trace: list[dict]) -> list[dict]:
    """Check the pipeline's trace rows ({public name: bool | enum value | int value}, one key per
    declared variable and per map cell `m[key]`) and return them as reference states. Raises
    ValueError on a missing or extra name, a wrongly typed value or a value outside the domain."""
    pubs = public_names(spec)
    names = [p for p, _ in pubs]
    out = []
    for t, row in enumerate(trace):
        if set(row) != set(names):
            raise ValueError(f"step {t}: names {sorted(row)} != declarations {sorted(names)}")
        st: dict = {}
        cells: dict = {}
        for pub, a in pubs:
            kind, v = _kind_of(spec, a), row[pub]
            if kind == "bool":
                ok = isinstance(v, bool)
            elif kind == "int":
                ok = isinstance(v, int) and not isinstance(v, bool) and v in _dom_of(spec, a)
            else:
                ok = isinstance(v, str) and v in _dom_of(spec, a)
            if not ok:
                raise ValueError(f"step {t}: {kind} {pub} has value {v!r}")
            if isinstance(a, Cell):
                cells.setdefault(a.map, {})[a.key] = v
            else:
                st[a] = v
        for n in spec.order:
            if n in spec.maps:
                st[n] = FrozenMap((k, cells[n][k]) for k in spec.maps[n].keys)
        out.append({n: st[n] for n in spec.order})
    return out


def _sat(spec, e, s, n=None, act=None):
    return _compile(spec, e)(s, n if n is not None else s, act)


def _is_state(spec, s):
    return all(_sat(spec, r, s) for r in spec.rules)


def _matching_actions(spec, s, n) -> list[str | None]:
    if not spec.actions:
        return [None] if all(_compile(spec, e)(s, n, None) for e in spec.trans) else []
    matched = []
    for act in spec.actions:
        if (
            _compile(spec, act.guard)(s, s, None)
            and _frame_check(act.frame_vars)(s, n)
            and _compile(spec, act.effect)(s, n, act.name)
            and all(_compile(spec, e)(s, n, act.name) for e in spec.trans)
        ):
            matched.append(act.name)
    return matched


def _step_ok(spec, s, n):
    return bool(_matching_actions(spec, s, n))


def _bad(spec, s):
    return any(_sat(spec, f, s) for f in spec.forbids)


def _fair_loop_exists(spec: Spec, st: list[dict], start_cyc: int, end_cyc: int) -> bool:
    if not spec.justices and not spec.compassions:
        return True
    justices = [_compile(spec, j) for j in spec.justices]
    compassions = [(_compile(spec, e), _compile(spec, t)) for e, t in spec.compassions]
    all_j = (1 << len(justices)) - 1
    states = {(0, 0, 0)}
    for t in range(start_cyc, end_cyc):
        acts = _matching_actions(spec, st[t], st[t + 1])
        if not acts:
            return False
        nxt = set()
        for act in acts:
            j_step = 0
            for idx, jf in enumerate(justices):
                if jf(st[t], st[t + 1], act):
                    j_step |= 1 << idx
            e_step, t_step = 0, 0
            for idx, (ef, tf) in enumerate(compassions):
                if ef(st[t], st[t + 1], act):
                    e_step |= 1 << idx
                if tf(st[t], st[t + 1], act):
                    t_step |= 1 << idx
            for jm, em, tm in states:
                nxt.add((jm | j_step, em | e_step, tm | t_step))
        states = nxt
    return any(jm == all_j and (em & ~tm) == 0 for jm, em, tm in states)


def validate_trace(spec: Spec, phase: str, trace, loop_start, rv: dict | None = None,
                   convention: str = "eq") -> tuple[bool, str]:
    """Check that a VIOLATION / INCONCLUSIVE trace is a genuine witness of the pipeline's
    selected semantics. Returns (ok, reason)."""
    if not trace:
        return False, "empty trace"
    try:
        st = decode_trace(spec, trace)
    except ValueError as e:
        return False, f"decode: {e}"
    for t, s in enumerate(st):
        if not _is_state(spec, s):
            return False, f"rule violated at step {t}"
    for t in range(len(st) - 1):
        if not _step_ok(spec, st[t], st[t + 1]):
            return False, f"trans violated {t}->{t + 1}"
    from_init = all(_sat(spec, e, st[0]) for e in spec.inits)
    if phase == "inductive_step":
        if len(st) != spec.steps + 2:
            return False, f"induction-step trace has {len(st)} states, expected steps+2 = {spec.steps + 2}"
        if not _bad(spec, st[-1]):
            return False, "induction-step trace: last state not bad"
        if any(_bad(spec, s) for s in st[:-1]):
            return False, "induction-step trace: bad state before last (non-standard)"
        return True, "induction-step cex" + (" (also from init)" if from_init else "")
    if not from_init:
        return False, "init violated at step 0"
    if phase == "ltl_completeness":
        if len(st) != spec.steps + 1:
            return False, f"completeness trace has {len(st)} states, expected steps+1 = {spec.steps + 1}"
        return True, "simple product path witness"
    if spec.mode in ("bmc", "induction"):
        if rv is None:
            rv = verdicts(spec)
        depth = rv["first_bad_depth"]
        if not _bad(spec, st[-1]):
            return False, "last state of the trace is not forbidden"
        if any(_bad(spec, s) for s in st[:-1]):
            return False, "trace continues past a forbidden state"
        if depth is None or len(st) - 1 != depth:
            return False, f"trace ends at depth {len(st) - 1}, first reachable bad depth is {depth}"
        return True, f"bad at step {depth} (first reachable)"
    # ltl / ltl_complete lasso
    N = len(st) - 1
    if N != spec.steps:
        return False, f"lasso has {len(st)} states, expected steps+1 = {spec.steps + 1}"
    if loop_start is None or not (0 <= loop_start < len(st)):
        return False, f"bad loop_start {loop_start!r}"
    l = loop_start
    if convention == "eq":
        if not (l < N and st[N] == st[l]):
            diag = " (only a loop edge T(s_N,s_l) closes it)" if _step_ok(spec, st[N], st[l]) else ""
            return False, f"loop: state {N} differs from loop start {l}{diag}"
        word, start_cyc, conv = st[:N], l, "s_N==s_l"
        if not _fair_loop_exists(spec, st, l, N):
            return False, "lasso loop violates fairness constraint"
    else:
        if not _step_ok(spec, st[N], st[l]):
            return False, f"loop-back {N}->{l} is not a transition"
        word, start_cyc, conv = st, l, "T(s_N,s_l)"
    for e in spec.eventually:
        if not any(_sat(spec, e, s) for s in word):
            return True, f"eventually violated, lasso {conv}"
    for a, b in spec.always_eventually:
        for j, s in enumerate(word):
            if _sat(spec, a, s):
                later = word[min(j, start_cyc):]
                if not any(_sat(spec, b, x) for x in later):
                    return True, f"always_eventually violated at {j}, lasso {conv}"
    return False, "lasso is genuine but no liveness property is violated on it"
