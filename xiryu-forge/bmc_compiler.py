"""`.xry` -> CNF.

The spec is parsed and validated once (`parse_spec`). Every surface literal is resolved
against the declaration table to a *typed atom*:

    (name, None)   boolean `var name`
    (name, value)  enum member (str) or int value (int) of `enum name` / `int name`

Each atom gets one slot per step, so the CNF variable of (step t, atom) is
`t * len(atoms) + slot + 1`; auxiliary variables (action selectors, Tseitin nodes,
forbid/loop/completeness selectors) come after all state slots. The allocation is
injective by construction: no two distinct atoms, and no atom and auxiliary variable,
share a CNF variable, whatever the spelling of the names (there is no string mangling
such as `name__value`). `CompiledCNF.decode_state` is the exact inverse used to display
traces.

Phases are built lazily (`iter_phases`), one depth at a time, so a caller that stops at
the first terminal result never constructs the deeper formulas.
"""
import itertools
import os
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

MODES = ("bmc", "induction", "ltl", "ltl_complete")
# Largest number of values of one `enum` / `int` declaration. The one-hot encoding adds
# n*(n-1)/2 at-most-one clauses per declaration and step (523,776 at 1024), so wider
# domains are rejected as a SPEC ERROR, checked arithmetically before anything is built.
MAX_DOMAIN_VALUES = 1024
# Bound on the Cartesian product size when lowering multi-variable integer arithmetic/comparisons.
MAX_INT_CMP_PRODUCT = 4096
# Words of the expression syntax; a declaration with one of these names would be ambiguous.
RESERVED = frozenset({"not", "and", "or", "next", "unchanged", "havoc", "true", "false"})


class XrySpecError(ValueError):
    """The .xry text is invalid or uses an unsupported form. Subclass of ValueError
    so existing `except ValueError` callers keep working."""


class XryLimitError(XrySpecError):
    """A size limit was exceeded. Never swallowed by parser backtracking."""


def _format_loc(line_no: int | None, file: str | None = None) -> str:
    if line_no is None:
        return ""
    return f"{file}:{line_no}" if file else f"line {line_no}"


def _spec_error(msg: str, line_no: int | None = None, file: str | None = None) -> XrySpecError:
    loc = _format_loc(line_no, file)
    if loc:
        return XrySpecError(f"{loc}: {msg}")
    return XrySpecError(msg)


_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ENUM_VALUE_RE = re.compile(r"[A-Za-z0-9_]+")
_INT_VALUE_RE = re.compile(r"-?\d+")
_INT_DECL_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s+(-?\d+)\.\.(-?\d+)")


@dataclass(frozen=True)
class SourceLine:
    file: str | None
    line_no: int
    text: str


@dataclass(frozen=True)
class Decl:
    name: str
    kind: str  # "bool" | "enum" | "int"
    values: tuple = ()  # enum: member names (str); int: lo..hi (int); bool: ()


# --------------------------------------------------------------------- Bool AST
@dataclass(frozen=True)
class BoolConst:
    value: bool


@dataclass(frozen=True)
class LitNode:
    positive: bool
    is_next: bool
    atom: tuple  # (decl name, None | value)


@dataclass(frozen=True)
class ActionTaken:
    positive: bool
    name: str


@dataclass(frozen=True)
class NotNode:
    sub: object


@dataclass(frozen=True)
class AndNode:
    items: tuple


@dataclass(frozen=True)
class OrNode:
    items: tuple


@dataclass(frozen=True)
class ImpNode:
    lhs: object
    rhs: object


@dataclass(frozen=True)
class IffNode:
    lhs: object
    rhs: object
    negated: bool = False  # used only in NNF when lhs/rhs are compound


@dataclass(frozen=True)
class HavocNode:
    vars: tuple


# ------------------------------------------------------------------ IntExpr AST
@dataclass(frozen=True)
class IntConst:
    value: int


@dataclass(frozen=True)
class IntVar:
    is_next: bool
    name: str


@dataclass(frozen=True)
class IntBinOp:
    op: str  # "+" | "-"
    lhs: object
    rhs: object


@dataclass(frozen=True)
class Action:
    name: str
    guard: object
    effect: object
    frame_vars: tuple
    line_no: int
    file: str | None = None


@dataclass
class Spec:
    mode: str
    steps: int
    decls: tuple
    atoms: tuple
    inits: list
    rules: list
    transitions: list
    forbids: list
    eventuallies: list
    always_eventuallies: list  # each: (trigger AST, goal AST)
    actions: tuple = ()
    justices: list = field(default_factory=list)
    compassions: list = field(default_factory=list)


@dataclass
class CompiledCNF:
    steps: int
    decls: tuple
    atoms: tuple
    num_vars: int
    clauses: list
    loop_vars: dict = field(default_factory=dict)

    def __post_init__(self):
        self._slot = {a: i for i, a in enumerate(self.atoms)}

    def atom_id(self, t: int, atom) -> int:
        return t * len(self.atoms) + self._slot[atom] + 1

    def decode_state(self, assignment: Mapping, t: int) -> dict:
        """Exact inverse of the atom allocation at step t: {name: bool | enum str | int}.
        Raises ValueError if an enum/int does not have exactly one value set."""
        state = {}
        for d in self.decls:
            if d.kind == "bool":
                state[d.name] = bool(assignment[self.atom_id(t, (d.name, None))])
            else:
                on = [v for v in d.values if assignment[self.atom_id(t, (d.name, v))]]
                if len(on) != 1:
                    raise ValueError(f"step {t}: {d.kind} {d.name!r} has {len(on)} values set")
                state[d.name] = on[0]
        return state


# ----------------------------------------------------------------------- Helpers
def _walk_ast(node) -> Iterator[object]:
    yield node
    if isinstance(node, NotNode):
        yield from _walk_ast(node.sub)
    elif isinstance(node, (AndNode, OrNode)):
        for item in node.items:
            yield from _walk_ast(item)
    elif isinstance(node, (ImpNode, IffNode)):
        yield from _walk_ast(node.lhs)
        yield from _walk_ast(node.rhs)


def _neg_ast(node):
    if isinstance(node, BoolConst):
        return BoolConst(not node.value)
    if isinstance(node, LitNode):
        return LitNode(not node.positive, node.is_next, node.atom)
    if isinstance(node, ActionTaken):
        return ActionTaken(not node.positive, node.name)
    if isinstance(node, NotNode):
        return node.sub
    return NotNode(node)


def _make_unchanged(names: list[str], decls: dict[str, Decl]):
    parts = []
    for name in names:
        decl = decls[name]
        if decl.kind == "bool":
            p0 = LitNode(True, False, (name, None))
            p1 = LitNode(True, True, (name, None))
            n0 = LitNode(False, False, (name, None))
            n1 = LitNode(False, True, (name, None))
            parts.append(ImpNode(p0, p1))
            parts.append(ImpNode(n0, n1))
        else:
            for v in decl.values:
                parts.append(ImpNode(LitNode(True, False, (name, v)), LitNode(True, True, (name, v))))
    return parts[0] if len(parts) == 1 else AndNode(tuple(parts))


# --------------------------------------------------------------- Int Lowering
def _collect_int_vars(expr, out: list[tuple[bool, str]]) -> None:
    if isinstance(expr, IntVar):
        key = (expr.is_next, expr.name)
        if key not in out:
            out.append(key)
    elif isinstance(expr, IntBinOp):
        _collect_int_vars(expr.lhs, out)
        _collect_int_vars(expr.rhs, out)


def _eval_int(expr, env: Mapping[tuple[bool, str], int]) -> int:
    if isinstance(expr, IntConst):
        return expr.value
    if isinstance(expr, IntVar):
        return env[(expr.is_next, expr.name)]
    if isinstance(expr, IntBinOp):
        lv = _eval_int(expr.lhs, env)
        rv = _eval_int(expr.rhs, env)
        return lv + rv if expr.op == "+" else lv - rv
    raise TypeError(f"Unexpected IntExpr: {expr!r}")


def _cmp_fn(op: str, a: int, b: int) -> bool:
    if op == "==":
        return a == b
    if op == "!=":
        return a != b
    if op == "<":
        return a < b
    if op == "<=":
        return a <= b
    if op == ">":
        return a > b
    if op == ">=":
        return a >= b
    raise ValueError(f"Unknown comparison op: {op!r}")


def _single_var_pred(var_key: tuple[bool, str], vals: tuple, sat_vals: list[int]):
    is_next, name = var_key
    if not sat_vals:
        return BoolConst(False)
    if len(sat_vals) == len(vals):
        return BoolConst(True)
    if len(sat_vals) <= len(vals) - len(sat_vals):
        lits = tuple(LitNode(True, is_next, (name, v)) for v in sat_vals)
        return lits[0] if len(lits) == 1 else OrNode(lits)
    sat_set = set(sat_vals)
    lits = tuple(LitNode(False, is_next, (name, v)) for v in vals if v not in sat_set)
    return lits[0] if len(lits) == 1 else AndNode(lits)


def _lower_int_cmp(op: str, lhs, rhs, decls: dict[str, Decl], line_no: int, file: str | None):
    vars_list: list[tuple[bool, str]] = []
    _collect_int_vars(lhs, vars_list)
    _collect_int_vars(rhs, vars_list)

    if not vars_list:
        return BoolConst(_cmp_fn(op, _eval_int(lhs, {}), _eval_int(rhs, {})))

    if len(vars_list) == 1:
        vk = vars_list[0]
        vals = decls[vk[1]].values
        sat = [v for v in vals if _cmp_fn(op, _eval_int(lhs, {vk: v}), _eval_int(rhs, {vk: v}))]
        return _single_var_pred(vk, vals, sat)

    # Fast linear lowering for functional equality/inequality: `v == f(u)` or `f(u) == v`
    if op in ("==", "!=") and len(vars_list) == 2:
        target_var = None
        expr_side = None
        other_var = None
        if isinstance(lhs, IntVar):
            rhs_vars: list[tuple[bool, str]] = []
            _collect_int_vars(rhs, rhs_vars)
            if (lhs.is_next, lhs.name) not in rhs_vars:
                target_var, expr_side, other_var = (lhs.is_next, lhs.name), rhs, rhs_vars[0]
        if target_var is None and isinstance(rhs, IntVar):
            lhs_vars: list[tuple[bool, str]] = []
            _collect_int_vars(lhs, lhs_vars)
            if (rhs.is_next, rhs.name) not in lhs_vars:
                target_var, expr_side, other_var = (rhs.is_next, rhs.name), lhs, lhs_vars[0]
        if target_var is not None and other_var is not None:
            t_vals = set(decls[target_var[1]].values)
            o_vals = decls[other_var[1]].values
            clauses = []
            for ov in o_vals:
                tv = _eval_int(expr_side, {other_var: ov})
                ant = LitNode(True, other_var[0], (other_var[1], ov))
                if op == "==":
                    if tv in t_vals:
                        clauses.append(ImpNode(ant, LitNode(True, target_var[0], (target_var[1], tv))))
                    else:
                        clauses.append(LitNode(False, other_var[0], (other_var[1], ov)))
                else:
                    if tv in t_vals:
                        clauses.append(ImpNode(ant, LitNode(False, target_var[0], (target_var[1], tv))))
            if not clauses:
                return BoolConst(True)
            return clauses[0] if len(clauses) == 1 else AndNode(tuple(clauses))

    # General N-variable comparison: guard against combinatorial explosion
    prod = 1
    for _, vname in vars_list:
        prod *= len(decls[vname].values)
        if prod > MAX_INT_CMP_PRODUCT:
            raise XryLimitError(str(_spec_error(
                f"Integer arithmetic/comparison spans > {MAX_INT_CMP_PRODUCT} combinations",
                line_no,
                file,
            )))

    prefix_vars = vars_list[:-1]
    last_var = vars_list[-1]
    last_vals = decls[last_var[1]].values
    parts = []
    for combo in itertools.product(*(decls[vn].values for _, vn in prefix_vars)):
        env = dict(zip(prefix_vars, combo))
        sat = []
        for lv in last_vals:
            env[last_var] = lv
            if _cmp_fn(op, _eval_int(lhs, env), _eval_int(rhs, env)):
                sat.append(lv)
        conseq = _single_var_pred(last_var, last_vals, sat)
        if isinstance(conseq, BoolConst) and conseq.value:
            continue
        ant_lits = tuple(LitNode(True, vk[0], (vk[1], val)) for vk, val in zip(prefix_vars, combo))
        if isinstance(conseq, BoolConst) and not conseq.value:
            if len(ant_lits) == 1:
                parts.append(_neg_ast(ant_lits[0]))
            else:
                parts.append(NotNode(AndNode(ant_lits)))
        else:
            ant = ant_lits[0] if len(ant_lits) == 1 else AndNode(ant_lits)
            parts.append(ImpNode(ant, conseq))
    if not parts:
        return BoolConst(True)
    return parts[0] if len(parts) == 1 else AndNode(tuple(parts))


# -------------------------------------------------------------------- Tokenizer
_STOP_TWO = ("->", "==", "!=", "<=", ">=")
_SINGLE_OPS = ("(", ")", ",", "+", "-", "<", ">")


def strip_inline_comment(line: str) -> str:
    """Strip a `# ...` comment (if any) from a single spec line."""
    idx = line.find("#")
    return line if idx < 0 else line[:idx]


def _tokenize_expr(expr: str, line_no: int, file: str | None = None) -> list[str]:
    tokens: list[str] = []
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "#":
            break
        if expr.startswith("<->", i):
            tokens.append("<->")
            i += 3
            continue
        if expr[i:i + 2] in _STOP_TWO:
            tokens.append(expr[i:i + 2])
            i += 2
            continue
        if ch in _SINGLE_OPS:
            tokens.append(ch)
            i += 1
            continue
        if ch.isalnum() or ch in ("_", "."):
            start = i
            while i < n:
                if expr[i].isspace() or expr[i] in _SINGLE_OPS or expr[i] == "#":
                    break
                if expr.startswith("<->", i) or expr[i:i + 2] in _STOP_TWO:
                    break
                if expr[i].isalnum() or expr[i] in ("_", "."):
                    i += 1
                else:
                    raise _spec_error(f"Unexpected character {expr[i]!r} in expression {expr!r}", line_no, file)
            tokens.append(expr[start:i])
            continue
        raise _spec_error(f"Unexpected token starting at {expr[i:]!r} in {expr!r}", line_no, file)
    return tokens


# ----------------------------------------------------------------------- Parser
_CMP_OPS = ("==", "!=", "<", "<=", ">", ">=")
_NON_VALUE_TOKENS = frozenset({"(", ")", ",", "->", "<->", "==", "!=", "<", "<=", ">", ">=", "+", "-", "and", "or", "not"})


class _ExprParser:
    def __init__(self, tokens: list[str], decls: dict[str, Decl], allow_next: bool,
                 next_ctx: str, line_no: int, file: str | None = None,
                 allow_havoc: bool = False):
        self.tokens = tokens
        self.pos = 0
        self.decls = decls
        self.allow_next = allow_next
        self.allow_havoc = allow_havoc
        self.next_ctx = next_ctx
        self.line_no = line_no
        self.file = file
        self.next_vars: set[str] = set()
        self.unchanged_vars: set[str] = set()
        self.havoc_vars: set[str] = set()

    def peek(self) -> str | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def take(self, expected: str | None = None) -> str:
        tok = self.peek()
        if tok is None or (expected is not None and tok != expected):
            want = f"`{expected}`" if expected is not None else "expression"
            got = "end of line" if tok is None else repr(tok)
            raise _spec_error(f"Expected {want}, got {got}", self.line_no, self.file)
        self.pos += 1
        return tok

    def parse(self):
        if self.peek() is None:
            raise _spec_error("Empty expression", self.line_no, self.file)
        node = self.parse_iff()
        if self.peek() is not None:
            raise _spec_error(f"Unexpected trailing token {self.peek()!r}", self.line_no, self.file)
        conflict = sorted(self.unchanged_vars & self.havoc_vars)
        if conflict:
            raise _spec_error(
                f"Conflicting `unchanged` and `havoc` for variable {conflict[0]!r} in `{self.next_ctx}`",
                self.line_no,
                self.file,
            )
        if self.havoc_vars:
            node = _strip_top_level_havoc(node, top=True, line_no=self.line_no, file=self.file)
        return node

    def parse_iff(self):
        lhs = self.parse_imp()
        while self.peek() == "<->":
            self.take()
            rhs = self.parse_imp()
            lhs = IffNode(lhs, rhs)
        return lhs

    def parse_imp(self):
        lhs = self.parse_disj()
        if self.peek() == "->":
            self.take()
            rhs = self.parse_imp()
            return ImpNode(lhs, rhs)
        return lhs

    def parse_disj(self):
        items = [self.parse_conj()]
        while self.peek() == "or":
            self.take()
            items.append(self.parse_conj())
        return items[0] if len(items) == 1 else OrNode(tuple(items))

    def parse_conj(self):
        items = [self.parse_unary()]
        while self.peek() == "and":
            self.take()
            items.append(self.parse_unary())
        return items[0] if len(items) == 1 else AndNode(tuple(items))

    def parse_unary(self):
        if self.peek() == "not":
            self.take()
            sub = self.parse_unary()
            if self.havoc_vars and any(isinstance(n, HavocNode) for n in _walk_ast(sub)):
                return NotNode(sub)
            return _neg_ast(sub)
        return self.parse_atom()

    def _split_var_tok(self, tok: str) -> tuple[bool, str]:
        if tok == "next.not" or tok.startswith("next.not."):
            raise _spec_error(f"Invalid literal {tok!r} (`next.not x`): write `not next.x`", self.line_no, self.file)
        if tok.startswith("next."):
            name = tok[5:]
            if name == "not" or not name:
                raise _spec_error(f"Invalid literal {tok!r} (`next.not x`): write `not next.x`", self.line_no, self.file)
            if not self.allow_next:
                raise _spec_error(
                    f"`next.` is only allowed in `trans`, `action` effect, or fairness (not in `{self.next_ctx}`)",
                    self.line_no,
                    self.file,
                )
            return True, name
        return False, tok

    def _is_int_var_tok(self, tok: str | None) -> bool:
        if tok is None or tok in _NON_VALUE_TOKENS or tok in RESERVED:
            return False
        name = tok[5:] if tok.startswith("next.") else tok
        decl = self.decls.get(name)
        return decl is not None and decl.kind == "int"

    def _can_start_int_expr(self, tok: str | None) -> bool:
        if tok is None:
            return False
        if tok == "-" or (tok.isascii() and tok.isdigit()):
            return True
        return self._is_int_var_tok(tok)

    def parse_int_expr(self):
        node = self.parse_int_term()
        while self.peek() in ("+", "-"):
            op = self.take()
            rhs = self.parse_int_term()
            node = IntBinOp(op, node, rhs)
        return node

    def parse_int_term(self):
        tok = self.peek()
        if tok == "(":
            self.take("(")
            inner = self.parse_int_expr()
            self.take(")")
            return inner
        if tok == "-":
            self.take("-")
            sub = self.parse_int_term()
            if isinstance(sub, IntConst):
                return IntConst(-sub.value)
            return IntBinOp("-", IntConst(0), sub)
        tok = self.take()
        if tok.isascii() and tok.isdigit():
            return IntConst(int(tok))
        is_next, name = self._split_var_tok(tok)
        if name in RESERVED:
            raise _spec_error(f"Reserved word {name!r} cannot be used as a variable in {tok!r}", self.line_no, self.file)
        if not _NAME_RE.fullmatch(name):
            raise _spec_error(f"Unsupported integer expression token {tok!r}", self.line_no, self.file)
        decl = self.decls.get(name)
        if decl is None:
            raise _spec_error(f"Undeclared variable {name!r} in {tok!r}", self.line_no, self.file)
        if decl.kind != "int":
            raise _spec_error(
                f"Arithmetic/ordered comparison is only supported on `int` variables, not {decl.kind} {name!r}",
                self.line_no,
                self.file,
            )
        if is_next:
            self.next_vars.add(name)
        return IntVar(is_next, name)

    def _check_direct_int_bounds(self, op: str, lhs, rhs) -> None:
        var_node: IntVar | None = None
        const_node: IntConst | None = None
        if isinstance(lhs, IntVar) and isinstance(rhs, IntConst):
            var_node, const_node = lhs, rhs
        elif isinstance(rhs, IntVar) and isinstance(lhs, IntConst):
            var_node, const_node = rhs, lhs
        if var_node is not None and const_node is not None:
            decl = self.decls[var_node.name]
            if const_node.value not in decl.values:
                lo, hi = decl.values[0], decl.values[-1]
                lhs_s = (f"next.{lhs.name}" if lhs.is_next else lhs.name) if isinstance(lhs, IntVar) else str(lhs.value)
                rhs_s = (f"next.{rhs.name}" if rhs.is_next else rhs.name) if isinstance(rhs, IntVar) else str(rhs.value)
                original = f"{lhs_s}{op}{rhs_s}"
                raise _spec_error(
                    f"Out-of-range integer comparison {original!r}: {str(const_node.value)!r} is not a declared value "
                    f"of int {var_node.name!r} ({lo}..{hi})",
                    self.line_no,
                    self.file,
                )

    def _parse_int_comparison(self, first_tok: str | None):
        lhs = self.parse_int_expr()
        op = self.peek()
        if op not in _CMP_OPS:
            if isinstance(lhs, IntVar) and op is None or op not in _CMP_OPS:
                if isinstance(lhs, IntVar):
                    raise _spec_error(
                        f"{lhs.name!r} is an enum/int; compare it with a value (`{lhs.name}==v` / `{lhs.name}!=v`) in {first_tok!r}",
                        self.line_no,
                        self.file,
                    )
            raise _spec_error(
                f"Expected comparison operator (`==`, `!=`, `<`, `<=`, `>`, `>=`) after integer expression, got {op!r}",
                self.line_no,
                self.file,
            )
        self.take()
        # Preserve legacy error for e.g. `n==x` when rhs is an undeclared identifier
        if isinstance(lhs, IntVar) and op in ("==", "!=") and self.peek() is not None:
            nxt = self.peek()
            if nxt is not None and nxt not in _NON_VALUE_TOKENS and nxt != "(" and not (nxt.isascii() and nxt.isdigit()):
                _, rname = self._split_var_tok(nxt)
                if rname not in self.decls:
                    val_tok = self.take()
                    original = f"{first_tok}{op}{val_tok}"
                    raise _spec_error(
                        f"Unknown value or unsupported comparison in {original!r}: {val_tok!r} is not a declared value "
                        f"of int {lhs.name!r}",
                        self.line_no,
                        self.file,
                    )
        rhs = self.parse_int_expr()
        self._check_direct_int_bounds(op, lhs, rhs)
        return _lower_int_cmp(op, lhs, rhs, self.decls, self.line_no, self.file)

    def parse_atom(self):
        tok = self.peek()
        if tok == "(":
            saved_pos = self.pos
            saved_next = set(self.next_vars)
            int_lhs = None
            try:
                cand = self.parse_int_expr()
                if self.peek() in _CMP_OPS:
                    int_lhs = cand
            except XryLimitError:
                raise
            except XrySpecError:
                pass
            if int_lhs is not None:
                op = self.take()
                rhs = self.parse_int_expr()
                self._check_direct_int_bounds(op, int_lhs, rhs)
                return _lower_int_cmp(op, int_lhs, rhs, self.decls, self.line_no, self.file)
            self.pos = saved_pos
            self.next_vars = saved_next
            self.take("(")
            inner = self.parse_iff()
            self.take(")")
            return inner
        if tok == "true":
            self.take()
            return BoolConst(True)
        if tok == "false":
            self.take()
            return BoolConst(False)
        if tok == "unchanged":
            return self._parse_unchanged()
        if tok == "havoc":
            return self._parse_havoc()
        if self._can_start_int_expr(tok):
            return self._parse_int_comparison(tok)
        return self._parse_lit()

    def _parse_var_list(self, fn_name: str) -> list[str]:
        self.take("(")
        if self.peek() == ")":
            raise _spec_error(f"`{fn_name}(...)` requires at least one variable name", self.line_no, self.file)
        names: list[str] = []
        while True:
            name_tok = self.take()
            if name_tok.startswith("next."):
                raise _spec_error(
                    f"Write variable name without `next.` inside `{fn_name}(...)`: {name_tok!r}",
                    self.line_no,
                    self.file,
                )
            if name_tok in RESERVED or not _NAME_RE.fullmatch(name_tok):
                raise _spec_error(f"Invalid variable name {name_tok!r} in `{fn_name}(...)`", self.line_no, self.file)
            if name_tok not in self.decls:
                raise _spec_error(f"Undeclared variable {name_tok!r} in `{fn_name}(...)`", self.line_no, self.file)
            names.append(name_tok)
            if self.peek() == ",":
                self.take(",")
                if self.peek() == ")":
                    raise _spec_error(f"Trailing comma in `{fn_name}(...)`", self.line_no, self.file)
            else:
                break
        self.take(")")
        return names

    def _parse_unchanged(self):
        self.take("unchanged")
        if not self.allow_next:
            raise _spec_error(
                f"`unchanged(...)` is only allowed in `trans`, `action` effect, or fairness (not in `{self.next_ctx}`)",
                self.line_no,
                self.file,
            )
        names = self._parse_var_list("unchanged")
        self.unchanged_vars.update(names)
        self.next_vars.update(names)
        return _make_unchanged(names, self.decls)

    def _parse_havoc(self):
        self.take("havoc")
        if not self.allow_havoc:
            raise _spec_error(
                f"`havoc(...)` is only allowed in an `action` effect (not in `{self.next_ctx}`)",
                self.line_no,
                self.file,
            )
        names = self._parse_var_list("havoc")
        self.havoc_vars.update(names)
        self.next_vars.update(names)
        return HavocNode(tuple(names))

    def _parse_lit(self):
        tok = self.take()
        if tok in _NON_VALUE_TOKENS:
            raise _spec_error(f"Unsupported literal or expression form {tok!r}", self.line_no, self.file)
        is_next, name = self._split_var_tok(tok)
        if name in RESERVED:
            raise _spec_error(f"Reserved word {name!r} cannot be used as a variable in {tok!r}", self.line_no, self.file)
        if not _NAME_RE.fullmatch(name):
            raise _spec_error(f"Unsupported literal or expression form {tok!r}", self.line_no, self.file)

        if self.peek() in ("<", "<=", ">", ">="):
            op = self.peek()
            decl = self.decls.get(name)
            kind = decl.kind if decl else "undeclared"
            raise _spec_error(
                f"Ordered comparison `{op}` is only supported on `int` variables, not {kind} {name!r}",
                self.line_no,
                self.file,
            )

        if self.peek() in ("==", "!="):
            op = self.take()
            neg_val = False
            if self.peek() == "-":
                self.take("-")
                neg_val = True
            val_tok = self.peek()
            if val_tok is None or val_tok in _NON_VALUE_TOKENS:
                raise _spec_error(f"Expected value after `{tok}{op}`", self.line_no, self.file)
            val_tok = self.take()
            if neg_val:
                val_tok = "-" + val_tok
            original = f"{tok}{op}{val_tok}"
            decl = self.decls.get(name)
            if decl is None:
                raise _spec_error(f"Undeclared variable {name!r} in {original!r}", self.line_no, self.file)
            if decl.kind == "bool":
                if neg_val:
                    raise _spec_error(
                        f"Unknown value or unsupported comparison in {original!r}: {val_tok!r} is not a boolean `var`",
                        self.line_no,
                        self.file,
                    )
                rhs_is_next, rhs_name = self._split_var_tok(val_tok)
                if rhs_name in RESERVED:
                    raise _spec_error(
                        f"Reserved word {rhs_name!r} cannot be used as a variable in {original!r}",
                        self.line_no,
                        self.file,
                    )
                if not _NAME_RE.fullmatch(rhs_name):
                    raise _spec_error(
                        f"Unknown value or unsupported comparison in {original!r}: {val_tok!r} is not a boolean `var`",
                        self.line_no,
                        self.file,
                    )
                rdecl = self.decls.get(rhs_name)
                if rdecl is None:
                    raise _spec_error(f"Undeclared variable {rhs_name!r} in {original!r}", self.line_no, self.file)
                if rdecl.kind != "bool":
                    raise _spec_error(
                        f"Cannot compare boolean `var` {name!r} with {rdecl.kind} {rhs_name!r} in {original!r}",
                        self.line_no,
                        self.file,
                    )
                if is_next:
                    self.next_vars.add(name)
                if rhs_is_next:
                    self.next_vars.add(rhs_name)
                iff = IffNode(LitNode(True, is_next, (name, None)), LitNode(True, rhs_is_next, (rhs_name, None)))
                return iff if op == "==" else NotNode(iff)

            # decl.kind == "enum": check `next.<var>` or another declared `enum` variable vs enum value
            if not neg_val and (val_tok.startswith("next.") or val_tok not in decl.values):
                rhs_is_next, rhs_name = self._split_var_tok(val_tok)
                if rhs_name in RESERVED:
                    raise _spec_error(
                        f"Reserved word {rhs_name!r} cannot be used as a variable in {original!r}",
                        self.line_no,
                        self.file,
                    )
                if _NAME_RE.fullmatch(rhs_name) and (rhs_is_next or rhs_name in self.decls):
                    rdecl = self.decls.get(rhs_name)
                    if rdecl is None:
                        raise _spec_error(f"Undeclared variable {rhs_name!r} in {original!r}", self.line_no, self.file)
                    if rdecl.kind != "enum":
                        raise _spec_error(
                            f"Cannot compare enum {name!r} with {rdecl.kind} {rhs_name!r} in {original!r}",
                            self.line_no,
                            self.file,
                        )
                    if decl.values != rdecl.values:
                        raise _spec_error(
                            f"Cannot compare enum {name!r} ({' | '.join(decl.values)}) with enum {rhs_name!r} "
                            f"({' | '.join(rdecl.values)}): enum value sets do not match in {original!r}",
                            self.line_no,
                            self.file,
                        )
                    if is_next:
                        self.next_vars.add(name)
                    if rhs_is_next:
                        self.next_vars.add(rhs_name)
                    pairs = tuple(
                        AndNode((LitNode(True, is_next, (name, v)), LitNode(True, rhs_is_next, (rhs_name, v))))
                        for v in decl.values
                    )
                    eq_ast = pairs[0] if len(pairs) == 1 else OrNode(pairs)
                    return eq_ast if op == "==" else NotNode(eq_ast)

            if neg_val or not _ENUM_VALUE_RE.fullmatch(val_tok):
                raise _spec_error(
                    f"Unknown value or unsupported comparison in {original!r}: {val_tok!r} is not a declared value "
                    f"of {decl.kind} {name!r}",
                    self.line_no,
                    self.file,
                )
            if val_tok not in decl.values:
                raise _spec_error(
                    f"Unknown value or unsupported comparison in {original!r}: {val_tok!r} is not a declared value "
                    f"of {decl.kind} {name!r}",
                    self.line_no,
                    self.file,
                )
            if val_tok in self.decls and self.decls[val_tok].kind == "enum":
                raise _spec_error(
                    f"Ambiguous identifier {val_tok!r} in {original!r}: matches both an enum value of {name!r} "
                    f"and declared enum variable {val_tok!r}",
                    self.line_no,
                    self.file,
                )
            if is_next:
                self.next_vars.add(name)
            return LitNode(op == "==", is_next, (name, val_tok))

        decl = self.decls.get(name)
        if decl is None:
            raise _spec_error(f"Undeclared variable {name!r} in {tok!r}", self.line_no, self.file)
        if decl.kind != "bool":
            raise _spec_error(
                f"{name!r} is an enum/int; compare it with a value (`{name}==v` / `{name}!=v`) in {tok!r}",
                self.line_no,
                self.file,
            )
        if is_next:
            self.next_vars.add(name)
        return LitNode(True, is_next, (name, None))


def _strip_top_level_havoc(node, *, top: bool, line_no: int, file: str | None):
    if isinstance(node, HavocNode):
        if top:
            return BoolConst(True)
        raise _spec_error(
            "'havoc(...)' may only appear as a positive top-level conjunct of an action effect",
            line_no,
            file,
        )
    if isinstance(node, AndNode):
        return AndNode(tuple(_strip_top_level_havoc(item, top=top, line_no=line_no, file=file) for item in node.items))
    if isinstance(node, NotNode):
        return NotNode(_strip_top_level_havoc(node.sub, top=False, line_no=line_no, file=file))
    if isinstance(node, OrNode):
        return OrNode(tuple(_strip_top_level_havoc(item, top=False, line_no=line_no, file=file) for item in node.items))
    if isinstance(node, ImpNode):
        return ImpNode(
            _strip_top_level_havoc(node.lhs, top=False, line_no=line_no, file=file),
            _strip_top_level_havoc(node.rhs, top=False, line_no=line_no, file=file),
        )
    if isinstance(node, IffNode):
        return IffNode(
            _strip_top_level_havoc(node.lhs, top=False, line_no=line_no, file=file),
            _strip_top_level_havoc(node.rhs, top=False, line_no=line_no, file=file),
            negated=node.negated,
        )
    return node


def _parse_expr_with_next(
    expr: str,
    decls: dict[str, Decl],
    allow_next: bool,
    next_ctx: str,
    line_no: int,
    file: str | None = None,
    allow_havoc: bool = False,
) -> tuple[object, set[str]]:
    tokens = _tokenize_expr(expr, line_no, file)
    parser = _ExprParser(tokens, decls, allow_next, next_ctx, line_no, file, allow_havoc=allow_havoc)
    return parser.parse(), parser.next_vars


def _parse_expr(
    expr: str,
    decls: dict[str, Decl],
    allow_next: bool,
    next_ctx: str,
    line_no: int,
    file: str | None = None,
    allow_havoc: bool = False,
):
    return _parse_expr_with_next(expr, decls, allow_next, next_ctx, line_no, file, allow_havoc=allow_havoc)[0]


# ------------------------------------------------------------------ Declarations
def _decl_name(name: str, line: str, decls: dict[str, Decl], line_no: int, file: str | None) -> str:
    name = name.strip()
    if not _NAME_RE.fullmatch(name):
        raise _spec_error(f"Invalid name {name!r} in {line!r} (use letters, digits and _)", line_no, file)
    if name in RESERVED:
        raise _spec_error(f"{name!r} is a reserved word and cannot be declared: {line!r}", line_no, file)
    if name in decls:
        raise _spec_error(
            f"{name!r} is already declared ({line!r}); each var/enum/int name may be declared once",
            line_no,
            file,
        )
    return name


def _check_width(name: str, width: int, line: str, line_no: int, file: str | None) -> None:
    if width > MAX_DOMAIN_VALUES:
        shown = line if len(line) <= 80 else line[:77] + "..."
        count = str(width) if width < 10**15 else "too many"
        raise _spec_error(
            f"{name!r} has {count} values; an enum/int may have at most {MAX_DOMAIN_VALUES}: {shown!r}",
            line_no,
            file,
        )


def _exactly_one(name: str, values) -> list:
    atoms = [(name, v) for v in values]
    clauses = [OrNode(tuple(LitNode(True, False, a) for a in atoms))]
    for i in range(len(atoms)):
        for j in range(i + 1, len(atoms)):
            clauses.append(OrNode((LitNode(False, False, atoms[i]), LitNode(False, False, atoms[j]))))
    return clauses


def split_spec_lines(text: str, file: str | None = None) -> list[str]:
    """Split on `\n` only (a trailing `\r` is dropped). `str.splitlines()` would also split
    on U+2028, \\f, \\v, \\x1c-\\x1e and \\x85, so a line that an editor shows as a single
    comment could hide a live directive after such a character. Any control character other
    than tab, and any Unicode line/paragraph separator, is therefore a SPEC ERROR."""
    lines = text.split("\n")
    out = []
    for line_no, line in enumerate(lines, start=1):
        if line.endswith("\r"):
            line = line[:-1]
        for ch in line:
            if (ord(ch) < 32 and ch != "\t") or ch in "\x7f\x85\u2028\u2029":
                raise _spec_error(
                    f"control or line-separator character U+{ord(ch):04X} is not allowed",
                    line_no,
                    file,
                )
        out.append(line)
    return out


def resolve_includes(
    xry_text: str,
    base_dir: Path | None = None,
    source_name: str | None = None,
) -> list[SourceLine]:
    """Expand `include <relpath>` directives recursively, preserving source location."""
    root_base = base_dir.resolve() if base_dir is not None else None
    active: list[Path] = []
    if root_base is not None and source_name is not None:
        active.append((root_base / source_name).resolve())
    seen_done: set[Path] = set()

    def display_name(p: Path) -> str:
        if root_base is not None:
            try:
                return os.path.relpath(p, root_base)
            except ValueError:
                pass
        return str(p)

    def walk_text(text: str, cur_dir: Path | None, cur_file: str | None) -> list[SourceLine]:
        out: list[SourceLine] = []
        for line_no, line_raw in enumerate(split_spec_lines(text, cur_file), start=1):
            trimmed_raw = line_raw.lstrip()
            if trimmed_raw == "include" or trimmed_raw.startswith(("include ", "include\t", "include#")):
                if trimmed_raw.startswith("include#"):
                    raise _spec_error(
                        "invalid '#' in include path; separate trailing comments with whitespace",
                        line_no,
                        cur_file,
                    )
                rest = trimmed_raw[7:]
                hash_idx = rest.find("#")
                if hash_idx >= 0:
                    if hash_idx > 0 and rest[hash_idx - 1].isspace():
                        rest = rest[:hash_idx]
                    else:
                        raise _spec_error(
                            "invalid '#' in include path; separate trailing comments with whitespace",
                            line_no,
                            cur_file,
                        )
                arg = rest.strip()
                if not arg:
                    raise _spec_error("`include` needs a file path: `include <path>`", line_no, cur_file)
                if cur_dir is None:
                    raise _spec_error("`include` requires a file-backed spec", line_no, cur_file)
                target = (cur_dir / arg).resolve()
                if target in active:
                    chain = " -> ".join(display_name(p) for p in [*active, target])
                    raise _spec_error(f"circular include: {chain}", line_no, cur_file)
                if target in seen_done:
                    continue
                try:
                    raw_bytes = target.read_bytes()
                except OSError as e:
                    raise _spec_error(
                        f"cannot include {arg!r}: {e.strerror or e}", line_no, cur_file
                    ) from e
                try:
                    inc_text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError as e:
                    raise _spec_error(
                        f"cannot include {arg!r}: not UTF-8 text ({e.reason})", line_no, cur_file
                    ) from e
                active.append(target)
                try:
                    out.extend(walk_text(inc_text, target.parent, display_name(target)))
                finally:
                    active.pop()
                seen_done.add(target)
            else:
                out.append(SourceLine(cur_file, line_no, line_raw))
        return out

    return walk_text(xry_text, base_dir, source_name)


def parse_spec(xry_text: str, base_dir: Path | None = None, source_name: str | None = None) -> Spec:
    """Parse and fully validate a spec (every expression is resolved against the
    declarations, independent of `steps`). Raises XrySpecError."""
    return parse_resolved(resolve_includes(xry_text, base_dir=base_dir, source_name=source_name))


def parse_resolved(resolved_lines: list[SourceLine]) -> Spec:
    """Parse and validate already-expanded source lines."""
    steps = 0
    steps_loc: tuple[int | None, str | None] = (None, None)
    mode = "bmc"
    seen_mode = False
    decls: dict[str, Decl] = {}
    actions_raw: list[tuple[int, str | None, str, str, str]] = []
    rules_raw: list[tuple[int, str | None, str, str]] = []
    safety_raw: list[tuple[int, str | None, str, str]] = []
    raw: dict[str, list[tuple[int, str | None, str]]] = {
        k: []
        for k in ("init", "trans", "eventually", "always_eventually",
                  "fair", "weak_fair", "strong_fair")
    }
    one_hot: list = []

    for sl in resolved_lines:
        line_no, cur_file = sl.line_no, sl.file
        line = strip_inline_comment(sl.text).strip()
        if not line:
            continue
        if line.startswith("mode "):
            if seen_mode:
                raise _spec_error("Duplicate `mode` directive", line_no, cur_file)
            seen_mode = True
            mode = line[5:].strip()
            if mode not in MODES:
                raise _spec_error(f"Unknown mode {mode!r} (expected one of: {', '.join(MODES)})", line_no, cur_file)
        elif line.startswith("steps "):
            arg = line[6:].strip()
            if not (arg.isascii() and arg.isdigit()):
                raise _spec_error(f"`steps` needs a non-negative integer: {line!r}", line_no, cur_file)
            if steps_loc != (None, None):
                raise _spec_error("Duplicate `steps` directive (also check `include`d files)", line_no, cur_file)
            steps = int(arg)
            steps_loc = (line_no, cur_file)
        elif line.startswith("var "):
            name = _decl_name(line[4:], line, decls, line_no, cur_file)
            decls[name] = Decl(name, "bool")
        elif line.startswith("enum "):
            if "=" not in line:
                raise _spec_error(f"`enum` needs the form `enum <name> = v1 | v2 ...`: {line!r}", line_no, cur_file)
            lhs, rhs = line[5:].split("=", 1)
            name = _decl_name(lhs, line, decls, line_no, cur_file)
            vals = [v.strip() for v in rhs.split("|")]
            _check_width(name, len(vals), line, line_no, cur_file)
            for i, v in enumerate(vals):
                if not _ENUM_VALUE_RE.fullmatch(v):
                    raise _spec_error(f"Invalid enum value {v!r} in {line!r}", line_no, cur_file)
                if v in RESERVED:
                    raise _spec_error(
                        f"{v!r} is a reserved word and cannot be an enum value: {line!r}", line_no, cur_file
                    )
                if v in vals[:i]:
                    raise _spec_error(f"duplicate value {v!r} in enum {name!r}: {line!r}", line_no, cur_file)
            decls[name] = Decl(name, "enum", tuple(vals))
            one_hot += _exactly_one(name, vals)
        elif line.startswith("int "):
            m = _INT_DECL_RE.fullmatch(line[4:].strip())
            if not m or int(m.group(2)) > int(m.group(3)):
                raise _spec_error(f"`int` needs the form `int <name> lo..hi` with lo <= hi: {line!r}", line_no, cur_file)
            name = _decl_name(m.group(1), line, decls, line_no, cur_file)
            lo, hi = int(m.group(2)), int(m.group(3))
            _check_width(name, hi - lo + 1, line, line_no, cur_file)
            vals = tuple(range(lo, hi + 1))
            decls[name] = Decl(name, "int", vals)
            one_hot += _exactly_one(name, vals)
        elif line.startswith("action "):
            body = line[7:].strip()
            if ":" not in body:
                raise _spec_error("`action` needs the form `action <name>: <guard> => <effect>`", line_no, cur_file)
            aname_raw, rest = body.split(":", 1)
            aname = aname_raw.strip()
            if not _NAME_RE.fullmatch(aname):
                raise _spec_error(f"Invalid action name {aname!r} in {line!r}", line_no, cur_file)
            if aname in RESERVED:
                raise _spec_error(
                    f"{aname!r} is a reserved word and cannot be an action name: {line!r}", line_no, cur_file
                )
            if "=>" not in rest:
                raise _spec_error(
                    "`action` needs the form `action <name>: <guard> => <effect>` (use `=>` between guard and effect)",
                    line_no,
                    cur_file,
                )
            guard_str, effect_str = rest.split("=>", 1)
            actions_raw.append((line_no, cur_file, aname, guard_str.strip(), effect_str.strip()))
        elif line.startswith("rule ") or line.startswith("assume "):
            kw = "rule" if line.startswith("rule ") else "assume"
            expr_str = line[len(kw) + 1:].strip()
            if not expr_str:
                raise _spec_error(f"Unsupported syntax: {line}", line_no, cur_file)
            rules_raw.append((line_no, cur_file, kw, expr_str))
        elif line.startswith("forbid ") or line.startswith("invariant "):
            kw = "forbid" if line.startswith("forbid ") else "invariant"
            expr_str = line[len(kw) + 1:].strip()
            if not expr_str:
                raise _spec_error(f"Unsupported syntax: {line}", line_no, cur_file)
            safety_raw.append((line_no, cur_file, kw, expr_str))
        else:
            for kw in raw:
                if line.startswith(kw + " "):
                    raw[kw].append((line_no, cur_file, line[len(kw) + 1:].strip()))
                    break
            else:
                raise _spec_error(f"Unsupported syntax: {line}", line_no, cur_file)

    seen_actions: set[str] = set()
    for line_no, cur_file, aname, _, _ in actions_raw:
        if aname in decls:
            raise _spec_error(f"Action name {aname!r} collides with a declared variable", line_no, cur_file)
        if aname in seen_actions:
            raise _spec_error(f"Action {aname!r} is already declared", line_no, cur_file)
        seen_actions.add(aname)

    ev_raw = raw["eventually"]
    ae_raw = raw["always_eventually"]

    if mode in ("bmc", "induction"):
        if ev_raw:
            raise _spec_error(
                f"`eventually` requires `mode ltl` or `mode ltl_complete` (mode is {mode})",
                ev_raw[0][0], ev_raw[0][1],
            )
        if ae_raw:
            raise _spec_error(
                f"`always_eventually` requires `mode ltl` or `mode ltl_complete` (mode is {mode})",
                ae_raw[0][0], ae_raw[0][1],
            )
        for fkw in ("fair", "weak_fair", "strong_fair"):
            if raw[fkw]:
                raise _spec_error(
                    f"`{fkw}` requires `mode ltl` or `mode ltl_complete` (mode is {mode})",
                    raw[fkw][0][0], raw[fkw][0][1],
                )
        if not safety_raw:
            raise _spec_error(f"`mode {mode}` needs at least one `forbid` (or `invariant`) property; nothing to verify")
    else:
        if safety_raw:
            s_ln, s_fn, s_kw, _ = safety_raw[0]
            raise _spec_error(
                f"`{s_kw}` is a safety property; use `mode bmc` or `mode induction`",
                s_ln, s_fn,
            )
        if steps < 1:
            raise _spec_error(
                f"`mode {mode}` requires `steps >= 1` for lasso loop detection.",
                steps_loc[0], steps_loc[1],
            )
        if not (ev_raw or ae_raw):
            raise _spec_error(f"`mode {mode}` requires at least one `eventually` or `always_eventually`.")

    inits = [_parse_expr(e, decls, False, "init", ln, fn) for ln, fn, e in raw["init"]]
    rules = one_hot + [_parse_expr(e, decls, False, kw, ln, fn) for ln, fn, kw, e in rules_raw]
    transitions = [_parse_expr(e, decls, True, "trans", ln, fn) for ln, fn, e in raw["trans"]]
    forbids = [
        _parse_expr(e, decls, False, "forbid", ln, fn)
        if kw == "forbid"
        else _neg_ast(_parse_expr(e, decls, False, "invariant", ln, fn))
        for ln, fn, kw, e in safety_raw
    ]
    eventuallies = [_parse_expr(e, decls, False, "eventually", ln, fn) for ln, fn, e in ev_raw]

    always_eventuallies = []
    for ln, fn, expr in ae_raw:
        ast = _parse_expr(expr, decls, False, "always_eventually", ln, fn)
        if not isinstance(ast, ImpNode):
            raise _spec_error(f"`always_eventually` needs the form `<trig> -> <goal>`: {expr!r}", ln, fn)
        always_eventuallies.append((ast.lhs, ast.rhs))

    actions_dict: dict[str, Action] = {}
    actions_list: list[Action] = []
    all_decl_names = list(decls.keys())
    for ln, fn, aname, guard_str, effect_str in actions_raw:
        guard_ast = _parse_expr(guard_str, decls, False, f"action {aname} guard", ln, fn)
        eff_ast, modified = _parse_expr_with_next(
            effect_str, decls, True, f"action {aname} effect", ln, fn, allow_havoc=True
        )
        frame_vars = tuple(v for v in all_decl_names if v not in modified)
        if frame_vars:
            frame_ast = _make_unchanged(list(frame_vars), decls)
            eff_ast = AndNode((eff_ast, frame_ast))
        act = Action(aname, guard_ast, eff_ast, frame_vars, ln, fn)
        actions_dict[aname] = act
        actions_list.append(act)

    justices: list = []
    compassions: list[tuple] = []

    for ln, fn, arg in raw["fair"]:
        if _NAME_RE.fullmatch(arg) and arg in actions_dict:
            justices.append(ActionTaken(True, arg))
            continue
        justices.append(_parse_expr(arg, decls, True, "fair", ln, fn))

    for ln, fn, arg in raw["weak_fair"]:
        if _NAME_RE.fullmatch(arg) and arg not in RESERVED:
            if arg in actions_dict:
                act = actions_dict[arg]
                justices.append(OrNode((_neg_ast(act.guard), ActionTaken(True, arg))))
                continue
            if arg not in decls:
                raise _spec_error(
                    f"Unknown action {arg!r} in `weak_fair` (expected an `action` name or `<enabled> -> <taken>`)",
                    ln, fn,
                )
            raise _spec_error("`weak_fair` needs an action name or `<enabled> -> <taken>`", ln, fn)
        ast = _parse_expr(arg, decls, True, "weak_fair", ln, fn)
        if not isinstance(ast, ImpNode):
            raise _spec_error("`weak_fair` needs an action name or `<enabled> -> <taken>`", ln, fn)
        justices.append(OrNode((_neg_ast(ast.lhs), ast.rhs)))

    for ln, fn, arg in raw["strong_fair"]:
        if _NAME_RE.fullmatch(arg) and arg not in RESERVED:
            if arg in actions_dict:
                act = actions_dict[arg]
                compassions.append((act.guard, ActionTaken(True, arg)))
                continue
            if arg not in decls:
                raise _spec_error(
                    f"Unknown action {arg!r} in `strong_fair` (expected an `action` name or `<enabled> -> <taken>`)",
                    ln, fn,
                )
            raise _spec_error("`strong_fair` needs an action name or `<enabled> -> <taken>`", ln, fn)
        ast = _parse_expr(arg, decls, True, "strong_fair", ln, fn)
        if not isinstance(ast, ImpNode):
            raise _spec_error("`strong_fair` needs an action name or `<enabled> -> <taken>`", ln, fn)
        compassions.append((ast.lhs, ast.rhs))

    decl_list = tuple(decls.values())
    atoms = tuple(
        a for d in decl_list for a in ([(d.name, None)] if d.kind == "bool" else [(d.name, v) for v in d.values])
    )
    return Spec(
        mode=mode,
        steps=steps,
        decls=decl_list,
        atoms=atoms,
        inits=inits,
        rules=rules,
        transitions=transitions,
        forbids=forbids,
        eventuallies=eventuallies,
        always_eventuallies=always_eventuallies,
        actions=tuple(actions_list),
        justices=justices,
        compassions=compassions,
    )


# ------------------------------------------------------------ NNF & CNF Emitter
def _is_simple(node) -> bool:
    return isinstance(node, (LitNode, ActionTaken))


def _to_nnf(node, neg: bool = False):
    if isinstance(node, BoolConst):
        return BoolConst(not node.value if neg else node.value)
    if isinstance(node, LitNode):
        return LitNode(not node.positive if neg else node.positive, node.is_next, node.atom)
    if isinstance(node, ActionTaken):
        return ActionTaken(not node.positive if neg else node.positive, node.name)
    if isinstance(node, NotNode):
        return _to_nnf(node.sub, not neg)
    if isinstance(node, ImpNode):
        if not neg:
            return _make_or((_to_nnf(node.lhs, True), _to_nnf(node.rhs, False)))
        return _make_and((_to_nnf(node.lhs, False), _to_nnf(node.rhs, True)))
    if isinstance(node, AndNode):
        items = tuple(_to_nnf(x, neg) for x in node.items)
        return _make_or(items) if neg else _make_and(items)
    if isinstance(node, OrNode):
        items = tuple(_to_nnf(x, neg) for x in node.items)
        return _make_and(items) if neg else _make_or(items)
    if isinstance(node, IffNode):
        if _is_simple(node.lhs) and _is_simple(node.rhs):
            a_pos = _to_nnf(node.lhs, False)
            a_neg = _to_nnf(node.lhs, True)
            b_pos = _to_nnf(node.rhs, False)
            b_neg = _to_nnf(node.rhs, True)
            if not neg:
                return _make_and((_make_or((a_neg, b_pos)), _make_or((a_pos, b_neg))))
            return _make_and((_make_or((a_pos, b_pos)), _make_or((a_neg, b_neg))))
        return IffNode(node.lhs, node.rhs, negated=neg)
    raise TypeError(f"Unexpected AST node: {node!r}")


def _make_and(items: tuple):
    flat = []
    for x in items:
        if isinstance(x, BoolConst):
            if not x.value:
                return BoolConst(False)
            continue
        if isinstance(x, AndNode):
            flat.extend(x.items)
        else:
            flat.append(x)
    if not flat:
        return BoolConst(True)
    return flat[0] if len(flat) == 1 else AndNode(tuple(flat))


def _make_or(items: tuple):
    flat = []
    for x in items:
        if isinstance(x, BoolConst):
            if x.value:
                return BoolConst(True)
            continue
        if isinstance(x, OrNode):
            flat.extend(x.items)
        else:
            flat.append(x)
    if not flat:
        return BoolConst(False)
    return flat[0] if len(flat) == 1 else OrNode(tuple(flat))


class _CNFEmitter:
    def __init__(self, next_id: int, lit_id, act_id, clauses: list[list[int]]):
        self.next_id = next_id
        self.lit_id = lit_id
        self.act_id = act_id
        self.clauses = clauses

    def fresh(self) -> int:
        v = self.next_id
        self.next_id += 1
        return v

    def _leaf_id(self, node, t: int) -> int:
        if isinstance(node, LitNode):
            return self.lit_id(t, node)
        return self.act_id(t, node)

    def _tseitin_bool(self, ast, t: int) -> int:
        """Allocate fresh variable z and emit z <-> ast at step t."""
        z = self.fresh()
        self.emit_implies([-z], _to_nnf(ast, False), t)
        self.emit_implies([z], _to_nnf(ast, True), t)
        return z

    def emit_implies(self, guards: list[int], nnf_node, t: int) -> None:
        """Emit clauses enforcing (AND(-g for g in guards)) -> nnf_node at step t."""
        if isinstance(nnf_node, BoolConst):
            if not nnf_node.value:
                self.clauses.append(list(guards))
            return
        if isinstance(nnf_node, (LitNode, ActionTaken)):
            self.clauses.append([*guards, self._leaf_id(nnf_node, t)])
            return
        if isinstance(nnf_node, AndNode):
            if len(guards) > 1 and len(nnf_node.items) > 1:
                g = self.fresh()
                self.clauses.append([*guards, g])
                guards = [-g]
            for item in nnf_node.items:
                self.emit_implies(guards, item, t)
            return
        if isinstance(nnf_node, OrNode):
            simple_lits = []
            compounds = []
            for item in nnf_node.items:
                if isinstance(item, BoolConst):
                    if item.value:
                        return
                elif isinstance(item, (LitNode, ActionTaken)):
                    simple_lits.append(self._leaf_id(item, t))
                else:
                    compounds.append(item)
            if not compounds:
                self.clauses.append([*guards, *simple_lits])
                return
            if (
                len(compounds) == 1
                and isinstance(compounds[0], AndNode)
                and all(isinstance(c, (LitNode, ActionTaken)) for c in compounds[0].items)
                and len(guards) + len(simple_lits) <= 4
            ):
                base = [*guards, *simple_lits]
                for child in compounds[0].items:
                    self.clauses.append([*base, self._leaf_id(child, t)])
                return
            z_vars = []
            for comp in compounds:
                z = self.fresh()
                z_vars.append(z)
                self.emit_implies([-z], comp, t)
            self.clauses.append([*guards, *simple_lits, *z_vars])
            return
        if isinstance(nnf_node, IffNode):
            za = self._tseitin_bool(nnf_node.lhs, t)
            zb = self._tseitin_bool(nnf_node.rhs, t)
            if not nnf_node.negated:
                self.clauses.append([*guards, -za, zb])
                self.clauses.append([*guards, za, -zb])
            else:
                self.clauses.append([*guards, za, zb])
                self.clauses.append([*guards, -za, -zb])
            return
        raise TypeError(f"Unexpected NNF node: {nnf_node!r}")


# --------------------------------------------------------------- CNF Builders
def _build_base_system(steps: int, spec: Spec, include_init: bool):
    """State variables for steps 0..steps, `init` (optional), `rule`s at every step,
    `trans` and `action`s for t = 0..steps-1.
    Returns (next free variable id, lit_id, clauses, act_id)."""
    width = len(spec.atoms)
    slot = {a: i for i, a in enumerate(spec.atoms)}

    def lit_id(t: int, lit: LitNode) -> int:
        vid = (t + 1 if lit.is_next else t) * width + slot[lit.atom] + 1
        return vid if lit.positive else -vid

    clauses: list[list[int]] = []
    next_id = (steps + 1) * width + 1

    act_vars: dict[tuple[int, str], int] = {}
    if spec.actions and steps > 0:
        for t in range(steps):
            for act in spec.actions:
                act_vars[(t, act.name)] = next_id
                next_id += 1

    def act_id(t: int, node: ActionTaken) -> int:
        vid = act_vars[(t, node.name)]
        return vid if node.positive else -vid

    emitter = _CNFEmitter(next_id, lit_id, act_id, clauses)

    if include_init:
        for expr in spec.inits:
            emitter.emit_implies([], _to_nnf(expr), 0)
    for t in range(steps + 1):
        for expr in spec.rules:
            emitter.emit_implies([], _to_nnf(expr), t)
    for t in range(steps):
        for expr in spec.transitions:
            emitter.emit_implies([], _to_nnf(expr), t)
        if spec.actions:
            step_acts = [act_vars[(t, act.name)] for act in spec.actions]
            clauses.append(step_acts)  # at least one action taken per step
            for i in range(len(step_acts)):
                for j in range(i + 1, len(step_acts)):
                    clauses.append([-step_acts[i], -step_acts[j]])  # at most one action per step
            for act in spec.actions:
                av = act_vars[(t, act.name)]
                emitter.emit_implies([-av], _to_nnf(act.guard), t)
                emitter.emit_implies([-av], _to_nnf(act.effect), t)

    return emitter.next_id, lit_id, clauses, act_id


def _compiled(spec: Spec, steps: int, next_id: int, clauses, loop_vars=None) -> CompiledCNF:
    return CompiledCNF(
        steps=steps,
        decls=spec.decls,
        atoms=spec.atoms,
        num_vars=next_id - 1,
        clauses=clauses,
        loop_vars=loop_vars or {},
    )


def _build_ltl_lasso_cnf(spec: Spec, with_property: bool = True) -> CompiledCNF:
    steps = spec.steps
    next_id, lit_id, clauses, act_id = _build_base_system(steps, spec, include_init=True)
    emitter = _CNFEmitter(next_id, lit_id, act_id, clauses)
    width = len(spec.atoms)

    # Lasso convention: state `steps` equals the loop-start state l < steps (every state
    # bit), so the run s_0 .. s_{steps-1} repeats s_l .. s_{steps-1} forever.
    loop_vars: dict[int, int] = {}
    for l in range(steps):
        lv = emitter.fresh()
        loop_vars[l] = lv
        for i in range(width):
            vl = l * width + i + 1
            vk = steps * width + i + 1
            clauses.append([-lv, -vl, vk])
            clauses.append([-lv, vl, -vk])

    clauses.append(list(loop_vars.values()))
    lvs = list(loop_vars.values())
    for i in range(len(lvs)):
        for j in range(i + 1, len(lvs)):
            clauses.append([-lvs[i], -lvs[j]])

    # Linear in_loop[t] <=> (t >= loop_start) for t in 0..steps-1
    in_loop: list[int] = [loop_vars[0]]
    for t in range(1, steps):
        il = emitter.fresh()
        in_loop.append(il)
        clauses.append([-in_loop[t - 1], il])
        clauses.append([-loop_vars[t], il])
        clauses.append([-il, in_loop[t - 1], loop_vars[t]])

    # Linear fairness constraints over loop transitions t = l .. steps - 1
    for justice in spec.justices:
        j_nnf = _to_nnf(justice)
        j_sats = [emitter.fresh() for _ in range(steps)]
        clauses.append(j_sats)
        for t, jv in enumerate(j_sats):
            clauses.append([-jv, in_loop[t]])
            emitter.emit_implies([-jv], j_nnf, t)

    for enabled, taken in spec.compassions:
        e_neg_nnf = _to_nnf(enabled, neg=True)
        t_pos_nnf = _to_nnf(taken, neg=False)
        no_e = emitter.fresh()
        t_sats = [emitter.fresh() for _ in range(steps)]
        clauses.append([no_e, *t_sats])
        for t in range(steps):
            emitter.emit_implies([-no_e, -in_loop[t]], e_neg_nnf, t)
            clauses.append([-t_sats[t], in_loop[t]])
            emitter.emit_implies([-t_sats[t]], t_pos_nnf, t)

    if not with_property:
        return _compiled(spec, steps, emitter.next_id, clauses, loop_vars)

    bad_vars: list[int] = []

    for goal in spec.eventuallies:
        bv = emitter.fresh()
        bad_vars.append(bv)
        neg_goal = _to_nnf(goal, neg=True)
        for t in range(steps + 1):
            emitter.emit_implies([-bv], neg_goal, t)

    for trig, goal in spec.always_eventuallies:
        pos_trig = _to_nnf(trig, neg=False)
        neg_goal = _to_nnf(goal, neg=True)
        ngf = [emitter.fresh() for _ in range(steps + 1)]
        emitter.emit_implies([-ngf[steps]], neg_goal, steps)
        for t in range(steps):
            emitter.emit_implies([-ngf[t]], neg_goal, t)
            clauses.append([-ngf[t], ngf[t + 1]])
        ngf_loop = emitter.fresh()
        for l in range(steps):
            clauses.append([-ngf_loop, -loop_vars[l], ngf[l]])
        for t in range(steps):
            bv_pre = emitter.fresh()
            bad_vars.append(bv_pre)
            clauses.append([-bv_pre, -in_loop[t]])
            emitter.emit_implies([-bv_pre], pos_trig, t)
            clauses.append([-bv_pre, ngf[t]])

            bv_cyc = emitter.fresh()
            bad_vars.append(bv_cyc)
            clauses.append([-bv_cyc, in_loop[t]])
            emitter.emit_implies([-bv_cyc], pos_trig, t)
            clauses.append([-bv_cyc, ngf_loop])

    clauses.append(bad_vars)
    return _compiled(spec, steps, emitter.next_id, clauses, loop_vars)


def _build_ltl_completeness_cnf(spec: Spec, kind: str, prop) -> CompiledCNF:
    """Simple-path completeness check at bound `steps`: UNSAT proves that no simple path
    of length `steps` exists in the product graph (system state x liveness monitor x
    fairness obligation tracker), certifying that any infinite fair counterexample would
    already have produced a fair lasso of length <= `steps`."""
    steps = spec.steps
    next_id, lit_id, clauses, act_id = _build_base_system(steps, spec, include_init=True)
    emitter = _CNFEmitter(next_id, lit_id, act_id, clauses)
    width = len(spec.atoms)
    slot = {a: i for i, a in enumerate(spec.atoms)}

    extra_bools: list[list[int]] = [[] for _ in range(steps + 1)]
    extra_onehots: list[list[list[int]]] = [[] for _ in range(steps + 1)]

    # 1. Liveness monitor
    tr: list[int] = []
    if kind == "eventually":
        neg_goal = _to_nnf(prop, neg=True)
        for t in range(steps + 1):
            emitter.emit_implies([], neg_goal, t)
    else:
        trig, goal = prop
        pos_trig = _to_nnf(trig, neg=False)
        neg_goal = _to_nnf(goal, neg=True)
        tr = [emitter.fresh() for _ in range(steps + 1)]
        for t in range(steps + 1):
            extra_bools[t].append(tr[t])
        emitter.emit_implies([-tr[0]], pos_trig, 0)
        for t in range(steps + 1):
            emitter.emit_implies([-tr[t]], neg_goal, t)
        for t in range(steps):
            clauses.append([-tr[t], tr[t + 1]])
            emitter.emit_implies([tr[t], -tr[t + 1]], pos_trig, t + 1)

    # 2. Compassion cycle tracker (when r > 0)
    r = len(spec.compassions)
    m = len(spec.justices)
    in_cyc: list[int] = []
    avoid: list[list[int]] = []
    if r > 0:
        in_cyc = [emitter.fresh() for _ in range(steps + 1)]
        avoid = [[emitter.fresh() for _ in range(r)] for _ in range(steps + 1)]
        for t in range(steps + 1):
            extra_bools[t].append(in_cyc[t])
            extra_bools[t].extend(avoid[t])
            if kind == "always_eventually":
                clauses.append([-in_cyc[t], tr[t]])
            for j in range(r):
                clauses.append([in_cyc[t], -avoid[t][j]])
        for t in range(steps):
            clauses.append([-in_cyc[t], in_cyc[t + 1]])
            for j in range(r):
                clauses.append([-in_cyc[t], -avoid[t][j], avoid[t + 1][j]])
                clauses.append([-in_cyc[t], avoid[t][j], -avoid[t + 1][j]])
                e_neg = _to_nnf(spec.compassions[j][0], neg=True)
                emitter.emit_implies([-in_cyc[t], -avoid[t][j]], e_neg, t)

    # 3. Round-robin fairness phase counter when total obligations M = m + r >= 2
    total_obs = m + r
    if total_obs >= 2:
        ph = [[emitter.fresh() for _ in range(total_obs)] for _ in range(steps + 1)]
        for t in range(steps + 1):
            extra_onehots[t].append(ph[t])
            clauses.append(ph[t])
            for i in range(total_obs):
                for j in range(i + 1, total_obs):
                    clauses.append([-ph[t][i], -ph[t][j]])
        clauses.append([ph[0][0]])

        act_flag: list[int] | None = in_cyc if r > 0 else (tr if kind == "always_eventually" else None)
        if act_flag is not None:
            for t in range(steps + 1):
                clauses.append([act_flag[t], ph[t][0]])
            for t in range(steps):
                clauses.append([act_flag[t], ph[t + 1][0]])

        for t in range(steps):
            act_guard = [-act_flag[t]] if act_flag is not None else []
            for p in range(total_obs):
                nxt_p = (p + 1) % total_obs
                clauses.append([*act_guard, -ph[t][p], ph[t + 1][p], ph[t + 1][nxt_p]])
                if p < m:
                    o_pos = _to_nnf(spec.justices[p], neg=False)
                    o_neg = _to_nnf(spec.justices[p], neg=True)
                    emitter.emit_implies([*act_guard, -ph[t][p], ph[t + 1][nxt_p]], o_neg, t)
                    emitter.emit_implies([*act_guard, -ph[t][p], ph[t + 1][p]], o_pos, t)
                else:
                    j = p - m
                    t_pos = _to_nnf(spec.compassions[j][1], neg=False)
                    t_neg = _to_nnf(spec.compassions[j][1], neg=True)
                    clauses.append([*act_guard, -ph[t][p], ph[t + 1][nxt_p], -avoid[t][j]])
                    emitter.emit_implies([*act_guard, -ph[t][p], ph[t + 1][nxt_p]], t_neg, t)
                    emitter.emit_implies([*act_guard, -ph[t][p], ph[t + 1][p], avoid[t][j]], t_pos, t)

    # 4. Pairwise distinctness of product vertices for all 0 <= i < j <= steps.
    # One difference variable per one-hot group is only correct because exactly-one holds for
    # every group at every step 0..steps (state enums/ints via spec.rules one_hot, `ph` via the
    # tracker clauses above). A group without that invariant must use per-bit differences.
    bool_slots = [slot[(d.name, None)] for d in spec.decls if d.kind == "bool"]
    onehot_slots = [[slot[(d.name, v)] for v in d.values] for d in spec.decls if d.kind != "bool"]

    def vertex_groups(t: int) -> tuple[list[int], list[list[int]]]:
        base = t * width + 1
        s_bools = [base + s for s in bool_slots]
        s_onehots = [[base + s for s in grp] for grp in onehot_slots]
        return s_bools + extra_bools[t], s_onehots + extra_onehots[t]

    verts = [vertex_groups(t) for t in range(steps + 1)]
    for i in range(steps + 1):
        bi_list, gi_list = verts[i]
        for j in range(i + 1, steps + 1):
            bj_list, gj_list = verts[j]
            diffs = []
            for bi, bj in zip(bi_list, bj_list):
                d = emitter.fresh()
                diffs.append(d)
                clauses.append([-d, bi, bj])
                clauses.append([-d, -bi, -bj])
            for gi, gj in zip(gi_list, gj_list):
                d = emitter.fresh()
                diffs.append(d)
                for bi, bj in zip(gi, gj):
                    clauses.append([-d, -bi, -bj])
            clauses.append(diffs)

    return _compiled(spec, steps, emitter.next_id, clauses)


def _build_safety(spec: Spec, k: int, include_init: bool, inductive_step: bool) -> CompiledCNF:
    next_id, lit_id, clauses, act_id = _build_base_system(k, spec, include_init)
    emitter = _CNFEmitter(next_id, lit_id, act_id, clauses)
    if inductive_step:
        for forbid_expr in spec.forbids:
            neg_forbid = _to_nnf(forbid_expr, neg=True)
            for t in range(k):
                emitter.emit_implies([], neg_forbid, t)
    bad_vars = []
    for forbid_expr in spec.forbids:
        bv = emitter.fresh()
        bad_vars.append(bv)
        emitter.emit_implies([-bv], _to_nnf(forbid_expr, neg=False), k)
    clauses.append(bad_vars)
    return _compiled(spec, k, emitter.next_id, clauses)


def iter_phases(spec: Spec) -> Iterator[tuple[str, CompiledCNF]]:
    """Yield (phase name, CNF) lazily, in solving order. A phase is built only when the
    caller asks for it, so stopping at a terminal result skips the deeper formulas."""
    if spec.mode in ("ltl", "ltl_complete"):
        yield "ltl_lasso", _build_ltl_lasso_cnf(spec)
        if spec.mode == "ltl_complete":
            for goal in spec.eventuallies:
                yield "ltl_completeness", _build_ltl_completeness_cnf(spec, "eventually", goal)
            for ae in spec.always_eventuallies:
                yield "ltl_completeness", _build_ltl_completeness_cnf(spec, "always_eventually", ae)
        return
    base_name = "bmc" if spec.mode == "bmc" else "base_case"
    for d in range(spec.steps + 1):
        yield base_name, _build_safety(spec, d, True, False)
    if spec.mode == "induction":
        yield "inductive_step", _build_safety(spec, spec.steps + 1, False, True)


def fair_run_cnf(spec: Spec) -> CompiledCNF:
    """ltl / ltl_complete only: the lasso CNF without the property, i.e. "a fair lasso with
    `steps` transitions starting in `init` exists". It is expected to be SATISFIABLE. If it
    is UNSAT, no run checked by the lasso phase satisfies the fairness constraints (or every
    run deadlocks within `steps`), so a "no lasso" verdict would hold vacuously. (Like
    sanity_cnf, SAT is the good outcome, so it is not one of `iter_phases`.)"""
    return _build_ltl_lasso_cnf(spec, with_property=False)


def sanity_cnf(spec: Spec) -> CompiledCNF:
    """CNF of `init` and all `rule`s at step 0. It is expected to be SATISFIABLE; if it
    is UNSAT the constraints are contradictory and every safety/liveness verdict of the
    spec is vacuously VERIFIED. (The runner must interpret SAT as OK here, the opposite
    of the verification phases, so it is not one of `iter_phases`.)"""
    next_id, _, clauses, _ = _build_base_system(0, spec, include_init=True)
    return _compiled(spec, 0, next_id, clauses)
