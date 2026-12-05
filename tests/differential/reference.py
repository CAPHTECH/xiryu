"""Independent reference semantics for the xiryu `.xry` DSL (stdlib only).

Written from docs/dsl-reference.en.md and skills/xiryu/references/xry-dsl.md
(plus the examples), WITHOUT consulting xiryu-forge/bmc_compiler.py.

The evaluator is explicit-state: it enumerates every assignment of the
declared variables, keeps those satisfying all `rule`s, builds the transition
relation from all `trans` lines, and answers each mode by graph search.

Semantic decisions (D*) where the docs are silent are listed in AMBIGUITIES
and are reported by the differential runner rather than silently assumed.
"""
from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field

AMBIGUITIES = {
    "D1-precedence": "Binding of mixed `and`/`or` without parentheses and associativity of "
                     "chained `->` are undocumented. Reference: not > and > or > -> ; `->` right-assoc.",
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
    "D10-mode-property": "Docs scope forbid to bmc/induction and eventually/always_eventually to ltl; "
                         "the reference rejects a property used in the wrong mode instead of ignoring it.",
    "D11-no-property": "A spec without any property is rejected (the compiler used to answer "
                       "VERIFIED, e.g. for an empty file). Missing `steps` defaults to 0 as in the code.",
    "D9-next-not": "`next.not x` is undocumented (doc form is `not next.x`); the reference rejects it.",
}


class SpecError(Exception):
    pass


KEYWORDS = {"not", "and", "or", "next"}
# docs/dsl-reference.en.md: "An `enum` or `int` may have at most 1024 values
# (`hi - lo + 1 <= 1024`); a wider one is a spec error". Checked on the count, before a domain
# (or any state) is built.
MAX_DOMAIN_VALUES = 1024
IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
# Values: enum members are [A-Za-z0-9_]+; int values may be negative (`int n -2..1`, `n==-1`).
ATOM_RE = re.compile(rf"^(next\.)?({IDENT})(?:(==|!=)(-?[A-Za-z0-9_]+))?$")
LINE_RE = re.compile(r"^(\w+)\s*(.*)$")


# ---------------------------------------------------------------- AST
@dataclass(frozen=True)
class Lit:
    nxt: bool
    var: str
    op: str | None  # None for bool vars, "==" / "!=" for enum/int
    val: str | None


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


def uses_next(e) -> bool:
    if isinstance(e, Lit):
        return e.nxt
    if isinstance(e, Not):
        return uses_next(e.e)
    return uses_next(e.a) or uses_next(e.b)


# ---------------------------------------------------------------- parser
def _tokenize(s: str) -> list[str]:
    toks: list[str] = []
    for part in s.replace("(", " ( ").replace(")", " ) ").split():
        if part.endswith("->") and part != "->":
            toks += [part[:-2], "->"]
        else:
            toks.append(part)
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

    def unary(self):
        tok = self.peek()
        if tok == "not":
            self.take()
            return Not(self.unary())
        if tok == "(":
            self.take()
            e = self.imp()
            self.take(")")
            return e
        tok = self.take()
        m = ATOM_RE.match(tok)
        if not m:
            raise SpecError(f"bad literal {tok!r}")
        nxt, var, op, val = bool(m.group(1)), m.group(2), m.group(3), m.group(4)
        if var in KEYWORDS:
            raise SpecError(f"bad literal {tok!r} (keyword used as variable; e.g. `next.not x` is not "
                            f"valid syntax, write `not next.x`)")
        return Lit(nxt, var, op, val)


def parse_expr(s: str, prec: str = "std", imp: str = "right"):
    p = _P(_tokenize(s), prec, imp)
    if p.peek() is None:
        raise SpecError("empty expression")
    e = p.imp()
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


def _check_lit(spec: Spec, lit: Lit):
    if lit.var not in spec.kinds:
        raise SpecError(f"undeclared variable {lit.var!r}")
    kind = spec.kinds[lit.var]
    if kind == "bool":
        if lit.op is not None:
            raise SpecError(f"comparison on bool var {lit.var!r}")
    else:
        if lit.op is None:
            raise SpecError(f"bare {kind} var {lit.var!r} used as literal")
        dom = spec.domains[lit.var]
        v = int(lit.val) if kind == "int" and re.fullmatch(r"-?\d+", lit.val) else lit.val
        if v not in dom:
            raise SpecError(f"value {lit.val!r} not in domain of {lit.var!r}")


def _walk(e):
    if isinstance(e, Lit):
        yield e
    elif isinstance(e, Not):
        yield from _walk(e.e)
    else:
        yield from _walk(e.a)
        yield from _walk(e.b)


def parse_spec(text: str, prec: str = "std", imp: str = "right") -> Spec:
    spec = Spec()
    seen_mode = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = LINE_RE.match(line)
        if not m:
            raise SpecError(f"bad line {raw!r}")
        kw, rest = m.group(1), m.group(2).strip()
        if kw == "mode":
            if rest not in ("bmc", "induction", "ltl"):
                raise SpecError(f"unknown mode {rest!r}")
            if seen_mode:
                raise SpecError("duplicate mode")
            seen_mode = True
            spec.mode = rest
        elif kw == "steps":
            if not re.fullmatch(r"\d+", rest):
                raise SpecError(f"bad steps {rest!r}")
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
        elif kw in ("init", "rule", "trans", "forbid", "eventually", "always_eventually"):
            e = parse_expr(rest, prec, imp)
            if kw == "trans":
                spec.trans.append(e)
            else:
                if uses_next(e):
                    raise SpecError(f"`next.` outside trans: {raw!r}")
                if kw == "always_eventually":
                    if not isinstance(e, Imp):
                        raise SpecError("always_eventually needs `<trig> -> <goal>`")
                    spec.always_eventually.append((e.a, e.b))
                else:
                    getattr(spec, {"init": "inits", "rule": "rules", "forbid": "forbids",
                                   "eventually": "eventually"}[kw]).append(e)
        else:
            raise SpecError(f"unknown directive {kw!r}")
    if spec.steps is None:
        # Docs give no default; the compiler uses 0. Following the code.
        spec.steps = 0
    if not (spec.forbids or spec.eventually or spec.always_eventually):
        raise SpecError("no property (forbid / eventually / always_eventually): nothing to verify")
    if spec.mode in ("bmc", "induction") and (spec.eventually or spec.always_eventually):
        raise SpecError("eventually/always_eventually are ltl-mode properties")
    if spec.mode == "ltl" and spec.forbids:
        raise SpecError("forbid is a bmc/induction property")
    if spec.mode == "ltl" and spec.steps < 1:
        # Docs also require >= 1 for induction, but the compiler accepts `steps 0`
        # (base depth 0 + 1-step induction, which is sound); following the code here.
        raise SpecError("steps must be >= 1 for ltl")
    for e in itertools.chain(spec.inits, spec.rules, spec.trans, spec.forbids, spec.eventually,
                             *spec.always_eventually):
        for lit in _walk(e):
            _check_lit(spec, lit)
    return spec


# ---------------------------------------------------------------- evaluation
def _compile(spec: Spec, e):
    """Return f(cur, nxt) -> bool where cur/nxt are dicts name->value."""
    if isinstance(e, Lit):
        var, nxt = e.var, e.nxt
        if e.op is None:
            return (lambda c, n: n[var]) if nxt else (lambda c, n: c[var])
        val = int(e.val) if spec.kinds[var] == "int" else e.val
        if e.op == "==":
            return (lambda c, n: n[var] == val) if nxt else (lambda c, n: c[var] == val)
        return (lambda c, n: n[var] != val) if nxt else (lambda c, n: c[var] != val)
    if isinstance(e, Not):
        f = _compile(spec, e.e)
        return lambda c, n: not f(c, n)
    fa, fb = _compile(spec, e.a), _compile(spec, e.b)
    if isinstance(e, And):
        return lambda c, n: fa(c, n) and fb(c, n)
    if isinstance(e, Or):
        return lambda c, n: fa(c, n) or fb(c, n)
    return lambda c, n: (not fa(c, n)) or fb(c, n)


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
        self.V = 0
        self.I = 0
        for i, s in enumerate(self.states):
            if all(f(s, s) for f in rules):
                self.V |= 1 << i
                if all(f(s, s) for f in inits):
                    self.I |= 1 << i
        vlist = list(_bits(self.V))
        self.succ = [0] * M
        for i in vlist:
            si = self.states[i]
            m = 0
            for j in vlist:
                sj = self.states[j]
                if all(f(si, sj) for f in trans):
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
        """States in S from which an infinite path staying in S exists."""
        X = S & self.V
        while True:
            Y = 0
            for i in _bits(X):
                if self.succ[i] & X:
                    Y |= 1 << i
            if Y == X:
                return X
            X = Y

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
        # shallowest depth with a reachable bad state (prefix semantics); a BMC / base-case
        # witness must end exactly there
        "first_bad_depth": next((t for t in range(steps + 1) if F[t] & bad), None),
    }
    # k-induction step-case variants (k transitions, prefix states not bad, last bad)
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
    R = model.layers(model.I, N)  # unrestricted exact-length layers
    # case 1: trigger at position i <= l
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
    # case 2: trigger strictly inside the loop (position i > l)
    for l in range(N):
        c = N - l + 1
        for v in _bits(R[l] & S):
            if model.closed_walk_through(v, c, S, trig):
                return True
    return False


def ltl_verdicts(model: Model, steps: int) -> dict:
    spec = model.spec
    exact = False
    bt = False  # bounded, loop edge T(s_N, s_l), positions 0..N
    be = False  # bounded, s_N == s_l with l < N  (== bt for N-1)
    reach_all = model.reach(model.I)
    for e in spec.eventually:
        goal = model.pred_mask(e)
        X = model.gfp_infinite(model.V & ~goal)
        exact |= bool(model.I & X)
        bt |= _lasso_eventually(model, goal, steps)
        be |= _lasso_eventually(model, goal, steps - 1)
    for a, b in spec.always_eventually:
        trig, goal = model.pred_mask(a), model.pred_mask(b)
        X = model.gfp_infinite(model.V & ~goal)
        exact |= bool(reach_all & trig & X)
        bt |= _lasso_always_eventually(model, trig, goal, steps)
        be |= _lasso_always_eventually(model, trig, goal, steps - 1)
    return {"exact": exact, "bounded_trans": bt, "bounded_eq": be}


def verdicts(spec: Spec) -> dict:
    model = Model(spec)
    if spec.mode in ("bmc", "induction"):
        v = safety_verdicts(model, spec.steps)
    else:
        v = ltl_verdicts(model, spec.steps)
    # No state satisfies init + rules: the pipeline must report VACUOUS.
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


def _sat(spec, e, s, n=None):
    return _compile(spec, e)(s, n if n is not None else s)


def _is_state(spec, s):
    return all(_sat(spec, r, s) for r in spec.rules)


def _step_ok(spec, s, n):
    return all(_compile(spec, e)(s, n) for e in spec.trans)


def _bad(spec, s):
    return any(_sat(spec, f, s) for f in spec.forbids)


def validate_trace(spec: Spec, phase: str, trace, loop_start, rv: dict | None = None,
                   convention: str = "eq") -> tuple[bool, str]:
    """Check that a VIOLATION / INCONCLUSIVE trace is a genuine witness of the pipeline's
    selected semantics. Returns (ok, reason).

    - inductive_step: exactly steps+2 states, no forbid before the last, last bad.
    - bmc / base_case: from init, ends exactly at the oracle's first reachable bad depth.
    - ltl: exactly steps+1 states (one lasso query at the requested bound) closed by the
      selected convention s_N == s_l with l < N. `convention="trans"` (loop edge
      T(s_N, s_l)) is a diagnostic used only by the reference self-check.
    """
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
        # Not an execution from init: a witness that the inductive step fails.
        if len(st) != spec.steps + 2:
            return False, f"induction-step trace has {len(st)} states, expected steps+2 = {spec.steps + 2}"
        if not _bad(spec, st[-1]):
            return False, "induction-step trace: last state not bad"
        if any(_bad(spec, s) for s in st[:-1]):
            return False, "induction-step trace: bad state before last (non-standard)"
        return True, "induction-step cex" + (" (also from init)" if from_init else "")
    if not from_init:
        return False, "init violated at step 0"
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
    # ltl lasso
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
