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
"""
from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field
from pathlib import Path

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
}


class SpecError(Exception):
    pass


KEYWORDS = {"not", "and", "or", "next", "unchanged", "havoc", "true", "false"}
MODES = ("bmc", "induction", "ltl", "ltl_complete")
MAX_DOMAIN_VALUES = 1024
MAX_INT_CMP_PRODUCT = 4096
IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
LINE_RE = re.compile(r"^(\w+)\s*(.*)$")


# ---------------------------------------------------------------- AST
@dataclass(frozen=True)
class BoolConst:
    value: bool


@dataclass(frozen=True)
class Lit:
    nxt: bool
    var: str
    op: str | None  # None for bool vars, "==" / "!=" for comparison
    val: str | None
    val_nxt: bool = False


@dataclass(frozen=True)
class ActionTaken:
    name: str


@dataclass(frozen=True)
class Unchanged:
    vars: tuple[str, ...]


@dataclass(frozen=True)
class Havoc:
    vars: tuple[str, ...]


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
    var: str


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
class Action:
    name: str
    guard: object
    effect: object
    frame_vars: tuple[str, ...]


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
    if isinstance(e, (BoolConst, ActionTaken)):
        return False
    if isinstance(e, (Unchanged, Havoc)):
        return True
    if isinstance(e, Lit):
        return e.nxt or e.val_nxt
    if isinstance(e, IntCmp):
        return _int_uses_next(e.a) or _int_uses_next(e.b)
    if isinstance(e, Not):
        return uses_next(e.e)
    return uses_next(e.a) or uses_next(e.b)


def _walk(e):
    yield e
    if isinstance(e, Not):
        yield from _walk(e.e)
    elif isinstance(e, (And, Or, Imp, Iff)):
        yield from _walk(e.a)
        yield from _walk(e.b)


# ---------------------------------------------------------------- parser
_TOKEN_RE = re.compile(r"\s*(?:(?P<op><->|->|==|!=|<=|>=|[(),+\-<>])|(?P<word>[\w.]+))")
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
        toks.append(m.group("op") or m.group("word"))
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

    def int_term(self):
        tok = self.peek()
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
        m = re.fullmatch(rf"(next\.)?({IDENT})", tok)
        if not m:
            raise SpecError(f"bad int token {tok!r}")
        nxt, var = bool(m.group(1)), m.group(2)
        if var in KEYWORDS:
            raise SpecError(f"keyword {var!r} in int expr")
        return IntVar(nxt, var)

    def unary(self):
        tok = self.peek()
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
                if not re.fullmatch(IDENT, v) or v in KEYWORDS:
                    raise SpecError(f"bad var in {fn}(): {v!r}")
                names.append(v)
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
        m_lhs = re.fullmatch(rf"(next\.)?({IDENT})", tok)
        if not m_lhs:
            raise SpecError(f"bad literal {tok!r}")
        nxt, var = bool(m_lhs.group(1)), m_lhs.group(2)
        if var in KEYWORDS:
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


def _check_expr(spec: Spec, root):
    unch_vars: set[str] = set()
    havoc_vars: set[str] = set()
    for node in _walk(root):
        if isinstance(node, Lit):
            if node.var not in spec.kinds:
                raise SpecError(f"undeclared variable {node.var!r}")
            kind = spec.kinds[node.var]
            if kind == "bool":
                if node.op is not None:
                    assert node.val is not None
                    if not re.fullmatch(IDENT, node.val) or node.val in KEYWORDS:
                        raise SpecError(f"bad boolean comparison rhs {node.val!r}")
                    if node.val not in spec.kinds:
                        raise SpecError(f"undeclared variable {node.val!r}")
                    if spec.kinds[node.val] != "bool":
                        raise SpecError(f"cannot compare bool {node.var!r} with {spec.kinds[node.val]} {node.val!r}")
            elif kind == "enum":
                if node.op is None:
                    raise SpecError(f"bare enum var {node.var!r} used as literal")
                assert node.val is not None
                dom = spec.domains[node.var]
                if not node.val_nxt and node.val in dom:
                    if spec.kinds.get(node.val) == "enum":
                        raise SpecError(f"ambiguous enum identifier {node.val!r}")
                else:
                    if not re.fullmatch(IDENT, node.val) or node.val in KEYWORDS:
                        raise SpecError(f"value {node.val!r} not in domain of {node.var!r}")
                    if node.val not in spec.kinds:
                        raise SpecError(f"value {node.val!r} not in domain of {node.var!r}")
                    if spec.kinds[node.val] != "enum":
                        raise SpecError(f"cannot compare enum {node.var!r} with {spec.kinds[node.val]} {node.val!r}")
                    if spec.domains[node.val] != dom:
                        raise SpecError(f"enum domain mismatch between {node.var!r} and {node.val!r}")
            else:
                if node.op is None:
                    raise SpecError(f"bare int var {node.var!r} used as literal")
                assert node.val is not None
                dom = spec.domains[node.var]
                if not node.val_nxt and re.fullmatch(r"-?\d+", node.val):
                    if int(node.val) not in dom:
                        raise SpecError(f"value {node.val!r} not in domain of {node.var!r}")
                else:
                    if not re.fullmatch(IDENT, node.val) or node.val in KEYWORDS:
                        raise SpecError(f"value {node.val!r} not in domain of {node.var!r}")
                    if node.val not in spec.kinds:
                        raise SpecError(f"value {node.val!r} not in domain of {node.var!r}")
                    if spec.kinds[node.val] != "int":
                        raise SpecError(f"cannot compare int {node.var!r} with {spec.kinds[node.val]} {node.val!r}")
        elif isinstance(node, IntCmp):
            seen_iv: list[tuple[bool, str]] = []
            for side in (node.a, node.b):
                for iv in _walk_int(side):
                    if isinstance(iv, IntVar):
                        if iv.var not in spec.kinds:
                            raise SpecError(f"undeclared variable {iv.var!r}")
                        if spec.kinds[iv.var] != "int":
                            raise SpecError(f"arithmetic/ordered comparison on {spec.kinds[iv.var]} {iv.var!r}")
                        key = (iv.nxt, iv.var)
                        if key not in seen_iv:
                            seen_iv.append(key)
            if isinstance(node.a, IntVar) and isinstance(node.b, IntConst):
                if node.b.value not in spec.domains[node.a.var]:
                    raise SpecError(f"out-of-range int comparison on {node.a.var!r}: {node.b.value}")
            elif isinstance(node.b, IntVar) and isinstance(node.a, IntConst):
                if node.a.value not in spec.domains[node.b.var]:
                    raise SpecError(f"out-of-range int comparison on {node.b.var!r}: {node.a.value}")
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
                    prod *= len(spec.domains[vn])
                    if prod > MAX_INT_CMP_PRODUCT:
                        raise SpecError(f"int comparison product > {MAX_INT_CMP_PRODUCT}")
        elif isinstance(node, Unchanged):
            for v in node.vars:
                if v not in spec.kinds:
                    raise SpecError(f"undeclared variable {v!r} in unchanged()")
            unch_vars.update(node.vars)
        elif isinstance(node, Havoc):
            for v in node.vars:
                if v not in spec.kinds:
                    raise SpecError(f"undeclared variable {v!r} in havoc()")
            havoc_vars.update(node.vars)
    if unch_vars & havoc_vars:
        raise SpecError(f"conflicting unchanged() and havoc() on {sorted(unch_vars & havoc_vars)[0]!r}")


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
    actions_raw: list[tuple[str, str, str]] = []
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
                name, lo, hi = mm.group(1), int(mm.group(2)), int(mm.group(3))
                if lo > hi:
                    raise SpecError("empty int range")
                if hi - lo + 1 > MAX_DOMAIN_VALUES:
                    raise SpecError(f"int {name!r} has more than {MAX_DOMAIN_VALUES} values")
                dom = tuple(range(lo, hi + 1))
            if name in spec.kinds or name in KEYWORDS:
                raise SpecError(f"bad/duplicate declaration {name!r}")
            spec.kinds[name] = "bool" if kw == "var" else kw
            spec.domains[name] = dom
            spec.order.append(name)
        elif kw == "action":
            if ":" not in rest or "=>" not in rest:
                raise SpecError(f"bad action {rest!r}")
            aname, body = rest.split(":", 1)
            aname = aname.strip()
            if not re.fullmatch(IDENT, aname) or aname in KEYWORDS:
                raise SpecError(f"bad action name {aname!r}")
            if "=>" not in body:
                raise SpecError(f"bad action {rest!r}")
            g_str, e_str = body.split("=>", 1)
            actions_raw.append((aname, g_str.strip(), e_str.strip()))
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

    actions_map: dict[str, Action] = {}
    for aname, g_str, e_str in actions_raw:
        if aname in spec.kinds or aname in actions_map:
            raise SpecError(f"duplicate/colliding action {aname!r}")
        g = parse_expr(g_str, prec, imp)
        _check_havoc_placement(g, allow_top=False)
        if uses_next(g):
            raise SpecError(f"`next.` in action guard {aname!r}")
        eff = parse_expr(e_str, prec, imp)
        _check_havoc_placement(eff, allow_top=True)
        modified = set()
        for node in _walk(eff):
            if isinstance(node, Lit):
                if node.nxt:
                    modified.add(node.var)
                if node.val_nxt and node.val is not None:
                    modified.add(node.val)
            elif isinstance(node, IntCmp):
                for side in (node.a, node.b):
                    for iv in _walk_int(side):
                        if isinstance(iv, IntVar) and iv.nxt:
                            modified.add(iv.var)
            elif isinstance(node, (Unchanged, Havoc)):
                modified.update(node.vars)
        frame = tuple(v for v in spec.order if v not in modified)
        act = Action(aname, g, eff, frame)
        actions_map[aname] = act
        spec.actions.append(act)

    for kw, arg in fair_raw:
        is_ident = bool(re.fullmatch(IDENT, arg)) and arg not in KEYWORDS
        if kw == "fair":
            if is_ident and arg in actions_map:
                spec.justices.append(ActionTaken(arg))
            elif is_ident and arg not in spec.kinds:
                raise SpecError(f"undeclared var/action {arg!r} in fair")
            else:
                fe = parse_expr(arg, prec, imp)
                _check_havoc_placement(fe, allow_top=False)
                spec.justices.append(fe)
        elif kw == "weak_fair":
            if is_ident and arg in actions_map:
                act = actions_map[arg]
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
            if is_ident and arg in actions_map:
                act = actions_map[arg]
                spec.compassions.append((act.guard, ActionTaken(arg)))
            elif is_ident:
                raise SpecError(f"unknown action {arg!r} in strong_fair")
            else:
                e = parse_expr(arg, prec, imp)
                _check_havoc_placement(e, allow_top=False)
                if not isinstance(e, Imp):
                    raise SpecError("strong_fair needs action or `<enabled> -> <taken>`")
                spec.compassions.append((e.a, e.b))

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
        var, nxt = e.var, e.nxt
        return (lambda c, n: n[var]) if nxt else (lambda c, n: c[var])
    fa, fb = _compile_int(e.a), _compile_int(e.b)
    if e.op == "+":
        return lambda c, n: fa(c, n) + fb(c, n)
    return lambda c, n: fa(c, n) - fb(c, n)


def _compile(spec: Spec, e):
    """Return f(cur, nxt, act=None) -> bool where cur/nxt are dicts name->value."""
    if isinstance(e, BoolConst):
        val = e.value
        return lambda c, n, a=None: val
    if isinstance(e, ActionTaken):
        target = e.name
        return lambda c, n, a=None: a == target
    if isinstance(e, Havoc):
        return lambda c, n, a=None: True
    if isinstance(e, Unchanged):
        vs = e.vars
        return lambda c, n, a=None: all(c[v] == n[v] for v in vs)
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
        var, nxt = e.var, e.nxt
        if e.op is None:
            return (lambda c, n, a=None: n[var]) if nxt else (lambda c, n, a=None: c[var])
        assert e.val is not None
        kind = spec.kinds[var]
        is_var_rhs = (
            e.val_nxt
            or kind == "bool"
            or (kind == "enum" and e.val not in spec.domains[var])
            or (kind == "int" and not re.fullmatch(r"-?\d+", e.val))
        )
        if is_var_rhs:
            rvar, rnxt = e.val, e.val_nxt
            if e.op == "==":
                return lambda c, n, a=None: (n[var] if nxt else c[var]) == (n[rvar] if rnxt else c[rvar])
            return lambda c, n, a=None: (n[var] if nxt else c[var]) != (n[rvar] if rnxt else c[rvar])
        val = int(e.val) if kind == "int" else e.val
        if e.op == "==":
            return (lambda c, n, a=None: n[var] == val) if nxt else (lambda c, n, a=None: c[var] == val)
        return (lambda c, n, a=None: n[var] != val) if nxt else (lambda c, n, a=None: c[var] != val)
    if isinstance(e, Not):
        f = _compile(spec, e.e)
        return lambda c, n, a=None: not f(c, n, a)
    fa, fb = _compile(spec, e.a), _compile(spec, e.b)
    if isinstance(e, And):
        return lambda c, n, a=None: fa(c, n, a) and fb(c, n, a)
    if isinstance(e, Or):
        return lambda c, n, a=None: fa(c, n, a) or fb(c, n, a)
    if isinstance(e, Imp):
        return lambda c, n, a=None: (not fa(c, n, a)) or fb(c, n, a)
    return lambda c, n, a=None: fa(c, n, a) == fb(c, n, a)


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
        self.states = [dict(zip(names, vals)) for vals in itertools.product(*(spec.domains[n] for n in names))]
        M = len(self.states)
        self.M = M
        rules = [_compile(spec, e) for e in spec.rules]
        inits = [_compile(spec, e) for e in spec.inits]
        trans = [_compile(spec, e) for e in spec.trans]
        actions = [
            (act.name, _compile(spec, act.guard), _compile(spec, act.effect), act.frame_vars)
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
                            all(si[v] == sj[v] for v in frame)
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
    model = Model(spec)
    if spec.mode in ("bmc", "induction"):
        v = safety_verdicts(model, spec.steps)
    else:
        v = ltl_verdicts(model, spec.steps)
    v["vacuous"] = model.I == 0
    v["model"] = model
    return v


# ---------------------------------------------------------------- trace validation
def decode_trace(spec: Spec, trace: list[dict]) -> list[dict]:
    """Check the pipeline's trace rows ({name: bool | enum value | int value}, one key per
    declaration) and return them as reference states. Raises ValueError on a missing or
    extra name, a wrongly typed value or a value outside the domain."""
    out = []
    for t, row in enumerate(trace):
        if set(row) != set(spec.order):
            raise ValueError(f"step {t}: names {sorted(row)} != declarations {sorted(spec.order)}")
        st = {}
        for n in spec.order:
            kind, v = spec.kinds[n], row[n]
            if kind == "bool":
                ok = isinstance(v, bool)
            elif kind == "int":
                ok = isinstance(v, int) and not isinstance(v, bool) and v in spec.domains[n]
            else:
                ok = isinstance(v, str) and v in spec.domains[n]
            if not ok:
                raise ValueError(f"step {t}: {kind} {n} has value {v!r}")
            st[n] = v
        out.append(st)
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
            and all(s[v] == n[v] for v in act.frame_vars)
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
