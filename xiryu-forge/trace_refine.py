"""Serial trace refinement (`xiryu-forge/delegate.py trace refine`): raw-JSON implementation traces vs. a `.xry` spec.

Phase 1 of issue #29.  A deterministic, fail-closed observation projection (`obs.toml`) maps each
raw JSON snapshot of an implementation to the finite abstract state of a `.xry` spec, optionally
through declarative ghost (history) variables.  Abstract variables that the implementation cannot
observe are listed as `hidden` and tracked as a belief set (all abstract states consistent with the
observations so far).  Each concrete step must be explained by an abstract action (guard, effect with
automatic frame, `trans`) or by an abstract stutter (unchanged abstract state), mirroring the
`Step` obligation of `xiryu refine`; an optional `rank` mirrors `RankNonNeg` / `StutterDecreases`.

The verdict is dynamic conformance of finitely many observed traces (`CONFORMS`), never a proof.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import decimal
from decimal import Decimal
import itertools
import json
from pathlib import Path
import re
import sys
import tomllib
from typing import Any

import annotation_reader
import bmc_compiler as bc
import domain_tv
import runner
import rust_bridge
import trace_check

SCHEMA_VERSION = "xiryu-trace-refine/v1"
OBS_SCHEMA = "xiryu-obs/v1"

MAX_HIDDEN_ASSIGNMENTS = 4096
MAX_PAIR_CHECKS = 500_000  # per trace: (belief state, candidate successor) pairs examined
MAX_REPORTED_UNMAPPED = 10
MAX_REPORTED_BELIEF = 8
MAX_EXPR_DEPTH = 64
MAX_AGGREGATE_STEPS = 1_000_000  # per snapshot: element visits by count/any/all/contains (nested aggregates multiply)
MAX_DECIMAL_EXPONENT = 1000  # |adjusted exponent| of JSON numbers with a fraction/exponent
MAX_REACH_WORK = 300_000  # candidate evaluations for the reachable-transition denominator

STUTTER = "<stutter>"
TRANS = "<trans>"
REJECTED = "<rejected>"  # a step with outcome "rejected": guard false, abstract state unchanged

OUTCOMES = ("applied", "rejected", "error")

REASON_ASSUME_VIOLATED = "ASSUME_VIOLATED"
REASON_INIT_VIOLATED = "INIT_VIOLATED"
REASON_GUARD_FALSE = "GUARD_FALSE"
REASON_EFFECT_MISMATCH = "EFFECT_MISMATCH"
REASON_NO_MATCHING_TRANSITION = "NO_MATCHING_TRANSITION"
REASON_STUTTER_NOT_DECREASING = "STUTTER_NOT_DECREASING"
REASON_RANK_NEGATIVE = "RANK_NEGATIVE"
REASON_MAP_NOT_TOTAL = "MAP_NOT_TOTAL"
REASON_UNMAPPED_FIELD = "UNMAPPED_FIELD"
REASON_OUTCOME_ERROR = "OUTCOME_ERROR"
REASON_REJECTION_GUARD_TRUE = "REJECTION_GUARD_TRUE"
REASON_REJECTED_STATE_CHANGED = "REJECTED_STATE_CHANGED"
REASON_FORBID_REACHED = "FORBID_REACHED"
REASON_REJECTED_RANK_INCREASED = "REJECTED_RANK_INCREASED"

_DEC_CTX = decimal.Context(
    prec=200,
    traps=[decimal.Inexact, decimal.Rounded, decimal.Overflow, decimal.InvalidOperation, decimal.DivisionByZero],
)


# ------------------------------------------------------------------ Errors
class ObsError(runner.XiryuError):
    """Static `obs.toml` error (exit 2)."""


class HiddenAssignmentLimit(ObsError):
    """The hidden variables exceed the observation adapter's enumeration limit."""


class _Undefined(Exception):
    def __init__(self, path_text: str):
        super().__init__(path_text)
        self.path_text = path_text


class _EvalTypeError(Exception):
    pass


class _NotTotal(Exception):
    pass


class _WorkBudgetExceeded(Exception):
    pass


# ------------------------------------------------------------------ Expression language
_TOKEN_RE = re.compile(
    r"""
    (?P<ws>\s+)
   |(?P<num>\d+(?:\.\d+)?)
   |(?P<str>"(?:[^"\\\x00-\x1f]|\\.)*")
   |(?P<root>\$prev\b|\$|@)
   |(?P<ident>[A-Za-z_][A-Za-z0-9_]*)
   |(?P<op>->|==|!=|<=|>=|[<>+\-*(),.;{}\[\]])
    """,
    re.X,
)
_TOKEN_RE_EQ = re.compile(
    r"""
    (?P<ws>\s+)
   |(?P<num>\d+(?:\.\d+)?)
   |(?P<str>"(?:[^"\\\x00-\x1f]|\\.)*")
   |(?P<root>\$prev\b|\$|@)
   |(?P<ident>[A-Za-z_][A-Za-z0-9_]*)
   |(?P<op>->|==|!=|<=|>=|[=<>+\-*(),.;{}\[\]])
    """,
    re.X,
)
_OBJECT_CALL_RE = re.compile(r"^\s*object\s*\(")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_KEYWORDS = frozenset({"and", "or", "not", "true", "false", "null", "case", "else", "ghost"})
_FUNCS = {
    "exists": (1, 1),
    "is_null": (1, 1),
    "coalesce": (2, None),
    "len": (1, 1),
    "count": (2, 2),
    "any": (2, 2),
    "all": (2, 2),
    "contains": (2, 2),
    "clamp": (3, 3),
}
_ELEM_FUNCS = frozenset({"count", "any", "all"})
_CMP_OPS = frozenset({"==", "!=", "<", "<=", ">", ">="})


class _Wild:
    """Index/key wildcard `[*]` (only in `ignore` patterns); distinct from a JSON key named "*"."""

    def __repr__(self) -> str:
        return "[*]"


WILD = _Wild()


@dataclass(frozen=True)
class _Tok:
    kind: str
    text: str
    pos: int


def _tokenize(src: str, where: str, *, allow_eq: bool = False) -> list[_Tok]:
    toks: list[_Tok] = []
    pos = 0
    pat = _TOKEN_RE_EQ if allow_eq else _TOKEN_RE
    while pos < len(src):
        m = pat.match(src, pos)
        if m is None:
            raise ObsError(f"{where}: unexpected character {src[pos]!r} at offset {pos}")
        kind = m.lastgroup
        assert kind is not None
        if kind != "ws":
            toks.append(_Tok(kind, m.group(), pos))
        pos = m.end()
    return toks


def _path_text(root: str, segs: tuple[Any, ...]) -> str:
    out = [root]
    for s in segs:
        if s is WILD:
            out.append("[*]")
        elif isinstance(s, int):
            out.append(f"[{s}]")
        elif _IDENT_RE.fullmatch(s):
            out.append(f".{s}")
        else:
            out.append(f"[{json.dumps(s, ensure_ascii=False)}]")
    return "".join(out)


class _Parser:
    def __init__(
        self,
        src: str,
        where: str,
        *,
        ghosts: frozenset[str],
        allow_ghost: bool,
        allow_prev: bool,
        allow_wild: bool = False,
        allow_eq: bool = False,
    ):
        self.where = where
        self.toks = _tokenize(src, where, allow_eq=allow_eq)
        self.pos = 0
        self.ghosts = ghosts
        self.allow_ghost = allow_ghost
        self.allow_prev = allow_prev
        self.allow_wild = allow_wild
        self.elem_depth = 0

    def err(self, msg: str) -> ObsError:
        if self.pos < len(self.toks):
            return ObsError(f"{self.where}: {msg} (at {self.toks[self.pos].text!r}, offset {self.toks[self.pos].pos})")
        return ObsError(f"{self.where}: {msg} (at end of expression)")

    def peek(self, k: int = 0) -> _Tok | None:
        i = self.pos + k
        return self.toks[i] if i < len(self.toks) else None

    def at(self, text: str) -> bool:
        t = self.peek()
        return t is not None and t.text == text and t.kind in ("op", "ident")

    def expect(self, text: str) -> _Tok:
        if not self.at(text):
            raise self.err(f"expected {text!r}")
        t = self.toks[self.pos]
        self.pos += 1
        return t

    def str_lit(self, t: _Tok) -> str:
        try:
            return json.loads(t.text)
        except ValueError as e:
            raise ObsError(f"{self.where}: invalid string literal {t.text} at offset {t.pos} ({e})") from None

    def parse_full(self) -> tuple:
        if not self.toks:
            raise ObsError(f"{self.where}: empty expression")
        try:
            node = self.parse_expr()
        except RecursionError:
            raise ObsError(f"{self.where}: expression nested too deeply") from None
        if self.pos != len(self.toks):
            raise self.err("unexpected trailing token")
        if _depth(node) > MAX_EXPR_DEPTH:
            raise ObsError(f"{self.where}: expression nested deeper than {MAX_EXPR_DEPTH}")
        return node

    def parse_object(self) -> tuple:
        """Parse whole-map `object($path, value_expr[, default = default_expr])` (Issue #119 Phase 3)."""
        if not self.toks:
            raise ObsError(f"{self.where}: empty expression")
        try:
            self.expect("object")
            self.expect("(")
            if self.at(")"):
                raise self.err("object() requires at least 2 arguments: ($path, value_expr[, default = expr])")
            path_node = self.parse_expr()
            if path_node[0] != "path" or path_node[1] != "$":
                raise ObsError(f"{self.where}: first argument of object() must be a `$...` JSON path")
            if not self.at(","):
                raise self.err("object() requires a value expression as its second argument")
            self.pos += 1
            self.elem_depth += 1
            try:
                val_node = self.parse_expr()
            finally:
                self.elem_depth -= 1
            default_node: tuple | None = None
            if self.at(","):
                self.pos += 1
                t = self.peek()
                if t is None or t.kind != "ident" or t.text != "default":
                    raise self.err("expected `default = <expr>` as the optional third argument of object()")
                self.pos += 1
                self.expect("=")
                t_val = self.peek()
                t_next = self.peek(1)
                if (
                    t_val is not None
                    and t_val.kind == "ident"
                    and t_val.text not in _KEYWORDS
                    and t_next is not None
                    and t_next.text == ")"
                ):
                    self.pos += 1
                    default_node = ("sym", t_val.text)
                else:
                    default_node = self.parse_expr()
            self.expect(")")
        except RecursionError:
            raise ObsError(f"{self.where}: expression nested too deeply") from None
        if self.pos != len(self.toks):
            raise self.err("unexpected trailing token")
        for sub in (path_node, val_node, *([default_node] if default_node is not None else [])):
            if _depth(sub) > MAX_EXPR_DEPTH:
                raise ObsError(f"{self.where}: expression nested deeper than {MAX_EXPR_DEPTH}")
        return ("object", path_node, val_node, default_node)

    def parse_expr(self) -> tuple:
        return self.parse_or()

    def parse_or(self) -> tuple:
        items = [self.parse_and()]
        while self.at("or"):
            self.pos += 1
            items.append(self.parse_and())
        return items[0] if len(items) == 1 else ("or", tuple(items))

    def parse_and(self) -> tuple:
        items = [self.parse_not()]
        while self.at("and"):
            self.pos += 1
            items.append(self.parse_not())
        return items[0] if len(items) == 1 else ("and", tuple(items))

    def parse_not(self) -> tuple:
        if self.at("not"):
            self.pos += 1
            return ("not", self.parse_not())
        return self.parse_cmp()

    def parse_cmp(self) -> tuple:
        lhs = self.parse_add()
        t = self.peek()
        if t is not None and t.kind == "op" and t.text in _CMP_OPS:
            self.pos += 1
            rhs = self.parse_add()
            t2 = self.peek()
            if t2 is not None and t2.kind == "op" and t2.text in _CMP_OPS:
                raise self.err("chained comparison is not allowed; use `and`")
            return ("cmp", t.text, lhs, rhs)
        return lhs

    def parse_add(self) -> tuple:
        node = self.parse_mul()
        while self.at("+") or self.at("-"):
            op = self.toks[self.pos].text
            self.pos += 1
            node = ("arith", op, node, self.parse_mul())
        return node

    def parse_mul(self) -> tuple:
        node = self.parse_unary()
        while self.at("*"):
            self.pos += 1
            node = ("arith", "*", node, self.parse_unary())
        return node

    def parse_unary(self) -> tuple:
        if self.at("-"):
            self.pos += 1
            return ("neg", self.parse_unary())
        return self.parse_primary()

    def parse_path(self) -> tuple:
        root_tok = self.toks[self.pos]
        root = root_tok.text
        if root == "@" and self.elem_depth == 0:
            raise self.err("`@` is only allowed inside the predicate of count/any/all or the value expression of object()")
        if root == "$prev" and not self.allow_prev:
            raise self.err("`$prev` is only allowed in ghost `next` expressions")
        self.pos += 1
        segs: list[Any] = []
        while True:
            if self.at("."):
                self.pos += 1
                t = self.peek()
                if t is None or t.kind != "ident":
                    raise self.err("expected a field name after `.`")
                segs.append(t.text)
                self.pos += 1
            elif self.at("["):
                self.pos += 1
                t = self.peek()
                if t is None:
                    raise self.err("unterminated `[`")
                if t.kind == "num" and "." not in t.text:
                    segs.append(int(t.text))
                elif t.kind == "str":
                    segs.append(self.str_lit(t))
                elif t.kind == "op" and t.text == "*" and self.allow_wild:
                    segs.append(WILD)
                else:
                    raise self.err("expected a non-negative integer index or a string key in `[...]`")
                self.pos += 1
                self.expect("]")
            else:
                break
        return ("path", root, tuple(segs), _path_text(root, tuple(segs)))

    def parse_case(self) -> tuple:
        self.expect("case")
        self.expect("{")
        branches: list[tuple[tuple | None, tuple]] = []
        saw_else = False
        while True:
            if self.at("}"):
                break
            if saw_else:
                raise self.err("`else` must be the last case branch")
            if self.at("else"):
                self.pos += 1
                cond = None
                saw_else = True
            else:
                cond = self.parse_expr()
            self.expect("->")
            t = self.peek()
            t1 = self.peek(1)
            if (
                t is not None
                and t.kind == "ident"
                and t.text not in _KEYWORDS
                and not (t1 is not None and t1.text == "(")
            ):
                self.pos += 1
                value: tuple = ("sym", t.text)
            else:
                value = self.parse_expr()
            branches.append((cond, value))
            if self.at(";"):
                self.pos += 1
                continue
            if not self.at("}"):
                raise self.err("expected `;` or `}` after a case branch")
        self.expect("}")
        if not branches:
            raise self.err("`case` needs at least one branch")
        return ("case", tuple(branches))

    def parse_primary(self) -> tuple:
        t = self.peek()
        if t is None:
            raise self.err("unexpected end of expression")
        if t.kind == "num":
            self.pos += 1
            if "." in t.text:
                return ("lit", Decimal(t.text))
            try:
                return ("lit", int(t.text))
            except ValueError:
                raise self.err(f"integer literal too large ({len(t.text)} digits)") from None
        if t.kind == "str":
            self.pos += 1
            return ("lit", self.str_lit(t))
        if t.kind == "root":
            return self.parse_path()
        if t.kind == "op" and t.text == "(":
            self.pos += 1
            node = self.parse_expr()
            self.expect(")")
            return node
        if t.kind == "ident":
            if t.text == "true":
                self.pos += 1
                return ("lit", True)
            if t.text == "false":
                self.pos += 1
                return ("lit", False)
            if t.text == "null":
                self.pos += 1
                return ("lit", None)
            if t.text == "case":
                return self.parse_case()
            if t.text == "ghost":
                if not self.allow_ghost:
                    raise self.err("ghost variables are not allowed here")
                self.pos += 1
                self.expect(".")
                nt = self.peek()
                if nt is None or nt.kind != "ident":
                    raise self.err("expected a ghost name after `ghost.`")
                if nt.text not in self.ghosts:
                    raise self.err(f"unknown ghost variable {nt.text!r}")
                self.pos += 1
                return ("ghost", nt.text)
            if t.text == "object":
                raise self.err("`object(...)` is only allowed as the top-level `[map]` expression for a 1-arg map/set")
            if t.text in _FUNCS:
                return self.parse_call()
            raise self.err(
                f"unknown identifier {t.text!r} (JSON paths start with `$`; string literals use double quotes)"
            )
        raise self.err("unexpected token")

    def parse_call(self) -> tuple:
        name = self.toks[self.pos].text
        self.pos += 1
        self.expect("(")
        args: list[tuple] = []
        if not self.at(")"):
            while True:
                if name in _ELEM_FUNCS and len(args) == 1:
                    self.elem_depth += 1
                    try:
                        args.append(self.parse_expr())
                    finally:
                        self.elem_depth -= 1
                else:
                    args.append(self.parse_expr())
                if self.at(","):
                    self.pos += 1
                    continue
                break
        self.expect(")")
        lo, hi = _FUNCS[name]
        if len(args) < lo or (hi is not None and len(args) > hi):
            want = f"{lo}" if lo == hi else (f"at least {lo}" if hi is None else f"{lo}..{hi}")
            raise ObsError(f"{self.where}: {name}() takes {want} argument(s), got {len(args)}")
        if name == "exists" and args[0][0] != "path":
            raise ObsError(f"{self.where}: exists() takes a JSON path (`$...` or `@...`)")
        return ("call", name, tuple(args))


def _children(cur: tuple) -> list[tuple]:
    op = cur[0]
    if op in ("and", "or"):
        return list(cur[1])
    if op in ("not", "neg"):
        return [cur[1]]
    if op in ("cmp", "arith"):
        return [cur[2], cur[3]]
    if op == "call":
        return list(cur[2])
    if op == "case":
        out = []
        for cond, val in cur[1]:
            if cond is not None:
                out.append(cond)
            out.append(val)
        return out
    return []


def _depth(node: tuple) -> int:
    best = 0
    stack = [(node, 1)]
    while stack:
        cur, d = stack.pop()
        best = max(best, d)
        stack.extend((ch, d + 1) for ch in _children(cur))
    return best


def _walk_nodes(node: tuple):
    stack = [node]
    while stack:
        cur = stack.pop()
        yield cur
        op = cur[0]
        if op in ("and", "or"):
            stack.extend(cur[1])
        elif op in ("not", "neg"):
            stack.append(cur[1])
        elif op in ("cmp", "arith"):
            stack.append(cur[2])
            stack.append(cur[3])
        elif op == "call":
            stack.extend(cur[2])
        elif op == "case":
            for cond, val in cur[1]:
                if cond is not None:
                    stack.append(cond)
                stack.append(val)


# ------------------------------------------------------------------ Evaluation
def _is_num(v: Any) -> bool:
    return isinstance(v, (int, Decimal)) and not isinstance(v, bool)


def _kind(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if _is_num(v):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    if isinstance(v, dict):
        return "object"
    return type(v).__name__


def _scalar_eq(a: Any, b: Any) -> bool:
    if a is None or b is None:
        if isinstance(a, (list, dict)) or isinstance(b, (list, dict)):
            raise _EvalTypeError(f"cannot compare {_kind(a)} with {_kind(b)}")
        return a is None and b is None
    ka, kb = _kind(a), _kind(b)
    if ka in ("array", "object") or kb in ("array", "object"):
        raise _EvalTypeError(f"cannot compare {ka} with {kb} (only scalars are comparable)")
    if ka != kb:
        raise _EvalTypeError(f"cannot compare {ka} with {kb}")
    return a == b


def _arith(op: str, a: Any, b: Any) -> Any:
    if not (_is_num(a) and _is_num(b)):
        raise _EvalTypeError(f"arithmetic `{op}` needs numbers, got {_kind(a)} and {_kind(b)}")
    if isinstance(a, int) and isinstance(b, int):
        return a + b if op == "+" else (a - b if op == "-" else a * b)
    try:
        da, db = Decimal(a), Decimal(b)
        if op == "+":
            return _DEC_CTX.add(da, db)
        if op == "-":
            return _DEC_CTX.subtract(da, db)
        return _DEC_CTX.multiply(da, db)
    except decimal.DecimalException as e:
        raise _EvalTypeError(f"inexact or overflowing decimal arithmetic `{op}` ({type(e).__name__})") from e


def _require_bool(v: Any, what: str) -> bool:
    if not isinstance(v, bool):
        raise _EvalTypeError(f"{what} must be a boolean, got {_kind(v)}")
    return v


class _Env:
    __slots__ = ("cur", "prev", "ghost", "elems", "work")

    def __init__(self, cur: Any, prev: Any, ghost: dict[str, Any], work: list[int] | None = None):
        self.cur = cur
        self.prev = prev
        self.ghost = ghost
        self.elems: list[Any] = []
        # Remaining aggregate element visits, shared by every expression of one snapshot.
        self.work = work if work is not None else [MAX_AGGREGATE_STEPS]

    def spend(self, n: int) -> None:
        self.work[0] -= n
        if self.work[0] < 0:
            raise _WorkBudgetExceeded(
                f"projection exceeded {MAX_AGGREGATE_STEPS} aggregate element visits for one snapshot (no verdict)"
            )


def _resolve_path(node: tuple, env: _Env) -> Any:
    _, root, segs, text = node
    if root == "$":
        val = env.cur
    elif root == "$prev":
        val = env.prev
    else:
        val = env.elems[-1]
    for s in segs:
        if isinstance(s, int):
            if not isinstance(val, list) or s >= len(val):
                raise _Undefined(text)
            val = val[s]
        else:
            if not isinstance(val, dict) or s not in val:
                raise _Undefined(text)
            val = val[s]
    return val


def _eval(node: tuple, env: _Env) -> Any:
    op = node[0]
    if op == "lit":
        return node[1]
    if op == "path":
        return _resolve_path(node, env)
    if op == "ghost":
        return env.ghost[node[1]]
    if op == "sym":
        return node[1]
    if op == "not":
        return not _require_bool(_eval(node[1], env), "operand of `not`")
    if op == "and":
        for ch in node[1]:
            if not _require_bool(_eval(ch, env), "operand of `and`"):
                return False
        return True
    if op == "or":
        for ch in node[1]:
            if _require_bool(_eval(ch, env), "operand of `or`"):
                return True
        return False
    if op == "cmp":
        cop = node[1]
        a = _eval(node[2], env)
        b = _eval(node[3], env)
        if cop == "==":
            return _scalar_eq(a, b)
        if cop == "!=":
            return not _scalar_eq(a, b)
        if not (_is_num(a) and _is_num(b)):
            raise _EvalTypeError(f"ordering `{cop}` needs numbers, got {_kind(a)} and {_kind(b)}")
        if cop == "<":
            return a < b
        if cop == "<=":
            return a <= b
        if cop == ">":
            return a > b
        return a >= b
    if op == "arith":
        return _arith(node[1], _eval(node[2], env), _eval(node[3], env))
    if op == "neg":
        v = _eval(node[1], env)
        if not _is_num(v):
            raise _EvalTypeError(f"unary `-` needs a number, got {_kind(v)}")
        if isinstance(v, int):
            return -v
        try:
            return _DEC_CTX.minus(v)
        except decimal.DecimalException as e:
            raise _EvalTypeError(f"inexact or overflowing decimal negation ({type(e).__name__})") from e
    if op == "case":
        return _eval_case(node, env)
    if op == "call":
        return _eval_call(node, env)
    raise AssertionError(f"unexpected node {op}")


def _eval_case(node: tuple, env: _Env) -> Any:
    hits: list[int] = []
    else_val: tuple | None = None
    for i, (cond, val) in enumerate(node[1]):
        if cond is None:
            else_val = val
            continue
        if _require_bool(_eval(cond, env), f"case branch {i + 1} condition"):
            hits.append(i)
    if len(hits) > 1:
        raise _NotTotal(f"case branches {', '.join(str(h + 1) for h in hits)} hold simultaneously (not exclusive)")
    if hits:
        return _eval(node[1][hits[0]][1], env)
    if else_val is not None:
        return _eval(else_val, env)
    raise _NotTotal("no case branch holds and there is no `else` branch (not exhaustive)")


def _eval_call(node: tuple, env: _Env) -> Any:
    name, args = node[1], node[2]
    if name == "exists":
        try:
            _resolve_path(args[0], env)
        except _Undefined:
            return False
        return True
    if name == "coalesce":
        for a in args:
            if a[0] == "path":
                try:
                    v = _resolve_path(a, env)
                except _Undefined:
                    continue
            else:
                v = _eval(a, env)
            if v is not None:
                return v
        return None
    if name == "is_null":
        return _eval(args[0], env) is None
    if name == "len":
        v = _eval(args[0], env)
        if not isinstance(v, (list, dict, str)):
            raise _EvalTypeError(f"len() needs an array, object or string, got {_kind(v)}")
        return len(v)
    if name == "contains":
        arr = _eval(args[0], env)
        if not isinstance(arr, list):
            raise _EvalTypeError(f"contains() needs an array, got {_kind(arr)}")
        needle = _eval(args[1], env)
        env.spend(len(arr))
        return any(_scalar_eq(x, needle) for x in arr)
    if name == "clamp":
        v, lo, hi = (_eval(a, env) for a in args)
        if not (_is_num(v) and _is_num(lo) and _is_num(hi)):
            raise _EvalTypeError("clamp() needs numbers")
        if lo > hi:
            raise _EvalTypeError(f"clamp() lower bound {lo} exceeds upper bound {hi}")
        return lo if v < lo else (hi if v > hi else v)
    # count / any / all
    arr = _eval(args[0], env)
    if not isinstance(arr, list):
        raise _EvalTypeError(f"{name}() needs an array, got {_kind(arr)}")
    n_true = 0
    for item in arr:
        env.spend(1)
        env.elems.append(item)
        try:
            r = _require_bool(_eval(args[1], env), f"{name}() predicate")
        finally:
            env.elems.pop()
        if r:
            n_true += 1
            if name == "any":
                return True
        elif name == "all":
            return False
    if name == "any":
        return False
    if name == "all":
        return True
    return n_true


# ------------------------------------------------------------------ obs.toml
@dataclass(frozen=True)
class _Target:
    """Finite type of a projected abstract variable or ghost."""

    kind: str  # bool | int | enum
    values: Any = ()  # enum: tuple of names; int: tuple or range of all values (contiguous)
    # `.dsl` specs: ((accepted name, emitted `.xry` value), ...) for an enum; the first names of
    # each value are the domain labels shown to the user.
    alias: tuple[tuple[str, str], ...] | None = None

    def lookup(self, name: Any) -> str | None:
        """The (emitted) enum value a name denotes, or None."""
        if self.alias is None:
            return name if name in self.values else None
        for k, v in self.alias:
            if k == name:
                return v
        return None

    def describe(self) -> str:
        if self.kind == "bool":
            return "bool"
        if self.kind == "enum":
            if self.alias is not None:
                shown = {}
                for k, v in self.alias:
                    shown.setdefault(v, k)
                return "enum {" + ", ".join(shown[v] for v in self.values) + "}"
            return "enum {" + ", ".join(self.values) + "}"
        return f"int {self.values[0]}..{self.values[-1]}"


@dataclass(frozen=True)
class _Ghost:
    name: str
    target: _Target
    init: tuple
    next: tuple


@dataclass(frozen=True)
class _WholeMapSpec:
    """A 1-arg map/set (or 1-arg record-map / pool field) eligible for `object(...)` projection."""

    name: str
    key_to_var: tuple[tuple[str, str], ...]  # ordered (canonical JSON key string, internal var name)
    target: _Target
    cell_labels: dict[str, str]  # internal var name -> public display name


@dataclass(frozen=True)
class _ObjectMap:
    """Compiled whole-map `object($path, value_expr[, default = expr])` projection (Issue #119 Phase 3)."""

    name: str
    base_path: tuple  # ("path", "$", segs, text)
    val_expr: tuple
    default_expr: tuple | None
    key_to_var: tuple[tuple[str, str], ...]
    key_set: frozenset[str]
    target: _Target
    cell_labels: dict[str, str]


@dataclass
class ObsConfig:
    maps: dict[str, tuple]  # abstract var -> expression AST (or ("object_cell", map_name) for object()-mapped cells)
    hidden: tuple[str, ...]
    ghosts: tuple[_Ghost, ...]
    rank: tuple | None
    reject_unmapped: bool
    patterns: tuple[tuple[Any, ...], ...]  # referenced `$` paths (each covers its subtree) + ignore patterns
    targets: dict[str, _Target] = field(default_factory=dict)
    read_patterns: tuple[tuple[Any, ...], ...] = ()  # referenced `$` paths only (subtree)
    ignore_patterns: tuple[tuple[Any, ...], ...] = ()
    partition_by: tuple | None = None  # `$...` path node
    audit: list[dict[str, str]] = field(default_factory=list)  # static soundness findings
    extra: dict[str, Any] = field(default_factory=dict)  # raw tables named by load_obs(extra_keys=...)
    # Issue #119: public names of map cells for the messages of `_project` (empty without maps).
    labels: dict[str, str] = field(default_factory=dict)
    # Issue #119 Phase 3: whole-map `object(...)` projections and read-path-only coverage patterns.
    object_maps: tuple[_ObjectMap, ...] = ()
    exact_read_patterns: tuple[tuple[Any, ...], ...] = ()  # exact leaf paths (no subtree)
    empty_read_patterns: tuple[tuple[Any, ...], ...] = ()  # empty container paths (`{}` / `[]` only)


_OBS_TOP_KEYS = frozenset({"schema", "hidden", "rank", "@rank", "unmapped_fields", "ignore", "map", "ghost", "partition_by"})
_GHOST_KEYS = frozenset({"type", "range", "values", "init", "next"})


def _decl_target(d: bc.Decl, naming: "_Naming | None" = None) -> _Target:
    if d.kind == "bool":
        return _Target("bool")
    if d.kind == "enum" and naming is not None:
        return _Target("enum", tuple(d.values), naming.enum_alias.get(d.name))
    return _Target(d.kind, tuple(d.values))


def _ghost_target(name: str, tbl: dict[str, Any]) -> _Target:
    where = f"obs [ghost.{name}]"
    gtype = tbl.get("type")
    if gtype == "bool":
        if "range" in tbl or "values" in tbl:
            raise ObsError(f"{where}: `range`/`values` are not allowed for type \"bool\"")
        return _Target("bool")
    if gtype == "int":
        if "values" in tbl:
            raise ObsError(f"{where}: `values` is not allowed for type \"int\"")
        rng = tbl.get("range")
        if (
            not isinstance(rng, list)
            or len(rng) != 2
            or any(isinstance(x, bool) or not isinstance(x, int) for x in rng)
            or rng[0] > rng[1]
        ):
            raise ObsError(f"{where}: type \"int\" needs `range = [lo, hi]` with integers lo <= hi")
        if rng[1] - rng[0] > 1_000_000:
            raise ObsError(f"{where}: int range wider than 1000000")
        return _Target("int", range(rng[0], rng[1] + 1))
    if gtype == "enum":
        if "range" in tbl:
            raise ObsError(f"{where}: `range` is not allowed for type \"enum\"")
        vals = tbl.get("values")
        if (
            not isinstance(vals, list)
            or not vals
            or any(not isinstance(v, str) or not _IDENT_RE.fullmatch(v) for v in vals)
            or len(set(vals)) != len(vals)
        ):
            raise ObsError(f"{where}: type \"enum\" needs `values` = a non-empty list of distinct identifiers")
        return _Target("enum", tuple(vals))
    raise ObsError(f"{where}: `type` must be \"bool\", \"int\" or \"enum\"")


def _check_syms(node: tuple, target: _Target, where: str) -> tuple:
    """Enum symbols are only legal as case results of enum targets, and must be declared values.

    Returns the expression with every symbol replaced by the (emitted `.xry`) value it denotes."""
    def visit(n: tuple, value_pos: bool) -> None:
        op = n[0]
        if op == "sym":
            if not value_pos or target.kind != "enum":
                raise ObsError(f"{where}: bare identifier {n[1]!r} is only allowed as a case result of an enum")
            if target.lookup(n[1]) is None:
                raise ObsError(f"{where}: {n[1]!r} is not a value of {target.describe()}")
            return
        if op == "case":
            for cond, val in n[1]:
                if cond is not None:
                    visit(cond, False)
                visit(val, value_pos)
            return
        if op in ("and", "or"):
            for ch in n[1]:
                visit(ch, False)
        elif op in ("not", "neg"):
            visit(n[1], False)
        elif op in ("cmp", "arith"):
            visit(n[2], False)
            visit(n[3], False)
        elif op == "call":
            for ch in n[2]:
                visit(ch, False)

    visit(node, True)
    if target.alias is None:
        return node

    def rewrite(n: tuple) -> tuple:
        if n[0] == "sym":
            return ("sym", target.lookup(n[1]))
        if n[0] == "case":
            return ("case", tuple((cond, rewrite(val)) for cond, val in n[1]))
        return n

    return rewrite(node)


def _collect_patterns(node: tuple) -> list[tuple[Any, ...]]:
    out: list[tuple[Any, ...]] = []
    for n in _walk_nodes(node):
        if n[0] == "path" and n[1] == "$":
            out.append(n[2])
    return out


def _collect_object_patterns(
    base_segs: tuple[Any, ...], val_expr: tuple
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """Collect `(subtree_read, exact_read, empty_read)` patterns for `object(base, val_expr)`.

    Unlike ordinary `$` paths (which cover their whole subtree), `@`-rooted paths inside `object(...)`
    cover ONLY the read leaf paths (`exact_read`) and empty containers traversed along those paths
    (`empty_read`), never unprojected sibling or nested fields (Issue #119 §5.6).
    """
    subtree_read: list[tuple[Any, ...]] = []
    exact_read: list[tuple[Any, ...]] = []
    empty_read: list[tuple[Any, ...]] = [base_segs]

    def walk(node: tuple, cur_prefix: tuple[Any, ...] | None) -> None:
        op = node[0]
        if op == "path":
            _, root, segs, _ = node
            if root == "$":
                subtree_read.append(segs)
            elif root == "@" and cur_prefix is not None:
                full = cur_prefix + segs
                exact_read.append(full)
                for k in range(len(cur_prefix), len(full)):
                    empty_read.append(full[:k])
            return
        if op == "call":
            fn, args = node[1], node[2]
            if fn in _ELEM_FUNCS:
                arr_expr, pred_expr = args[0], args[1]
                if arr_expr[0] == "path" and arr_expr[1] == "@" and cur_prefix is not None:
                    arr_prefix = cur_prefix + arr_expr[2]
                    empty_read.append(arr_prefix)
                    for k in range(len(cur_prefix), len(arr_prefix)):
                        empty_read.append(arr_prefix[:k])
                    walk(pred_expr, arr_prefix + (WILD,))
                else:
                    walk(arr_expr, cur_prefix)
                    walk(pred_expr, None)
                return
            if fn == "contains":
                arr_expr, needle_expr = args[0], args[1]
                if arr_expr[0] == "path" and arr_expr[1] == "@" and cur_prefix is not None:
                    arr_prefix = cur_prefix + arr_expr[2]
                    empty_read.append(arr_prefix)
                    for k in range(len(cur_prefix), len(arr_prefix)):
                        empty_read.append(arr_prefix[:k])
                    exact_read.append(arr_prefix + (WILD,))
                else:
                    walk(arr_expr, cur_prefix)
                walk(needle_expr, cur_prefix)
                return
            for a in args:
                walk(a, cur_prefix)
            return
        for ch in _children(node):
            walk(ch, cur_prefix)

    walk(val_expr, base_segs + (WILD,))
    return subtree_read, exact_read, empty_read


def _check_static_default(
    node: tuple, target: _Target, where: str, ghost_targets: dict[str, _Target]
) -> None:
    """Statically validate an `object(..., default = expr)` expression against `target`."""
    has_dynamic = any(n[0] in ("path", "ghost") for n in _walk_nodes(node))
    if not has_dynamic:
        try:
            val = _eval(node, _Env(None, None, {}))
            _to_target(val, target, where)
        except (_EvalTypeError, _NotTotal, _WorkBudgetExceeded) as e:
            raise ObsError(f"{where}: invalid default value: {e}") from None
        return
    op = node[0]
    if op in ("and", "or", "not", "cmp") or (
        op == "call" and node[1] in ("exists", "is_null", "any", "all", "contains")
    ):
        if target.kind != "bool":
            raise ObsError(f"{where}: default expression produces bool, expected {target.describe()}")
    elif op in ("arith", "neg") or (op == "call" and node[1] in ("len", "count", "clamp")):
        if target.kind != "int":
            raise ObsError(f"{where}: default expression produces number, expected {target.describe()}")
    elif op == "ghost":
        gt = ghost_targets.get(node[1])
        if gt is not None and gt.kind != target.kind:
            raise ObsError(
                f"{where}: ghost.{node[1]} has type {gt.describe()}, expected {target.describe()}"
            )


_DSFL_MAP_1ARG_RE = re.compile(r"^mp_(\d+)_k(\d+)$")
_DSFL_MAP_1ARG_REC_RE = re.compile(r"^mp_(\d+)_k(\d+)_f(\d+)$")
_DSFL_MAP_MULTI_RE = re.compile(r"^mp_(\d+)_k(\d+(?:_\d+)+)(?:_f(\d+))?$")
_DSFL_POOL_GEN_RE = re.compile(r"^pl_(\d+)_k(\d+)_f(\d+)$")
_DSFL_POOL_LEG_RE = re.compile(r"^pl_(\d+)_(.+)__(\d+)__(.+)$")
_DISP_1ARG_SCALAR_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\[([^\[\],]+)\]$")
_DISP_1ARG_FIELD_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\[([^\[\],]+)\]\.([A-Za-z_][A-Za-z0-9_]*)$")
_DISP_MULTI_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\[[^\]]+\](?:\.([A-Za-z_][A-Za-z0-9_]*))?$")


def _whole_map_catalog(
    spec: bc.Spec, decls: dict[str, bc.Decl], naming: "_Naming | None"
) -> tuple[dict[str, _WholeMapSpec], set[str], set[str]]:
    """Build `(whole_maps, multi_arg_maps, record_maps)` eligible for / rejected by `object(...)`."""
    whole_maps: dict[str, _WholeMapSpec] = {}
    multi_arg_maps: set[str] = set()
    record_maps: set[str] = set()
    if naming is None:
        for m in spec.maps:
            if m.key_kind == "tuple":
                multi_arg_maps.add(m.name)
                continue
            key_to_var = tuple((str(k), cell) for k, cell in zip(m.keys, m.cells))
            cell_labels = {cell: m.public(i) for i, cell in enumerate(m.cells)}
            target = _decl_target(decls[m.cells[0]], None)
            whole_maps[m.name] = _WholeMapSpec(m.name, key_to_var, target, cell_labels)
        return whole_maps, multi_arg_maps, record_maps

    grouped: dict[str, list[tuple[str, str, str]]] = {}
    for vd in naming.decl_spec.decls:
        disp = _decl_display_name(vd)
        xn = vd.xry_name
        if _DSFL_MAP_1ARG_RE.fullmatch(xn):
            m = _DISP_1ARG_SCALAR_RE.fullmatch(disp)
            if m is not None:
                grouped.setdefault(m.group(1), []).append((m.group(2), xn, disp))
        elif _DSFL_MAP_1ARG_REC_RE.fullmatch(xn) or _DSFL_POOL_GEN_RE.fullmatch(xn) or _DSFL_POOL_LEG_RE.fullmatch(xn):
            m = _DISP_1ARG_FIELD_RE.fullmatch(disp)
            if m is not None:
                record_maps.add(m.group(1))
                grouped.setdefault(f"{m.group(1)}.{m.group(3)}", []).append((m.group(2), xn, disp))
        elif _DSFL_MAP_MULTI_RE.fullmatch(xn):
            m = _DISP_MULTI_RE.fullmatch(disp)
            if m is not None:
                multi_arg_maps.add(m.group(1))
                if m.group(2) is not None:
                    multi_arg_maps.add(f"{m.group(1)}.{m.group(2)}")

    for tname, entries in grouped.items():
        if tname in naming.var:
            continue
        keys = [k for k, _, _ in entries]
        if len(set(keys)) != len(keys):
            continue
        targets_seen = [_decl_target(decls[xn], naming) for _, xn, _ in entries]
        first_t = targets_seen[0]
        if any(t != first_t for t in targets_seen[1:]):
            continue
        whole_maps[tname] = _WholeMapSpec(
            name=tname,
            key_to_var=tuple((k, xn) for k, xn, _ in entries),
            target=first_t,
            cell_labels={xn: disp for _, xn, disp in entries},
        )
    return whole_maps, multi_arg_maps, record_maps


def _decl_display_name(vd: Any) -> str:
    """Display name of a declarative variable (pool / queue / bag / map / set / struct slots), as `refine` printed it (moved from the
    removed `refine.py`, Issue #137 P2b)."""
    if getattr(vd, "display_name", None):
        return vd.display_name
    if not vd.is_internal:
        return vd.domain_name
    if (m := re.fullmatch(r"pl_(\d+)_(.+)", vd.xry_name)) is not None:
        plen = int(m.group(1))
        rest = m.group(2)
        pname = rest[:plen]
        idx_s, fname = rest[plen + 2 :].split("__", 1)
        return f"{pname}[{idx_s}].{fname}"
    if (m := re.fullmatch(r"q_(\d+)_(.+)", vd.xry_name)) is not None:
        qlen = int(m.group(1))
        rest = m.group(2)
        qname = rest[:qlen]
        tail = rest[qlen + 2 :]
        if tail == "len":
            return f"{qname}.len"
        if tail.startswith("slot_"):
            return f"{qname}[{tail[5:]}]"
    if (m := re.fullmatch(r"b_(\d+)_(.+)", vd.xry_name)) is not None:
        blen = int(m.group(1))
        rest = m.group(2)
        bname = rest[:blen]
        tail = rest[blen + 2 :]
        if tail == "len":
            return f"{bname}.len"
        if tail.startswith("cnt_"):
            return f"{bname}.count({tail[4:]})"
    return vd.domain_name


class _Naming:
    """Names of a declarative `.dsl` spec: what `obs.toml`, traces and reports use instead of the
    emitted `.xry` names.  Every accepted name must denote exactly one emitted name (fail closed)."""

    def __init__(self, decl_spec: Any, spec: bc.Spec):
        self.decl_spec = decl_spec
        self.var: dict[str, str] = {}
        self.var_display: dict[str, str] = {}
        self.enum_alias: dict[str, tuple[tuple[str, str], ...]] = {}
        self.enum_display: dict[str, dict[str, str]] = {}
        bdecls = {d.name: d for d in spec.decls}
        if {vd.xry_name for vd in decl_spec.decls} != set(bdecls):
            raise runner.XiryuError("trace refine: declarative variables do not match the emitted `.xry` (no verdict)")

        def add(table: dict[str, str], key: str, val: str, what: str) -> None:
            if table.get(key, val) != val:
                raise ObsError(f"trace refine --domain: {what} name {key!r} is ambiguous ({table[key]!r} / {val!r})")
            table[key] = val

        for vd in decl_spec.decls:
            disp = _decl_display_name(vd)
            self.var_display[vd.xry_name] = disp
            for key in (disp, vd.domain_name, vd.xry_name):
                add(self.var, key, vd.xry_name, "variable")
            if bdecls[vd.xry_name].kind == "enum":
                pairs: dict[str, str] = {}
                for dv, xv in zip(vd.values, vd.xry_values):
                    add(pairs, str(dv), str(xv), f"value of {disp}")
                for xv in vd.xry_values:
                    add(pairs, str(xv), str(xv), f"value of {disp}")
                if set(pairs.values()) != set(bdecls[vd.xry_name].values):
                    raise runner.XiryuError(f"trace refine: values of {disp!r} do not match the emitted `.xry` (no verdict)")
                self.enum_alias[vd.xry_name] = tuple(pairs.items())
                self.enum_display[vd.xry_name] = {str(xv): str(dv) for dv, xv in zip(vd.values, vd.xry_values)}
        self.action: dict[str, str] = {}
        self.action_display: dict[str, str] = {}
        for ad in decl_spec.actions:
            self.action_display[ad.xry_name] = ad.label
            add(self.action, ad.label, ad.xry_name, "action")
            add(self.action, ad.xry_name, ad.xry_name, "action")
        if set(self.action_display) != {a.name for a in spec.actions}:
            raise runner.XiryuError("trace refine: declarative actions do not match the emitted `.xry` (no verdict)")

    def state(self, st: dict[str, Any] | None) -> dict[str, Any] | None:
        if st is None:
            return None
        return {
            self.var_display[k]: (self.enum_display[k].get(str(v), v) if k in self.enum_display else v)
            for k, v in st.items()
        }

    def act(self, name: str | None) -> str | None:
        if name is None or name in (STUTTER, TRANS, REJECTED):
            return name
        return self.action_display.get(name, name)

    def text(self, s: str) -> str:
        """A rendered spec formula: shown with the emitted `.xry` names (as before)."""
        return s


class _PublicNames:
    """Names of a `.xry` spec with `map` / `set` (Issue #119): map cells and indexed-action instances are
    internal (`@0.1`, `@a0.1`) inside the checker and public (`m[alice]`, `lock(alice)`) in its inputs and
    outputs.  `obs.toml` names and trace actions are converted to internal names once at the entrance
    (`var_in`, `action_in`); a report is converted to public names once at the exit (`_display_result`).
    An internal name written in the input is not a public name, so it does not resolve (exit 2)."""

    def __init__(self, spec: bc.Spec):
        pub = spec.public_names
        self.public_names = pub
        self.var_display = {d.name: pub.get(d.name, d.name) for d in spec.decls}
        self.action_display = {a.name: pub.get(a.name, a.name) for a in spec.actions}
        self.var_in = {v: k for k, v in self.var_display.items()}
        self.action_in = {v: k for k, v in self.action_display.items()}
        self.map_names = frozenset(m.name for m in spec.maps)

    def state(self, st: dict[str, Any] | None) -> dict[str, Any] | None:
        if st is None:
            return None
        return {self.var_display.get(k, k): v for k, v in st.items()}

    def act(self, name: str | None) -> str | None:
        if name is None or name in (STUTTER, TRANS, REJECTED):
            return name
        return self.action_display.get(name, name)

    def text(self, s: str) -> str:
        """A rendered spec formula (`render_ast`): spec names and values only, never raw JSON."""
        return bc.publicize_text(s, self.public_names)


def load_obs(text: str, spec: bc.Spec, source: str = "obs", naming: _Naming | None = None,
             extra_keys: frozenset[str] = frozenset()) -> ObsConfig:
    """`extra_keys`: further top-level tables a caller parses itself (`--concurrent`: `op`); their raw
    values are returned in `ObsConfig.extra`.  Without it every other key is an error, as before."""
    try:
        doc = tomllib.loads(text.removeprefix("﻿"))
    except tomllib.TOMLDecodeError as e:
        raise ObsError(f"{source}: invalid TOML ({e})") from e
    extra = sorted(set(doc) - _OBS_TOP_KEYS - extra_keys)
    if extra:
        raise ObsError(f"{source}: unknown top-level key(s) {', '.join(extra)}")
    if doc.get("schema") != OBS_SCHEMA:
        raise ObsError(f"{source}: `schema = \"{OBS_SCHEMA}\"` is required")

    decls = {d.name: d for d in spec.decls}
    pubn = _PublicNames(spec) if naming is None and spec.public_names else None
    whole_maps, multi_arg_maps, record_maps = _whole_map_catalog(spec, decls, naming)

    def resolve_scalar(name: str) -> str | None:
        if pubn is not None:
            return pubn.var_in.get(name)
        if naming is None:
            return name if name in decls else None
        return naming.var.get(name)

    hidden_given = doc.get("hidden", [])
    if not isinstance(hidden_given, list) or any(not isinstance(h, str) for h in hidden_given):
        raise ObsError(f"{source}: `hidden` must be a list of abstract variable names")
    hidden_raw: list[str] = []
    for h in hidden_given:
        if h in whole_maps or h in multi_arg_maps or h in record_maps:
            raise ObsError(
                f"{source}: {h!r} is a whole `map` / `set`; `hidden` must name its cells one by one "
                f"(`{h}[key]`) (whole-map `hidden` is not supported; Issue #119 Phase 3 covers `[map]` `object(...)` only)"
            )
        xh = resolve_scalar(h)
        if xh is None:
            raise ObsError(f"{source}: `hidden` names undeclared abstract variable {h!r}")
        hidden_raw.append(xh)
    if len(set(hidden_raw)) != len(hidden_raw):
        raise ObsError(f"{source}: duplicate name in `hidden`")

    unm = doc.get("unmapped_fields", "reject")
    if unm not in ("reject", "allow"):
        raise ObsError(f"{source}: `unmapped_fields` must be \"reject\" or \"allow\"")

    ghost_tbl = doc.get("ghost", {})
    if not isinstance(ghost_tbl, dict):
        raise ObsError(f"{source}: `ghost` must be a table of `[ghost.NAME]` tables")
    ghost_names = frozenset(ghost_tbl)
    ghosts: list[_Ghost] = []
    ghost_targets: dict[str, _Target] = {}
    for gname in sorted(ghost_tbl):
        tbl = ghost_tbl[gname]
        where = f"{source} [ghost.{gname}]"
        if not _IDENT_RE.fullmatch(gname):
            raise ObsError(f"{where}: ghost name must be an identifier")
        if not isinstance(tbl, dict):
            raise ObsError(f"{where}: must be a table")
        g_extra = sorted(set(tbl) - _GHOST_KEYS)
        if g_extra:
            raise ObsError(f"{where}: unknown key(s) {', '.join(g_extra)}")
        target = _ghost_target(gname, tbl)
        for k in ("init", "next"):
            if not isinstance(tbl.get(k), str):
                raise ObsError(f"{where}: `{k}` expression (string) is required")
        init_ast = _Parser(tbl["init"], f"{where} init", ghosts=ghost_names, allow_ghost=False, allow_prev=False).parse_full()
        next_ast = _Parser(tbl["next"], f"{where} next", ghosts=ghost_names, allow_ghost=True, allow_prev=True).parse_full()
        _check_syms(init_ast, target, f"{where} init")
        _check_syms(next_ast, target, f"{where} next")
        ghosts.append(_Ghost(gname, target, init_ast, next_ast))
        ghost_targets[gname] = target

    map_tbl = doc.get("map")
    if not isinstance(map_tbl, dict):
        raise ObsError(f"{source}: `[map]` table is required")
    maps: dict[str, tuple] = {}
    targets: dict[str, _Target] = {}
    object_maps: list[_ObjectMap] = []
    for given, expr in map_tbl.items():
        where = f"{source} [map] {given}"
        if not isinstance(expr, str):
            raise ObsError(f"{where}: mapping must be an expression string")
        if given in whole_maps:
            if not _OBJECT_CALL_RE.match(expr):
                raise ObsError(
                    f"{where}: {given!r} is a whole `map` / `set`; project it with `object($..., ...)` "
                    f"(Issue #119 Phase 3) or name its cells one by one (`{given}[key]`)"
                )
            wm = whole_maps[given]
            _, base_path, val_expr, default_expr = _Parser(
                expr, where, ghosts=ghost_names, allow_ghost=True, allow_prev=False, allow_eq=True
            ).parse_object()
            for _, vname in wm.key_to_var:
                cell_label = wm.cell_labels[vname]
                if vname in maps:
                    raise ObsError(
                        f"{where}: cannot mix whole-map `object(...)` with per-cell mapping for {cell_label!r}"
                    )
                if vname in hidden_raw:
                    raise ObsError(
                        f"{where}: cannot mix whole-map `object(...)` with `hidden` cell {cell_label!r}"
                    )
            val_expr = _check_syms(val_expr, wm.target, where)
            if default_expr is not None:
                default_expr = _check_syms(default_expr, wm.target, f"{where} default")
                _check_static_default(default_expr, wm.target, f"{where} default", ghost_targets)
            om = _ObjectMap(
                name=wm.name,
                base_path=base_path,
                val_expr=val_expr,
                default_expr=default_expr,
                key_to_var=wm.key_to_var,
                key_set=frozenset(k for k, _ in wm.key_to_var),
                target=wm.target,
                cell_labels=wm.cell_labels,
            )
            object_maps.append(om)
            for _, vname in wm.key_to_var:
                maps[vname] = ("object_cell", wm.name)
                targets[vname] = wm.target
            continue
        if given in multi_arg_maps:
            raise ObsError(
                f"{where}: {given!r} is a multi-argument `map` / `rel`; `object(...)` supports 1-arg maps only "
                f"— name its cells one by one (`{given}[k1,k2]`)"
            )
        if given in record_maps:
            raise ObsError(
                f"{where}: {given!r} is a record-valued `map` / `pool`; project each field separately "
                f"(`\"{given}.<field>\" = 'object(...)'`) or name its cells one by one"
            )
        vname = resolve_scalar(given)
        if vname is None:
            raise ObsError(f"{where}: undeclared abstract variable {given!r}")
        if vname in maps:
            if maps[vname][0] == "object_cell":
                raise ObsError(
                    f"{where}: cannot mix per-cell mapping {given!r} with whole-map `object(...)` for {maps[vname][1]!r}"
                )
            raise ObsError(f"{where}: variable is mapped twice")
        if vname in hidden_raw:
            raise ObsError(f"{where}: variable is both mapped and listed in `hidden`")
        if _OBJECT_CALL_RE.match(expr):
            raise ObsError(
                f"{where}: `object(...)` is only allowed for a 1-arg `map` / `set` (or 1-arg record-map field), not {given!r}"
            )
        target = _decl_target(decls[vname], naming)
        ast = _Parser(expr, where, ghosts=ghost_names, allow_ghost=True, allow_prev=False).parse_full()
        ast = _check_syms(ast, target, where)
        maps[vname] = ast
        targets[vname] = target
    missing = sorted(set(decls) - set(maps) - set(hidden_raw))
    if missing:
        shown = [naming.var_display[m] for m in missing] if naming is not None else (
            [pubn.var_display[m] for m in missing] if pubn is not None else missing)
        raise ObsError(f"{source}: abstract variable(s) neither mapped nor `hidden`: {', '.join(shown)}")

    n_hidden = 1
    for h in hidden_raw:
        d = decls[h]
        n_hidden *= 2 if d.kind == "bool" else len(d.values)
        if n_hidden > MAX_HIDDEN_ASSIGNMENTS:
            raise HiddenAssignmentLimit(
                f"{source}: hidden variables span more than {MAX_HIDDEN_ASSIGNMENTS} abstract valuations"
            )

    rank_ast = None
    if "rank" in doc and "@rank" in doc:
        raise ObsError(f"{source}: give either `rank` or `\"@rank\"`, not both")
    rank_key = "rank" if "rank" in doc else ("@rank" if "@rank" in doc else None)
    if rank_key is not None:
        if not isinstance(doc[rank_key], str):
            raise ObsError(f"{source}: `rank` must be an integer expression string")
        rank_ast = _Parser(doc[rank_key], f"{source} rank", ghosts=ghost_names, allow_ghost=True, allow_prev=False).parse_full()
        _check_syms(rank_ast, _Target("int", (0,)), f"{source} rank")

    partition_ast = None
    if "partition_by" in doc:
        pb = doc["partition_by"]
        if not isinstance(pb, str):
            raise ObsError(f"{source}: `partition_by` must be a JSON path string")
        partition_ast = _Parser(pb, f"{source} partition_by", ghosts=frozenset(), allow_ghost=False, allow_prev=False).parse_full()
        if partition_ast[0] != "path" or partition_ast[1] != "$" or not partition_ast[2]:
            raise ObsError(f"{source}: `partition_by` must be a `$.field...` path (not `$` itself)")

    read: list[tuple[Any, ...]] = []
    exact_read: list[tuple[Any, ...]] = []
    empty_read: list[tuple[Any, ...]] = []
    for ast in [
        *(a for a in maps.values() if a[0] != "object_cell"),
        *(g.init for g in ghosts),
        *(g.next for g in ghosts),
    ] + ([rank_ast] if rank_ast else []):
        read.extend(_collect_patterns(ast))
    for om in object_maps:
        sub_r, ex_r, emp_r = _collect_object_patterns(om.base_path[2], om.val_expr)
        read.extend(sub_r)
        exact_read.extend(ex_r)
        empty_read.extend(emp_r)
        if om.default_expr is not None:
            read.extend(_collect_patterns(om.default_expr))
    if partition_ast is not None:
        read.append(partition_ast[2])
    ignored: list[tuple[Any, ...]] = []
    ign = doc.get("ignore", [])
    if not isinstance(ign, list) or any(not isinstance(p, str) for p in ign):
        raise ObsError(f"{source}: `ignore` must be a list of JSON path strings")
    for p in ign:
        ast = _Parser(p, f"{source} ignore {p!r}", ghosts=frozenset(), allow_ghost=False, allow_prev=False, allow_wild=True).parse_full()
        if ast[0] != "path" or ast[1] != "$":
            raise ObsError(f"{source}: ignore entry {p!r} must be a `$...` path")
        ignored.append(ast[2])

    hidden_t = tuple(h for h in (d.name for d in spec.decls) if h in hidden_raw)
    show = ((lambda x: naming.var_display[x]) if naming is not None
            else (lambda x: pubn.var_display[x]) if pubn is not None else (lambda x: x))
    object_maps_t = tuple(object_maps)
    audit = _static_audit(spec, maps, ghosts, rank_ast, hidden_t, unm, ign, ignored, show, object_maps=object_maps_t)
    return ObsConfig(
        maps=maps,
        hidden=hidden_t,
        ghosts=tuple(ghosts),
        rank=rank_ast,
        reject_unmapped=(unm == "reject"),
        patterns=tuple(read + ignored),
        targets=targets,
        read_patterns=tuple(read),
        ignore_patterns=tuple(ignored),
        partition_by=partition_ast,
        audit=audit,
        extra={k: doc[k] for k in extra_keys if k in doc},
        labels=dict(pubn.var_display) if pubn is not None else {},
        object_maps=object_maps_t,
        exact_read_patterns=tuple(dict.fromkeys(exact_read)),
        empty_read_patterns=tuple(dict.fromkeys(empty_read)),
    )


# ------------------------------------------------------------------ obs.toml soundness audit
def _refs(node: tuple, *, count_elem: bool = False) -> tuple[bool, set[str]]:
    """(reads the snapshot through `$` / `$prev` [and `@` if `count_elem`], ghost names read)."""
    reads = False
    ghosts: set[str] = set()
    roots = ("$", "$prev", "@") if count_elem else ("$", "$prev")
    for n in _walk_nodes(node):
        if n[0] == "path" and n[1] in roots:
            reads = True
        elif n[0] == "ghost":
            ghosts.add(n[1])
    return reads, ghosts


def _static_audit(
    spec, maps, ghosts, rank_ast, hidden, unm, ign_text, ignored, show, *, object_maps: tuple[_ObjectMap, ...] = ()
) -> list[dict[str, str]]:
    """Findings that can weaken what CONFORMS means (syntactic, per obs.toml; see the docs)."""
    out: list[dict[str, str]] = []
    # A ghost observes the implementation if its init/next reads the snapshot, directly or via another such ghost.
    observing: set[str] = set()
    changed = True
    while changed:
        changed = False
        for g in ghosts:
            if g.name in observing:
                continue
            r1, g1 = _refs(g.init)
            r2, g2 = _refs(g.next)
            if r1 or r2 or ((g1 | g2) & observing):
                observing.add(g.name)
                changed = True
    for vname, ast in maps.items():
        if ast[0] == "object_cell":
            continue
        reads, gs = _refs(ast)
        if not reads and not (gs & observing):
            out.append({"code": "CONSTANT_PROJECTION", "severity": "warning",
                        "detail": f"[map] {show(vname)} reads no JSON value (directly or through a ghost): its value never depends on the implementation"})
    for om in object_maps:
        if om.default_expr is None:
            reads, gs = _refs(om.val_expr, count_elem=True)
            if not reads and not (gs & observing):
                out.append({"code": "CONSTANT_PROJECTION", "severity": "warning",
                            "detail": f"[map] {om.name} reads no JSON value (directly or through a ghost): its value never depends on the implementation"})
    if rank_ast is not None:
        reads, gs = _refs(rank_ast)
        if not reads and not (gs & observing):
            out.append({"code": "CONSTANT_PROJECTION", "severity": "warning",
                        "detail": "`rank` reads no JSON value: StutterDecreases is decided by a constant"})
    if hidden:
        out.append({"code": "HIDDEN_VARIABLES", "severity": "info",
                    "detail": f"not observed (belief tracking): {', '.join(show(h) for h in hidden)}"})
        if 2 * len(hidden) > len(spec.decls):
            out.append({"code": "EXCESSIVE_HIDDEN", "severity": "warning",
                        "detail": f"{len(hidden)} of {len(spec.decls)} abstract variables are `hidden` (more than half are not observed)"})
    if unm == "allow":
        out.append({"code": "UNMAPPED_ALLOW", "severity": "warning",
                    "detail": "unmapped_fields = \"allow\": JSON values no mapping reads are not reported"})
    for text, pat in zip(ign_text, ignored):
        if all(seg is WILD for seg in pat):
            out.append({"code": "BROAD_IGNORE", "severity": "warning",
                        "detail": f"ignore {text!r} matches every value at its depth (the whole snapshot below it is unchecked)"})
    return out


def _seg_match(ps: Any, s: Any) -> bool:
    return ps is WILD or (type(ps) is type(s) and ps == s)


def _pat_matches_prefix(path: tuple[Any, ...], pats: tuple[tuple[Any, ...], ...]) -> bool:
    return any(
        len(p) <= len(path) and all(_seg_match(ps, s) for ps, s in zip(p, path))
        for p in pats
    )


def _pat_matches_exact(path: tuple[Any, ...], pats: tuple[tuple[Any, ...], ...]) -> bool:
    return any(
        len(p) == len(path) and all(_seg_match(ps, s) for ps, s in zip(p, path))
        for p in pats
    )


def _leaf_counts(
    raw: Any,
    read: tuple,
    ignored: tuple,
    acc: dict[str, int],
    *,
    exact_read: tuple = (),
    empty_read: tuple = (),
) -> None:
    """Count leaf values read by a mapping, covered only by `ignore`, or neither."""
    stack: list[tuple[tuple, Any, str | None]] = [((), raw, None)]
    while stack:
        path, node, cls = stack.pop()
        # `read` is inherited by the whole subtree; `ignored` is not final: a mapping may still read
        # a value below an ignored prefix (`ignore = ["$.obj"]`, `x = "$.obj.x"`), and then it is read.
        if cls != "read" and _pat_matches_prefix(path, read):
            cls = "read"
        elif cls is None and _pat_matches_prefix(path, ignored):
            cls = "ignored"
        if isinstance(node, dict) and node:
            stack.extend((path + (k,), v, cls) for k, v in node.items())
        elif isinstance(node, list) and node:
            stack.extend((path + (i,), v, cls) for i, v in enumerate(node))
        else:
            if cls != "read":
                if exact_read and _pat_matches_exact(path, exact_read):
                    cls = "read"
                elif empty_read and isinstance(node, (dict, list)) and not node and _pat_matches_exact(path, empty_read):
                    cls = "read"
            acc[cls or "unmapped"] += 1


# ------------------------------------------------------------------ Trace input
@dataclass(frozen=True)
class _RawTrace:
    name: str
    steps: tuple[tuple[Any, str | None, str], ...]  # (raw state, action label, outcome)
    partition: Any = None  # the `partition_by` key value, if split


def _bounded_decimal(text: str) -> Decimal:
    d = Decimal(text)
    if d and abs(d.adjusted()) > MAX_DECIMAL_EXPONENT:
        raise ValueError(f"number {text[:40]} exceeds the supported exponent range (|exponent| <= {MAX_DECIMAL_EXPONENT})")
    return d


def _reject_lone_surrogates(doc: Any, ctx: str) -> None:
    """`\\ud800`-style escapes decode to lone surrogates, which are not Unicode text: they would pass
    the check and then crash the UTF-8 report writer. Reject them as invalid input (exit 2)."""
    stack = [doc]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            stack.extend(node.keys())
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, str):
            try:
                node.encode("utf-8")
            except UnicodeEncodeError as e:
                raise runner.XiryuError(f"{ctx}: invalid JSON (lone surrogate \\u{ord(node[e.start]):04x} is not Unicode text)") from None


def _loads_raw(text: str, ctx: str) -> Any:
    try:
        doc = json.loads(
            text,
            object_pairs_hook=trace_check._strict_object_pairs_hook,
            parse_constant=trace_check._reject_bad_json_constant,
            parse_float=_bounded_decimal,
        )
        _reject_lone_surrogates(doc, ctx)
        return doc
    except RecursionError as e:
        raise runner.XiryuError(f"{ctx}: JSON nesting depth exceeded") from e
    except (ValueError, decimal.DecimalException) as e:
        raise runner.XiryuError(f"{ctx}: invalid JSON ({e})") from e


def _step_record(obj: Any, idx: int, ctx: str) -> tuple[Any, str | None, str]:
    if not isinstance(obj, dict):
        raise runner.XiryuError(f"{ctx}: step {idx} must be an object")
    extra = sorted(set(obj) - {"state", "action", "outcome"})
    if extra:
        raise runner.XiryuError(f"{ctx}: step {idx} unknown key(s) {', '.join(extra)}")
    if "state" not in obj:
        raise runner.XiryuError(f"{ctx}: step {idx} must include `state` (the raw JSON snapshot)")
    act = obj.get("action")
    if act is not None and not isinstance(act, str):
        raise runner.XiryuError(f"{ctx}: step {idx} `action` must be a string or null")
    outcome = obj.get("outcome", "applied")
    if outcome not in OUTCOMES:
        raise runner.XiryuError(f"{ctx}: step {idx} `outcome` must be one of {', '.join(OUTCOMES)}")
    if outcome == "rejected" and act is None:
        raise runner.XiryuError(f"{ctx}: step {idx} has outcome \"rejected\" but names no `action` (the rejected request)")
    return obj["state"], act, outcome


def _check_first_step(trace: "_RawTrace", ctx: str) -> None:
    _, act, outcome = trace.steps[0]
    if act is not None:
        raise runner.XiryuError(f"{ctx}: step 0 must not specify an `action`")
    if outcome != "applied":
        raise runner.XiryuError(f"{ctx}: step 0 must not specify an `outcome` (it is the initial snapshot)")


def parse_raw_trace(text: str, name: str, *, jsonl: bool, partitioned: bool = False) -> _RawTrace:
    steps: list[tuple[Any, str | None, str]] = []
    if jsonl:
        for ln_no, raw in enumerate(text.split("\n"), start=1):
            raw = raw.removesuffix("\r")
            if not raw.strip():
                continue
            ctx = f"{name} line {ln_no}"
            steps.append(_step_record(_loads_raw(raw, ctx), len(steps), ctx))
    else:
        doc = _loads_raw(text, name)
        if not isinstance(doc, dict):
            raise runner.XiryuError(f"{name}: top-level value must be an object")
        extra = sorted(set(doc) - {"steps"})
        if extra:
            raise runner.XiryuError(f"{name}: unknown top-level key(s) {', '.join(extra)}")
        if not isinstance(doc.get("steps"), list):
            raise runner.XiryuError(f"{name}: `steps` must be a list")
        for idx, item in enumerate(doc["steps"]):
            steps.append(_step_record(item, idx, name))
    if not steps:
        raise runner.XiryuError(f"{name}: trace must contain at least 1 step")
    out = _RawTrace(name, tuple(steps))
    if not partitioned:
        _check_first_step(out, name)
    return out


def split_partitions(trace: _RawTrace, key_path: tuple) -> list[_RawTrace]:
    """`partition_by`: split an interleaved multi-entity trace into one trace per key value, keeping
    the order of the records.  The key must be a string or an integer in every record, of one kind."""
    groups: dict[Any, list[tuple[Any, str | None, str]]] = {}
    kinds: set[str] = set()
    for idx, rec in enumerate(trace.steps):
        env = _Env(rec[0], None, {})
        try:
            key = _resolve_path(key_path, env)
        except _Undefined as e:
            raise runner.XiryuError(f"{trace.name}: record {idx}: `partition_by` path {e.path_text} is undefined") from None
        if isinstance(key, bool) or not (isinstance(key, str) or isinstance(key, int)):
            raise runner.XiryuError(
                f"{trace.name}: record {idx}: `partition_by` value must be a string or an integer, got {_kind(key)}"
            )
        kinds.add(type(key).__name__)
        if len(kinds) > 1:
            raise runner.XiryuError(f"{trace.name}: record {idx}: `partition_by` values mix strings and integers (ambiguous)")
        groups.setdefault(key, []).append(rec)
    out = []
    for key, recs in groups.items():
        part = _RawTrace(f"{trace.name}[{json.dumps(key, ensure_ascii=False)}]", tuple(recs), key)
        _check_first_step(part, part.name)
        out.append(part)
    return out


# ------------------------------------------------------------------ Projection
def _unmapped_paths(
    raw: Any,
    patterns: tuple[tuple[Any, ...], ...],
    *,
    exact_patterns: tuple[tuple[Any, ...], ...] = (),
    empty_patterns: tuple[tuple[Any, ...], ...] = (),
) -> list[str]:
    out: list[str] = []
    stack: list[tuple[tuple[Any, ...], Any]] = [((), raw)]
    while stack:
        path, node = stack.pop()
        if _pat_matches_prefix(path, patterns):
            continue
        if isinstance(node, dict) and node:
            for k in reversed(list(node)):
                stack.append((path + (k,), node[k]))
        elif isinstance(node, list) and node:
            for i in range(len(node) - 1, -1, -1):
                stack.append((path + (i,), node[i]))
        else:
            if exact_patterns and _pat_matches_exact(path, exact_patterns):
                continue
            if empty_patterns and isinstance(node, (dict, list)) and not node and _pat_matches_exact(path, empty_patterns):
                continue
            out.append(_path_text("$", path))
    return out


class _StepFailure(Exception):
    def __init__(self, reason: str, detail: str, item: str | None):
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.item = item


def _to_target(v: Any, target: _Target, what: str) -> Any:
    if target.kind == "bool":
        if not isinstance(v, bool):
            raise _EvalTypeError(f"{what}: expected bool, got {_kind(v)}")
        return v
    if target.kind == "enum":
        if not isinstance(v, str):
            raise _EvalTypeError(f"{what}: expected an enum value (string), got {_kind(v)}")
        xv = target.lookup(v)
        if xv is None:
            raise _NotTotal(f"{what}: value {v!r} is outside {target.describe()}")
        return xv
    if not _is_num(v):
        raise _EvalTypeError(f"{what}: expected an integer, got {_kind(v)}")
    if isinstance(v, Decimal):
        if v != v.to_integral_value():
            raise _NotTotal(f"{what}: non-integral number {v} is outside {target.describe()}")
        v = int(v)
    if v not in target.values:
        raise _NotTotal(f"{what}: value {v} is outside {target.describe()} (use clamp() only if saturation is intended)")
    return v


def _guarded(fn, item: str, where: str):
    try:
        return fn()
    except _Undefined as e:
        raise runner.XiryuError(
            f"{where}: {item}: JSON path {e.path_text} is undefined (guard it with exists()/coalesce())"
        ) from None
    except _EvalTypeError as e:
        raise runner.XiryuError(f"{where}: {item}: type error: {e}") from None
    except _NotTotal as e:
        raise _StepFailure(REASON_MAP_NOT_TOTAL, f"{item}: {e}", item) from None
    except _WorkBudgetExceeded as e:
        raise runner.XiryuError(f"{where}: {item}: {e}") from None


def _project(
    obs: ObsConfig, raw: Any, prev_raw: Any, prev_ghost: dict[str, Any] | None, where: str
) -> tuple[dict[str, Any], dict[str, Any], int | None]:
    resolved_objs: list[tuple[_ObjectMap, dict[str, Any]]] = []
    for om in obs.object_maps:
        env_base = _Env(raw, None, {})
        try:
            obj_val = _resolve_path(om.base_path, env_base)
        except _Undefined as e:
            raise _StepFailure(
                REASON_MAP_NOT_TOTAL,
                f"map {om.name}: object path {e.path_text} is missing",
                f"map {om.name}",
            ) from None
        if not isinstance(obj_val, dict):
            raise _StepFailure(
                REASON_MAP_NOT_TOTAL,
                f"map {om.name}: object path {om.base_path[3]} must be a JSON object, got {_kind(obj_val)}",
                f"map {om.name}",
            )
        extra_keys = sorted(k for k in obj_val if k not in om.key_set)
        if extra_keys:
            shown = ", ".join(repr(k) for k in extra_keys[:MAX_REPORTED_UNMAPPED])
            more = f" (+{len(extra_keys) - MAX_REPORTED_UNMAPPED} more)" if len(extra_keys) > MAX_REPORTED_UNMAPPED else ""
            raise _StepFailure(
                REASON_MAP_NOT_TOTAL,
                f"map {om.name}: unexpected key(s) in {om.base_path[3]} outside declared domain: {shown}{more}",
                f"map {om.name}",
            )
        resolved_objs.append((om, obj_val))

    if obs.reject_unmapped:
        unmapped = _unmapped_paths(
            raw,
            obs.patterns,
            exact_patterns=obs.exact_read_patterns,
            empty_patterns=obs.empty_read_patterns,
        )
        if unmapped:
            shown = ", ".join(unmapped[:MAX_REPORTED_UNMAPPED])
            more = f" (+{len(unmapped) - MAX_REPORTED_UNMAPPED} more)" if len(unmapped) > MAX_REPORTED_UNMAPPED else ""
            raise _StepFailure(
                REASON_UNMAPPED_FIELD,
                f"JSON value(s) read by no mapping and not in `ignore`: {shown}{more}",
                unmapped[0],
            )
    work = [MAX_AGGREGATE_STEPS]
    ghost: dict[str, Any] = {}
    for g in obs.ghosts:
        if prev_ghost is None:
            env = _Env(raw, None, {}, work)
            ghost[g.name] = _guarded(lambda: _to_target(_eval(g.init, env), g.target, f"ghost.{g.name}"), f"ghost.{g.name} init", where)
        else:
            env = _Env(raw, prev_raw, prev_ghost, work)
            ghost[g.name] = _guarded(lambda: _to_target(_eval(g.next, env), g.target, f"ghost.{g.name}"), f"ghost.{g.name} next", where)
    image: dict[str, Any] = {}
    for vname, ast in obs.maps.items():
        if ast[0] == "object_cell":
            continue
        env = _Env(raw, None, ghost, work)
        tgt = obs.targets[vname]
        label = obs.labels.get(vname, vname)
        image[vname] = _guarded(lambda: _to_target(_eval(ast, env), tgt, label), f"map {label}", where)
    for om, obj_val in resolved_objs:
        if om.default_expr is None:
            missing_keys = [k for k, _ in om.key_to_var if k not in obj_val]
            if missing_keys:
                shown = ", ".join(repr(k) for k in missing_keys[:MAX_REPORTED_UNMAPPED])
                more = f" (+{len(missing_keys) - MAX_REPORTED_UNMAPPED} more)" if len(missing_keys) > MAX_REPORTED_UNMAPPED else ""
                raise _StepFailure(
                    REASON_MAP_NOT_TOTAL,
                    f"map {om.name}: missing key(s) in {om.base_path[3]} (no `default` specified): {shown}{more}",
                    f"map {om.name}",
                )
        for k_str, vname in om.key_to_var:
            cell_label = om.cell_labels[vname]
            env = _Env(raw, None, ghost, work)
            if k_str in obj_val:
                env.elems.append(obj_val[k_str])
                try:
                    def _eval_cell() -> Any:
                        env.spend(1)
                        return _eval(om.val_expr, env)

                    val = _guarded(_eval_cell, f"map {cell_label}", where)
                finally:
                    env.elems.pop()
            else:
                assert om.default_expr is not None
                val = _guarded(lambda: _eval(om.default_expr, env), f"map {cell_label} default", where)
            try:
                image[vname] = _to_target(val, om.target, cell_label)
            except (_EvalTypeError, _NotTotal) as e:
                raise _StepFailure(REASON_MAP_NOT_TOTAL, f"map {cell_label}: {e}", f"map {cell_label}") from None
    rank_val: int | None = None
    if obs.rank is not None:
        env = _Env(raw, None, ghost, work)

        def _rank() -> int:
            v = _eval(obs.rank, env)
            if not _is_num(v):
                raise _EvalTypeError(f"rank: expected an integer, got {_kind(v)}")
            if isinstance(v, Decimal):
                if v != v.to_integral_value():
                    raise _EvalTypeError(f"rank: non-integral number {v}")
                v = int(v)
            return int(v)

        rank_val = _guarded(_rank, "rank", where)
    return image, ghost, rank_val


# ------------------------------------------------------------------ Belief-state refinement
def _state_key(s: dict[str, Any], names: tuple[str, ...]) -> tuple:
    return tuple(s[n] for n in names)


def _candidates(spec: bc.Spec, obs: ObsConfig, image: dict[str, Any]) -> list[dict[str, Any]]:
    if not obs.hidden:
        return [dict(image)]
    decls = {d.name: d for d in spec.decls}
    doms = [([False, True] if decls[h].kind == "bool" else list(decls[h].values)) for h in obs.hidden]
    out = []
    for combo in itertools.product(*doms):
        st = dict(image)
        st.update(zip(obs.hidden, combo))
        out.append(st)
    return out


def _sample(states: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [dict(s) for s in states[:MAX_REPORTED_BELIEF]]


def _check_one_trace(
    spec: bc.Spec,
    obs: ObsConfig,
    trace: _RawTrace,
    *,
    check_init: bool,
    naming: _Naming | None = None,
    check_properties: bool = False,
    leaves: dict[str, int] | None = None,
) -> dict[str, Any]:
    user_rules = tuple(spec.rules[bc.domain_expr_count(spec):])
    actions = {a.name: a for a in spec.actions}
    names = tuple(d.name for d in spec.decls)
    n = len(trace.steps)
    outs = [o for _, _, o in trace.steps]

    # Emitted (`.xry`) action of each step; a `.dsl` trace may name the domain label.  Entrance conversion
    # (Issue #119): a `.xry` trace names an indexed-action instance by its public name `lock(alice)`; an
    # internal name `@a0.0` written in the trace is undeclared.
    action_in = {bc.public_name(spec, a): a for a in actions}
    xacts: list[str | None] = []
    for t, (_, act, _o) in enumerate(trace.steps):
        if act is not None:
            if not spec.actions:
                raise runner.XiryuError(f"{trace.name}: step {t}: trace names action {act!r}, but the spec has no actions")
            xa = naming.action.get(act) if naming is not None else action_in.get(act)
            if xa is None:
                raise runner.XiryuError(f"{trace.name}: step {t}: undeclared action {act!r}")
            xacts.append(xa)
        else:
            xacts.append(None)
    # Per projected step: (image, rank); kept for the non-conformance certificate.
    proj: list[tuple[dict[str, Any], int | None]] = []

    beliefs: list[list[dict[str, Any]]] = []
    edges: list[list[tuple[int, int, tuple[str, ...]]]] = [[]]
    step_info: list[dict[str, Any]] = []
    pair_budget = [MAX_PAIR_CHECKS]

    def fail(reason: str, t: int, detail: str, *, item: str | None = None, observed=None, prev=None,
             status="REFINEMENT_VIOLATED", cands=None, stutter_ok=True):
        diag_extra: dict[str, Any] = {}
        if t > 0 and observed is not None and len(proj) > t:
            before = proj[t - 1][0]
            diag_extra["diff"] = {k: [before[k], v] for k, v in observed.items() if before.get(k) != v}
        if prev is not None and cands is not None and outs[t] == "applied":
            diag_extra["near_miss"] = near_miss(spec, prev, cands, xacts[t], stutter_ok)
        return {
            "_proj": proj,
            "_xacts": xacts,
            "_outs": outs,
            "trace": trace.name,
            "partition": trace.partition,
            "status": status,
            "reason_code": reason,
            "failed_step": t,
            "failing_prefix_length": t + 1,
            "diagnostic": {
                "detail": detail,
                "item": item,
                "action": trace.steps[t][1],
                "observed": observed,
                "prev_belief_size": len(prev) if prev is not None else None,
                "prev_belief_sample": _sample(prev) if prev is not None else None,
                "outcome": outs[t],
                **diag_extra,
            },
            "steps": step_info,
        }

    prev_raw: Any = None
    prev_ghost: dict[str, Any] | None = None
    prev_rank: int | None = None
    for t, (raw, act_label, outcome) in enumerate(trace.steps):
        act = xacts[t]
        where = f"{trace.name} step {t}"
        if outcome == "error":
            # The implementation reported an unexpected failure: an immediate violation (snapshot not projected).
            return fail(REASON_OUTCOME_ERROR, t, f"step {t} has outcome \"error\" (unexpected implementation failure)",
                        prev=beliefs[-1] if beliefs else None)
        try:
            image, ghost, rank_val = _project(obs, raw, prev_raw, prev_ghost, where)
        except _StepFailure as e:
            return fail(e.reason, t, e.detail, item=e.item, status="INVALID_TRACE")
        if leaves is not None:
            _leaf_counts(
                raw,
                obs.read_patterns,
                obs.ignore_patterns,
                leaves,
                exact_read=obs.exact_read_patterns,
                empty_read=obs.empty_read_patterns,
            )
        proj.append((image, rank_val))
        if rank_val is not None and rank_val < 0:
            return fail(REASON_RANK_NEGATIVE, t, f"rank = {rank_val} < 0 (RankNonNeg)", observed=image)

        cands = [c for c in _candidates(spec, obs, image) if all(domain_tv._eval_a(r, c, None) for r in user_rules)]
        if not cands:
            return fail(REASON_ASSUME_VIOLATED, t, "no abstract state consistent with the observation satisfies `assume`/`rule`",
                        observed=image, prev=beliefs[-1] if beliefs else None)

        if t == 0:
            b0 = cands if not check_init else [c for c in cands if all(domain_tv._eval_a(e, c, None) for e in spec.inits)]
            if not b0:
                return fail(REASON_INIT_VIOLATED, 0, "no abstract state consistent with the observation satisfies `init`", observed=image)
            beliefs.append(b0)
        elif outcome == "rejected":
            # A rejected request: the action's guard is false and the abstract state is unchanged
            # (a valid negative step; no StutterDecreases obligation).
            prev_b = beliefs[-1]
            if obs.rank is not None and rank_val is not None and prev_rank is not None and rank_val > prev_rank:
                # A rejection may keep `rank` but not raise it: otherwise relabelling internal steps as
                # rejections could reset StutterDecreases indefinitely.
                return fail(REASON_REJECTED_RANK_INCREASED, t,
                            f"`{act_label}` was rejected at step {t}, but rank increased ({prev_rank} -> {rank_val})",
                            observed=image)
            a_obj = actions[act]
            index = {_state_key(c, names): j for j, c in enumerate(cands)}
            step_edges = []
            guard_false_seen = False
            for i, s_ in enumerate(prev_b):
                pair_budget[0] -= 1
                if pair_budget[0] < 0:
                    raise runner.XiryuError(
                        f"{trace.name}: belief tracking exceeded {MAX_PAIR_CHECKS} state-pair checks (no verdict)"
                    )
                if domain_tv._eval_a(a_obj.guard, s_, None):
                    continue
                guard_false_seen = True
                j = index.get(_state_key(s_, names))
                if j is not None:
                    step_edges.append((i, j, (REJECTED,)))
            if not step_edges:
                if not guard_false_seen:
                    reason = REASON_REJECTION_GUARD_TRUE
                    detail = (f"`{act_label}` was rejected at step {t}, but its guard holds in every abstract state of "
                              f"step {t - 1} (the spec would apply it)")
                else:
                    reason = REASON_REJECTED_STATE_CHANGED
                    detail = f"`{act_label}` was rejected at step {t}, but the abstract state changed"
                return fail(reason, t, detail, observed=image, prev=prev_b, cands=None)
            live = sorted({j for _, j, _ in step_edges})
            remap = {j: k for k, j in enumerate(live)}
            beliefs.append([cands[j] for j in live])
            edges.append([(i, remap[j], labels) for i, j, labels in step_edges])
        else:
            prev_b = beliefs[-1]
            stutter_ok = obs.rank is None or (rank_val is not None and prev_rank is not None and rank_val < prev_rank)
            step_edges: list[tuple[int, int, tuple[str, ...]]] = []
            guard_seen = False
            rank_blocked = False
            for i, s in enumerate(prev_b):
                if act is not None:
                    a_obj = actions[act]
                    if not domain_tv._eval_a(a_obj.guard, s, None):
                        continue
                    guard_seen = True
                enabled = None
                for j, c in enumerate(cands):
                    pair_budget[0] -= 1
                    if pair_budget[0] < 0:
                        raise runner.XiryuError(
                            f"{trace.name}: belief tracking exceeded {MAX_PAIR_CHECKS} state-pair checks (no verdict)"
                        )
                    same = s == c
                    labels: list[str] = []
                    if act is not None:
                        a_obj = actions[act]
                        if domain_tv._eval_a(a_obj.effect, s, c) and all(
                            domain_tv._eval_a(tr, s, c, action=act) for tr in spec.transitions
                        ):
                            labels.append(act)
                    else:
                        if same:
                            labels.append(STUTTER)
                        if spec.actions:
                            if enabled is None:
                                enabled = [a for a in spec.actions if domain_tv._eval_a(a.guard, s, None)]
                            for a in enabled:
                                if domain_tv._eval_a(a.effect, s, c) and all(
                                    domain_tv._eval_a(tr, s, c, action=a.name) for tr in spec.transitions
                                ):
                                    labels.append(a.name)
                        elif not same and all(domain_tv._eval_a(tr, s, c) for tr in spec.transitions):
                            labels.append(TRANS)
                    if labels and same and not stutter_ok:
                        # StutterDecreases: an abstract-image-preserving step must decrease `rank`.
                        rank_blocked = True
                        continue
                    if labels:
                        step_edges.append((i, j, tuple(labels)))
            if not step_edges:
                if act is not None and not guard_seen:
                    reason, detail = REASON_GUARD_FALSE, f"action `{act_label}` guard is false in every abstract state of step {t - 1}"
                elif rank_blocked:
                    reason = REASON_STUTTER_NOT_DECREASING
                    detail = (f"step {t - 1} -> {t} leaves the abstract state unchanged but rank does not decrease "
                              f"({prev_rank} -> {rank_val})")
                elif act is not None:
                    reason, detail = REASON_EFFECT_MISMATCH, f"step {t - 1} -> {t} does not match `{act_label}` effect, auto-frame, or `trans`"
                else:
                    reason, detail = REASON_NO_MATCHING_TRANSITION, f"step {t - 1} -> {t} is neither an abstract stutter nor any action/`trans` step"
                return fail(reason, t, detail, observed=image, prev=prev_b, cands=cands, stutter_ok=stutter_ok)
            live = sorted({j for _, j, _ in step_edges})
            remap = {j: k for k, j in enumerate(live)}
            beliefs.append([cands[j] for j in live])
            edges.append([(i, remap[j], labels) for i, j, labels in step_edges])

        step_info.append({
            "index": t,
            "action": act_label,
            "outcome": outcome,
            "observed": image,
            "ghost": ghost,
            "rank": rank_val,
            "belief_size": len(beliefs[-1]),
            # Internal (emitted `.xry`) names, never converted for display: what `trace attest` reads.
            "internal": {"action": act},
        })
        prev_raw, prev_ghost, prev_rank = raw, ghost, rank_val

    # Backward pruning: keep only belief states / edges lying on a complete explanation of the trace.
    alive: list[set[int]] = [set() for _ in range(n)]
    alive[n - 1] = set(range(len(beliefs[n - 1])))
    alive_edges: list[list[tuple[int, int, tuple[str, ...]]]] = [[] for _ in range(n)]
    for t in range(n - 1, 0, -1):
        alive_edges[t] = [e for e in edges[t] if e[1] in alive[t]]
        alive[t - 1] = {e[0] for e in alive_edges[t]}

    for t in range(n):
        info = step_info[t]
        info["abstract"] = dict(beliefs[t][next(iter(alive[t]))]) if len(alive[t]) == 1 else None
        info["explained_belief_size"] = len(alive[t])
        if t == 0:
            info["explanations"] = []
            info["certain_label"] = None
        else:
            label_sets = {e[2] for e in alive_edges[t]}
            all_labels = sorted({lab for ls in label_sets for lab in ls})
            info["explanations"] = all_labels
            info["certain_label"] = next(iter(label_sets))[0] if len(label_sets) == 1 and len(next(iter(label_sets))) == 1 else None
        info["internal"]["explanations"] = list(info["explanations"])
        info["internal"]["certain_label"] = info["certain_label"]

    result_status, reason, failed, diag = "CONFORMS", None, None, None
    property_warnings: list[dict[str, Any]] = []
    if check_properties and spec.forbids:
        # Direct check of the spec's `forbid` / `invariant` lines (their disjunction) on the explanations:
        # the trace violates a property when every complete explanation (a path through the pruned
        # belief graph) passes through a forbidden state.
        def bad_forbids(st: dict[str, Any]) -> list[str]:
            return [render_ast(f) for f in spec.forbids if domain_tv._eval_a(f, st, None)]

        bad_at = [{k: bad_forbids(beliefs[t][k]) for k in alive[t]} for t in range(n)]
        clean = {k for k in alive[0] if not bad_at[0][k]}
        first_dead = 0 if not clean else None
        for t in range(1, n):
            if first_dead is not None:
                break
            clean = {j for i, j, _ in alive_edges[t] if i in clean and not bad_at[t][j]}
            if not clean:
                first_dead = t
        if first_dead is not None:
            t = first_dead
            hit = sorted({f for k in alive[t] for f in bad_at[t][k]})
            result_status, reason, failed = "PROPERTY_VIOLATED", REASON_FORBID_REACHED, t
            diag = {"detail": (f"every explanation of steps 0..{t} passes through a state satisfying a "
                               f"`forbid` / negated `invariant` (at step {t}: {'; '.join(hit) or 'earlier step'})"),
                    "item": hit[0] if hit else None, "action": trace.steps[t][1], "observed": proj[t][0],
                    "prev_belief_size": None, "prev_belief_sample": None, "outcome": outs[t],
                    "explanation_sample": _sample([beliefs[t][k] for k in sorted(alive[t])])}
        else:
            for t in range(n):
                hits = [k for k in alive[t] if bad_at[t][k]]
                if hits:
                    texts = sorted({f for k in hits for f in bad_at[t][k]})
                    property_warnings.append({"step": t, "forbid": " | ".join(texts),
                                              "detail": f"{len(hits)} of {len(alive[t])} explanations satisfy a forbid"})

    return {
        "_proj": proj,
        "_xacts": xacts,
        "_outs": outs,
        "trace": trace.name,
        "partition": trace.partition,
        "status": result_status,
        "reason_code": reason,
        "failed_step": failed,
        "failing_prefix_length": None if failed is None else failed + 1,
        "diagnostic": diag,
        "property_warnings": property_warnings,
        "steps": step_info,
    }


# ------------------------------------------------------------------ Near-miss diagnostics
MAX_NEAR_MISS_PAIRS = 20_000


def render_ast(node) -> str:
    """Readable text of a `.xry` boolean AST (emitted names for a `.dsl` spec)."""
    if isinstance(node, bc.BoolConst):
        return "true" if node.value else "false"
    if isinstance(node, bc.LitNode):
        name, val = node.atom
        ref = f"next.{name}" if node.is_next else name
        if val is None:
            return ref if node.positive else f"not {ref}"
        return f"{ref} {'==' if node.positive else '!='} {val}"
    if isinstance(node, bc.ActionTaken):
        return f"{'' if node.positive else 'not '}taken({node.name})"
    if isinstance(node, bc.NotNode):
        return f"not ({render_ast(node.sub)})"
    if isinstance(node, bc.AndNode):
        return " and ".join(f"({render_ast(x)})" if isinstance(x, (bc.OrNode, bc.ImpNode, bc.IffNode)) else render_ast(x) for x in node.items)
    if isinstance(node, bc.OrNode):
        return " or ".join(f"({render_ast(x)})" if isinstance(x, (bc.AndNode, bc.ImpNode, bc.IffNode)) else render_ast(x) for x in node.items)
    if isinstance(node, bc.ImpNode):
        return f"({render_ast(node.lhs)}) -> ({render_ast(node.rhs)})"
    if isinstance(node, bc.IffNode):
        return f"({render_ast(node.lhs)}) {'!=' if node.negated else '=='} ({render_ast(node.rhs)})"
    return repr(node)


def _conjuncts(node) -> list:
    if isinstance(node, bc.AndNode):
        return [c for x in node.items for c in _conjuncts(x)]
    return [node]


def _effect_core(a: bc.Action):
    """The written effect without the automatic frame (`effect` = AND(written, unchanged(frame)) when framed)."""
    if a.frame_vars and isinstance(a.effect, bc.AndNode) and len(a.effect.items) == 2:
        return a.effect.items[0]
    return a.effect


def near_miss(spec: bc.Spec, prev: list[dict[str, Any]], cands: list[dict[str, Any]], act: str | None,
              stutter_ok: bool) -> dict[str, Any] | None:
    """The closest admissible-looking step: over (belief state, candidate, action) the fewest failing
    guard / effect / frame / `trans` conjuncts.  Diagnostic only; it never affects a verdict."""
    acts = [a for a in spec.actions if act is None or a.name == act]
    if not acts:
        return None
    best: tuple | None = None
    budget = MAX_NEAR_MISS_PAIRS
    truncated = False
    for s_ in prev[:MAX_REPORTED_BELIEF]:
        for a in acts:
            g_fail = [render_ast(g) for g in _conjuncts(a.guard) if not domain_tv._eval_a(g, s_, None)]
            core = _conjuncts(_effect_core(a))
            for c in cands:
                budget -= 1
                if budget < 0:
                    truncated = True
                    break
                e_fail = [render_ast(e) for e in core if not domain_tv._eval_a(e, s_, c)]
                f_fail = [v for v in a.frame_vars if s_[v] != c[v]]
                t_fail = [render_ast(t_) for t_ in spec.transitions if not domain_tv._eval_a(t_, s_, c, action=a.name)]
                blocked = 1 if (s_ == c and not stutter_ok) else 0
                score = len(g_fail) + len(e_fail) + len(f_fail) + len(t_fail) + blocked
                if best is None or score < best[0]:
                    best = (score, a.name, s_, c, g_fail, e_fail, f_fail, t_fail, blocked)
            if truncated:
                break
        if truncated:
            break
    if best is None:
        return None
    score, name, s_, c, g_fail, e_fail, f_fail, t_fail, blocked = best
    return {
        "action": name,
        "mismatches": score,
        "from": dict(s_),
        "to": dict(c),
        "failing_guard": g_fail,
        "failing_effect": e_fail,
        "frame_violations": f_fail,
        "failing_trans": t_fail,
        "stutter_without_rank_decrease": bool(blocked),
        "searched": "truncated" if truncated else "complete over the reported belief sample",
    }


# ------------------------------------------------------------------ Reachable abstract transitions
class _ReachBudget(Exception):
    pass


def _domain_values(d: bc.Decl) -> tuple:
    return (False, True) if d.kind == "bool" else tuple(d.values)


def reachable_transitions(spec: bc.Spec, budget: int = MAX_REACH_WORK) -> tuple[set[tuple], set[tuple]] | None:
    """All abstract states reachable from `init` and all abstract transitions `(s, s')` out of them.

    A transition is what a trace step may be explained by apart from a stutter (see `_check_one_trace`):
    an action whose guard holds in `s` and whose effect (with the automatic frame) and `trans` lines
    hold on `(s, s')`, or, for a spec without actions, `s' != s` with `trans`.  Every state satisfies
    the spec's `assume` / `rule` lines.  The search is unbounded (not limited to `steps`); it returns
    None when it needs more than `budget` candidate evaluations (no denominator is invented)."""
    names = tuple(d.name for d in spec.decls)
    doms = {d.name: _domain_values(d) for d in spec.decls}
    user_rules = tuple(spec.rules[bc.domain_expr_count(spec):])
    work = [budget]

    def spend() -> None:
        work[0] -= 1
        if work[0] < 0:
            raise _ReachBudget

    def legal(st: dict[str, Any]) -> bool:
        return all(domain_tv._eval_a(r, st, None) for r in user_rules)

    try:
        frontier: list[dict[str, Any]] = []
        seen: set[tuple] = set()
        for combo in itertools.product(*(doms[n] for n in names)):
            spend()
            st = dict(zip(names, combo))
            if legal(st) and all(domain_tv._eval_a(e, st, None) for e in spec.inits):
                seen.add(combo)
                frontier.append(st)
        trans: set[tuple] = set()
        while frontier:
            s = frontier.pop()
            sk = _state_key(s, names)
            succ: list[tuple[dict[str, Any], str | None]] = []
            if spec.actions:
                for a in spec.actions:
                    spend()
                    if not domain_tv._eval_a(a.guard, s, None):
                        continue
                    frame = set(a.frame_vars)
                    mod = [n for n in names if n not in frame]
                    for combo in itertools.product(*(doms[m] for m in mod)):
                        spend()
                        c = dict(s)
                        c.update(zip(mod, combo))
                        if domain_tv._eval_a(a.effect, s, c) and all(
                            domain_tv._eval_a(tr, s, c, action=a.name) for tr in spec.transitions
                        ):
                            succ.append((c, a.name))
            else:
                for combo in itertools.product(*(doms[n] for n in names)):
                    spend()
                    c = dict(zip(names, combo))
                    if c != s and all(domain_tv._eval_a(tr, s, c) for tr in spec.transitions):
                        succ.append((c, None))
            for c, _ in succ:
                if not legal(c):
                    continue
                ck = _state_key(c, names)
                trans.add((sk, ck))
                if ck not in seen:
                    seen.add(ck)
                    frontier.append(c)
        return seen, trans
    except _ReachBudget:
        return None


# ------------------------------------------------------------------ Non-conformance certificate
CERT_REASONS = frozenset({
    REASON_INIT_VIOLATED,
    REASON_ASSUME_VIOLATED,
    REASON_GUARD_FALSE,
    REASON_EFFECT_MISMATCH,
    REASON_NO_MATCHING_TRANSITION,
    REASON_STUTTER_NOT_DECREASING,
    REASON_REJECTION_GUARD_TRUE,
    REASON_REJECTED_STATE_CHANGED,
})


def _stutter_ok(obs: ObsConfig, proj: list[tuple[dict[str, Any], int | None]], t: int) -> bool:
    """Whether step t-1 -> t may leave the abstract state unchanged (StutterDecreases)."""
    if obs.rank is None:
        return True
    prev_r, cur_r = proj[t - 1][1], proj[t][1]
    return prev_r is not None and cur_r is not None and cur_r < prev_r


def prefix_cnf(
    spec: bc.Spec,
    obs: ObsConfig,
    proj: list[tuple[dict[str, Any], int | None]],
    xacts: list[str | None],
    length: int,
    *,
    check_init: bool,
    outs: list[str] | None = None,
) -> bc.CompiledCNF:
    """CNF that is satisfiable iff abstract states s_0..s_{length-1} explain the first `length` steps.

    s_t agrees with the projected observation of step t on every mapped variable (hidden variables
    are free), satisfies the spec's rules (and `init` at t = 0 unless `check_init` is false), and each
    step s_{t-1} -> s_t is admissible exactly as in `_check_one_trace`: the labelled action (guard,
    effect with frame, `trans`), or, unlabelled, an abstract stutter or some action (for a spec
    without actions: `s' != s` and `trans`); with a rank that does not decrease, `s' == s` is excluded.
    """
    if length < 1 or length > len(proj):
        raise runner.XiryuError(f"trace refine: certificate prefix length {length} out of range (no verdict)")
    decls = {d.name: d for d in spec.decls}
    names = [d.name for d in spec.decls]
    atoms = spec.atoms
    width = len(atoms)
    slot = {a: i for i, a in enumerate(atoms)}
    clauses: list[list[int]] = []

    def var_id(t: int, atom) -> int:
        return t * width + slot[atom] + 1

    def lit_id(t: int, lit) -> int:
        vid = var_id(t + 1 if lit.is_next else t, lit.atom)
        return vid if lit.positive else -vid

    def act_id(t: int, node) -> int:
        raise runner.XiryuError("trace refine: action reference in a step formula (no verdict)")

    emitter = bc._CNFEmitter(length * width + 1, lit_id, act_id, clauses)

    def assert_ast(ast, t: int) -> None:
        emitter.emit_implies([], bc._to_nnf(ast, False), t)

    for t in range(length):
        for d in spec.decls:
            if d.kind == "bool":
                continue
            ids = [var_id(t, (d.name, v)) for v in d.values]
            clauses.append(list(ids))
            for i in range(len(ids)):
                for j in range(i + 1, len(ids)):
                    clauses.append([-ids[i], -ids[j]])
        for r in spec.rules:
            assert_ast(r, t)
        image = proj[t][0]
        for vname, val in image.items():
            if decls[vname].kind == "bool":
                vid = var_id(t, (vname, None))
                clauses.append([vid if val else -vid])
            else:
                clauses.append([var_id(t, (vname, val))])
    if check_init:
        for e in spec.inits:
            assert_ast(e, 0)
    same = bc._make_unchanged(names, decls)
    for t in range(1, length):
        act = xacts[t]
        if outs is not None and outs[t] == "rejected":
            # Rejected request: guard false in s, abstract state unchanged, no rank obligation.
            a = next(x for x in spec.actions if x.name == act)
            assert_ast(bc._make_and((bc._neg_ast(a.guard), same)), t - 1)
            continue
        if act is not None:
            a = next(x for x in spec.actions if x.name == act)
            step = bc._make_and((a.guard, a.effect, *spec.transitions))
        elif spec.actions:
            step = bc.OrNode((same, *(bc._make_and((a.guard, a.effect, *spec.transitions)) for a in spec.actions)))
        else:
            step = bc.OrNode((same, bc._make_and((bc._neg_ast(same), *spec.transitions))))
        assert_ast(step, t - 1)
        if not _stutter_ok(obs, proj, t):
            assert_ast(bc._neg_ast(same), t - 1)
    return bc.CompiledCNF(
        steps=length - 1,
        decls=spec.decls,
        atoms=atoms,
        num_vars=emitter.next_id - 1,
        clauses=clauses,
    )


def _replay_explanation(
    spec: bc.Spec,
    obs: ObsConfig,
    proj: list[tuple[dict[str, Any], int | None]],
    xacts: list[str | None],
    states: list[dict[str, Any]],
    *,
    check_init: bool,
    outs: list[str] | None = None,
) -> str | None:
    """Re-check a decoded SAT model with the concrete evaluator; returns a problem or None."""
    user_rules = tuple(spec.rules[bc.domain_expr_count(spec):])
    actions = {a.name: a for a in spec.actions}
    for t, st in enumerate(states):
        if any(st[k] != v for k, v in proj[t][0].items()):
            return f"state {t} disagrees with the observation"
        if not all(domain_tv._eval_a(r, st, None) for r in user_rules):
            return f"state {t} violates a rule"
    if check_init and not all(domain_tv._eval_a(e, states[0], None) for e in spec.inits):
        return "state 0 violates init"
    for t in range(1, len(states)):
        s, c = states[t - 1], states[t]
        same = s == c
        if outs is not None and outs[t] == "rejected":
            if not same or domain_tv._eval_a(actions[xacts[t]].guard, s, None):
                return f"rejected step {t} is not admissible"
            continue
        if same and not _stutter_ok(obs, proj, t):
            return f"step {t} repeats the state without a rank decrease"

        def fires(a: bc.Action) -> bool:
            return (
                domain_tv._eval_a(a.guard, s, None)
                and domain_tv._eval_a(a.effect, s, c)
                and all(domain_tv._eval_a(tr, s, c, action=a.name) for tr in spec.transitions)
            )

        if xacts[t] is not None:
            ok = fires(actions[xacts[t]])
        elif spec.actions:
            ok = same or any(fires(a) for a in spec.actions)
        else:
            ok = same or all(domain_tv._eval_a(tr, s, c) for tr in spec.transitions)
        if not ok:
            return f"step {t} is not admissible"
    return None


def _certify_unsat(compiled: bc.CompiledCNF) -> tuple[bytes, bytes]:
    """(CNF bytes, DRAT proof bytes) after `xiryu-kernel` accepted the proof for exactly these CNF
    bytes (read from stdin, as in `runner._solve_and_certify`).  Any other outcome raises (exit 2)."""
    data = runner._dimacs(compiled)
    with runner._private_dir() as tmp:
        cnf_path = tmp / "problem.cnf"
        drat_path = tmp / "proof.drat"
        cnf_path.write_bytes(data)
        code, out, err = runner._run_tool(
            [runner.find_cadical(), "--no-binary", str(cnf_path), str(drat_path)], "CaDiCaL", runner.SolverError
        )
        if code == 10:
            raise runner.XiryuError(
                "trace refine: the certificate CNF is satisfiable although the belief set is empty "
                "(encoder/checker disagreement; no certificate, no verdict)"
            )
        if code != 20:
            msg = runner._last_line(err, out)
            raise runner.SolverError(f"CaDiCaL exited with code {code}" + (f": {msg}" if msg else ""))
        if not drat_path.is_file():
            raise runner.SolverError("CaDiCaL answered UNSAT but wrote no proof file; no certificate")
        proof = drat_path.read_bytes()
    kernel = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
    with runner._private_dir() as tmp:
        drat_path = tmp / "proof.drat"
        drat_path.write_bytes(proof)
        code, _out, err = runner._run_tool([kernel, "-", str(drat_path)], "xiryu-kernel", input_bytes=data)
    if code != 0:
        raise runner.XiryuError(
            f"trace refine: xiryu-kernel did not accept the non-conformance proof (exit {code}): "
            f"{runner._last_line(err)}; no certificate"
        )
    return data, proof


def certify_failure(
    spec: bc.Spec,
    obs: ObsConfig,
    result: dict[str, Any],
    *,
    check_init: bool,
    out_dir: Path,
    stem: str,
) -> dict[str, Any]:
    """Kernel-checked DRAT certificate that the failing prefix of a REFINEMENT_VIOLATED trace has no
    explanation (the belief set is empty).  Files are written only after the kernel accepted them."""
    reason = result["reason_code"]
    if result["status"] != "REFINEMENT_VIOLATED" or reason not in CERT_REASONS:
        return {"status": "NOT_APPLICABLE", "detail": f"no belief-set certificate for {reason or result['status']}"}
    proj, xacts, outs = result["_proj"], result["_xacts"], result["_outs"]
    length = result["failing_prefix_length"]
    if len(proj) != length:
        raise runner.XiryuError("trace refine: failing prefix and projections disagree (no certificate)")
    cross_check = "none (prefix of length 1)"
    if length >= 2:
        # The one-step-shorter prefix has a non-empty belief set: its CNF must be satisfiable, and
        # the decoded states must replay as an explanation (guards the encoder against over-constraint).
        shorter = prefix_cnf(spec, obs, proj, xacts, length - 1, check_init=check_init, outs=outs)
        status, trace, _loop, _detail = runner._solve_and_certify(shorter)
        if status != "SAT" or trace is None:
            raise runner.XiryuError(
                f"trace refine: the explainable prefix of length {length - 1} encodes as {status} "
                "(encoder/checker disagreement; no certificate)"
            )
        problem = _replay_explanation(spec, obs, proj, xacts, trace, check_init=check_init, outs=outs)
        if problem is not None:
            raise runner.XiryuError(f"trace refine: certificate cross-check replay failed ({problem}); no certificate")
        cross_check = f"prefix of length {length - 1} is satisfiable and its model replays as an explanation"
    compiled = prefix_cnf(spec, obs, proj, xacts, length, check_init=check_init, outs=outs)
    data, proof = _certify_unsat(compiled)
    cnf_path = out_dir / f"{stem}.cnf"
    drat_path = out_dir / f"{stem}.drat"
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        cnf_path.write_bytes(data)
        drat_path.write_bytes(proof)
    except OSError as e:
        raise runner.XiryuError(f"cannot write certificate to {out_dir}: {e.strerror or e}") from e
    return {
        "status": "KERNEL_ACCEPTED",
        "claim": (
            f"no sequence of abstract states explains steps 0..{length - 1} "
            f"(UNSAT of the prefix encoding; DRAT proof accepted by xiryu-kernel)"
        ),
        "cnf": str(cnf_path),
        "drat": str(drat_path),
        "prefix_length": length,
        "num_vars": compiled.num_vars,
        "num_clauses": len(compiled.clauses),
        "cross_check": cross_check,
        "trusted": "xiryu-kernel (DRAT check); the CNF encoding and projection are untrusted Python",
    }


# ------------------------------------------------------------------ Driver / report
def _load_spec(spec_text: str, base_dir: Path | None, source_name: str | None,
               command: str | None = None) -> bc.Spec:
    """`command`: a caller that does not handle `map` / `set` yet (Issue #119) names itself here and
    such a spec is refused (exit 2).  Serial `trace refine` and `trace attest` pass None."""
    spec = rust_bridge.parse_spec_rust(spec_text, base_dir, source_name)
    if command is not None:
        bc.reject_maps(spec, command)
    return spec


def _load_declarative_input(spec_path: Path, domain: str) -> tuple[bc.Spec, Any]:
    """A declarative `.dsl` spec as `refine --domain` loaded it (moved from the removed `refine.py`, Issue #137
    P2b): the emitted `.xry`, accepted only if the 1-step translation validation passes (else exit 2)."""
    import declarative_domain as dd
    import domain_engine

    text = runner._read_input(spec_path)
    schema = dd.resolve_declarative_schema(domain, "refine --domain")
    base_dir, _ = runner.include_base(spec_path)
    decl_spec = dd.parse_declarative_spec(schema, text, base_dir=base_dir, source_name=str(spec_path))
    xry_text = dd.emit_xry(decl_spec)
    parsed_xry = rust_bridge.parse_spec_rust(xry_text, source_name=str(spec_path))
    sem_obj = dd.build_semantics(decl_spec)
    sem_b = domain_tv.parse_semantics(sem_obj)
    tv = domain_tv.validate_translation(sem_b, parsed_xry)
    if tv.status == domain_tv.TV_FAIL:
        raise domain_engine.DomainMismatchError(
            f"DOMAIN MISMATCH: 1-step translation validation failed on {spec_path} "
            f"(declarative domain '{schema.name}'): {tv.reason}"
        )
    if tv.status != domain_tv.TV_PASS:
        raise runner.XiryuError(f"translation validation did not complete on {spec_path}: {tv.reason}")
    return parsed_xry, decl_spec


def load_declarative_spec(spec_path: Path, domain: str) -> tuple[bc.Spec, Any]:
    """`.dsl` upper spec: the declarative engine's `.xry` emission, gated by its kernel-certified
    1-step translation validation exactly as in `refine --domain` (TV failure or no TV result: exit 2)."""
    import declarative_domain as dd

    dd.resolve_declarative_schema(domain, "trace refine --domain")  # names this command in its errors
    spec, decl_spec = _load_declarative_input(spec_path, domain)
    if spec.mode == "bmc" and spec.steps == 0:
        # With `steps 0` the 1-step TV skips the step relation (no step is ever taken in that BMC
        # run), but a trace has steps: checking it against an unvalidated step relation could
        # report CONFORMS for a translation that disagrees with the domain.  Fail closed.
        raise runner.XiryuError(
            f"trace refine --domain: {spec_path} has `steps 0`, so its translation validation does not "
            "cover the step relation a trace needs; use `steps >= 1` (no verdict)"
        )
    return spec, decl_spec


def _assert_no_action_refs(spec: bc.Spec) -> None:
    # `trans` lines are evaluated with the step's action name in trace refine and without it in
    # `refine` / `trace check`.  The `.xry` grammar cannot reference an action in `trans`, so the
    # three agree; should that ever change, refuse instead of silently diverging.
    for tr in spec.transitions:
        if domain_tv._has_action_taken(tr):
            raise runner.XiryuError("trace refine: `trans` line references an action; not supported (no verdict)")


def check_traces(
    spec_text: str,
    obs_text: str,
    traces: list[tuple[str, str]],
    *,
    base_dir: Path | None = None,
    source_name: str | None = None,
    obs_name: str = "obs",
    jsonl: bool = False,
    check_init: bool = True,
    require_action_coverage: bool = False,
    domain: str | None = None,
    spec_path: Path | None = None,
    certificate_dir: Path | None = None,
    reach_budget: int = MAX_REACH_WORK,
    strict_obs: bool = False,
    check_properties: bool = False,
) -> dict[str, Any]:
    """Check raw-JSON traces `[(name, text), ...]` against `.xry` `spec_text` through `obs_text`.

    With `domain`, the spec is the declarative `.dsl` at `spec_path` (`spec_text` is ignored)."""
    if not traces:
        raise runner.XiryuError("trace refine needs at least one trace")
    naming: _Naming | None = None
    if domain is not None:
        if spec_path is None:
            raise runner.XiryuError("trace refine --domain needs the spec path")
        spec, decl_spec = load_declarative_spec(spec_path, domain)
        naming = _Naming(decl_spec, spec)
    else:
        spec = _load_spec(spec_text, base_dir, source_name)
        # Same fail-closed `#:` annotation validation as `trace check` (malformed annotations exit 2).
        annotation_reader._read_validated_xry_annotations(spec, spec_text, base_dir, source_name)
    _assert_no_action_refs(spec)
    # Exit conversion of the report: `.dsl` names, or the public names of a `.xry` spec with maps.
    disp: _Naming | _PublicNames | None = naming if naming is not None else (
        _PublicNames(spec) if spec.public_names else None)
    obs = load_obs(obs_text, spec, obs_name, naming)
    findings = list(obs.audit)
    if strict_obs:
        bad = [f for f in findings if f["severity"] == "warning"]
        if bad:
            raise ObsError(
                f"{obs_name}: rejected by --strict-obs: " + "; ".join(f"{f['code']}: {f['detail']}" for f in bad)
            )
    parsed: list[_RawTrace] = []
    for name, text in traces:
        raw_trace = parse_raw_trace(text, name, jsonl=jsonl, partitioned=obs.partition_by is not None)
        parsed.extend(split_partitions(raw_trace, obs.partition_by) if obs.partition_by is not None else [raw_trace])
    leaves = {"read": 0, "ignored": 0, "unmapped": 0}
    results = [
        _check_one_trace(spec, obs, tr, check_init=check_init, naming=naming,
                         check_properties=check_properties, leaves=leaves)
        for tr in parsed
    ]
    if leaves["ignored"] > leaves["read"]:
        findings.append({"code": "EXCESSIVE_IGNORE", "severity": "warning",
                         "detail": f"{leaves['ignored']} JSON leaf values were covered only by `ignore`, "
                                   f"more than the {leaves['read']} read by a mapping"})
    if strict_obs:
        bad = [f for f in findings[len(obs.audit):] if f["severity"] == "warning"]
        if bad:
            raise runner.XiryuError(
                f"{obs_name}: rejected by --strict-obs: " + "; ".join(f"{f['code']}: {f['detail']}" for f in bad)
            )

    if certificate_dir is not None:
        for i, res in enumerate(results):
            if res["status"] == "REFINEMENT_VIOLATED":
                res["certificate"] = certify_failure(
                    spec, obs, res, check_init=check_init, out_dir=certificate_dir, stem=f"trace{i}"
                )

    action_names = [a.name for a in spec.actions]
    certain: set[str] = set()
    possible: set[str] = set()
    rejected_acts: set[str] = set()
    stutter_steps = 0
    rejected_steps = 0
    abs_states: set[tuple] = set()
    abs_trans: set[tuple] = set()
    names = tuple(d.name for d in spec.decls)
    max_depth = 0
    for res in results:
        if res["status"] not in ("CONFORMS", "PROPERTY_VIOLATED"):
            continue
        prev_abs = None
        depth = 0
        for info in res["steps"]:
            lab = info["certain_label"]
            if lab is not None and lab not in (STUTTER, TRANS, REJECTED):
                certain.add(lab)
            if lab == STUTTER:
                stutter_steps += 1
            if lab == REJECTED:
                rejected_steps += 1
                rejected_acts.add(res["_xacts"][info["index"]])
            if info["index"] > 0 and not set(info["explanations"]) <= {STUTTER, REJECTED}:
                depth += 1  # may be a non-stutter abstract step
            possible.update(x for x in info["explanations"] if x not in (STUTTER, TRANS, REJECTED))
            cur_abs = info["abstract"]
            if cur_abs is not None:
                abs_states.add(_state_key(cur_abs, names))
                if prev_abs is not None and lab is not None and lab not in (STUTTER, REJECTED):
                    abs_trans.add((_state_key(prev_abs, names), _state_key(cur_abs, names)))
            prev_abs = cur_abs
        max_depth = max(max_depth, depth)
    uncovered = [a for a in action_names if a not in certain]

    reach = reachable_transitions(spec, reach_budget)
    if reach is None:
        trans_cov: dict[str, Any] = {
            "reachable_abstract_states": None,
            "reachable_transitions": None,
            "transitions_covered": None,
            "transition_coverage_ratio": None,
            "transitions_outside_reachable": None,
            "reachable_transitions_note": (
                f"not computed: the reachable state space needs more than {reach_budget} candidate "
                "evaluations; the ratio is unavailable (only the observed count is reported)"
            ),
        }
    else:
        r_states, r_trans = reach
        covered_t = abs_trans & r_trans
        outside = len(abs_trans) - len(covered_t)
        if check_init and outside:
            # Every certain step of a conforming trace starting in `init` is a reachable transition.
            raise runner.XiryuError(
                f"trace refine: {outside} observed transition(s) lie outside the computed reachable "
                "transitions (internal disagreement; no verdict)"
            )
        trans_cov = {
            "reachable_abstract_states": len(r_states),
            "reachable_transitions": len(r_trans),
            "transitions_covered": len(covered_t),
            "transition_coverage_ratio": (round(len(covered_t) / len(r_trans), 4) if r_trans else None),
            "transitions_outside_reachable": outside,
            "reachable_transitions_note": (
                "denominator: distinct (s, s') action/`trans` steps from abstract states reachable from `init` "
                "under `assume`/`rule` (unbounded, not limited to `steps`); numerator: those that are the "
                "certain explanation of a step between uniquely determined states"
            ),
        }

    def act_out(a: str) -> str:
        return disp.act(a) if disp is not None else a

    coverage = {
        "actions_total": len(action_names),
        "actions_covered": [act_out(a) for a in action_names if a in certain],
        "actions_possibly_covered": [act_out(a) for a in action_names if a in possible and a not in certain],
        "actions_uncovered": [act_out(a) for a in uncovered],
        "stutter_steps": stutter_steps,
        "rejected_steps": rejected_steps,
        "actions_rejected": [act_out(a) for a in action_names if a in rejected_acts],
        "distinct_abstract_states": len(abs_states),
        "distinct_abstract_transitions": len(abs_trans),
        **trans_cov,
        "counted_over": (
            "traces that refine the spec (CONFORMS, or PROPERTY_VIOLATED under --check-properties); an action counts "
            "as covered only where it is the unique explanation of a step; rejected steps count only as negative coverage"
        ),
    }

    warnings = [f"{f['code']}: {f['detail']}" for f in findings if f["severity"] == "warning"]
    premises: dict[str, Any] = {
        "spec_mode": spec.mode,
        "spec_steps": spec.steps,
        "spec_properties": (
            ("checked on the explained states of these traces only (--check-properties); for other runs "
             if check_properties else "not checked by trace refine: ")
            + "the spec's forbid/invariant carry over to the implementation only if `xiryu check` on this "
            "spec returns VERIFIED (refinement transitivity)"
        ),
        "max_abstract_depth_upper_bound": max_depth,
        "properties_checked_on_traces": bool(check_properties),
    }
    if not check_init:
        premises["depth_note"] = "--no-check-init: traces may start in a non-initial state, so the depth says nothing about the bmc bound"
        warnings.append("UNCHECKED_START: --no-check-init; the traces are not established as runs from `init`, "
                        "so the spec's verified properties (and its bmc bound) do not transfer to them")
    elif spec.mode == "bmc" and max_depth > spec.steps:
        warnings.append(
            f"BMC_BOUND_EXCEEDED: a trace may take up to {max_depth} abstract (non-stutter) steps, more than the "
            f"spec's `steps {spec.steps}`; a bmc VERIFIED result does not cover the states after step {spec.steps}"
        )
    for res in results:
        for w in res.get("property_warnings", []):
            forbid = disp.text(w["forbid"]) if disp is not None else w["forbid"]
            warnings.append(f"FORBID_POSSIBLE: {res['trace']} step {w['step']}: {w['detail']} `{forbid}`")

    for res in results:
        res.pop("_proj", None)
        res.pop("_xacts", None)
        res.pop("_outs", None)
        if disp is not None:
            _display_result(res, disp)

    statuses = [r["status"] for r in results]
    if "INVALID_TRACE" in statuses:
        status, code = "INVALID_TRACE", 5
    elif "REFINEMENT_VIOLATED" in statuses:
        status, code = "REFINEMENT_VIOLATED", 1
    elif "PROPERTY_VIOLATED" in statuses:
        status, code = "PROPERTY_VIOLATED", 1
    elif require_action_coverage and uncovered:
        status, code = "COVERAGE_INSUFFICIENT", 3
    else:
        status, code = "CONFORMS", 0

    report = {
        "schema": SCHEMA_VERSION,
        "status": status,
        "exit_code": code,
        "assurance": "dynamic conformance of the observed traces only; not a proof",
        "check_init": bool(check_init),
        "hidden": [disp.var_display[h] for h in obs.hidden] if disp is not None else list(obs.hidden),
        "ghosts": [g.name for g in obs.ghosts],
        "rank": obs.rank is not None,
        "require_action_coverage": bool(require_action_coverage),
        "assurance_warnings": warnings,
        "premises": premises,
        "obs_audit": {"findings": findings, "leaf_values": leaves, "strict": bool(strict_obs)},
        "partition_by": obs.partition_by[3] if obs.partition_by is not None else None,
        "coverage": coverage,
        "traces": results,
    }
    if domain is not None:
        report["spec_domain"] = domain
    n_steps = sum(len(r["steps"]) for r in results)
    report["scope"] = (
        f"{len(results)} observed trace(s) ({n_steps} explained steps) through the obs.toml projection, "
        "not a proof about other runs"
    )
    report["unmodeled"] = (
        "runs other than these traces, implementation state not read by obs.toml, interleavings between "
        "partitions, the spec's own properties (see premises)"
    )
    return report


def _display_result(res: dict[str, Any], naming: "_Naming | _PublicNames") -> None:
    """Rewrite emitted `.xry` names in one trace result to the `.dsl` names (or, for a `.xry` spec with
    maps, internal names to public names).  The `internal` field of each step is left as it is."""
    for info in res["steps"]:
        info["observed"] = naming.state(info["observed"])
        if "abstract" in info:
            info["abstract"] = naming.state(info["abstract"])
        if "explanations" in info:
            info["explanations"] = [naming.act(x) for x in info["explanations"]]
            info["certain_label"] = naming.act(info["certain_label"])
    diag = res.get("diagnostic")
    if diag is not None:
        diag["observed"] = naming.state(diag.get("observed"))
        for key in ("prev_belief_sample", "explanation_sample"):
            if diag.get(key) is not None:
                diag[key] = [naming.state(x) for x in diag[key]]
        if diag.get("diff"):
            diag["diff"] = {naming.var_display[k]: [naming.state({k: a})[naming.var_display[k]],
                                                   naming.state({k: b})[naming.var_display[k]]]
                            for k, (a, b) in diag["diff"].items()}
        nm = diag.get("near_miss")
        if nm:
            nm["action"] = naming.act(nm["action"])
            nm["from"], nm["to"] = naming.state(nm["from"]), naming.state(nm["to"])
            nm["frame_violations"] = [naming.var_display[v] for v in nm["frame_violations"]]
            for key in ("failing_guard", "failing_effect", "failing_trans"):
                nm[key] = [naming.text(x) for x in nm[key]]
        if res.get("reason_code") == REASON_FORBID_REACHED:
            # Built from rendered `forbid` formulas only (no trace text).
            diag["detail"] = naming.text(diag["detail"])
            if diag.get("item") is not None:
                diag["item"] = naming.text(diag["item"])
    for w in res.get("property_warnings", []):
        w["forbid"] = naming.text(w["forbid"])


def format_text_report(report: dict[str, Any]) -> str:
    status = report["status"]
    traces = report["traces"]
    lines = [
        f"[trace] Result: {status}",
        "[trace] Detail: trace refinement "
        f"({len(traces)} trace{'s' if len(traces) != 1 else ''}; dynamic conformance, not a proof), "
        f"check_init={'true' if report['check_init'] else 'false'}, "
        f"hidden={','.join(report['hidden']) or '-'}, ghosts={','.join(report['ghosts']) or '-'}, "
        f"rank={'true' if report['rank'] else 'false'}",
    ]
    cov = report["coverage"]
    cov_line = f"[trace] Action coverage: {len(cov['actions_covered'])}/{cov['actions_total']}"
    if cov["actions_uncovered"]:
        cov_line += f" (uncovered: {', '.join(cov['actions_uncovered'])})"
    cov_line += f", stutter_steps={cov['stutter_steps']}, abstract_transitions={cov['distinct_abstract_transitions']}"
    lines.append(cov_line)
    if cov["reachable_transitions"] is None:
        lines.append(
            f"[trace] Transition coverage: {cov['distinct_abstract_transitions']} observed; ratio unavailable "
            f"({cov['reachable_transitions_note']})"
        )
    else:
        ratio = cov["transition_coverage_ratio"]
        pct = f" ({ratio * 100:.1f}%)" if ratio is not None else ""
        extra = (f", {cov['transitions_outside_reachable']} observed outside the reachable set"
                 if cov["transitions_outside_reachable"] else "")
        lines.append(
            f"[trace] Transition coverage: {cov['transitions_covered']}/{cov['reachable_transitions']} "
            f"reachable abstract transitions{pct}{extra}"
        )
    if cov.get("rejected_steps"):
        lines.append(f"[trace] Negative coverage: {cov['rejected_steps']} rejected step(s); "
                     f"actions rejected: {', '.join(cov['actions_rejected'])}")
    prem = report.get("premises")
    if prem is not None:
        lines.append(f"[trace] Premise: {prem['spec_properties']} (mode {prem['spec_mode']}, steps {prem['spec_steps']}; "
                     f"refining traces take <= {prem['max_abstract_depth_upper_bound']} abstract steps)")
    for w in report.get("assurance_warnings", []):
        lines.append(f"[trace] Assurance warning: {domain_tv.printable(w)}")
    for r in traces:
        nm = domain_tv.printable(r["trace"])
        if r["status"] == "CONFORMS":
            lines.append(f"[trace] {nm}: CONFORMS ({len(r['steps'])} steps)")
        else:
            lines.append(
                f"[trace] {nm}: {r['status']} ({r['reason_code']}) at step {r['failed_step']}: "
                f"{domain_tv.printable(r['diagnostic']['detail'])}"
            )
            obs_img = r["diagnostic"].get("observed")
            if obs_img is not None:
                lines.append(f"[trace]   observed abstract: {json.dumps(obs_img, sort_keys=True, default=str)}")
            nm = r["diagnostic"].get("near_miss")
            if nm:
                parts = [f"{k}: {', '.join(map(str, nm[k]))}" for k in
                         ("failing_guard", "failing_effect", "frame_violations", "failing_trans") if nm[k]]
                if nm["stutter_without_rank_decrease"]:
                    parts.append("stutter without rank decrease")
                lines.append(f"[trace]   near miss: `{domain_tv.printable(nm['action'])}` ({nm['mismatches']} mismatch(es)"
                             + (f"; {domain_tv.printable('; '.join(parts))}" if parts else "") + ")")
            cert = r.get("certificate")
            if cert is not None:
                if cert["status"] == "KERNEL_ACCEPTED":
                    lines.append(
                        f"[trace]   certificate: KERNEL_ACCEPTED {domain_tv.printable(cert['cnf'])} "
                        f"{domain_tv.printable(cert['drat'])} (prefix of {cert['prefix_length']} steps)"
                    )
                else:
                    lines.append(f"[trace]   certificate: {cert['status']} ({cert['detail']})")
    return "\n".join(lines) + "\n"


def _json_default(o: Any) -> Any:
    if isinstance(o, Decimal):
        return str(o)
    raise TypeError(f"not JSON serializable: {type(o).__name__}")


def run_trace_refine_cli(*args: Any, **kwargs: Any) -> int:
    """CLI handler for `xiryu-forge/delegate.py trace refine`; returns the exit code of the report.

    Fail-closed in both modes: an unexpected exception is an ERROR (exit 2), not a traceback (exit 1, the
    REFINEMENT_VIOLATED code; Issue #67)."""
    return trace_check.run_fail_closed("trace refine", _run_trace_refine_cli, *args, **kwargs)


def _run_trace_refine_cli(
    spec_arg: str,
    obs_arg: str,
    trace_args: list[str],
    *,
    jsonl: bool = False,
    json_out: str | None = None,
    check_init: bool = True,
    require_action_coverage: bool = False,
    domain: str | None = None,
    certificate_dir: str | None = None,
    strict_obs: bool = False,
    check_properties: bool = False,
    json_compact: bool = False,
    concurrent: bool = False,
) -> int:
    """CLI handler for `xiryu-forge/delegate.py trace refine`; returns exit code (0 | 1 | 2 | 3 | 5)."""
    if concurrent:
        for flag, given in (("--domain", domain is not None), ("--check-properties", check_properties)):
            if given:
                raise runner.XiryuError(f"trace refine --concurrent does not support {flag}")
    stdin_users = [a for a in [spec_arg, obs_arg, *trace_args] if trace_check._is_stdin_target(a)]
    if len(stdin_users) > 1:
        raise runner.XiryuError("at most one of SPEC, OBS and TRACE may read stdin")
    if trace_check._is_stdin_target(spec_arg) or trace_check._is_stdin_target(obs_arg):
        raise runner.XiryuError("SPEC and OBS must be files (only TRACE may be '-')")

    if certificate_dir is not None and json_out not in (None, "-"):
        # The JSON report is written after the certificates: it must not overwrite one of them.
        # With `partition_by` there can be more certificates than TRACE arguments: reserve every traceN name.
        target = Path(json_out).resolve()
        if target.parent == Path(certificate_dir).resolve() and re.fullmatch(r"trace[0-9]+\.(cnf|drat)", target.name):
            raise runner.XiryuError(f"--json-out {json_out} would overwrite a certificate file in --emit-certificate {certificate_dir}")

    spec_path = Path(spec_arg)
    if domain is None:
        spec_text = runner._read_input(spec_path)
        base_dir, source_name = runner.include_base(spec_path)
    else:
        spec_text, base_dir, source_name = "", None, None
    obs_text = runner._read_input(Path(obs_arg))
    traces: list[tuple[str, str]] = []
    for ta in trace_args:
        if ta == "-":
            traces.append(("<stdin>", trace_check._read_stdin_utf8("trace")))
        else:
            traces.append((ta, runner._read_input(Path(ta))))

    if concurrent:
        import trace_concurrent

        try:
            report = trace_concurrent.check_concurrent_traces(
                spec_text,
                obs_text,
                traces,
                base_dir=base_dir,
                source_name=source_name,
                obs_name=obs_arg,
                jsonl=jsonl,
                check_init=check_init,
                require_action_coverage=require_action_coverage,
                certificate_dir=Path(certificate_dir) if certificate_dir is not None else None,
                strict_obs=strict_obs,
            )
            # Render once inside the guard, so a rendering failure is also exit 2, not a traceback (exit 1).
            json.dumps(report, ensure_ascii=False, default=_json_default)
            trace_concurrent.format_text_report(report)
        except (runner.XiryuError, bc.XrySpecError, annotation_reader.AnnotationError):
            raise
        except (RecursionError, MemoryError) as e:
            raise runner.XiryuError(f"trace refine --concurrent: resource limit ({type(e).__name__}); no verdict") from e
        except Exception as e:
            # An unexpected exception must not exit 1 (the NON_LINEARIZABLE code) through a traceback.
            raise runner.XiryuError(
                f"trace refine --concurrent: internal error ({type(e).__name__}): {e}; no verdict"
            ) from e
        formatter = trace_concurrent.format_text_report
    else:
        report = check_traces(
            spec_text,
            obs_text,
            traces,
            base_dir=base_dir,
            source_name=source_name,
            obs_name=obs_arg,
            jsonl=jsonl,
            check_init=check_init,
            require_action_coverage=require_action_coverage,
            domain=domain,
            spec_path=spec_path,
            certificate_dir=Path(certificate_dir) if certificate_dir is not None else None,
            strict_obs=strict_obs,
            check_properties=check_properties,
        )
        formatter = format_text_report
    payload = json.dumps(report, indent=2, ensure_ascii=False, default=_json_default) + "\n"
    if json_compact:
        # `--json` (#26 style): one compact JSON line on stdout; `--json-out PATH` still writes indented JSON.
        if json_out not in (None, "-"):
            _write_report(json_out, payload)
        sys.stdout.write(json.dumps(report, ensure_ascii=False, separators=(",", ":"), default=_json_default) + "\n")
    elif json_out == "-":
        sys.stdout.write(payload)
    else:
        if json_out is not None:
            _write_report(json_out, payload)
        sys.stdout.write(formatter(report))
    return int(report["exit_code"])


def _write_report(json_out: str, payload: str) -> None:
    out_path = Path(json_out)
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload, encoding="utf-8")
    except OSError as e:
        raise runner.XiryuError(f"cannot write {json_out}: {e.strerror or e}") from e
