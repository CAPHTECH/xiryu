"""Expression tokenizer, include resolver, macro argument validator, and AST expression parser."""
from __future__ import annotations

import difflib
import itertools
import math
import os
import re
from pathlib import Path
from typing import Any

import bmc_compiler as bc
from declarative_schema import (
    ActorEqSlot,
    BAnd,
    BConst,
    BIff,
    BImp,
    BNot,
    BOr,
    BagDef,
    BoolExpr,
    BoolRef,
    EnumEq,
    ExprMacro,
    IBin,
    IConst,
    INeg,
    IVar,
    IntCmp,
    IntExpr,
    PoolDef,
    PropertyParam,
    QueueDef,
    RecEqRec,
    RecEqUser,
    RecHasRole,
    StateEq,
    TransitionMeta,
    UnchangedExpr,
    VarDecl,
    _IDENT_RE,
    _RESERVED_BASE,
    _Tok,
    _alpha_rename_template,
    _is_bound_var_ref_token,
    _spec_err,
    _tokenize_expr,
)

class _RangeError(bc.XrySpecError):
    """Out-of-bounds integer literal in a direct comparison; never swallowed by backtracking."""


def _reject_double_underscore(name: str, what: str, ln: int | None, fn: str | None) -> None:
    if "__" in name:
        raise _spec_err(f"{what} {name!r} must not contain '__' (reserved for internal lowered names)", ln, fn)


def _did_you_mean(word: str, candidates: Any) -> str:
    matches = difflib.get_close_matches(word, list(candidates), n=1, cutoff=0.6)
    return f" (did you mean '{matches[0]}'?)" if matches else ""


def _strip_line_comment(raw: str) -> str:
    """Strip `# ...` comment from a single `.dsl` source line."""
    idx = raw.find("#")
    return raw[:idx] if idx >= 0 else raw


def _resolve_includes(
    text: str,
    include_kw: str,
    allow_includes: bool,
    base_dir: Path | None,
    source_name: str | None,
) -> list[bc.SourceLine]:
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

    def walk(cur_text: str, cur_dir: Path | None, cur_file: str | None) -> list[bc.SourceLine]:
        out: list[bc.SourceLine] = []
        for line_no, raw in enumerate(bc.split_spec_lines(cur_text, cur_file), start=1):
            code = _strip_line_comment(raw).strip()
            if code == include_kw or (
                code.startswith(include_kw) and code[len(include_kw)].isspace()
            ):
                if not allow_includes:
                    raise _spec_err(f"`{include_kw}` is disabled in this domain", line_no, cur_file)
                arg = code[len(include_kw):].strip()
                if not arg:
                    raise _spec_err(f"`{include_kw}` needs a file path: `{include_kw} <path>`", line_no, cur_file)
                if cur_dir is None:
                    raise _spec_err(f"`{include_kw}` requires a file-backed spec", line_no, cur_file)
                target = (cur_dir / arg).resolve()
                if target in active:
                    chain = " -> ".join(display_name(p) for p in [*active, target])
                    raise _spec_err(f"circular {include_kw}: {chain}", line_no, cur_file)
                if target in seen_done:
                    continue
                try:
                    raw_bytes = target.read_bytes()
                except OSError as e:
                    raise _spec_err(f"cannot include {arg!r}: {e.strerror or e}", line_no, cur_file) from e
                try:
                    inc_text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError as e:
                    raise _spec_err(f"cannot include {arg!r}: not UTF-8 text ({e.reason})", line_no, cur_file) from e
                active.append(target)
                try:
                    out.extend(walk(inc_text, target.parent, display_name(target)))
                finally:
                    active.pop()
                seen_done.add(target)
            else:
                out.append(bc.SourceLine(cur_file, line_no, raw))
        return out

    return walk(text, base_dir, source_name)


def _rename_caller_bound_vars_in_arg(
    arg_str: str,
    rename_map: dict[str, str],
    non_bv_lhs: set[str],
    ln: int | None,
    fn: str | None,
) -> str:
    if not rename_map:
        return arg_str
    toks = _tokenize_expr(arg_str, ln, fn)
    replacements: dict[int, str] = {}

    def _walk(lo: int, hi: int, shadowed: frozenset[str]) -> None:
        k = lo
        while k < hi:
            t = toks[k]
            if (
                t.kind == "IDENT"
                and t.text in ("forall", "exists", "count")
                and (k == 0 or toks[k - 1].kind != "DOT")
                and k + 5 < hi
                and toks[k + 1].kind == "LPAREN"
                and toks[k + 2].kind == "IDENT"
                and toks[k + 3].kind == "IDENT"
                and toks[k + 3].text == "in"
                and toks[k + 5].kind == "COLON"
            ):
                depth = 1
                close_idx = k + 2
                while close_idx < hi and depth > 0:
                    if toks[close_idx].kind == "LPAREN":
                        depth += 1
                    elif toks[close_idx].kind == "RPAREN":
                        depth -= 1
                        if depth == 0:
                            break
                    close_idx += 1
                _walk(k + 6, close_idx, shadowed | {toks[k + 2].text})
                k = close_idx + 1
                continue
            if (
                t.kind == "IDENT"
                and t.text in rename_map
                and t.text not in shadowed
                and _is_bound_var_ref_token(toks, k, rename_map, non_bv_lhs)
            ):
                replacements[k] = rename_map[t.text]
            k += 1

    _walk(0, len(toks), frozenset())
    if not replacements:
        return arg_str
    out_parts: list[str] = []
    last_end = 0
    for idx in sorted(replacements):
        tok = toks[idx]
        out_parts.append(arg_str[last_end : tok.start])
        out_parts.append(replacements[idx])
        last_end = tok.end
    out_parts.append(arg_str[last_end:])
    return "".join(out_parts)


def _cmp_int_domain(op: str, a: int, b: int) -> bool:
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
    raise ValueError(f"unknown int cmp {op!r}")


_COUNT_AT_LEAST_MAX_TERMS = 50_000


def _at_least_bool(bs: list[BoolExpr], m: int, err_fn: Any) -> BoolExpr:
    if m <= 0:
        return BConst(True)
    if m > len(bs):
        return BConst(False)
    if m == 1:
        return bs[0] if len(bs) == 1 else BOr(tuple(bs))
    if m == len(bs):
        return bs[0] if len(bs) == 1 else BAnd(tuple(bs))
    if math.comb(len(bs), m) > _COUNT_AT_LEAST_MAX_TERMS:
        raise err_fn(f"`count(...)` threshold {m} of {len(bs)} exceeds combinatorial expansion limit")
    terms = [BAnd(tuple(bs[i] for i in comb)) for comb in itertools.combinations(range(len(bs)), m)]
    return terms[0] if len(terms) == 1 else BOr(tuple(terms))


def _desugar_count(conds: list[BoolExpr], op: str, target: int, err_fn: Any) -> BoolExpr:
    true_cnt = sum(1 for c in conds if isinstance(c, BConst) and c.value)
    rem = [c for c in conds if not isinstance(c, BConst)]
    k = target - true_cnt
    n = len(rem)
    if n == 0:
        return BConst(_cmp_int_domain(op, 0, k))
    if op == ">=":
        return _at_least_bool(rem, k, err_fn)
    if op == ">":
        return _at_least_bool(rem, k + 1, err_fn)
    if op == "<=":
        if k < 0:
            return BConst(False)
        if k >= n:
            return BConst(True)
        if k == 0:
            nots = [BNot(b) for b in rem]
            return nots[0] if len(nots) == 1 else BAnd(tuple(nots))
        return BNot(_at_least_bool(rem, k + 1, err_fn))
    if op == "<":
        return _desugar_count(rem, "<=", k - 1, err_fn)
    if op == "==":
        if k < 0 or k > n:
            return BConst(False)
        if k == 0:
            nots = [BNot(b) for b in rem]
            return nots[0] if len(nots) == 1 else BAnd(tuple(nots))
        if k == n:
            return rem[0] if n == 1 else BAnd(tuple(rem))
        return BAnd((_at_least_bool(rem, k, err_fn), BNot(_at_least_bool(rem, k + 1, err_fn))))
    if op == "!=":
        if k < 0 or k > n:
            return BConst(True)
        return BNot(_desugar_count(rem, "==", k, err_fn))
    raise ValueError(f"unknown comparison op {op!r}")


_FLIP_CMP = {"==": "==", "!=": "!=", "<": ">", "<=": ">=", ">": "<", ">=": "<="}


def _resolve_target_ref_name(
    tok: str,
    what: str,
    pools: dict[str, PoolDef],
    bound_vars: dict[str, tuple[str, int]],
    ln: int | None,
    fn: str | None,
) -> str:
    if "." not in tok and "[" not in tok:
        if not _IDENT_RE.fullmatch(tok):
            raise _spec_err(f"invalid identifier {tok!r} in `{what}`", ln, fn)
        _reject_double_underscore(tok, f"`{what}` target", ln, fn)
        return tok
    m_idx = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\[\s*(-?\d+)\s*\]\.([A-Za-z_][A-Za-z0-9_]*)", tok)
    if m_idx:
        pname, idx_val, fname = m_idx.group(1), int(m_idx.group(2)), m_idx.group(3)
        if pname not in pools:
            raise _spec_err(f"`{what}`: unknown pool {pname!r}" + _did_you_mean(pname, pools), ln, fn)
        pool = pools[pname]
        if idx_val < 0 or idx_val >= pool.size:
            raise _spec_err(f"`{what}`: pool {pname!r} index {idx_val} out of bounds 0..{pool.size - 1}", ln, fn)
        if fname not in pool.field_map:
            raise _spec_err(
                f"`{what}`: unknown field {fname!r} on pool {pname!r}" + _did_you_mean(fname, pool.field_map), ln, fn
            )
        return f"{pname}__{idx_val}__{fname}"
    m_bnd = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)", tok)
    if m_bnd:
        vname, fname = m_bnd.group(1), m_bnd.group(2)
        if vname not in bound_vars:
            raise _spec_err(f"`{what}`: unknown bound variable {vname!r}", ln, fn)
        pname, slot_idx = bound_vars[vname]
        pool = pools[pname]
        if fname not in pool.field_map:
            raise _spec_err(
                f"`{what}`: unknown field {fname!r} on pool {pname!r}" + _did_you_mean(fname, pool.field_map), ln, fn
            )
        return f"{pname}__{slot_idx}__{fname}"
    raise _spec_err(f"invalid variable reference {tok!r} in `{what}`", ln, fn)


def _validate_macro_args(
    mname: str,
    params: tuple[PropertyParam, ...],
    distinct_params: tuple[tuple[str, str], ...],
    raw_args: list[str],
    *,
    decl_by_domain: dict[str, VarDecl],
    states: set[str],
    roles: set[str],
    users: set[str],
    records: set[str],
    pools: dict[str, PoolDef],
    queues: dict[str, QueueDef],
    bags: dict[str, BagDef],
    bound_vars: dict[str, tuple[str, int]],
    parse_expr_fn: Any,
    allow_slot_refs: bool,
    ln: int | None,
    fn: str | None,
) -> dict[str, str]:
    if len(raw_args) != len(params):
        if not params:
            raise _spec_err(f"`{mname}` takes 0 arguments", ln, fn)
        expected = ", ".join(f"<{p.name}>" for p in params)
        raise _spec_err(f"`{mname}` expects arguments `{expected}`", ln, fn)

    def _resolve_typed_var(arg: str, expected_kinds: tuple[str, ...], label: str) -> str:
        if allow_slot_refs and ("." in arg or "[" in arg):
            dn = _resolve_target_ref_name(arg, mname, pools, bound_vars, ln, fn)
            d = decl_by_domain.get(dn)
            if d is None or d.kind not in expected_kinds:
                raise _spec_err(f"`{mname}`: unknown {label} {arg!r}", ln, fn)
            return arg
        _reject_double_underscore(arg, f"`{mname}` {label}", ln, fn)
        d = decl_by_domain.get(arg)
        if d is None or d.kind not in expected_kinds or d.is_internal:
            cands = [k for k, v in decl_by_domain.items() if v.kind in expected_kinds and not v.is_internal]
            raise _spec_err(f"`{mname}`: unknown {label} {arg!r}" + _did_you_mean(arg, cands), ln, fn)
        return arg

    subs: dict[str, str] = {}
    for p, arg in zip(params, raw_args):
        if p.kind == "state":
            if arg not in states:
                raise _spec_err(f"`{mname}`: unknown state {arg!r}" + _did_you_mean(arg, states), ln, fn)
            subs[p.name] = arg
        elif p.kind == "flag":
            subs[p.name] = _resolve_typed_var(arg, ("flag", "var"), "flag/bool")
        elif p.kind == "int":
            subs[p.name] = _resolve_typed_var(arg, ("counter", "int"), "int/counter")
        elif p.kind == "enum":
            subs[p.name] = _resolve_typed_var(arg, ("enum",), "enum")
        elif p.kind == "record":
            if arg not in records:
                raise _spec_err(f"`{mname}`: unknown record slot {arg!r}" + _did_you_mean(arg, records), ln, fn)
            subs[p.name] = arg
        elif p.kind == "role":
            if arg not in roles:
                raise _spec_err(f"`{mname}`: unknown role {arg!r}" + _did_you_mean(arg, roles), ln, fn)
            subs[p.name] = arg
        elif p.kind == "user":
            if arg not in users:
                raise _spec_err(f"`{mname}`: unknown user {arg!r}" + _did_you_mean(arg, users), ln, fn)
            subs[p.name] = arg
        elif p.kind == "pool":
            if arg in pools:
                subs[p.name] = arg
            elif allow_slot_refs and arg in bound_vars:
                subs[p.name] = arg
            elif allow_slot_refs and (m_idx := re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\[\s*(-?\d+)\s*\]", arg)):
                pname, idx_val = m_idx.group(1), int(m_idx.group(2))
                if pname not in pools:
                    raise _spec_err(f"`{mname}`: unknown pool {pname!r}" + _did_you_mean(pname, pools), ln, fn)
                pool = pools[pname]
                if idx_val < 0 or idx_val >= pool.size:
                    raise _spec_err(
                        f"`{mname}`: pool {pname!r} index {idx_val} out of bounds 0..{pool.size - 1}", ln, fn
                    )
                subs[p.name] = arg
            else:
                cands = set(pools) | (set(bound_vars) if allow_slot_refs else set())
                raise _spec_err(f"`{mname}`: unknown pool {arg!r}" + _did_you_mean(arg, cands), ln, fn)
        elif p.kind == "queue":
            if arg not in queues:
                raise _spec_err(f"`{mname}`: unknown queue {arg!r}" + _did_you_mean(arg, queues), ln, fn)
            subs[p.name] = arg
        elif p.kind == "bag":
            if arg not in bags:
                raise _spec_err(f"`{mname}`: unknown bag {arg!r}" + _did_you_mean(arg, bags), ln, fn)
            subs[p.name] = arg
        elif p.kind == "state_or_flag":
            if arg.startswith("state:"):
                st_name = arg[6:]
                if st_name not in states:
                    raise _spec_err(f"`{mname}`: unknown state {st_name!r}" + _did_you_mean(st_name, states), ln, fn)
                subs[p.name] = f"(state == {st_name})"
            elif arg.startswith("flag:"):
                fl_name = arg[5:]
                subs[p.name] = _resolve_typed_var(fl_name, ("flag", "var"), "flag")
            elif allow_slot_refs and ("." in arg or "[" in arg):
                subs[p.name] = _resolve_typed_var(arg, ("flag", "var"), "flag")
            else:
                _reject_double_underscore(arg, f"`{mname}` state or flag", ln, fn)
                in_s = arg in states
                d = decl_by_domain.get(arg)
                in_f = d is not None and d.kind in ("flag", "var") and not d.is_internal
                if in_s and in_f:
                    raise _spec_err(
                        f"`{mname}`: {arg!r} is both a state and a flag; use `state:{arg}` or `flag:{arg}`", ln, fn
                    )
                if in_s:
                    subs[p.name] = f"(state == {arg})"
                elif in_f:
                    subs[p.name] = arg
                else:
                    flag_cands = {
                        k for k, v in decl_by_domain.items() if v.kind in ("flag", "var") and not v.is_internal
                    }
                    raise _spec_err(
                        f"`{mname}`: unknown state or flag {arg!r}" + _did_you_mean(arg, states | flag_cands),
                        ln,
                        fn,
                    )
        elif p.kind == "expr":
            parse_expr_fn(arg, mname)
            subs[p.name] = f"({arg})"

    def _canon_arg_tokens(val: str) -> tuple[tuple[str, str], ...]:
        toks = _tokenize_expr(val, ln, fn)
        while len(toks) >= 2 and toks[0].kind == "LPAREN" and toks[-1].kind == "RPAREN":
            depth = 0
            wraps = True
            for ti, tk in enumerate(toks):
                if tk.kind == "LPAREN":
                    depth += 1
                elif tk.kind == "RPAREN":
                    depth -= 1
                    if depth == 0 and ti < len(toks) - 1:
                        wraps = False
                        break
            if wraps and depth == 0:
                toks = toks[1:-1]
            else:
                break
        return tuple((tk.kind, str(int(tk.text)) if tk.kind == "INT" else tk.text) for tk in toks)

    raw_by_param = {p.name: a for p, a in zip(params, raw_args)}
    for p1, p2 in distinct_params:
        if _canon_arg_tokens(subs[p1]) == _canon_arg_tokens(subs[p2]):
            raise _spec_err(
                f"`{mname}` requires distinct `{p1}` and `{p2}` (got {raw_by_param[p1]!r} and {raw_by_param[p2]!r})",
                ln,
                fn,
            )
    return subs


def _strip_optional_when(body: str) -> tuple[str, str]:
    """Split optional trailing `when <expr>` at parenthesis depth 0."""
    m = None
    depth = 0
    for idx in range(len(body)):
        if body[idx] == "(":
            depth += 1
        elif body[idx] == ")" and depth > 0:
            depth -= 1
        elif depth == 0 and body[idx : idx + 4] == "when":
            prev_ok = idx > 0 and body[idx - 1].isspace()
            next_ok = idx + 4 < len(body) and body[idx + 4].isspace()
            if prev_ok and next_ok:
                m = idx
                break
    if m is None:
        return body.strip(), "true"
    return body[:m].strip(), body[m + 4 :].strip()


class _ExprParser:
    """Recursive-descent parser for declarative domain boolean/integer expressions."""

    def __init__(
        self,
        expr: str,
        decl_by_domain: dict[str, VarDecl],
        *,
        allow_next: bool,
        allow_actor: bool,
        states: set[str],
        roles: set[str],
        users: set[str],
        records: set[str],
        transition_map: dict[str, TransitionMeta] | None,
        action_xry_names: set[str],
        ln: int | None,
        fn: str | None,
        where: str,
        pools: dict[str, PoolDef] | None = None,
        queues: dict[str, QueueDef] | None = None,
        bags: dict[str, BagDef] | None = None,
        bound_vars: dict[str, tuple[str, int]] | None = None,
        pools_enabled: bool = False,
        queues_enabled: bool = False,
        bags_enabled: bool = False,
        expr_macros: dict[str, ExprMacro] | None = None,
        used_expr_macros: list[str] | None = None,
        macro_stack: tuple[str, ...] = (),
        alloc_fresh_bv: Any = None,
        expr_macro_overrides: dict[str, bool] | None = None,
        depth_base: int = 0,
    ):
        self.raw = expr
        self.toks = _tokenize_expr(expr, ln, fn)
        # Issue #126: the `.xry` nesting limit, on the tokens before any recursion. A macro body
        # adds its depth to that of the expression calling it (`depth_base`).
        self.nesting = depth_base + bc._expr_depth([t.text for t in self.toks])
        if self.nesting > bc.MAX_EXPR_DEPTH:
            raise bc.XryLimitError(str(_spec_err(bc._expr_depth_message(self.nesting), ln, fn)))
        self.pos = 0
        self.decl_by_domain = decl_by_domain
        self.allow_next = allow_next
        self.allow_actor = allow_actor
        self.states = states
        self.roles = roles
        self.users = users
        self.records = records
        self.transition_map = transition_map
        self.action_xry_names = action_xry_names
        self.ln = ln
        self.fn = fn
        self.where = where
        self.pools = pools or {}
        self.queues = queues or {}
        self.bags = bags or {}
        self.bound_vars = dict(bound_vars) if bound_vars else {}
        self.pools_enabled = pools_enabled
        self.queues_enabled = queues_enabled
        self.bags_enabled = bags_enabled
        self.expr_macros = expr_macros or {}
        self.used_expr_macros = used_expr_macros
        self.macro_stack = macro_stack
        if alloc_fresh_bv is None:
            _local_cnt = [0]
            _local_used = set(decl_by_domain) | states | roles | users | records | set(self.pools) | set(self.queues) | set(self.bags) | set(self.bound_vars) | {t.text for t in self.toks if t.kind == "IDENT"}

            def _default_alloc(prefix: str = "_mbv") -> str:
                while True:
                    cand = f"{prefix}{_local_cnt[0]}"
                    _local_cnt[0] += 1
                    if cand not in _local_used:
                        _local_used.add(cand)
                        return cand

            self.alloc_fresh_bv = _default_alloc
        else:
            self.alloc_fresh_bv = alloc_fresh_bv
        self.expr_macro_overrides = expr_macro_overrides or {}
        self.modified_xry: set[str] = set()
        self.next_containers: set[str] = set()

    def _sub_parse(
        self,
        expr_str: str,
        where_str: str,
        *,
        stack: tuple[str, ...] | None = None,
        bound_vars_override: dict[str, tuple[str, int]] | None = None,
        depth_base: int = 0,
    ) -> tuple[BoolExpr, set[str], set[str]]:
        sub = _ExprParser(
            expr_str,
            self.decl_by_domain,
            allow_next=self.allow_next,
            allow_actor=self.allow_actor,
            states=self.states,
            roles=self.roles,
            users=self.users,
            records=self.records,
            transition_map=self.transition_map,
            action_xry_names=self.action_xry_names,
            ln=self.ln,
            fn=self.fn,
            where=where_str,
            pools=self.pools,
            queues=self.queues,
            bags=self.bags,
            bound_vars=self.bound_vars if bound_vars_override is None else bound_vars_override,
            pools_enabled=self.pools_enabled,
            queues_enabled=self.queues_enabled,
            bags_enabled=self.bags_enabled,
            expr_macros=self.expr_macros,
            used_expr_macros=self.used_expr_macros,
            macro_stack=self.macro_stack if stack is None else stack,
            alloc_fresh_bv=self.alloc_fresh_bv,
            expr_macro_overrides=self.expr_macro_overrides,
            depth_base=depth_base,
        )
        ast, mods = sub.parse_full()
        return ast, mods, sub.next_containers

    def _err(self, msg: str) -> bc.XrySpecError:
        return _spec_err(f"{self.where}: {msg}", self.ln, self.fn)

    def _peek(self, off: int = 0) -> _Tok | None:
        i = self.pos + off
        return self.toks[i] if i < len(self.toks) else None

    def _pop(self) -> _Tok:
        t = self.toks[self.pos]
        self.pos += 1
        return t

    def parse_full(self) -> tuple[BoolExpr, set[str]]:
        if not self.toks:
            raise self._err("empty expression")
        ast = self._parse_iff()
        if self.pos != len(self.toks):
            raise self._err(f"unexpected trailing token {self.toks[self.pos].text!r} in {self.raw!r}")
        return ast, self.modified_xry

    def _parse_iff(self) -> BoolExpr:
        lhs = self._parse_imp()
        while (t := self._peek()) is not None and t.kind == "OP" and t.text == "<->":
            self._pop()
            rhs = self._parse_imp()
            lhs = BIff(lhs, rhs)
        return lhs

    def _parse_imp(self) -> BoolExpr:
        lhs = self._parse_or()
        if (t := self._peek()) is not None and t.kind == "OP" and t.text == "->":
            self._pop()
            rhs = self._parse_imp()
            return BImp(lhs, rhs)
        return lhs

    def _parse_or(self) -> BoolExpr:
        items = [self._parse_and()]
        while (t := self._peek()) is not None and t.kind == "IDENT" and t.text == "or":
            self._pop()
            items.append(self._parse_and())
        return items[0] if len(items) == 1 else BOr(tuple(items))

    def _parse_and(self) -> BoolExpr:
        items = [self._parse_not()]
        while (t := self._peek()) is not None and t.kind == "IDENT" and t.text == "and":
            self._pop()
            items.append(self._parse_not())
        return items[0] if len(items) == 1 else BAnd(tuple(items))

    def _parse_not(self) -> BoolExpr:
        t = self._peek()
        if t is not None and ((t.kind == "IDENT" and t.text == "not") or (t.kind == "OP" and t.text == "!")):
            self._pop()
            return BNot(self._parse_not())
        return self._parse_atom()

    def _parse_next_prefix(self) -> tuple[bool, bool]:
        t = self._peek()
        if t is not None and t.kind == "IDENT" and t.text == "next":
            nxt = self._peek(1)
            if nxt is not None and nxt.kind in ("DOT", "LPAREN"):
                if not self.allow_next:
                    kind_s = "`next.`" if nxt.kind == "DOT" else "`next(...)`"
                    raise self._err(f"{kind_s} is not allowed in {self.where}")
                self._pop()
                self._pop()
                return True, (nxt.kind == "LPAREN")
        return False, False

    def _parse_target_ref(self, is_next: bool, had_parens: bool) -> tuple[str, Any]:
        bt = self._peek()
        if bt is None or bt.kind != "IDENT":
            got = bt.text if bt else "<eof>"
            raise self._err(f"expected variable name, got {got!r}")
        base = bt.text
        if base == "next" and self._peek(1) is not None and self._peek(1).kind in ("DOT", "LPAREN"):
            raise self._err("nested `next` is not allowed")
        self._pop()
        if "__" in base:
            raise self._err(
                f"identifier {base!r} must not contain '__' (internal lowered names cannot be referenced directly)"
            )

        res: tuple[str, Any]
        if base in self.bound_vars:
            pname, slot_idx = self.bound_vars[base]
            dot = self._peek()
            if dot is None or dot.kind != "DOT":
                raise self._err(f"bound pool variable {base!r} requires `.<field>`")
            self._pop()
            ft = self._peek()
            if ft is None or ft.kind != "IDENT":
                raise self._err(f"expected field name after `{base}.`")
            self._pop()
            pool = self.pools[pname]
            if ft.text not in pool.field_map:
                raise self._err(
                    f"unknown field {ft.text!r} on pool {pname!r}" + _did_you_mean(ft.text, pool.field_map)
                )
            dom_name = f"{pname}__{slot_idx}__{ft.text}"
            res = ("decl", self.decl_by_domain[dom_name])
        elif base in self.pools:
            lb = self._peek()
            if lb is None or lb.kind != "LBRACK":
                raise self._err(f"pool {base!r} requires `[<index>].<field>`")
            self._pop()
            neg = False
            if (mt := self._peek()) is not None and mt.kind == "OP" and mt.text == "-":
                neg = True
                self._pop()
            it = self._peek()
            if it is None or it.kind != "INT":
                got = it.text if it else "<eof>"
                raise self._err(f"pool {base!r} index must be a constant integer, got {got!r}")
            self._pop()
            idx_val = -int(it.text) if neg else int(it.text)
            rb = self._peek()
            if rb is None or rb.kind != "RBRACK":
                raise self._err(f"expected ']' after pool index in `{base}[{idx_val}`")
            self._pop()
            pool = self.pools[base]
            if idx_val < 0 or idx_val >= pool.size:
                raise self._err(f"pool {base!r} index {idx_val} out of bounds 0..{pool.size - 1}")
            dot = self._peek()
            if dot is None or dot.kind != "DOT":
                raise self._err(f"expected `.<field>` after `{base}[{idx_val}]`")
            self._pop()
            ft = self._peek()
            if ft is None or ft.kind != "IDENT":
                raise self._err(f"expected field name after `{base}[{idx_val}].`")
            self._pop()
            if ft.text not in pool.field_map:
                raise self._err(
                    f"unknown field {ft.text!r} on pool {base!r}" + _did_you_mean(ft.text, pool.field_map)
                )
            dom_name = f"{base}__{idx_val}__{ft.text}"
            res = ("decl", self.decl_by_domain[dom_name])
        elif base in self.queues:
            if is_next:
                self.next_containers.add(base)
            q = self.queues[base]
            dot = self._peek()
            if dot is None or dot.kind != "DOT":
                raise self._err(f"queue {base!r} requires `.len`, `.empty`, `.full`, `.head`, or `.contains(...)`")
            self._pop()
            at = self._peek()
            if at is None or at.kind != "IDENT":
                raise self._err(f"expected attribute after `{base}.`")
            self._pop()
            attr = at.text
            if attr == "len":
                res = ("decl", self.decl_by_domain[f"{base}__len"])
            elif attr in ("empty", "full", "head"):
                res = (f"queue_{attr}", base)
            elif attr == "contains":
                lp = self._peek()
                if lp is None or lp.kind != "LPAREN":
                    raise self._err(f"`{base}.contains` requires parentheses: `{base}.contains(<item>)`")
                self._pop()
                vt = self._peek()
                if vt is None or vt.kind not in ("IDENT", "INT"):
                    raise self._err(f"expected item inside `{base}.contains(...)`")
                self._pop()
                if vt.text not in q.items:
                    raise self._err(f"unknown item {vt.text!r} for queue {base!r}" + _did_you_mean(vt.text, q.items))
                rp = self._peek()
                if rp is None or rp.kind != "RPAREN":
                    raise self._err(f"expected ')' closing `{base}.contains({vt.text})`")
                self._pop()
                res = ("queue_contains", (base, vt.text))
            else:
                raise self._err(
                    f"unknown queue attribute `{base}.{attr}`"
                    + _did_you_mean(attr, ("len", "empty", "full", "head", "contains"))
                )
        elif base in self.bags:
            if is_next:
                self.next_containers.add(base)
            b = self.bags[base]
            dot = self._peek()
            if dot is None or dot.kind != "DOT":
                raise self._err(f"bag {base!r} requires `.len`, `.empty`, `.full`, `.has(...)`, or `.count(...)`")
            self._pop()
            at = self._peek()
            if at is None or at.kind != "IDENT":
                raise self._err(f"expected attribute after `{base}.`")
            self._pop()
            attr = at.text
            if attr == "len":
                res = ("decl", self.decl_by_domain[f"{base}__len"])
            elif attr in ("empty", "full"):
                res = (f"bag_{attr}", base)
            elif attr in ("has", "count"):
                lp = self._peek()
                if lp is None or lp.kind != "LPAREN":
                    raise self._err(f"`{base}.{attr}` requires parentheses: `{base}.{attr}(<item>)`")
                self._pop()
                vt = self._peek()
                if vt is None or vt.kind not in ("IDENT", "INT"):
                    raise self._err(f"expected item inside `{base}.{attr}(...)`")
                self._pop()
                if vt.text not in b.items:
                    raise self._err(f"unknown item {vt.text!r} for bag {base!r}" + _did_you_mean(vt.text, b.items))
                rp = self._peek()
                if rp is None or rp.kind != "RPAREN":
                    raise self._err(f"expected ')' closing `{base}.{attr}({vt.text})`")
                self._pop()
                if attr == "count":
                    res = ("decl", self.decl_by_domain[f"{base}__cnt_{vt.text}"])
                else:
                    res = ("bag_has", (base, vt.text))
            else:
                raise self._err(
                    f"unknown bag attribute `{base}.{attr}`"
                    + _did_you_mean(attr, ("len", "empty", "full", "has", "count"))
                )
        else:
            if (dt := self._peek()) is not None and dt.kind == "DOT":
                nt = self._peek(1)
                suffix = f".{nt.text}" if nt is not None and nt.kind == "IDENT" else "."
                raise self._err(f"invalid dotted identifier {(base + suffix)!r}")
            decl = self.decl_by_domain.get(base)
            if decl is None or decl.is_internal:
                cands = (
                    {d.domain_name for d in self.decl_by_domain.values() if not d.is_internal}
                    | set(self.pools)
                    | set(self.queues)
                    | set(self.bags)
                    | {"true", "false"}
                )
                raise self._err(f"unknown identifier {base!r}" + _did_you_mean(base, cands))
            res = ("decl", decl)

        if had_parens:
            rp = self._peek()
            if rp is None or rp.kind != "RPAREN":
                raise self._err("expected ')' after variable inside `next(...)`")
            self._pop()
        return res

    def _parse_quantifier_body(self, kind_kw: str) -> tuple[PoolDef, list[BoolExpr]]:
        if not self.pools_enabled:
            raise self._err(f"`{kind_kw}(...)` requires `pools` feature to be enabled")
        self._pop()  # kind_kw
        lp = self._peek()
        if lp is None or lp.kind != "LPAREN":
            raise self._err(f"`{kind_kw}` requires `(<var> in <pool>: <expr>)`")
        self._pop()
        vt = self._peek()
        if vt is None or vt.kind != "IDENT":
            raise self._err(f"`{kind_kw}` expected bound variable name")
        self._pop()
        vname = vt.text
        if "__" in vname:
            raise self._err(f"`{kind_kw}` variable {vname!r} must not contain '__'")
        if vname in self.bound_vars:
            raise self._err(f"`{kind_kw}` variable {vname!r} shadows enclosing bound variable {vname!r}")
        bad_names = (
            _RESERVED_BASE
            | {"in", "forall", "exists", "count", "actor", "none", "has_role", "state"}
            | set(self.decl_by_domain)
            | set(self.pools)
            | set(self.queues)
            | set(self.bags)
            | set(self.expr_macros)
            | self.states
            | self.roles
            | self.users
            | self.records
        )
        if vname in bad_names:
            raise self._err(f"`{kind_kw}` variable {vname!r} collides with a reserved keyword or declared symbol")
        in_tok = self._peek()
        if in_tok is None or in_tok.kind != "IDENT" or in_tok.text != "in":
            raise self._err(f"`{kind_kw}` expected `in <pool>` after {vname!r}")
        self._pop()
        pt = self._peek()
        if pt is None or pt.kind != "IDENT" or pt.text not in self.pools:
            got = pt.text if pt else "<eof>"
            raise self._err(f"`{kind_kw}`: unknown pool {got!r}" + _did_you_mean(got, self.pools))
        self._pop()
        pool = self.pools[pt.text]
        col = self._peek()
        if col is None or col.kind != "COLON":
            raise self._err(f"`{kind_kw}` expected `:` before body expression")
        self._pop()

        body_start = self.pos
        results: list[BoolExpr] = []
        body_end: int | None = None
        try:
            for idx in range(pool.size):
                self.pos = body_start
                self.bound_vars[vname] = (pool.name, idx)
                item = self._parse_iff()
                if body_end is None:
                    body_end = self.pos
                results.append(item)
        finally:
            self.bound_vars.pop(vname, None)

        assert body_end is not None
        self.pos = body_end
        rp = self._peek()
        if rp is None or rp.kind != "RPAREN":
            raise self._err(f"missing ')' closing `{kind_kw}({vname} in {pool.name}: ...)`")
        self._pop()
        return pool, results

    def _parse_int_const(self, ctx: str) -> int:
        neg = False
        if (t := self._peek()) is not None and t.kind == "OP" and t.text == "-":
            neg = True
            self._pop()
        nt = self._peek()
        if nt is None or nt.kind != "INT":
            got = nt.text if nt else "<eof>"
            raise self._err(f"expected integer constant {ctx}, got {got!r}")
        self._pop()
        return -int(nt.text) if neg else int(nt.text)

    def _try_parse_int_const_before_count(self) -> BoolExpr | None:
        if not self.pools_enabled:
            return None
        saved = self.pos
        neg = False
        t = self._peek()
        if t is not None and t.kind == "OP" and t.text == "-":
            neg = True
            self._pop()
            t = self._peek()
        if t is None or t.kind != "INT":
            self.pos = saved
            return None
        val = -int(t.text) if neg else int(t.text)
        self._pop()
        op_t = self._peek()
        cnt_t = self._peek(1)
        lp_t = self._peek(2)
        if (
            op_t is not None
            and op_t.kind == "OP"
            and op_t.text in ("==", "!=", "<", "<=", ">", ">=")
            and cnt_t is not None
            and cnt_t.kind == "IDENT"
            and cnt_t.text == "count"
            and lp_t is not None
            and lp_t.kind == "LPAREN"
        ):
            self._pop()  # op_t
            _pool, conds = self._parse_quantifier_body("count")
            return _desugar_count(conds, _FLIP_CMP[op_t.text], val, self._err)
        self.pos = saved
        return None

    def _make_int_cmp(self, op: str, lhs: IntExpr, rhs: IntExpr) -> IntCmp:
        if isinstance(lhs, IVar) and isinstance(rhs, IConst):
            vals = self.decl_by_domain[lhs.name].values
            if rhs.value < vals[0] or rhs.value > vals[-1]:
                raise _RangeError(
                    f"{self._format_loc_prefix()}{self.where}: integer literal {rhs.value} is outside `{lhs.name}` bounds {vals[0]}..{vals[-1]}"
                )
        elif isinstance(rhs, IVar) and isinstance(lhs, IConst):
            vals = self.decl_by_domain[rhs.name].values
            if lhs.value < vals[0] or lhs.value > vals[-1]:
                raise _RangeError(
                    f"{self._format_loc_prefix()}{self.where}: integer literal {lhs.value} is outside `{rhs.name}` bounds {vals[0]}..{vals[-1]}"
                )
        return IntCmp(op, lhs, rhs)

    def _format_loc_prefix(self) -> str:
        if self.ln is not None:
            return f"{self.fn}:{self.ln}: " if self.fn else f"line {self.ln}: "
        return f"{self.fn}: " if self.fn else ""

    def _queue_head_expr(self, qname: str, item: str, positive: bool, is_next: bool) -> BoolExpr:
        head_eq = BAnd(
            (
                IntCmp(">", IVar(f"{qname}__len", is_next=is_next), IConst(0)),
                EnumEq(f"{qname}__slot_0", item, positive=True, is_next=is_next),
            )
        )
        return head_eq if positive else BNot(head_eq)

    def _parse_atom(self) -> BoolExpr:
        t = self._peek()
        if t is None:
            raise self._err(f"unexpected end of expression in {self.raw!r}")
        if t.kind == "LPAREN":
            saved_pos = self.pos
            saved_mod = set(self.modified_xry)
            saved_nc = set(self.next_containers)
            try:
                lhs_int = self._parse_int_expr()
                cmp_tok = self._peek()
                if cmp_tok is not None and cmp_tok.kind == "OP" and cmp_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    self._pop()
                    rhs_int = self._parse_int_expr()
                    return self._make_int_cmp(cmp_tok.text, lhs_int, rhs_int)
            except (bc.XryLimitError, _RangeError):
                raise
            except bc.XrySpecError:
                pass
            self.pos = saved_pos
            self.modified_xry = saved_mod
            self.next_containers = saved_nc
            self._pop()
            inner = self._parse_iff()
            closing = self._peek()
            if closing is None or closing.kind != "RPAREN":
                raise self._err(f"missing ')' in {self.raw!r}")
            self._pop()
            return inner

        cnt_rhs = self._try_parse_int_const_before_count()
        if cnt_rhs is not None:
            return cnt_rhs

        if t.kind == "IDENT" and t.text == "true":
            self._pop()
            return BConst(True)
        if t.kind == "IDENT" and t.text == "false":
            self._pop()
            return BConst(False)
        if t.kind == "IDENT" and t.text == "unchanged":
            self._pop()
            if not self.allow_next:
                raise self._err(f"`unchanged(...)` is not allowed in {self.where}")
            if self._peek() is None or self._peek().kind != "LPAREN":
                raise self._err("`unchanged` requires parentheses: `unchanged(v1, v2, ...)`")
            self._pop()
            names: list[str] = []
            while True:
                nt = self._peek()
                if nt is None or nt.kind != "IDENT":
                    raise self._err("expected variable name inside `unchanged(...)`")
                if nt.text in self.pools:
                    self._pop()
                    if self._peek() is not None and self._peek().kind == "LBRACK":
                        self.pos -= 1
                        kind, val = self._parse_target_ref(False, False)
                        assert kind == "decl"
                        self.modified_xry.add(val.xry_name)
                        names.append(val.domain_name)
                    else:
                        pool = self.pools[nt.text]
                        for idx in range(pool.size):
                            for pf in pool.fields:
                                dn = f"{pool.name}__{idx}__{pf.name}"
                                self.modified_xry.add(self.decl_by_domain[dn].xry_name)
                                names.append(dn)
                elif nt.text in self.queues and (self._peek(1) is None or self._peek(1).kind in ("COMMA", "RPAREN")):
                    self._pop()
                    q = self.queues[nt.text]
                    self.next_containers.add(q.name)
                    dn_len = f"{q.name}__len"
                    self.modified_xry.add(self.decl_by_domain[dn_len].xry_name)
                    names.append(dn_len)
                    for k in range(q.cap):
                        dn_s = f"{q.name}__slot_{k}"
                        self.modified_xry.add(self.decl_by_domain[dn_s].xry_name)
                        names.append(dn_s)
                elif nt.text in self.bags and (self._peek(1) is None or self._peek(1).kind in ("COMMA", "RPAREN")):
                    self._pop()
                    b = self.bags[nt.text]
                    self.next_containers.add(b.name)
                    dn_len = f"{b.name}__len"
                    self.modified_xry.add(self.decl_by_domain[dn_len].xry_name)
                    names.append(dn_len)
                    for item in b.items:
                        dn_c = f"{b.name}__cnt_{item}"
                        self.modified_xry.add(self.decl_by_domain[dn_c].xry_name)
                        names.append(dn_c)
                else:
                    kind, val = self._parse_target_ref(False, False)
                    if kind != "decl":
                        raise self._err("expected variable inside `unchanged(...)`")
                    if val.is_container_internal:
                        self.next_containers.add(val.domain_name.split("__", 1)[0])
                    self.modified_xry.add(val.xry_name)
                    names.append(val.domain_name)
                sep = self._peek()
                if sep is not None and sep.kind == "COMMA":
                    self._pop()
                    continue
                if sep is not None and sep.kind == "RPAREN":
                    self._pop()
                    break
                raise self._err("expected ',' or ')' inside `unchanged(...)`")
            return UnchangedExpr(tuple(names))

        # Check `actor ==/!= <slot>` (valid in transition `when`)
        if t.kind == "IDENT" and t.text == "actor":
            if not self.allow_actor:
                raise self._err("`actor` can only be used inside a transition `when` guard")
            self._pop()
            op_tok = self._peek()
            if op_tok is None or op_tok.kind != "OP" or op_tok.text not in ("==", "!="):
                raise self._err("`actor` must be followed by `== <slot>` or `!= <slot>`")
            self._pop()
            rhs_tok = self._peek()
            if rhs_tok is None or rhs_tok.kind != "IDENT" or rhs_tok.text not in self.records:
                got = rhs_tok.text if rhs_tok else "<eof>"
                raise self._err(f"expected record slot after `actor {op_tok.text}`, got {got!r}" + _did_you_mean(got, self.records))
            self._pop()
            return ActorEqSlot(rhs_tok.text, positive=(op_tok.text == "=="))

        # Quantifiers & cardinality aggregates (when `pools` enabled)
        if t.kind == "IDENT" and t.text in ("forall", "exists") and self.pools_enabled:
            kw = t.text
            _pool, conds = self._parse_quantifier_body(kw)
            if kw == "forall":
                return conds[0] if len(conds) == 1 else BAnd(tuple(conds))
            return conds[0] if len(conds) == 1 else BOr(tuple(conds))

        if t.kind == "IDENT" and t.text == "count" and self._peek(1) is not None and self._peek(1).kind == "LPAREN":
            _pool, conds = self._parse_quantifier_body("count")
            op_tok = self._peek()
            if op_tok is None or op_tok.kind != "OP" or op_tok.text not in ("==", "!=", "<", "<=", ">", ">="):
                raise self._err("`count(...)` must be compared with ==, !=, <, <=, >, or >=")
            self._pop()
            k = self._parse_int_const("on RHS of `count(...)` comparison")
            return _desugar_count(conds, op_tok.text, k, self._err)

        # `<item> ==/!= [next.]<queue>.head`
        if (
            self.queues_enabled
            and t.kind in ("IDENT", "INT")
            and t.text not in self.bound_vars
            and (op_t := self._peek(1)) is not None
            and op_t.kind == "OP"
            and op_t.text in ("==", "!=")
        ):
            saved_pos = self.pos
            saved_mod = set(self.modified_xry)
            saved_nc = set(self.next_containers)
            self._pop()  # item
            self._pop()  # op
            try:
                rhs_next, rhs_parens = self._parse_next_prefix()
                rhs_t = self._peek()
                if rhs_t is not None and rhs_t.kind == "IDENT" and rhs_t.text in self.queues:
                    rkind, rval = self._parse_target_ref(rhs_next, rhs_parens)
                    if rkind == "queue_head":
                        q = self.queues[rval]
                        if t.text not in q.items:
                            raise self._err(
                                f"unknown item {t.text!r} for queue {rval!r}" + _did_you_mean(t.text, q.items)
                            )
                        return self._queue_head_expr(rval, t.text, op_t.text == "==", rhs_next)
            except bc.XrySpecError as e:
                if "unknown item" in str(e) or "is not allowed" in str(e):
                    raise
            self.pos = saved_pos
            self.modified_xry = saved_mod
            self.next_containers = saved_nc

        # Bound pool variable compile-time slot equality/inequality: `<v1> ==/!= <v2>`
        if t.kind == "IDENT" and t.text in self.bound_vars and (self._peek(1) is None or self._peek(1).kind != "DOT"):
            self._pop()
            op_tok = self._peek()
            if op_tok is None or op_tok.kind != "OP" or op_tok.text not in ("==", "!="):
                raise self._err(f"bound pool variable {t.text!r} requires `.<field>` or `==`/`!=` with another bound variable")
            self._pop()
            rhs_tok = self._peek()
            if rhs_tok is None or rhs_tok.kind != "IDENT" or rhs_tok.text not in self.bound_vars:
                got = rhs_tok.text if rhs_tok else "<eof>"
                raise self._err(f"expected bound pool variable after `{t.text} {op_tok.text}`, got {got!r}")
            self._pop()
            p1, idx1 = self.bound_vars[t.text]
            p2, idx2 = self.bound_vars[rhs_tok.text]
            if p1 != p2:
                raise self._err(
                    f"cannot compare bound variables {t.text!r} (pool {p1!r}) and {rhs_tok.text!r} (pool {p2!r}) from different pools"
                )
            return BConst((idx1 == idx2) if op_tok.text == "==" else (idx1 != idx2))

        # Distinguish boolean/enum/record/container atom vs integer comparison.
        if t.kind == "IDENT":
            if t.text in self.expr_macros:
                mname = t.text
                macro = self.expr_macros[mname]
                if mname in self.macro_stack:
                    chain = " -> ".join([*self.macro_stack, mname])
                    raise self._err(f"cyclic expression macro call: {chain}")
                self._pop()
                nxt = self._peek()
                if nxt is not None and nxt.kind == "DOT":
                    nt = self._peek(1)
                    suffix = f".{nt.text}" if nt is not None and nt.kind == "IDENT" else "."
                    raise self._err(f"expression macro {mname!r} does not support `{suffix}`")
                if nxt is not None and nxt.kind == "LBRACK":
                    raise self._err(f"expression macro {mname!r} cannot be indexed with `[...]`")
                raw_args: list[str] = []
                if nxt is not None and nxt.kind == "LPAREN":
                    self._pop()
                    if (rp := self._peek()) is not None and rp.kind == "RPAREN":
                        self._pop()
                    else:
                        arg_start_tok = self._peek()
                        if arg_start_tok is None:
                            raise self._err(f"unclosed '(' in call to `{mname}(...)`")
                        depth = 1
                        brack_depth = 0
                        last_tok: _Tok | None = None
                        while True:
                            cur = self._peek()
                            if cur is None:
                                raise self._err(f"unclosed '(' in call to `{mname}(...)`")
                            if cur.kind == "LPAREN":
                                depth += 1
                                last_tok = self._pop()
                            elif cur.kind == "LBRACK":
                                brack_depth += 1
                                last_tok = self._pop()
                            elif cur.kind == "RBRACK":
                                if brack_depth == 0:
                                    raise self._err(f"unexpected ']' in call to `{mname}(...)`")
                                brack_depth -= 1
                                last_tok = self._pop()
                            elif cur.kind == "RPAREN":
                                if depth == 1:
                                    if brack_depth != 0:
                                        raise self._err(f"unclosed '[' in call to `{mname}(...)`")
                                    if last_tok is None:
                                        raise self._err(f"empty argument in call to `{mname}(...)`")
                                    raw_args.append(self.raw[arg_start_tok.start : last_tok.end].strip())
                                    self._pop()
                                    break
                                depth -= 1
                                last_tok = self._pop()
                            elif cur.kind == "COMMA" and depth == 1 and brack_depth == 0:
                                if last_tok is None:
                                    raise self._err(f"empty argument before ',' in call to `{mname}(...)`")
                                raw_args.append(self.raw[arg_start_tok.start : last_tok.end].strip())
                                self._pop()
                                arg_start_tok = self._peek()
                                last_tok = None
                                if arg_start_tok is None:
                                    raise self._err(f"unclosed '(' in call to `{mname}(...)`")
                            else:
                                last_tok = self._pop()

                subs = _validate_macro_args(
                    mname,
                    macro.params,
                    macro.distinct_params,
                    raw_args,
                    decl_by_domain=self.decl_by_domain,
                    states=self.states,
                    roles=self.roles,
                    users=self.users,
                    records=self.records,
                    pools=self.pools,
                    queues=self.queues,
                    bags=self.bags,
                    bound_vars=self.bound_vars,
                    parse_expr_fn=lambda e_s, w_s: self._sub_parse(e_s, w_s),
                    allow_slot_refs=True,
                    ln=self.ln,
                    fn=self.fn,
                )
                if self.used_expr_macros is not None and mname not in self.used_expr_macros:
                    self.used_expr_macros.append(mname)
                cmp_nxt = self._peek()
                if cmp_nxt is not None and cmp_nxt.kind == "OP" and cmp_nxt.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean expression macro `{mname}` cannot be compared with `{cmp_nxt.text}`")
                if mname in self.expr_macro_overrides:
                    return BConst(self.expr_macro_overrides[mname])

                callee_bvs: dict[str, tuple[str, int]] = {}
                if self.bound_vars and subs:
                    non_bv_lhs = {"state", "actor"} | set(self.decl_by_domain) | self.records
                    bv_rename = {bv: self.alloc_fresh_bv("_cbv") for bv in self.bound_vars}
                    for bv, cbv in bv_rename.items():
                        callee_bvs[cbv] = self.bound_vars[bv]
                    subs = {
                        pk: _rename_caller_bound_vars_in_arg(pv, bv_rename, non_bv_lhs, self.ln, self.fn)
                        for pk, pv in subs.items()
                    }
                alpha_tmpl = _alpha_rename_template(macro.expr, self.alloc_fresh_bv)
                expanded = re.sub(r"\{([^{}]+)\}", lambda m: subs[m.group(1)], alpha_tmpl)
                sub_ast, sub_mods, sub_nc = self._sub_parse(
                    expanded,
                    f"{self.where} ({mname})",
                    stack=(*self.macro_stack, mname),
                    bound_vars_override=callee_bvs,
                    depth_base=self.nesting,
                )
                self.modified_xry.update(sub_mods)
                self.next_containers.update(sub_nc)
                return sub_ast

            saved_pos = self.pos
            saved_mod = set(self.modified_xry)
            saved_nc = set(self.next_containers)
            is_next, had_parens = self._parse_next_prefix()
            ref_kind, ref_val = self._parse_target_ref(is_next, had_parens)

            if ref_kind == "queue_empty":
                q = self.queues[ref_val]
                nxt_tok = self._peek()
                if nxt_tok is not None and nxt_tok.kind == "OP" and nxt_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean `{q.name}.empty` cannot be compared with `{nxt_tok.text}`")
                return IntCmp("==", IVar(f"{q.name}__len", is_next=is_next), IConst(0))

            if ref_kind == "queue_full":
                q = self.queues[ref_val]
                nxt_tok = self._peek()
                if nxt_tok is not None and nxt_tok.kind == "OP" and nxt_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean `{q.name}.full` cannot be compared with `{nxt_tok.text}`")
                return IntCmp("==", IVar(f"{q.name}__len", is_next=is_next), IConst(q.cap))

            if ref_kind == "queue_head":
                q = self.queues[ref_val]
                op_tok = self._peek()
                if op_tok is None or op_tok.kind != "OP" or op_tok.text not in ("==", "!="):
                    raise self._err(f"`{q.name}.head` requires `== <item>` or `!= <item>`")
                self._pop()
                vt = self._peek()
                if vt is None or vt.kind not in ("IDENT", "INT"):
                    raise self._err(f"expected item after `{q.name}.head {op_tok.text}`")
                self._pop()
                if vt.text not in q.items:
                    raise self._err(f"unknown item {vt.text!r} for queue {q.name!r}" + _did_you_mean(vt.text, q.items))
                return self._queue_head_expr(q.name, vt.text, op_tok.text == "==", is_next)

            if ref_kind == "queue_contains":
                qname, item = ref_val
                q = self.queues[qname]
                nxt_tok = self._peek()
                if nxt_tok is not None and nxt_tok.kind == "OP" and nxt_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean `{qname}.contains(...)` cannot be compared with `{nxt_tok.text}`")
                terms = tuple(
                    BAnd(
                        (
                            EnumEq(f"{qname}__slot_{k}", item, positive=True, is_next=is_next),
                            IntCmp(">", IVar(f"{qname}__len", is_next=is_next), IConst(k)),
                        )
                    )
                    for k in range(q.cap)
                )
                return terms[0] if len(terms) == 1 else BOr(terms)

            if ref_kind == "bag_empty":
                b = self.bags[ref_val]
                nxt_tok = self._peek()
                if nxt_tok is not None and nxt_tok.kind == "OP" and nxt_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean `{b.name}.empty` cannot be compared with `{nxt_tok.text}`")
                return IntCmp("==", IVar(f"{b.name}__len", is_next=is_next), IConst(0))

            if ref_kind == "bag_full":
                b = self.bags[ref_val]
                nxt_tok = self._peek()
                if nxt_tok is not None and nxt_tok.kind == "OP" and nxt_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean `{b.name}.full` cannot be compared with `{nxt_tok.text}`")
                return IntCmp("==", IVar(f"{b.name}__len", is_next=is_next), IConst(b.cap))

            if ref_kind == "bag_has":
                bname, item = ref_val
                nxt_tok = self._peek()
                if nxt_tok is not None and nxt_tok.kind == "OP" and nxt_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean `{bname}.has(...)` cannot be compared with `{nxt_tok.text}`")
                return IntCmp(">", IVar(f"{bname}__cnt_{item}", is_next=is_next), IConst(0))

            assert ref_kind == "decl"
            decl: VarDecl = ref_val
            vname = decl.domain_name
            if decl.kind in ("flag", "var"):
                if is_next:
                    self.modified_xry.add(decl.xry_name)
                nxt_tok = self._peek()
                if nxt_tok is not None and nxt_tok.kind == "OP" and nxt_tok.text in ("==", "!=", "<", "<=", ">", ">="):
                    raise self._err(f"boolean `{vname}` cannot be compared with `{nxt_tok.text}`")
                return BoolRef(vname, positive=True, is_next=is_next)

            if decl.kind in ("state", "enum"):
                op_tok = self._peek()
                if op_tok is None or op_tok.kind != "OP" or op_tok.text not in ("==", "!="):
                    raise self._err(f"`{vname}` requires `== <value>` or `!= <value>`")
                self._pop()
                vt = self._peek()
                if vt is None or vt.kind not in ("IDENT", "INT"):
                    raise self._err(f"expected value after `{vname} {op_tok.text}`")
                self._pop()
                if vt.text not in decl.values:
                    raise self._err(
                        f"unknown value {vt.text!r} for `{vname}`" + _did_you_mean(vt.text, decl.values)
                    )
                if is_next:
                    self.modified_xry.add(decl.xry_name)
                pos = op_tok.text == "=="
                if decl.kind == "state":
                    return StateEq(vt.text, positive=pos, is_next=is_next)
                return EnumEq(vname, vt.text, positive=pos, is_next=is_next)

            if decl.kind == "record":
                op_tok = self._peek()
                if op_tok is not None and op_tok.kind == "IDENT" and op_tok.text == "has_role":
                    self._pop()
                    rt = self._peek()
                    if rt is None or rt.kind != "IDENT" or rt.text not in self.roles:
                        got = rt.text if rt else "<eof>"
                        raise self._err(f"unknown role {got!r} in `{vname} has_role`" + _did_you_mean(got, self.roles))
                    self._pop()
                    if is_next:
                        self.modified_xry.add(decl.xry_name)
                    return RecHasRole(vname, rt.text, positive=True, is_next=is_next)
                if op_tok is None or op_tok.kind != "OP" or op_tok.text not in ("==", "!="):
                    raise self._err(f"record slot `{vname}` expects `==`, `!=`, or `has_role`")
                self._pop()
                is_next2, had_parens2 = self._parse_next_prefix()
                rhs_tok = self._peek()
                if rhs_tok is None or rhs_tok.kind != "IDENT":
                    raise self._err(f"expected `none`, a user, or a record slot after `{vname} {op_tok.text}`")
                self._pop()
                rname = rhs_tok.text
                if had_parens2:
                    rp2 = self._peek()
                    if rp2 is None or rp2.kind != "RPAREN":
                        raise self._err("expected ')' after variable inside `next(...)`")
                    self._pop()
                if is_next or is_next2:
                    if is_next:
                        self.modified_xry.add(decl.xry_name)
                    if is_next2:
                        rdecl = self.decl_by_domain.get(rname)
                        if rdecl is not None:
                            self.modified_xry.add(rdecl.xry_name)
                pos = op_tok.text == "=="
                if rname == "none" and not is_next2:
                    return RecEqUser(vname, "none", positive=pos, is_next=is_next)
                if rname in self.users and not is_next2:
                    return RecEqUser(vname, rname, positive=pos, is_next=is_next)
                if rname in self.records:
                    return RecEqRec(vname, rname, positive=pos, is_next1=is_next, is_next2=is_next2)
                raise self._err(
                    f"unknown record operand {rname!r} (expected `none`, a user, or a record slot)"
                    + _did_you_mean(rname, self.users | self.records | {"none"})
                )

            assert decl.kind in ("counter", "int")
            self.pos = saved_pos
            self.modified_xry = saved_mod
            self.next_containers = saved_nc

        # Integer comparison: <int_expr> <cmp_op> <int_expr>
        lhs = self._parse_int_expr()
        cmp_tok = self._peek()
        if cmp_tok is None or cmp_tok.kind != "OP" or cmp_tok.text not in ("==", "!=", "<", "<=", ">", ">="):
            raise self._err(f"integer expression must be compared with ==, !=, <, <=, >, or >= in {self.raw!r}")
        self._pop()
        rhs = self._parse_int_expr()

        return self._make_int_cmp(cmp_tok.text, lhs, rhs)

    def _parse_int_expr(self) -> IntExpr:
        lhs = self._parse_int_term()
        while (t := self._peek()) is not None and t.kind == "OP" and t.text in ("+", "-"):
            self._pop()
            rhs = self._parse_int_term()
            lhs = IBin(t.text, lhs, rhs)
        return lhs

    def _parse_int_term(self) -> IntExpr:
        t = self._peek()
        if t is None:
            raise self._err(f"expected integer term in {self.raw!r}")
        if t.kind == "OP" and t.text == "-":
            self._pop()
            sub = self._parse_int_term()
            if isinstance(sub, IConst):
                return IConst(-sub.value)
            return INeg(sub)
        if t.kind == "INT":
            self._pop()
            return IConst(int(t.text))
        if t.kind == "LPAREN":
            self._pop()
            sub = self._parse_int_expr()
            closing = self._peek()
            if closing is None or closing.kind != "RPAREN":
                raise self._err(f"missing ')' in integer expression {self.raw!r}")
            self._pop()
            return sub
        if t.kind == "IDENT":
            is_next, had_parens = self._parse_next_prefix()
            ref_kind, ref_val = self._parse_target_ref(is_next, had_parens)
            if ref_kind != "decl" or ref_val.kind not in ("counter", "int"):
                desc = ref_val.domain_name if ref_kind == "decl" else str(ref_val)
                raise self._err(
                    f"{desc!r} is not an integer/counter variable"
                    + _did_you_mean(desc, [k for k, d in self.decl_by_domain.items() if d.kind in ("counter", "int")])
                )
            if is_next and not ref_val.is_container_internal:
                self.modified_xry.add(ref_val.xry_name)
            return IVar(ref_val.domain_name, is_next=is_next)
        raise self._err(f"expected integer term, got {t.text!r}")
