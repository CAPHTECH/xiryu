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
import math
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import py_text

MODES = ("bmc", "induction", "ltl", "ltl_complete")
# Largest number of values of one `enum` / `int` declaration. The one-hot encoding adds
# n*(n-1)/2 at-most-one clauses per declaration and step (523,776 at 1024), so wider
# domains are rejected as a SPEC ERROR, checked arithmetically before anything is built.
MAX_DOMAIN_VALUES = 1024
# Bound on the Cartesian product size when lowering multi-variable integer arithmetic/comparisons.
MAX_INT_CMP_PRODUCT = 4096
# Largest nesting depth of one expression (`_expr_depth`, Issue #126), checked on the tokens
# before any recursive parsing, so deeper input is a SPEC ERROR, not a RecursionError.
MAX_EXPR_DEPTH = 100
# Words of the expression syntax; a declaration with one of these names would be ambiguous.
RESERVED = frozenset({"not", "and", "or", "next", "unchanged", "havoc", "true", "false"})
# Finite maps / sets (Issue #119, Phase 1). Map keys and int endpoints of map declarations
# must fit in a signed 64-bit integer (the Rust parser reads them as i64).
I64_MIN = -(2**63)
I64_MAX = 2**63 - 1
# Value-exclusivity clauses of one map (|K| * C(|V|, 2)) may not exceed one 1024-value enum.
MAX_MAP_EXCLUSIVITY = MAX_DOMAIN_VALUES * (MAX_DOMAIN_VALUES - 1) // 2
# Indexed-action instances: per declaration (= at most one map's keys) and in total.
MAX_ACTION_INSTANCES = 4096
# Estimated clauses per transition (S + F + A + B, see `_ClauseBudget`).
# Only specs that declare a map or set are checked, so existing specs behave as before.
# Calibrated in #128 (design §6): a spec at the limit, steps 2, checks in about 3 minutes.
MAX_CLAUSES_PER_TRANSITION = 250_000
# Internal names of map cells (`@<decl>.<key>`) and indexed-action instances
# (`@a<action>.<key>`). `@` cannot be written in a spec, so they never collide with user names.
_INTERNAL_NAME_RE = re.compile(r"@a?[0-9]+\.[0-9]+")
# Quantifiers over a map's keys (Issue #119, Phase 1b): `forall(k in m: ...)`, `exists(...)`,
# `count(k in m: ...) <op> <int>`. Contextual: a quantifier only when followed by `( name in name :`.
_QUANT_KWS = ("forall", "exists", "count")
# Nested quantifiers: product of the key counts along one nesting chain (design §3.8).
MAX_QUANT_PRODUCT = 4096
# `count(...)`: terms of one combinatorial expansion, as DSFL (`declarative_expr._COUNT_AT_LEAST_MAX_TERMS`).
MAX_COUNT_TERMS = 50_000
# Size of an expression with every quantifier expanded, in tokens: a quantifier counts as the sizes
# of its body copies (a `count` term as the sizes of the copies it selects), nested quantifiers
# included. Checked before each copy and each `count` expansion is built.
MAX_QUANT_EXPANSION = 4_000_000
# Quantifiers nested inside one another (checked before the body is parsed). Nested quantifiers over
# maps of two or more keys stop at 12 levels (2**12 = MAX_QUANT_PRODUCT); this bounds the rest
# (single-key maps), well below the recursion either frontend can afford.
MAX_QUANT_DEPTH = 16


class XrySpecError(ValueError):
    """The .xry text is invalid or uses an unsupported form. Subclass of ValueError
    so existing `except ValueError` callers keep working."""


class _InternalNameSpecError(XrySpecError):
    """An internal name (`@0.1`) written in a spec: reported as written, never publicized."""


def _norm_int(text: str) -> tuple[str, int | None]:
    """A matched `[+-]?[0-9]+` as (normalized spelling, value if it fits in a signed 64-bit
    integer, else None). Does not call `int()` on unbounded text, so it does not depend on the
    interpreter's integer-string length limit."""
    neg = text.startswith("-")
    digits = text.lstrip("+-").lstrip("0")
    if not digits:
        return "0", 0
    shown = f"-{digits}" if neg else digits
    if len(digits) > 19:
        return shown, None
    value = int(shown)
    return shown, value if I64_MIN <= value <= I64_MAX else None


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
# Digits as Python 3.13 reads them on every Python (Issue #127; the native parser uses the same table).
_INT_DECL_RE = re.compile(rf"([A-Za-z_][A-Za-z0-9_]*)\s+(-?{py_text.DIGIT}+)\.\.(-?{py_text.DIGIT}+)")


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


@dataclass(frozen=True)
class MapInfo:
    """A `map` / `set` declaration. Each key is one ordinary variable (a *cell*) whose
    internal name is `@<decl_index>.<key_index>` and whose public name is `name[key]`."""
    name: str
    decl_index: int
    is_set: bool
    key_kind: str  # "int" | "label"
    keys: tuple  # int keys (normalized) or label strings, in declaration order
    value_kind: str  # "bool" | "enum" | "int"
    values: tuple  # as `Decl.values`
    cells: tuple  # internal cell names, parallel to `keys`
    line_no: int
    file: str | None = None

    def public(self, key_index: int) -> str:
        return f"{self.name}[{self.keys[key_index]}]"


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
    # Finite maps (Issue #119). Empty for specs without `map` / `set`.
    maps: tuple = ()  # MapInfo, in declaration order
    # internal name -> public name, for map cells and indexed-action instances only;
    # every other variable or action name is already public.
    public_names: dict = field(default_factory=dict)
    # internal action name -> (template name, key, line_no, file, parameter name), for indexed-action instances.
    action_origins: dict = field(default_factory=dict)
    # parallel to `inits`: None for an `init` line, else ("default", map name, line_no, file).
    init_origins: list = field(default_factory=list)


def reject_maps(spec: "Spec", command: str) -> None:
    """Fail closed in a command that does not handle maps yet (Issue #119): exit 2, no verdict."""
    if spec.maps:
        raise XrySpecError(
            f"`xiryu {command}` does not support `map` / `set` declarations yet (Issue #119); use `xiryu check`"
        )


def public_name(spec: "Spec", name: str) -> str:
    """The public spelling of a variable or action name of `spec`."""
    return spec.public_names.get(name, name)


def publicize_text(text: str, public_names: Mapping) -> str:
    """Replace every internal map-cell / action-instance name in `text` by its public name."""
    if not public_names or "@" not in text:
        return text
    return _INTERNAL_NAME_RE.sub(lambda m: public_names.get(m.group(0), m.group(0)), text)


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
_MAP_KEY_TOKEN_RE = re.compile(r"[+-]?[A-Za-z0-9_]+")
_SINGLE_OPS = ("(", ")", ",", "+", "-", "<", ">")


def strip_inline_comment(line: str) -> str:
    """Strip a `# ...` comment (if any) from a single spec line."""
    idx = line.find("#")
    return line if idx < 0 else line[:idx]


def _is_name_char(ch: str) -> bool:
    return (ch.isascii() and ch.isalnum()) or ch in ("_", ".")


def _quant_colon(tokens: list[str]) -> bool:
    """Whether a `:` after `tokens` ends a quantifier header `forall ( k in m` (Issue #119, Phase 1b).
    Anywhere else `:` stays an unexpected character, as before."""
    return (
        len(tokens) >= 5
        and tokens[-5] in _QUANT_KWS
        and tokens[-4] == "("
        and bool(_NAME_RE.fullmatch(tokens[-3]))
        and tokens[-2] == "in"
        and bool(_NAME_RE.fullmatch(tokens[-1]))
    )


def _quant_span_end(tokens: list[str], i: int) -> int | None:
    """If a quantifier header `forall ( k in m :` starts at `tokens[i]`, the index after its closing
    `)` (or `len(tokens)` when it is unclosed); else None."""
    if not (tokens[i] in _QUANT_KWS and i + 5 < len(tokens) and tokens[i + 5] == ":" and tokens[i + 1] == "("
            and tokens[i + 3] == "in"):
        return None
    depth = 0
    for j in range(i + 6, len(tokens)):
        if tokens[j] == "(":
            depth += 1
        elif tokens[j] == ")":
            if depth == 0:
                return j + 1
            depth -= 1
    return len(tokens)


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
        if ch == ":" and _quant_colon(tokens):
            tokens.append(":")
            i += 1
            continue
        # Names are ASCII (Issue #127): any other character ends the token, whatever the Unicode
        # database of this Python says, so the native frontend gives the same message.
        if _is_name_char(ch):
            start = i
            token = None
            while i < n:
                if expr[i].isspace() or expr[i] in _SINGLE_OPS or expr[i] == "#":
                    break
                if expr[i] == ":" and _quant_colon(tokens + [expr[start:i]]):
                    break
                if expr.startswith("<->", i) or expr[i:i + 2] in _STOP_TWO:
                    break
                if _is_name_char(expr[i]):
                    i += 1
                elif expr[i] == "[":
                    if not expr[start:i].isascii():
                        raise _spec_error(f"Unexpected token starting at {expr[start:]!r} in {expr!r}", line_no, file)
                    # Map cell `m[k]` / `next.m[k]` (Issue #119): one token `m[k]`, spaces
                    # inside the brackets dropped. The key is resolved by the parser.
                    close = expr.find("]", i)
                    key = expr[i + 1:close].strip() if close >= 0 else ""
                    if close < 0 or not _MAP_KEY_TOKEN_RE.fullmatch(key):
                        shown = expr[start:close + 1] if close >= 0 else expr[start:]
                        raise _spec_error(
                            f"Invalid map key in {shown!r}: write `m[k]` with one constant key "
                            "or the action's parameter",
                            line_no,
                            file,
                        )
                    token = f"{expr[start:i]}[{key}]"
                    i = close + 1
                    if i < n and (_is_name_char(expr[i]) or expr[i] == "["):
                        raise _spec_error(
                            f"Unexpected character {expr[i]!r} after {token!r} in expression {expr!r}",
                            line_no,
                            file,
                        )
                    break
                else:
                    raise _spec_error(f"Unexpected character {expr[i]!r} in expression {expr!r}", line_no, file)
            tokens.append(token if token is not None else expr[start:i])
            continue
        raise _spec_error(f"Unexpected token starting at {expr[i:]!r} in {expr!r}", line_no, file)
    return tokens


# ----------------------------------------------------------------------- Parser
_CMP_OPS = ("==", "!=", "<", "<=", ">", ">=")
_NON_VALUE_TOKENS = frozenset({"(", ")", ",", "->", "<->", "==", "!=", "<", "<=", ">", ">=", "+", "-", "and", "or", "not"})


class _DeclTable(dict):
    """The declaration table of one spec: name -> Decl, plus its maps (`.maps`, name -> MapInfo),
    so every expression parsed against it can resolve `m[k]`."""

    def __init__(self, maps: Mapping):
        super().__init__()
        self.maps = maps


def _is_ident(name: str, decls: Mapping) -> bool:
    """A user identifier, or the internal name of a declared map cell."""
    return bool(_NAME_RE.fullmatch(name)) or (name.startswith("@") and name in decls)


def _resolve_map_key(mi: MapInfo, key: str, bindings: Mapping, decls: Mapping, maps: Mapping,
                     shown: str, line_no: int, file: str | None, what: str = "Parameter") -> int:
    """Index of the cell of `mi` named by the key text `key` (a constant, or the parameter
    of the indexed action being expanded, or a quantifier's bound variable)."""
    bound = bindings.get(key)
    if bound is not None:
        bmi, idx = bound
        if bmi.key_kind != mi.key_kind or bmi.keys != mi.keys:
            raise _spec_error(
                f"{what} {key!r} ranges over the keys of map {bmi.name!r}; map {mi.name!r} has "
                f"different keys, so {shown!r} is not allowed",
                line_no,
                file,
            )
        return idx
    if mi.key_kind == "int":
        if not re.fullmatch(r"[+-]?\d+", key) or not key.lstrip("+-").isascii():
            raise _spec_error(f"Key {key!r} in {shown!r} is not an integer key of map {mi.name!r}", line_no, file)
        _, value = _norm_int(key)
        lo, hi = mi.keys[0], mi.keys[-1]
        if value is None or not lo <= value <= hi:
            raise _spec_error(
                f"Key {key!r} in {shown!r} is out of range for map {mi.name!r} ({lo}..{hi})", line_no, file
            )
        return value - lo
    if key in decls or key in maps:
        raise _spec_error(
            f"Ambiguous key {key!r} in {shown!r}: it is a key of map {mi.name!r} and also a declared name",
            line_no,
            file,
        )
    try:
        return mi.keys.index(key)
    except ValueError:
        raise _spec_error(f"Key {key!r} in {shown!r} is not a key of map {mi.name!r}", line_no, file) from None


def _resolve_map_tokens(tokens: list[str], decls: Mapping, maps: Mapping, bindings: Mapping,
                        line_no: int, file: str | None, qvars: Mapping | None = None) -> list[str]:
    """Replace each `m[k]` / `next.m[k]` token by the internal cell name (Issue #119).
    Quantifier bodies are kept as written: the parser resolves them once per key (Phase 1b).
    `qvars` (bound variable -> quantifier keyword) are the enclosing quantifiers' bound
    variables, which may only appear as a map key."""
    out = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        end = _quant_span_end(tokens, i)
        if end is not None:
            out.extend(tokens[i:end])
            i = end
            continue
        i += 1
        if qvars:
            bare = tok[5:] if tok.startswith("next.") else tok
            if bare in qvars:
                raise _spec_error(
                    f"Bound variable {bare!r} of `{qvars[bare]}` can only be used as a map key (`m[{bare}]`); "
                    "using it as a value or comparing bound variables is not supported yet",
                    line_no,
                    file,
                )
        if not tok.endswith("]") or "[" not in tok:
            out.append(tok)
            continue
        prefix = "next." if tok.startswith("next.") else ""
        name, key = tok[len(prefix):-1].split("[", 1)
        mi = maps.get(name)
        if mi is None:
            if name in decls:
                raise _spec_error(f"{name!r} is not a map, so {tok!r} cannot index it", line_no, file)
            raise _spec_error(f"Undeclared map {name!r} in {tok!r}", line_no, file)
        what = "Bound variable" if qvars and key in qvars else "Parameter"
        idx = _resolve_map_key(mi, key, bindings, decls, maps, tok, line_no, file, what)
        out.append(prefix + mi.cells[idx])
    return out


_SIGN_CONTEXT = frozenset({"(", ",", "==", "!=", "<", "<=", ">", ">=", "+", "-", "and", "or", "not", "!", "->", "<->"})


def _expr_depth(tokens: list[str]) -> int:
    """Nesting depth of an expression, from its tokens (Issue #126; the Rust parsers compute the
    same number with `xiryu_decl_ir::depth::expr_nesting_depth`). A parenthesized group, and the
    whole expression, has depth 1 + (its `->` and `<->` tokens) + the largest, over the operands
    that its own `and` / `or` / `->` / `<->` separate, of (that operand's `not` / `!` / `+` / `-`
    tokens + its deepest group). A `-` that is the sign of an integer literal (directly before
    digits, and at the start or after `(`, `,`, a comparison, `+`, `-`, `and`, `or`, `not`, `!`,
    `->` or `<->`) does not count. An unmatched `)` is ignored and an unclosed `(` ends with the
    expression. Iterative."""
    # Per open group: [`->`/`<->` count, current operand's `not`/`!`/`+`/`-` count,
    # current operand's deepest group, deepest finished operand].
    stack = [[0, 0, 0, 0]]

    def end_group() -> None:
        low, high, child, best = stack.pop()
        stack[-1][2] = max(stack[-1][2], 1 + low + max(best, high + child))

    for i, tok in enumerate(tokens):
        if tok == "(":
            stack.append([0, 0, 0, 0])
        elif tok == ")":
            if len(stack) > 1:
                end_group()
        elif tok in ("and", "or", "->", "<->"):
            group = stack[-1]
            group[3] = max(group[3], group[1] + group[2])
            group[1] = group[2] = 0
            if tok != "and" and tok != "or":
                group[0] += 1
        elif tok in ("not", "!", "+", "-"):
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            sign = (tok == "-" and nxt.isascii() and nxt.isdigit()
                    and (i == 0 or tokens[i - 1] in _SIGN_CONTEXT))
            if not sign:
                stack[-1][1] += 1
    while len(stack) > 1:
        end_group()
    low, high, child, best = stack[0]
    return 1 + low + max(best, high + child)


def _expr_depth_message(depth: int) -> str:
    return (f"Expression nesting depth {depth} exceeds the limit of {MAX_EXPR_DEPTH} "
            "(each `(`, `not`, `->`, `<->`, `+` and `-` adds a level)")


def _check_expr_depth(tokens: list[str], line_no: int | None, file: str | None) -> None:
    depth = _expr_depth(tokens)
    if depth > MAX_EXPR_DEPTH:
        raise XryLimitError(str(_spec_error(_expr_depth_message(depth), line_no, file)))


class _ExprParser:
    def __init__(self, tokens: list[str], decls: dict[str, Decl], allow_next: bool,
                 next_ctx: str, line_no: int, file: str | None = None,
                 allow_havoc: bool = False, maps: Mapping | None = None, *,
                 bindings: Mapping | None = None, qvars: Mapping | None = None,
                 quant_product: int = 1, quant_kw: str | None = None, quant_depth: int = 0):
        # Before any recursive code: every parser of `.xry` expressions is built here.
        _check_expr_depth(tokens, line_no, file)
        self.tokens = tokens
        self.pos = 0
        self.decls = decls
        self.maps = maps or {}
        self.allow_next = allow_next
        self.allow_havoc = allow_havoc
        self.next_ctx = next_ctx
        self.line_no = line_no
        self.file = file
        self.next_vars: set[str] = set()
        self.unchanged_vars: set[str] = set()
        self.havoc_vars: set[str] = set()
        # Quantifiers (Issue #119, Phase 1b): the bound keys in scope (action parameter and enclosing
        # quantifiers, name -> (MapInfo, key index)), the enclosing quantifiers' variables (name ->
        # keyword), the product of their key counts, the innermost keyword, and how many quantifiers
        # enclose this parser. The expanded size of `tokens` is len(tokens) + quant_extra (each
        # quantifier parsed here replaces its own tokens by its expanded size). The expansion work is
        # len(tokens) + quant_work: like quant_extra, but a quantifier that folds to a constant is
        # still charged the work of its copies, so the cap bounds the whole formula's work.
        self.bindings = bindings or {}
        self.qvars = qvars or {}
        self.quant_product = quant_product
        self.quant_kw = quant_kw
        self.quant_depth = quant_depth
        self.quant_extra = 0
        self.quant_work = 0
        self.quant_seen = False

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
        if self.quant_seen:
            # The whole expression's expansion work (order-independent; prefixes were checked as
            # each quantifier was built).
            self._check_expansion(len(self.tokens) + self.quant_work)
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
        if tok in _QUANT_KWS and _quant_span_end(self.tokens, self.pos) is not None:
            raise _spec_error(
                f"`{tok}(...)` cannot be used in an integer expression; compare it as "
                "`count(k in m: ...) <op> <integer>`",
                self.line_no,
                self.file,
            )
        tok = self.take()
        if tok.isascii() and tok.isdigit():
            return IntConst(int(tok))
        is_next, name = self._split_var_tok(tok)
        if name in RESERVED:
            raise _spec_error(f"Reserved word {name!r} cannot be used as a variable in {tok!r}", self.line_no, self.file)
        if not _is_ident(name, self.decls):
            raise _spec_error(f"Unsupported integer expression token {tok!r}", self.line_no, self.file)
        decl = self.decls.get(name)
        if decl is None:
            self._reject_bare_map(name, tok)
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
            if (nxt is not None and nxt not in _NON_VALUE_TOKENS and nxt != "(" and not (nxt.isascii() and nxt.isdigit())
                    and _quant_span_end(self.tokens, self.pos) is None):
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
        if tok in _QUANT_KWS and _quant_span_end(self.tokens, self.pos) is not None:
            return self._parse_quantifier()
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
            if name_tok in RESERVED or not _is_ident(name_tok, self.decls):
                raise _spec_error(f"Invalid variable name {name_tok!r} in `{fn_name}(...)`", self.line_no, self.file)
            if name_tok in self.maps:
                names.extend(c for c in self.maps[name_tok].cells if c not in names)
            elif name_tok not in self.decls:
                raise _spec_error(f"Undeclared variable {name_tok!r} in `{fn_name}(...)`", self.line_no, self.file)
            elif name_tok not in names:
                names.append(name_tok)
            if self.peek() == ",":
                self.take(",")
                if self.peek() == ")":
                    raise _spec_error(f"Trailing comma in `{fn_name}(...)`", self.line_no, self.file)
            else:
                break
        self.take(")")
        return names

    def _reject_bare_map(self, name: str, shown: str) -> None:
        if name in self.maps:
            raise _spec_error(
                f"Map {name!r} needs a key here: write `{name}[k]` (in {shown!r})", self.line_no, self.file
            )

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
        if self.quant_kw is not None:
            raise _spec_error(
                f"`havoc(...)` is not allowed inside `{self.quant_kw}(...)`; write it outside the quantifier",
                self.line_no,
                self.file,
            )
        names = self._parse_var_list("havoc")
        self.havoc_vars.update(names)
        self.next_vars.update(names)
        return HavocNode(tuple(names))

    def _check_expansion(self, n: int) -> None:
        if n > MAX_QUANT_EXPANSION:
            raise _spec_error(
                f"Quantifiers in `{self.next_ctx}` expand to more than {MAX_QUANT_EXPANSION} terms; "
                "use smaller maps or split the formula",
                self.line_no,
                self.file,
            )

    def _parse_quantifier(self):
        """`forall(k in m: body)` / `exists(...)` / `count(k in m: body) <op> <int>` (Issue #119,
        Phase 1b). The body is resolved and parsed once per key of `m` with `k` bound to that key,
        so the `next.` / `unchanged` / `havoc` sets are collected from every copy before `count`
        drops constant terms (design §3.4 rule 1)."""
        first = self.pos
        kw = self.take()
        self.take("(")
        var = self.take()
        self.take("in")
        mname = self.take()
        self.take(":")
        shown = f"{kw}({var} in {mname}: ...)"
        mi = self.maps.get(mname)
        if mi is None:
            raise _spec_error(
                f"`{shown}` ranges over {mname!r}, which is not a declared map or set", self.line_no, self.file
            )
        clash = None
        if var in RESERVED:
            clash = "a reserved word"
        elif var in self.decls or var in self.maps:
            clash = "a declared variable or map"
        elif mi.key_kind == "label" and var in mi.keys:
            clash = f"a key of map {mname!r}"
        elif any(d.kind == "enum" and var in d.values for d in self.decls.values()):
            clash = "an enum value"
        elif var in self.bindings:
            clash = "already bound by an enclosing quantifier or the action's parameter"
        if clash is not None:
            raise _spec_error(
                f"Bound variable {var!r} of `{kw}` is {clash}; choose another name", self.line_no, self.file
            )
        start = close = self.pos
        depth = 0
        while close < len(self.tokens) and (self.tokens[close] != ")" or depth > 0):
            depth += {"(": 1, ")": -1}.get(self.tokens[close], 0)
            close += 1
        if close == len(self.tokens):
            raise _spec_error("Expected `)`, got end of line", self.line_no, self.file)
        body = self.tokens[start:close]
        self.pos = close + 1
        if self.quant_depth >= MAX_QUANT_DEPTH:
            raise _spec_error(
                f"Quantifiers are nested more than {MAX_QUANT_DEPTH} deep (at `{shown}`)", self.line_no, self.file
            )
        product = self.quant_product * len(mi.keys)
        if product > MAX_QUANT_PRODUCT:
            raise _spec_error(
                f"Nested quantifiers range over more than {MAX_QUANT_PRODUCT} key combinations (at `{shown}`)",
                self.line_no,
                self.file,
            )
        op = target = None
        if kw == "count":
            op = self.peek()
            ok = op in _CMP_OPS
            if ok:
                self.take()
                neg = self.peek() == "-"
                if neg:
                    self.take()
                c_tok = self.peek()
                ok = c_tok is not None and c_tok.isascii() and c_tok.isdigit()
            if not ok:
                raise _spec_error(
                    f"`{shown}` must be compared with an integer constant (`count(...) >= 1`; "
                    "==, !=, <, <=, >, >=)",
                    self.line_no,
                    self.file,
                )
            self.take()
            digits = c_tok.lstrip("0") or "0"
            # Only the position of the constant relative to 0..|keys| matters; very long literals are
            # clamped so they never reach int()'s digit limit.
            target = 10**18 if len(digits) > 18 else int(digits)
            if neg:
                target = -target
        qvars = {**self.qvars, var: kw}
        bodies, sizes, works = [], [], []
        for j in range(len(mi.keys)):
            bindings = {**self.bindings, var: (mi, j)}
            toks = _resolve_map_tokens(body, self.decls, self.maps, bindings, self.line_no, self.file, qvars)
            sub = _ExprParser(
                toks, self.decls, self.allow_next, self.next_ctx, self.line_no, self.file,
                allow_havoc=self.allow_havoc, maps=self.maps, bindings=bindings, qvars=qvars,
                quant_product=product, quant_kw=kw, quant_depth=self.quant_depth + 1,
            )
            bodies.append(sub.parse())
            sizes.append(len(toks) + sub.quant_extra)
            works.append(len(toks) + sub.quant_work)
            self._check_expansion(sum(works))
            self.next_vars |= sub.next_vars
            self.unchanged_vars |= sub.unchanged_vars
            self.havoc_vars |= sub.havoc_vars
        if kw == "forall":
            node, size = (bodies[0] if len(bodies) == 1 else AndNode(tuple(bodies))), sum(sizes)
        elif kw == "exists":
            node, size = (bodies[0] if len(bodies) == 1 else OrNode(tuple(bodies))), sum(sizes)
        else:
            node, size = self._desugar_count(bodies, sizes, op, target)
        # Work done: the copies (even when the result folds to a constant) or the expansion built.
        work = max(size, sum(works))
        self._check_expansion(work)
        self.quant_extra += size - (self.pos - first)
        self.quant_work += work - (self.pos - first)
        self.quant_seen = True
        # The expression parsed so far (a prefix's work is never larger than the whole's).
        self._check_expansion(self.pos + self.quant_work)
        return node

    def _at_least(self, bs: list, ws: list, m: int):
        """At least `m` of `bs` hold (`declarative_expr._at_least_bool`), and its expanded size (`ws`:
        the sizes of `bs`)."""
        if m <= 0:
            return BoolConst(True), 1
        if m > len(bs):
            return BoolConst(False), 1
        if m == 1:
            return (bs[0] if len(bs) == 1 else OrNode(tuple(bs))), sum(ws)
        if m == len(bs):
            return (bs[0] if len(bs) == 1 else AndNode(tuple(bs))), sum(ws)
        size = self._at_least_size(ws, m)
        self._check_expansion(size)
        terms = [AndNode(tuple(bs[i] for i in comb)) for comb in itertools.combinations(range(len(bs)), m)]
        return OrNode(tuple(terms)), size

    def _at_least_size(self, ws: list, m: int) -> int:
        """Expanded size of `_at_least(bs, ws, m)` for 1 < m < len(ws), without building it; a term
        count over MAX_COUNT_TERMS is a SPEC ERROR."""
        n = len(ws)
        if math.comb(n, m) > MAX_COUNT_TERMS:
            raise _spec_error(
                f"`count(...)` threshold {m} of {n} exceeds the combinatorial expansion limit "
                f"({MAX_COUNT_TERMS} terms)",
                self.line_no,
                self.file,
            )
        # Each of the C(n, m) terms holds m copies: every copy is in C(n - 1, m - 1) terms.
        return math.comb(n - 1, m - 1) * sum(ws)

    def _desugar_count(self, conds: list, ws: list, op: str, target: int):
        """`count(...) <op> target` over the body copies `conds` of sizes `ws`
        (`declarative_expr._desugar_count`), and its expanded size: constant copies are counted and
        dropped, the rest is expanded combinatorially."""
        true_cnt = sum(1 for c in conds if isinstance(c, BoolConst) and c.value)
        kept = [(c, w) for c, w in zip(conds, ws) if not isinstance(c, BoolConst)]
        rem = [c for c, _ in kept]
        rw = [w for _, w in kept]
        k = target - true_cnt
        n = len(rem)
        if n == 0:
            return BoolConst(_cmp_fn(op, 0, k)), 1
        if op == ">=":
            return self._at_least(rem, rw, k)
        if op == ">":
            return self._at_least(rem, rw, k + 1)
        if op == "<=":
            if k < 0:
                return BoolConst(False), 1
            if k >= n:
                return BoolConst(True), 1
            if k == 0:
                nots = [_neg_ast(b) for b in rem]
                return (nots[0] if len(nots) == 1 else AndNode(tuple(nots))), sum(rw)
            node, size = self._at_least(rem, rw, k + 1)
            return _neg_ast(node), size
        if op == "<":
            return self._desugar_count(rem, rw, "<=", k - 1)
        if op == "==":
            if k < 0 or k > n:
                return BoolConst(False), 1
            if k == 0:
                nots = [_neg_ast(b) for b in rem]
                return (nots[0] if len(nots) == 1 else AndNode(tuple(nots))), sum(rw)
            if k == n:
                return (rem[0] if n == 1 else AndNode(tuple(rem))), sum(rw)
            # Both threshold expansions together are checked before either is built.
            self._check_expansion(sum(
                self._at_least_size(rw, t) if 1 < t < n else sum(rw) for t in (k, k + 1)
            ))
            lo, w_lo = self._at_least(rem, rw, k)
            hi, w_hi = self._at_least(rem, rw, k + 1)
            return AndNode((lo, _neg_ast(hi))), w_lo + w_hi
        if k < 0 or k > n:  # "!="
            return BoolConst(True), 1
        node, size = self._desugar_count(rem, rw, "==", k)
        return _neg_ast(node), size

    def _parse_lit(self):
        tok = self.take()
        if tok in _NON_VALUE_TOKENS:
            raise _spec_error(f"Unsupported literal or expression form {tok!r}", self.line_no, self.file)
        is_next, name = self._split_var_tok(tok)
        if name in RESERVED:
            raise _spec_error(f"Reserved word {name!r} cannot be used as a variable in {tok!r}", self.line_no, self.file)
        if not _is_ident(name, self.decls):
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
                self._reject_bare_map(name, original)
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
                if not _is_ident(rhs_name, self.decls):
                    raise _spec_error(
                        f"Unknown value or unsupported comparison in {original!r}: {val_tok!r} is not a boolean `var`",
                        self.line_no,
                        self.file,
                    )
                rdecl = self.decls.get(rhs_name)
                if rdecl is None:
                    self._reject_bare_map(rhs_name, original)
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
                if _is_ident(rhs_name, self.decls) and (rhs_is_next or rhs_name in self.decls):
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
            if val_tok in self.maps:
                raise _spec_error(
                    f"Ambiguous identifier {val_tok!r} in {original!r}: matches both an enum value of {name!r} "
                    f"and declared map {val_tok!r}",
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
            self._reject_bare_map(name, tok)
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
    maps: Mapping | None = None,
    bindings: Mapping | None = None,
) -> tuple[object, set[str]]:
    tokens = _tokenize_expr(expr, line_no, file)
    if maps is None:
        maps = getattr(decls, "maps", None)
    if any(t.endswith("]") for t in tokens):
        tokens = _resolve_map_tokens(tokens, decls, maps or {}, bindings or {}, line_no, file)
    parser = _ExprParser(tokens, decls, allow_next, next_ctx, line_no, file, allow_havoc=allow_havoc, maps=maps,
                         bindings=bindings)
    return parser.parse(), parser.next_vars


def _parse_expr(
    expr: str,
    decls: dict[str, Decl],
    allow_next: bool,
    next_ctx: str,
    line_no: int,
    file: str | None = None,
    allow_havoc: bool = False,
    maps: Mapping | None = None,
):
    return _parse_expr_with_next(expr, decls, allow_next, next_ctx, line_no, file, allow_havoc=allow_havoc,
                                 maps=maps)[0]


# ------------------------------------------------------------------ Declarations
def _decl_name(name: str, line: str, decls: dict[str, Decl], line_no: int, file: str | None,
               maps: Mapping | None = None) -> str:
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
    if maps is not None and name in maps:
        raise _spec_error(f"{name!r} is already declared as a map or set ({line!r})", line_no, file)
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


def domain_expr_count(spec: "Spec") -> int:
    """How many leading `spec.rules` are the `_exactly_one` clauses of the enum / int declarations (the rest are
    the user's `rule` / `assume` lines). Moved from structure_audit.py (Issue #137 P2c)."""
    cnt = 0
    for d in spec.decls:
        if d.kind != "bool":
            n = len(d.values)
            cnt += 1 + (n * (n - 1)) // 2
    return cnt


_MAP_RANGE_RE = re.compile(r"(-?\d+)\.\.(-?\d+)")


def _parse_int_range(text: str, what: str, line: str, line_no: int, file: str | None) -> tuple:
    m = _MAP_RANGE_RE.fullmatch(text)
    if not m or not text.replace("-", "").replace(".", "").replace(" ", "").isascii():
        raise _spec_error(f"Invalid {what} {text!r} in {line!r}", line_no, file)
    ends = (_norm_int(m.group(1)), _norm_int(m.group(2)))
    for shown, v in ends:
        if v is None:
            raise _spec_error(
                f"{what} endpoint {shown} does not fit in a signed 64-bit integer: {line!r}", line_no, file
            )
    lo, hi = ends[0][1], ends[1][1]
    width = hi - lo + 1
    if width < 1:
        raise _spec_error(f"{what} {text!r} is empty (lo > hi): {line!r}", line_no, file)
    if width > MAX_DOMAIN_VALUES:
        raise _spec_error(
            f"{what} {text!r} has {width} values; at most {MAX_DOMAIN_VALUES} are allowed: {line!r}", line_no, file
        )
    return tuple(range(lo, hi + 1))


def _parse_labels(text: str, what: str, line: str, line_no: int, file: str | None) -> tuple:
    vals = [v.strip() for v in text.split("|")]
    if len(vals) > MAX_DOMAIN_VALUES:
        raise _spec_error(
            f"{what} has {len(vals)} values; at most {MAX_DOMAIN_VALUES} are allowed: {line!r}", line_no, file
        )
    for i, v in enumerate(vals):
        if not _ENUM_VALUE_RE.fullmatch(v) or not v.isascii():
            raise _spec_error(f"Invalid {what} {v!r} in {line!r}", line_no, file)
        if v in RESERVED:
            raise _spec_error(f"{v!r} is a reserved word and cannot be a {what}: {line!r}", line_no, file)
        if v in vals[:i]:
            raise _spec_error(f"duplicate {what} {v!r}: {line!r}", line_no, file)
    return tuple(vals)


def _parse_map_decl(line: str, kw: str, decl_index: int, decls: dict, maps: dict, line_no: int,
                    file: str | None) -> tuple[MapInfo, str | None]:
    """Parse `map <name> : <keys> -> <values> [= <default>]` or `set <name> : <keys> [= {..}]`.
    Returns the MapInfo and the default text (None when absent)."""
    body = line[len(kw) + 1:]
    form = (f"`map` needs the form `map <name> : <keys> -> <values> [= <default>]`" if kw == "map"
            else "`set` needs the form `set <name> : <keys> [= {k1, k2}]`")
    if ":" not in body:
        raise _spec_error(f"{form}: {line!r}", line_no, file)
    name_raw, rest = body.split(":", 1)
    name = _decl_name(name_raw, line, decls, line_no, file, maps)
    default = None
    if "=" in rest:
        rest, default = rest.split("=", 1)
        default = default.strip()
        if not default:
            raise _spec_error(f"{form}: {line!r}", line_no, file)
    if kw == "map":
        if "->" not in rest:
            raise _spec_error(f"{form}: {line!r}", line_no, file)
        keys_text, vals_text = (x.strip() for x in rest.split("->", 1))
    else:
        keys_text, vals_text = rest.strip(), "bool"
    if not keys_text or not vals_text:
        raise _spec_error(f"{form}: {line!r}", line_no, file)
    if ".." in keys_text:
        key_kind, keys = "int", _parse_int_range(keys_text, "key range", line, line_no, file)
    else:
        key_kind, keys = "label", _parse_labels(keys_text, "key", line, line_no, file)
    if vals_text == "bool":
        value_kind, values = "bool", ()
    elif ".." in vals_text:
        value_kind, values = "int", _parse_int_range(vals_text, "value range", line, line_no, file)
    else:
        value_kind, values = "enum", _parse_labels(vals_text, "value", line, line_no, file)
    if value_kind != "bool":
        excl = len(keys) * (len(values) * (len(values) - 1) // 2)
        if excl > MAX_MAP_EXCLUSIVITY:
            raise _spec_error(
                f"map {name!r} needs {excl} value-exclusivity clauses per step ({len(keys)} keys x "
                f"{len(values)} values); at most {MAX_MAP_EXCLUSIVITY} are allowed: {line!r}",
                line_no,
                file,
            )
    cells = tuple(f"@{decl_index}.{j}" for j in range(len(keys)))
    return MapInfo(name, decl_index, kw == "set", key_kind, keys, value_kind, values, cells, line_no, file), default


def _map_default_inits(mi: MapInfo, default: str, line: str, line_no: int, file: str | None) -> list:
    """The per-cell initial conditions of `= <default>`, built directly as literals."""
    if mi.is_set:
        if not (default.startswith("{") and default.endswith("}")):
            raise _spec_error(f"`set` default must be a literal `{{k1, k2}}`: {line!r}", line_no, file)
        inner = default[1:-1].strip()
        members: set[int] = set()
        for raw in ([x.strip() for x in inner.split(",")] if inner else []):
            if not raw or not _MAP_KEY_TOKEN_RE.fullmatch(raw):
                raise _spec_error(f"Invalid element {raw!r} in `set` default: {line!r}", line_no, file)
            idx = _resolve_map_key(mi, raw, {}, {}, {}, f"{mi.name} = {default}", line_no, file)
            if idx in members:
                raise _spec_error(f"duplicate element {raw!r} in `set` default: {line!r}", line_no, file)
            members.add(idx)
        return [LitNode(j in members, False, (c, None)) for j, c in enumerate(mi.cells)]
    if mi.value_kind == "bool":
        if default not in ("true", "false"):
            raise _spec_error(f"default of bool map {mi.name!r} must be `true` or `false`: {line!r}", line_no, file)
        return [LitNode(default == "true", False, (c, None)) for c in mi.cells]
    if mi.value_kind == "int":
        if not re.fullmatch(r"-?[0-9]+", default) or _norm_int(default)[1] not in mi.values:
            raise _spec_error(
                f"default {default!r} is not a value of map {mi.name!r} ({mi.values[0]}..{mi.values[-1]}): {line!r}",
                line_no,
                file,
            )
        value = _norm_int(default)[1]
    else:
        if default not in mi.values:
            raise _spec_error(
                f"default {default!r} is not a value of map {mi.name!r} ({' | '.join(mi.values)}): {line!r}",
                line_no,
                file,
            )
        value = default
    return [LitNode(True, False, (c, value)) for c in mi.cells]


_INDEXED_ACTION_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\((.*)\)")


def _ast_cost(node, budget: int) -> int:
    """Upper bound on the clauses `_CNFEmitter.emit_implies` emits for `node` under one guard,
    in either polarity (`<->` is expanded twice by Tseitin). Saturates at `budget + 1`.
    A subtree shared by several parents is counted once per parent, as Tseitin expands it."""
    cap = budget + 1
    # Post-order without recursion: deep `<->` / `->` chains must not hit the recursion limit.
    # Every rule is monotone and at least the cost of each child, so saturating children at
    # `cap` gives the same result as saturating only the root.
    done: dict[int, int] = {}
    stack: list[tuple[object, bool]] = [(node, False)]
    while stack:
        cur, expanded = stack.pop()
        if isinstance(cur, (BoolConst, LitNode, ActionTaken, HavocNode)):
            done[id(cur)] = 1
            continue
        if isinstance(cur, NotNode):
            kids: tuple = (cur.sub,)
        elif isinstance(cur, (AndNode, OrNode)):
            kids = tuple(cur.items)
        elif isinstance(cur, (ImpNode, IffNode)):
            kids = (cur.lhs, cur.rhs)
        else:
            raise TypeError(f"Unexpected AST node: {cur!r}")
        if not expanded:
            stack.append((cur, True))
            stack.extend((k, False) for k in kids if id(k) not in done)
            continue
        costs = [done[id(k)] for k in kids]
        if isinstance(cur, NotNode):
            value = costs[0]
        elif isinstance(cur, (AndNode, OrNode)):
            value = 1 + sum(costs)
        elif isinstance(cur, ImpNode):
            value = 1 + costs[0] + costs[1]
        else:
            value = 2 + 2 * (costs[0] + costs[1])
        done[id(cur)] = min(cap, value)
    return done[id(node)]


def _frame_cost(decl: Decl) -> int:
    return 2 if decl.kind == "bool" else len(decl.values)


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
                return Path(os.path.relpath(p, root_base)).as_posix()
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
    public_names: dict[str, str] = {}
    try:
        return _parse_resolved(resolved_lines, public_names)
    except XrySpecError as e:
        if not public_names or isinstance(e, _InternalNameSpecError):
            raise
        # Messages are written in terms of the variables the parser sees; show map cells and
        # action instances by their public names (`m[alice]`, `lock(alice)`).
        raise type(e)(publicize_text(str(e), public_names)) from None


def _parse_resolved(resolved_lines: list[SourceLine], public_names: dict[str, str]) -> Spec:
    steps = 0
    steps_loc: tuple[int | None, str | None] = (None, None)
    mode = "bmc"
    seen_mode = False
    maps: dict[str, MapInfo] = {}
    decls: dict[str, Decl] = _DeclTable(maps)
    map_defaults: list[tuple[MapInfo, str, str]] = []  # (map, default text, line)
    decl_count = 0  # var / enum / int / map / set declarations, in order (internal cell names)
    actions_raw: list[tuple[int, str | None, str, str, str]] = []
    # action name -> (parameter, map name) for indexed actions `action a(k in m): ...`
    action_params: dict[str, tuple[str, str]] = {}
    rules_raw: list[tuple[int, str | None, str, str]] = []
    safety_raw: list[tuple[int, str | None, str, str]] = []
    raw: dict[str, list[tuple[int, str | None, str]]] = {
        k: []
        for k in ("init", "trans", "eventually", "always_eventually",
                  "fair", "weak_fair", "strong_fair")
    }
    # (name, values) of enum/int variables and non-bool cells, in declaration order; their
    # exactly-one constraints are built after the size estimate has accepted the spec.
    one_hot_decls: list[tuple[str, Sequence]] = []

    for sl in resolved_lines:
        line_no, cur_file = sl.line_no, sl.file
        line = strip_inline_comment(sl.text).strip()
        if not line:
            continue
        internal = _INTERNAL_NAME_RE.search(line)
        if internal is not None:
            raise _InternalNameSpecError(
                _spec_error(
                    f"{internal.group(0)!r} is an internal name and cannot be written in a spec; "
                    "write a map cell as `m[key]`",
                    line_no,
                    cur_file,
                ).args[0]
            )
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
            name = _decl_name(line[4:], line, decls, line_no, cur_file, maps)
            decls[name] = Decl(name, "bool")
            decl_count += 1
        elif line.startswith(("map ", "set ")):
            kw = line[:3]
            mi, default = _parse_map_decl(line, kw, decl_count, decls, maps, line_no, cur_file)
            maps[mi.name] = mi
            decl_count += 1
            for j, cell in enumerate(mi.cells):
                vals = mi.values
                decls[cell] = Decl(cell, mi.value_kind, vals)
                public_names[cell] = mi.public(j)
                if mi.value_kind != "bool":
                    one_hot_decls.append((cell, vals))
            if default is not None:
                map_defaults.append((mi, default, line))
        elif line.startswith("enum "):
            if "=" not in line:
                raise _spec_error(f"`enum` needs the form `enum <name> = v1 | v2 ...`: {line!r}", line_no, cur_file)
            lhs, rhs = line[5:].split("=", 1)
            name = _decl_name(lhs, line, decls, line_no, cur_file, maps)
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
            one_hot_decls.append((name, vals))
            decl_count += 1
        elif line.startswith("int "):
            m = _INT_DECL_RE.fullmatch(line[4:].strip())
            if not m or py_text.to_int(m.group(2)) > py_text.to_int(m.group(3)):
                raise _spec_error(f"`int` needs the form `int <name> lo..hi` with lo <= hi: {line!r}", line_no, cur_file)
            name = _decl_name(m.group(1), line, decls, line_no, cur_file, maps)
            lo, hi = py_text.to_int(m.group(2)), py_text.to_int(m.group(3))
            _check_width(name, hi - lo + 1, line, line_no, cur_file)
            vals = tuple(range(lo, hi + 1))
            decls[name] = Decl(name, "int", vals)
            one_hot_decls.append((name, vals))
            decl_count += 1
        elif line.startswith("action "):
            body = line[7:].strip()
            if ":" not in body:
                raise _spec_error("`action` needs the form `action <name>: <guard> => <effect>`", line_no, cur_file)
            aname_raw, rest = body.split(":", 1)
            aname = aname_raw.strip()
            im = _INDEXED_ACTION_RE.fullmatch(aname)
            if im is not None:
                params = [x.strip() for x in im.group(2).split(",")]
                if len(params) != 1:
                    raise _spec_error(
                        f"Indexed action {im.group(1)!r} must have exactly one parameter `(k in m)`: {line!r}",
                        line_no,
                        cur_file,
                    )
                pm = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s+in\s+([A-Za-z_][A-Za-z0-9_]*)", params[0])
                if pm is None:
                    raise _spec_error(
                        f"Indexed action parameter must have the form `k in m`: {line!r}", line_no, cur_file
                    )
                aname = im.group(1)
                if aname in action_params or any(a[2] == aname for a in actions_raw):
                    raise _spec_error(f"Action {aname!r} is already declared", line_no, cur_file)
                action_params[aname] = (pm.group(1), pm.group(2))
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
        if aname in decls or aname in maps:
            raise _spec_error(f"Action name {aname!r} collides with a declared variable", line_no, cur_file)
        if aname in seen_actions:
            raise _spec_error(f"Action {aname!r} is already declared", line_no, cur_file)
        seen_actions.add(aname)
    if action_params:
        enum_values = {v for d in decls.values() if d.kind == "enum" for v in d.values}
        for line_no, cur_file, aname, _, _ in actions_raw:
            if aname not in action_params:
                continue
            param, mname = action_params[aname]
            mi = maps.get(mname)
            if mi is None:
                raise _spec_error(
                    f"Indexed action {aname!r} ranges over {mname!r}, which is not a declared map or set",
                    line_no,
                    cur_file,
                )
            clash = None
            if param in RESERVED:
                clash = "a reserved word"
            elif param in decls or param in maps:
                clash = "a declared variable or map"
            elif param in seen_actions:
                clash = "an action name"
            elif mi.key_kind == "label" and param in mi.keys:
                clash = f"a key of map {mname!r}"
            elif param in enum_values:
                clash = "an enum value"
            if clash is not None:
                raise _spec_error(
                    f"Parameter {param!r} of action {aname!r} is {clash}; choose another name", line_no, cur_file
                )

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

    # Size estimate for specs with maps (design §6), counted while the spec is expanded so that
    # an oversized spec stops before its constraints and action instances are all built.
    budget = _ClauseBudget(MAX_CLAUSES_PER_TRANSITION) if maps else None
    if budget is not None:
        n_instances = sum(len(maps[action_params[a][1]].keys) if a in action_params else 1
                          for _, _, a, _, _ in actions_raw)
        budget.add("S", _exclusivity_cost(one_hot_decls))
        budget.add("A", _action_exclusivity_cost(n_instances))
    one_hot = [c for name, vals in one_hot_decls for c in _exactly_one(name, vals)]
    inits = [_parse_expr(e, decls, False, "init", ln, fn) for ln, fn, e in raw["init"]]
    init_origins: list = [None] * len(inits)
    for mi, default, dline in map_defaults:
        cell_inits = _map_default_inits(mi, default, dline, mi.line_no, mi.file)
        inits.extend(cell_inits)
        init_origins.extend(("default", mi.name, mi.line_no, mi.file) for _ in cell_inits)
    rules = one_hot + [_parse_expr(e, decls, False, kw, ln, fn) for ln, fn, kw, e in rules_raw]
    user_rules = rules[len(one_hot):]
    transitions = [_parse_expr(e, decls, True, "trans", ln, fn) for ln, fn, e in raw["trans"]]
    if budget is not None:
        for ast in [*transitions, *user_rules]:
            budget.add_ast(ast)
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

    # Actions: an indexed action `a(k in m)` becomes one instance per key of `m`, named
    # `@a<action index>.<key index>` (public name `a(<key>)`); its guard and effect are parsed
    # with `k` bound to that key, so `m[k]` is a constant cell in each instance.
    instances: list[tuple[str, int, str | None, str, str, Mapping]] = []
    action_origins: dict[str, tuple] = {}
    for a_index, (ln, fn, aname, guard_str, effect_str) in enumerate(actions_raw):
        if aname not in action_params:
            instances.append((aname, ln, fn, guard_str, effect_str, {}))
            continue
        param, mname = action_params[aname]
        mi = maps[mname]
        for j, key in enumerate(mi.keys):
            iname = f"@a{a_index}.{j}"
            public_names[iname] = f"{aname}({key})"
            action_origins[iname] = (aname, key, ln, fn, param)
            instances.append((iname, ln, fn, guard_str, effect_str, {param: (mi, j)}))
    if len(instances) - (len(actions_raw) - len(action_params)) > MAX_ACTION_INSTANCES:
        raise _spec_error(
            f"indexed actions expand to more than {MAX_ACTION_INSTANCES} instances in total"
        )

    all_decl_names = list(decls.keys())
    all_frame = sum(_frame_cost(d) for d in decls.values()) if budget is not None else 0
    parsed_actions: list[tuple[str, int, str | None, object, object, set]] = []
    for iname, ln, fn, guard_str, effect_str, bindings in instances:
        shown = public_names.get(iname, iname)
        guard_ast = _parse_expr_with_next(
            guard_str, decls, False, f"action {shown} guard", ln, fn, maps=maps, bindings=bindings
        )[0]
        eff_ast, modified = _parse_expr_with_next(
            effect_str, decls, True, f"action {shown} effect", ln, fn, allow_havoc=True, maps=maps, bindings=bindings
        )
        parsed_actions.append((iname, ln, fn, guard_ast, eff_ast, modified))
        if budget is not None:
            budget.add("F", all_frame - sum(_frame_cost(decls[v]) for v in modified))
            budget.add_ast(guard_ast)
            budget.add_ast(eff_ast)

    actions_dict: dict[str, Action] = {}
    actions_list: list[Action] = []
    for iname, ln, fn, guard_ast, eff_ast, modified in parsed_actions:
        frame_vars = tuple(v for v in all_decl_names if v not in modified)
        if frame_vars:
            frame_ast = _make_unchanged(list(frame_vars), decls)
            eff_ast = AndNode((eff_ast, frame_ast))
        act = Action(iname, guard_ast, eff_ast, frame_vars, ln, fn)
        actions_dict[iname] = act
        actions_list.append(act)

    justices: list = []
    compassions: list[tuple] = []

    def reject_indexed_fairness(kw: str, arg: str, ln: int, fn: str | None) -> None:
        head = arg.split("(", 1)[0].strip()
        if head in _QUANT_KWS:
            # `fair exists(j in m: ...)` is a quantifier (the expression parser's contextual rule),
            # even next to an indexed action named `exists`.
            try:
                toks = _tokenize_expr(arg, ln, fn)
            except XrySpecError:
                toks = []
            if toks and _quant_span_end(toks, 0) is not None:
                return
        if head in action_params:
            raise _spec_error(
                f"`{kw}` on indexed action {head!r} is not supported yet; state a fairness condition "
                f"over map cells instead (for example `{kw} m[k]`)",
                ln,
                fn,
            )

    for ln, fn, arg in raw["fair"]:
        reject_indexed_fairness("fair", arg, ln, fn)
        if _NAME_RE.fullmatch(arg) and arg in actions_dict:
            justices.append(ActionTaken(True, arg))
            continue
        justices.append(_parse_expr(arg, decls, True, "fair", ln, fn))

    for ln, fn, arg in raw["weak_fair"]:
        reject_indexed_fairness("weak_fair", arg, ln, fn)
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
        reject_indexed_fairness("strong_fair", arg, ln, fn)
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
        maps=tuple(maps.values()),
        public_names=dict(public_names),
        action_origins=action_origins,
        init_origins=init_origins,
    )


class _EstimateExceeded(Exception):
    pass


class _ClauseBudget:
    """Clauses per transition of a spec with maps (design §6): S value exclusivity of enum/int
    variables and cells, A action exclusivity, B `trans` and `rule` bodies, then per action
    instance F its automatic frame and B its guard and effect (`_ast_cost`, an upper bound),
    added in that order. The first addition that takes the total over `limit` raises the
    SPEC ERROR, showing the parts counted so far."""

    def __init__(self, limit: int, *, raise_spec_error: bool = True) -> None:
        self.limit = limit
        self.raise_spec_error = raise_spec_error
        self.c = {"S": 0, "F": 0, "A": 0, "B": 0}

    def total(self) -> int:
        return self.c["S"] + self.c["F"] + self.c["A"] + self.c["B"]

    def add(self, part: str, n: int) -> None:
        self.c[part] += n
        if self.total() > self.limit:
            if not self.raise_spec_error:
                raise _EstimateExceeded()
            c = self.c
            raise _spec_error(
                f"the spec needs more than {self.limit} CNF clauses per transition, the limit for specs with maps "
                f"(counted before stopping: S={c['S']} value exclusivity, F={c['F']} frames, "
                f"A={c['A']} action exclusivity, B={c['B']} guards/effects/trans/rules)"
            )

    def add_ast(self, ast) -> None:
        self.add("B", _ast_cost(ast, self.limit - self.total()))


def _exclusivity_cost(one_hot_decls) -> int:
    return sum(len(v) * (len(v) - 1) // 2 + 1 for _, v in one_hot_decls)


def _action_exclusivity_cost(n_actions: int) -> int:
    return n_actions * (n_actions - 1) // 2 + 1 if n_actions else 0


def _transition_estimate(decls: Mapping, parsed_actions: list, transitions: list, user_rules: list,
                         limit: int) -> tuple[dict, bool]:
    """The `_ClauseBudget` count of an already parsed spec (for tests); returns
    ({"S", "F", "A", "B"}, exceeded)."""
    budget = _ClauseBudget(limit, raise_spec_error=False)
    all_frame = sum(_frame_cost(d) for d in decls.values())
    try:
        budget.add("S", _exclusivity_cost((d.name, d.values) for d in decls.values() if d.kind != "bool"))
        budget.add("A", _action_exclusivity_cost(len(parsed_actions)))
        for ast in [*transitions, *user_rules]:
            budget.add_ast(ast)
        for _, _, _, guard_ast, eff_ast, modified in parsed_actions:
            budget.add("F", all_frame - sum(_frame_cost(decls[v]) for v in modified))
            budget.add_ast(guard_ast)
            budget.add_ast(eff_ast)
    except _EstimateExceeded:
        return budget.c, True
    return budget.c, False


DOMAIN_MAPS_UNSUPPORTED = (
    "the domain translator produced a `map` / `set` declaration, which `--domain` does not support yet "
    "(Issue #119)"
)


def declares_maps(xry_text: str) -> bool:
    """Whether `.xry` text (without `include`s) has a `map` or `set` line: the same test the
    parser uses to dispatch the line."""
    return any(strip_inline_comment(raw.rstrip("\r")).strip().startswith(("map ", "set "))
               for raw in xry_text.split("\n"))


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
