"""Transition, action, directive, and post-apply conflict parser for declarative DSFL specs."""
from __future__ import annotations

import itertools
import re
from pathlib import Path

import bmc_compiler as bc
from declarative_expr import (
    _ExprParser,
    _did_you_mean,
    _reject_double_underscore,
    _rename_caller_bound_vars_in_arg,
    _resolve_includes,
    _resolve_target_ref_name,
    _spec_err,
    _strip_line_comment,
    _strip_optional_when,
    _validate_macro_args,
)
from declarative_schema import (
    ActionDef,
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
    CANONICAL_KEYWORDS,
    DeclarativeSchema,
    DeclarativeSpec,
    EnumEq,
    EnumEqEnum,
    FairAction,
    FairExpr,
    FairImp,
    IBin,
    IConst,
    IVar,
    IntCmp,
    PoolDef,
    PoolFieldDef,
    QueueDef,
    RecEqUser,
    StateEq,
    TransitionMeta,
    UnchangedExpr,
    VarDecl,
    _BAG_CLAUSE_KEYWORDS,
    _CLAUSE_KEYWORDS,
    _IDENT_RE,
    _QUEUE_CLAUSE_KEYWORDS,
    _RESERVED_BASE,
    _alpha_rename_template,
    _parse_transition_clauses,
    _split_balanced_call,
)

def _parse_ident_list(text: str, what: str, ln: int | None, fn: str | None) -> list[str]:
    parts = [p.strip() for p in text.replace(",", " ").split() if p.strip()]
    if not parts:
        raise _spec_err(f"`{what}` expects at least one identifier", ln, fn)
    for p in parts:
        if not _IDENT_RE.fullmatch(p):
            raise _spec_err(f"invalid identifier {p!r} in `{what}`", ln, fn)
    return parts


def _split_target_refs(text: str) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    depth = 0
    for ch in text:
        if ch == "[":
            depth += 1
            cur.append(ch)
        elif ch == "]" and depth > 0:
            depth -= 1
            cur.append(ch)
        elif depth == 0 and (ch.isspace() or ch == ","):
            if cur:
                items.append("".join(cur))
                cur.clear()
        else:
            cur.append(ch)
    if cur:
        items.append("".join(cur))
    return items


def _split_top_level_arrow(text: str) -> tuple[str, str] | None:
    depth = 0
    hits: list[int] = []
    i = 0
    while i < len(text) - 1:
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif depth == 0 and text[i : i + 2] == "->":
            # Distinguish `<->` vs `->`
            if i > 0 and text[i - 1] == "<":
                i += 2
                continue
            hits.append(i)
            i += 2
            continue
        i += 1
    if len(hits) != 1:
        return None
    idx = hits[0]
    return text[:idx].strip(), text[idx + 2 :].strip()


def _substitute_actor_in_expr(expr: BoolExpr, user: str) -> BoolExpr:
    if isinstance(expr, ActorEqSlot):
        return RecEqUser(expr.slot, user, positive=expr.positive)
    if isinstance(expr, BNot):
        return BNot(_substitute_actor_in_expr(expr.sub, user))
    if isinstance(expr, BAnd):
        return BAnd(tuple(_substitute_actor_in_expr(x, user) for x in expr.items))
    if isinstance(expr, BOr):
        return BOr(tuple(_substitute_actor_in_expr(x, user) for x in expr.items))
    if isinstance(expr, BImp):
        return BImp(_substitute_actor_in_expr(expr.lhs, user), _substitute_actor_in_expr(expr.rhs, user))
    if isinstance(expr, BIff):
        return BIff(_substitute_actor_in_expr(expr.lhs, user), _substitute_actor_in_expr(expr.rhs, user))
    return expr


def parse_declarative_spec(
    schema: DeclarativeSchema,
    text: str,
    *,
    base_dir: Path | None = None,
    source_name: str | None = None,
    disabled_macros: frozenset[str] = frozenset(),
    expr_macro_overrides: dict[str, bool] | None = None,
    disabled_effect_macros: frozenset[str] = frozenset(),
) -> DeclarativeSpec:
    resolved = _resolve_includes(
        text,
        schema.keywords["include"],
        bool(schema.features["includes"]),
        base_dir,
        source_name,
    )

    mode = schema.default_mode
    seen_mode = False
    steps = schema.default_steps
    seen_steps = False
    steps_loc: tuple[int | None, str | None] = (None, None)

    states: list[str] = []
    seen_states_dir = False
    initial_state: str | None = None
    seen_initial_dir = False
    roles: list[str] = []
    seen_roles_dir = False
    users: dict[str, tuple[str, ...]] = {}
    records: list[str] = []
    seen_records_dir = False

    flags: list[str] = []
    vars_bool: list[str] = []
    counters: list[tuple[str, int, int]] = []  # (name, lo, hi), init=0
    ints: list[tuple[str, int, int]] = []
    enums: list[tuple[str, tuple[str, ...]]] = []

    pools: dict[str, PoolDef] = {}
    queues: dict[str, QueueDef] = {}
    bags: dict[str, BagDef] = {}

    raw_items: dict[str, list[tuple[int, str | None, str]]] = {
        k: []
        for k in (
            "init",
            "deny",
            "transition",
            "action",
            "trans",
            "forbid",
            "eventually",
            "always_eventually",
            "fair",
            "weak_fair",
            "strong_fair",
        )
    }
    assume_items: list[tuple[int, str | None, str, str]] = []
    macro_calls: list[tuple[int, str | None, str, str]] = []

    all_active_surfaces = set(schema.surface_to_canonical) | set(schema.properties)

    def _parse_pool_field(seg: str, pname: str, fln: int | None, ffn: str | None) -> PoolFieldDef:
        if ":" not in seg:
            raise _spec_err(f"pool {pname!r} field {seg!r} must have `<name>: <type>`", fln, ffn)
        fname_raw, ftype_raw = seg.split(":", 1)
        fname = fname_raw.strip()
        if not _IDENT_RE.fullmatch(fname):
            raise _spec_err(f"invalid field name {fname!r} in pool {pname!r}", fln, ffn)
        _reject_double_underscore(fname, f"pool {pname!r} field", fln, ffn)
        type_part = ftype_raw
        def_part: str | None = None
        if "=" in ftype_raw:
            type_part, def_raw = ftype_raw.split("=", 1)
            def_part = def_raw.strip()
            if not def_part:
                raise _spec_err(f"pool {pname!r} field {fname!r}: missing default value after '='", fln, ffn)
        type_part = type_part.strip()
        if type_part == "bool":
            if def_part is not None and def_part not in ("true", "false"):
                raise _spec_err(
                    f"pool {pname!r} field {fname!r}: bool default must be 'true' or 'false', got {def_part!r}",
                    fln,
                    ffn,
                )
            return PoolFieldDef(fname, "bool", (), (def_part == "true") if def_part is not None else None)
        m_enum = re.fullmatch(r"enum\s*\(([^()]*)\)", type_part)
        if m_enum:
            vals = [v.strip() for v in m_enum.group(1).split(",") if v.strip()] if m_enum.group(1).strip() else []
            if not vals or any(not re.fullmatch(r"[A-Za-z0-9_]+", v) for v in vals):
                raise _spec_err(f"pool {pname!r} field {fname!r}: invalid enum values in {type_part!r}", fln, ffn)
            for v in vals:
                _reject_double_underscore(v, f"pool {pname!r} field {fname!r} enum value", fln, ffn)
            if len(set(vals)) != len(vals):
                raise _spec_err(f"pool {pname!r} field {fname!r}: duplicate enum value", fln, ffn)
            if len(vals) > schema.limits["max_enum_values"] or len(vals) > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"pool {pname!r} field {fname!r} has {len(vals)} enum values (> max_enum_values={schema.limits['max_enum_values']})",
                    fln,
                    ffn,
                )
            if def_part is not None and def_part not in vals:
                raise _spec_err(
                    f"pool {pname!r} field {fname!r}: unknown enum default {def_part!r}" + _did_you_mean(def_part, vals),
                    fln,
                    ffn,
                )
            return PoolFieldDef(fname, "enum", tuple(vals), def_part)
        m_int = re.fullmatch(r"int\s+(-?\d+)\.\.(-?\d+)", type_part)
        if m_int:
            lo, hi = int(m_int.group(1)), int(m_int.group(2))
            if lo > hi:
                raise _spec_err(f"pool {pname!r} field {fname!r}: int bounds {lo}..{hi} have lo > hi", fln, ffn)
            width = hi - lo + 1
            if width > schema.limits["max_int_width"] or width > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"pool {pname!r} field {fname!r} int width ({width}) exceeds limit ({schema.limits['max_int_width']})",
                    fln,
                    ffn,
                )
            def_int: int | None = None
            if def_part is not None:
                if not re.fullmatch(r"-?\d+", def_part):
                    raise _spec_err(
                        f"pool {pname!r} field {fname!r}: int default must be an integer, got {def_part!r}", fln, ffn
                    )
                def_int = int(def_part)
                if def_int < lo or def_int > hi:
                    raise _spec_err(
                        f"pool {pname!r} field {fname!r}: default {def_int} is outside bounds {lo}..{hi}", fln, ffn
                    )
            return PoolFieldDef(fname, "int", (lo, hi), def_int)
        raise _spec_err(
            f"pool {pname!r} field {fname!r}: expected `bool`, `enum(v1, ...)`, or `int lo..hi`, got {type_part!r}",
            fln,
            ffn,
        )

    def _split_pool_segments(chunk: str, fln: int | None, ffn: str | None) -> list[str]:
        segs: list[str] = []
        cur: list[str] = []
        depth = 0
        for ch in chunk:
            if ch == "(":
                depth += 1
                cur.append(ch)
            elif ch == ")":
                if depth == 0:
                    raise _spec_err("unexpected ')' in `pool` field declaration", fln, ffn)
                depth -= 1
                cur.append(ch)
            elif depth == 0 and ch in (";", ","):
                s = "".join(cur).strip()
                if s:
                    segs.append(s)
                cur.clear()
            else:
                cur.append(ch)
        if depth != 0:
            raise _spec_err("unclosed '(' in `pool` field declaration", fln, ffn)
        s = "".join(cur).strip()
        if s:
            segs.append(s)
        return segs

    line_idx = 0
    while line_idx < len(resolved):
        sl = resolved[line_idx]
        line_idx += 1
        ln, fn = sl.line_no, sl.file
        line = _strip_line_comment(sl.text).strip()
        if not line:
            continue
        parts = line.split(None, 1)
        head = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""

        canon = schema.surface_to_canonical.get(head)
        if canon is None:
            if head in schema.properties:
                macro_def = schema.properties[head]
                if not rest and macro_def.params:
                    raise _spec_err(f"`{head}` requires arguments", ln, fn)
                macro_calls.append((ln, fn, head, rest))
                continue
            if head in schema.expr_macros:
                raise _spec_err(
                    f"expression macro {head!r} cannot be used as a top-level directive; use it inside an expression",
                    ln,
                    fn,
                )
            if head in schema.effect_macros:
                apply_kw_surf = schema.keywords.get("apply", "apply")
                raise _spec_err(
                    f"effect macro {head!r} cannot be used as a top-level directive; use `{apply_kw_surf} {head}` inside a transition/action",
                    ln,
                    fn,
                )
            # Friendly error when using a known keyword disabled by features.
            disabled_match = [c for c, surf in schema.keywords.items() if surf == head]
            if disabled_match:
                raise _spec_err(f"`{head}` is not enabled in domain `{schema.name}`", ln, fn)
            raise _spec_err(f"unknown directive {head!r}" + _did_you_mean(head, all_active_surfaces), ln, fn)

        if canon == "mode":
            if seen_mode:
                raise _spec_err(f"duplicate `{head}` directive", ln, fn)
            seen_mode = True
            if rest not in bc.MODES:
                raise _spec_err(f"unknown mode {rest!r} (expected one of: {', '.join(bc.MODES)})", ln, fn)
            if rest not in schema.allowed_modes:
                raise _spec_err(
                    f"mode {rest!r} is not allowed in domain `{schema.name}` "
                    f"(allowed: {', '.join(schema.allowed_modes)})",
                    ln,
                    fn,
                )
            mode = rest
        elif canon == "steps":
            if seen_steps:
                raise _spec_err(f"duplicate `{head}` directive", ln, fn)
            seen_steps = True
            steps_loc = (ln, fn)
            if not (rest.isascii() and rest.isdigit()):
                raise _spec_err(f"`{head}` needs a non-negative integer, got {rest!r}", ln, fn)
            steps = int(rest)
            if steps > schema.limits["max_steps"]:
                raise _spec_err(
                    f"`{head}` ({steps}) exceeds domain limit max_steps={schema.limits['max_steps']}", ln, fn
                )
        elif canon == "states":
            if seen_states_dir:
                raise _spec_err(f"duplicate `{head}` declaration", ln, fn)
            seen_states_dir = True
            slist = _parse_ident_list(rest, head, ln, fn)
            for s in slist:
                _reject_double_underscore(s, "state", ln, fn)
            if len(slist) < 2:
                raise _spec_err(f"`{head}` requires at least 2 states", ln, fn)
            if len(slist) > schema.limits["max_states"]:
                raise _spec_err(f"too many states ({len(slist)} > max_states={schema.limits['max_states']})", ln, fn)
            if len(set(slist)) != len(slist):
                raise _spec_err(f"duplicate state in `{head}`", ln, fn)
            states = slist
        elif canon == "initial":
            if seen_initial_dir:
                raise _spec_err(f"duplicate `{head}` directive", ln, fn)
            seen_initial_dir = True
            if not _IDENT_RE.fullmatch(rest):
                raise _spec_err(f"`{head}` expects one state name, got {rest!r}", ln, fn)
            initial_state = rest
        elif canon == "roles":
            if seen_roles_dir:
                raise _spec_err(f"duplicate `{head}` declaration", ln, fn)
            seen_roles_dir = True
            rlist = _parse_ident_list(rest, head, ln, fn)
            for r in rlist:
                _reject_double_underscore(r, "role", ln, fn)
            if len(rlist) > schema.limits["max_roles"]:
                raise _spec_err(f"too many roles ({len(rlist)} > max_roles={schema.limits['max_roles']})", ln, fn)
            if len(set(rlist)) != len(rlist):
                raise _spec_err(f"duplicate role in `{head}`", ln, fn)
            roles = rlist
        elif canon == "user":
            if ":" not in rest:
                raise _spec_err(f"`{head}` needs the form `{head} <name>: <r1>, ...`", ln, fn)
            uname_raw, r_raw = rest.split(":", 1)
            uname = uname_raw.strip()
            if not _IDENT_RE.fullmatch(uname):
                raise _spec_err(f"invalid user name {uname!r}", ln, fn)
            if "__" in uname:
                raise _spec_err(f"user name {uname!r} must not contain '__'", ln, fn)
            if uname in users:
                raise _spec_err(f"duplicate user {uname!r}", ln, fn)
            uroles = _parse_ident_list(r_raw, f"{head} {uname}", ln, fn)
            if len(set(uroles)) != len(uroles):
                raise _spec_err(f"duplicate role for user {uname!r}", ln, fn)
            users[uname] = tuple(uroles)
            if len(users) > schema.limits["max_users"]:
                raise _spec_err(f"too many users ({len(users)} > max_users={schema.limits['max_users']})", ln, fn)
        elif canon == "records":
            if seen_records_dir:
                raise _spec_err(f"duplicate `{head}` declaration", ln, fn)
            seen_records_dir = True
            reclist = _parse_ident_list(rest, head, ln, fn)
            for rec in reclist:
                _reject_double_underscore(rec, "record slot", ln, fn)
            if len(set(reclist)) != len(reclist):
                raise _spec_err(f"duplicate record slot in `{head}`", ln, fn)
            records = reclist
            if len(records) > schema.limits["max_records"]:
                raise _spec_err(
                    f"too many record slots ({len(records)} > max_records={schema.limits['max_records']})", ln, fn
                )
        elif canon == "flags":
            flist = _parse_ident_list(rest, head, ln, fn)
            for fl in flist:
                _reject_double_underscore(fl, "flag", ln, fn)
                if fl in flags:
                    raise _spec_err(f"duplicate flag {fl!r}", ln, fn)
                flags.append(fl)
        elif canon == "var":
            if not _IDENT_RE.fullmatch(rest):
                raise _spec_err(f"invalid bool variable name {rest!r}", ln, fn)
            _reject_double_underscore(rest, "bool variable", ln, fn)
            vars_bool.append(rest)
        elif canon == "counter":
            m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s+(?:0\.\.)?(\d+)", rest)
            if not m:
                raise _spec_err(f"`{head}` needs `<name> <max>` (or `<name> 0..<max>`), got {rest!r}", ln, fn)
            cname, hi = m.group(1), int(m.group(2))
            _reject_double_underscore(cname, "counter", ln, fn)
            if hi < 1:
                raise _spec_err(f"`{head}` {cname!r} max must be >= 1, got {hi}", ln, fn)
            width = hi + 1
            if width > schema.limits["max_int_width"] or width > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"`{head}` {cname!r} range width ({width}) exceeds limit ({schema.limits['max_int_width']})", ln, fn
                )
            counters.append((cname, 0, hi))
        elif canon == "int":
            m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s+(-?\d+)\.\.(-?\d+)", rest)
            if not m or int(m.group(2)) > int(m.group(3)):
                raise _spec_err(f"`{head}` needs `<name> lo..hi` with lo <= hi, got {rest!r}", ln, fn)
            iname, lo, hi = m.group(1), int(m.group(2)), int(m.group(3))
            _reject_double_underscore(iname, "int", ln, fn)
            width = hi - lo + 1
            if width > schema.limits["max_int_width"] or width > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"`{head}` {iname!r} range width ({width}) exceeds limit ({schema.limits['max_int_width']})", ln, fn
                )
            ints.append((iname, lo, hi))
        elif canon == "enum":
            if "=" not in rest:
                raise _spec_err(f"`{head}` needs `<name> = v1 | v2 | ...`", ln, fn)
            ename_raw, vals_raw = rest.split("=", 1)
            ename = ename_raw.strip()
            if not _IDENT_RE.fullmatch(ename):
                raise _spec_err(f"invalid enum name {ename!r}", ln, fn)
            _reject_double_underscore(ename, "enum", ln, fn)
            vals = [v.strip() for v in vals_raw.split("|")]
            if not vals or any(not re.fullmatch(r"[A-Za-z0-9_]+", v) for v in vals):
                raise _spec_err(f"invalid enum values in `{line}`", ln, fn)
            for v in vals:
                _reject_double_underscore(v, f"enum {ename!r} value", ln, fn)
            if len(set(vals)) != len(vals):
                raise _spec_err(f"duplicate value in enum {ename!r}", ln, fn)
            if len(vals) > schema.limits["max_enum_values"] or len(vals) > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"enum {ename!r} has {len(vals)} values (> max_enum_values={schema.limits['max_enum_values']})",
                    ln,
                    fn,
                )
            enums.append((ename, tuple(vals)))
        elif canon == "pool":
            if "{" not in rest:
                raise _spec_err(f"`{head}` needs `<name> <size> {{ <field>: <type> ... }}`", ln, fn)
            before_brace, after_brace = rest.split("{", 1)
            hdr_toks = before_brace.split()
            if len(hdr_toks) != 2:
                raise _spec_err(f"`{head}` needs `<name> <size> {{ ... }}`", ln, fn)
            pname, size_str = hdr_toks
            if not _IDENT_RE.fullmatch(pname):
                raise _spec_err(f"invalid pool name {pname!r}", ln, fn)
            _reject_double_underscore(pname, "pool", ln, fn)
            if pname in pools:
                raise _spec_err(f"duplicate pool {pname!r}", ln, fn)
            if not (size_str.isascii() and size_str.isdigit()):
                raise _spec_err(f"pool {pname!r} size must be a positive integer, got {size_str!r}", ln, fn)
            psize = int(size_str)
            if psize < 1 or psize > schema.limits["max_pool_size"]:
                raise _spec_err(
                    f"pool {pname!r} size ({psize}) must be in 1..{schema.limits['max_pool_size']}", ln, fn
                )
            if len(pools) + 1 > schema.limits["max_pools"]:
                raise _spec_err(
                    f"too many pools ({len(pools) + 1} > max_pools={schema.limits['max_pools']})", ln, fn
                )

            chunks: list[tuple[int | None, str | None, str]] = []
            if "}" in after_brace:
                if "{" in after_brace.split("}", 1)[0]:
                    raise _spec_err("nested '{' in `pool` block", ln, fn)
                body_part, trailing = after_brace.split("}", 1)
                if trailing.strip():
                    raise _spec_err(f"unexpected trailing text after '}}' in `pool`: {trailing.strip()!r}", ln, fn)
                if body_part.strip():
                    chunks.append((ln, fn, body_part))
            else:
                if after_brace.strip():
                    chunks.append((ln, fn, after_brace))
                closed = False
                while line_idx < len(resolved):
                    sl2 = resolved[line_idx]
                    line_idx += 1
                    t2 = _strip_line_comment(sl2.text).strip()
                    if not t2:
                        continue
                    if "}" in t2:
                        before_end, trailing = t2.split("}", 1)
                        if "{" in before_end:
                            raise _spec_err("nested '{' in `pool` block", sl2.line_no, sl2.file)
                        if trailing.strip():
                            raise _spec_err(
                                f"unexpected trailing text after '}}' in `pool`: {trailing.strip()!r}",
                                sl2.line_no,
                                sl2.file,
                            )
                        if before_end.strip():
                            chunks.append((sl2.line_no, sl2.file, before_end))
                        closed = True
                        break
                    if "{" in t2:
                        raise _spec_err("nested '{' in `pool` block", sl2.line_no, sl2.file)
                    chunks.append((sl2.line_no, sl2.file, t2))
                if not closed:
                    raise _spec_err(f"unclosed `pool` {pname!r} (missing '}}')", ln, fn)

            pfields: list[PoolFieldDef] = []
            pfield_map: dict[str, PoolFieldDef] = {}
            for fln, ffn, chunk in chunks:
                for seg in _split_pool_segments(chunk, fln, ffn):
                    pf = _parse_pool_field(seg, pname, fln, ffn)
                    if pf.name in pfield_map:
                        raise _spec_err(f"duplicate field {pf.name!r} in pool {pname!r}", fln, ffn)
                    pfields.append(pf)
                    pfield_map[pf.name] = pf
            if not pfields:
                raise _spec_err(f"pool {pname!r} must declare at least one field", ln, fn)
            if len(pfields) > schema.limits["max_pool_fields"]:
                raise _spec_err(
                    f"pool {pname!r} has {len(pfields)} fields (> max_pool_fields={schema.limits['max_pool_fields']})",
                    ln,
                    fn,
                )
            pools[pname] = PoolDef(pname, psize, tuple(pfields), pfield_map)
        elif canon == "queue":
            m_q = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s+cap\s+(\d+)\s+of\s*\(([^()]*)\)", rest)
            if not m_q:
                raise _spec_err(f"`{head}` needs `<name> cap <C> of (v1, v2, ...)`, got {rest!r}", ln, fn)
            qname, qcap = m_q.group(1), int(m_q.group(2))
            _reject_double_underscore(qname, "queue", ln, fn)
            if qname in queues:
                raise _spec_err(f"duplicate queue {qname!r}", ln, fn)
            if qcap < 1 or qcap > schema.limits["max_queue_cap"]:
                raise _spec_err(
                    f"queue {qname!r} capacity ({qcap}) must be in 1..{schema.limits['max_queue_cap']}", ln, fn
                )
            if len(queues) + 1 > schema.limits["max_queues"]:
                raise _spec_err(
                    f"too many queues ({len(queues) + 1} > max_queues={schema.limits['max_queues']})", ln, fn
                )
            if qcap + 1 > schema.limits["max_int_width"] or qcap + 1 > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"queue {qname!r} capacity width ({qcap + 1}) exceeds max_int_width={schema.limits['max_int_width']}",
                    ln,
                    fn,
                )
            raw_items_q = [v.strip() for v in m_q.group(3).split(",")] if m_q.group(3).strip() else []
            if not raw_items_q or any(not re.fullmatch(r"[A-Za-z0-9_]+", v) for v in raw_items_q):
                raise _spec_err(f"invalid item list in queue {qname!r}: {rest!r}", ln, fn)
            if "none" in raw_items_q:
                raise _spec_err(f"queue {qname!r} item list must not contain reserved sentinel 'none'", ln, fn)
            for v in raw_items_q:
                _reject_double_underscore(v, f"queue {qname!r} item", ln, fn)
            if len(set(raw_items_q)) != len(raw_items_q):
                raise _spec_err(f"duplicate item in queue {qname!r}", ln, fn)
            if len(raw_items_q) + 1 > schema.limits["max_enum_values"] or len(raw_items_q) + 1 > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"queue {qname!r} has too many item types ({len(raw_items_q) + 1} > max_enum_values={schema.limits['max_enum_values']})",
                    ln,
                    fn,
                )
            queues[qname] = QueueDef(qname, qcap, tuple(raw_items_q))
        elif canon == "bag":
            m_b = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s+cap\s+(\d+)\s+of\s*\(([^()]*)\)", rest)
            if not m_b:
                raise _spec_err(f"`{head}` needs `<name> cap <C> of (v1, v2, ...)`, got {rest!r}", ln, fn)
            bname, bcap = m_b.group(1), int(m_b.group(2))
            _reject_double_underscore(bname, "bag", ln, fn)
            if bname in bags:
                raise _spec_err(f"duplicate bag {bname!r}", ln, fn)
            if bcap < 1 or bcap > schema.limits["max_bag_cap"]:
                raise _spec_err(
                    f"bag {bname!r} capacity ({bcap}) must be in 1..{schema.limits['max_bag_cap']}", ln, fn
                )
            if len(bags) + 1 > schema.limits["max_bags"]:
                raise _spec_err(
                    f"too many bags ({len(bags) + 1} > max_bags={schema.limits['max_bags']})", ln, fn
                )
            if bcap + 1 > schema.limits["max_int_width"] or bcap + 1 > bc.MAX_DOMAIN_VALUES:
                raise _spec_err(
                    f"bag {bname!r} capacity width ({bcap + 1}) exceeds max_int_width={schema.limits['max_int_width']}",
                    ln,
                    fn,
                )
            raw_items_b = [v.strip() for v in m_b.group(3).split(",")] if m_b.group(3).strip() else []
            if not raw_items_b or any(not re.fullmatch(r"[A-Za-z0-9_]+", v) for v in raw_items_b):
                raise _spec_err(f"invalid item list in bag {bname!r}: {rest!r}", ln, fn)
            for v in raw_items_b:
                _reject_double_underscore(v, f"bag {bname!r} item", ln, fn)
            if len(set(raw_items_b)) != len(raw_items_b):
                raise _spec_err(f"duplicate item in bag {bname!r}", ln, fn)
            if len(raw_items_b) > schema.limits["max_bag_items"]:
                raise _spec_err(
                    f"bag {bname!r} has too many item types ({len(raw_items_b)} > max_bag_items={schema.limits['max_bag_items']})",
                    ln,
                    fn,
                )
            bags[bname] = BagDef(bname, bcap, tuple(raw_items_b))
        elif canon in ("assume", "rule"):
            if not rest:
                raise _spec_err(f"`{head}` requires an argument", ln, fn)
            assume_items.append((ln, fn, head, rest))
        else:
            if not rest:
                raise _spec_err(f"`{head}` requires an argument", ln, fn)
            raw_items[canon].append((ln, fn, rest))

    # Structural & semantic validation on declarations
    if schema.features["state_machine"]:
        if not states:
            raise _spec_err(f"missing required `{schema.keywords['states']}` declaration", None, source_name)
        if schema.features["initial_required"] and initial_state is None:
            raise _spec_err(f"missing required `{schema.keywords['initial']}` declaration", None, source_name)
    if initial_state is not None and initial_state not in states:
        raise _spec_err(
            f"unknown initial state {initial_state!r}" + _did_you_mean(initial_state, states), None, source_name
        )

    role_set = set(roles)
    for uname, uroles in users.items():
        if not roles:
            raise _spec_err(f"user {uname!r} declared without `{schema.keywords['roles']}`", None, source_name)
        for ur in uroles:
            if ur not in role_set:
                raise _spec_err(f"user {uname!r} holds unknown role {ur!r}" + _did_you_mean(ur, roles), None, source_name)
    if records and not users:
        raise _spec_err(f"`{schema.keywords['records']}` requires at least one `{schema.keywords['user']}`", None, source_name)

    pool_flags = sum(p.size for p in pools.values() for pf in p.fields if pf.kind == "bool")
    pool_ints = sum(p.size for p in pools.values() for pf in p.fields if pf.kind == "int")
    pool_enums = sum(p.size for p in pools.values() for pf in p.fields if pf.kind == "enum")
    queue_ints = len(queues)
    queue_enums = sum(q.cap for q in queues.values())
    bag_ints = sum(1 + len(b.items) for b in bags.values())

    total_flags = len(flags) + len(vars_bool) + pool_flags
    if total_flags > schema.limits["max_flags"]:
        raise _spec_err(
            f"too many boolean variables ({total_flags} > max_flags={schema.limits['max_flags']})",
            None,
            source_name,
        )
    total_ints = len(counters) + len(ints) + pool_ints + queue_ints + bag_ints
    if total_ints > schema.limits["max_ints"]:
        raise _spec_err(
            f"too many integer variables ({total_ints} > max_ints={schema.limits['max_ints']})",
            None,
            source_name,
        )
    total_enums = (1 if states else 0) + len(records) + len(enums) + pool_enums + queue_enums
    if total_enums > schema.limits["max_enums"]:
        raise _spec_err(
            f"too many enum variables ({total_enums} > max_enums={schema.limits['max_enums']})", None, source_name
        )

    # Check identifier disjointness & build VarDecls
    decls: list[VarDecl] = []
    decl_by_domain: dict[str, VarDecl] = {}
    used_xry_names: set[str] = set()
    reserved_vars = set(_RESERVED_BASE)
    if users or records:
        reserved_vars.update({"none", "actor", "has_role"})
    if schema.features["pools"]:
        reserved_vars.update({"forall", "exists", "count", "in"})
    if schema.features["queues"]:
        reserved_vars.add("none")
    active_container_kws: frozenset[str] = frozenset(
        (_QUEUE_CLAUSE_KEYWORDS if schema.features["queues"] else frozenset())
        | (_BAG_CLAUSE_KEYWORDS if schema.features["bags"] else frozenset())
    )
    if schema.features["state_machine"]:
        reserved_vars.add("state")
        reserved_vars.update(_CLAUSE_KEYWORDS - {"havoc", "apply"})
        if "havoc" in schema.keywords:
            reserved_vars.add(schema.keywords["havoc"])
        if "apply" in schema.keywords:
            reserved_vars.add(schema.keywords["apply"])
        reserved_vars.update(active_container_kws)

    def _add_decl(d: VarDecl) -> None:
        if d.domain_name in decl_by_domain:
            raise _spec_err(f"duplicate declaration of {d.domain_name!r}", None, source_name)
        if d.xry_name in used_xry_names:
            raise _spec_err(f"variable name {d.domain_name!r} collides in lowered IR", None, source_name)
        if d.domain_name != "state" and d.domain_name in reserved_vars:
            raise _spec_err(f"variable name {d.domain_name!r} is reserved in this domain", None, source_name)
        if not d.is_internal and d.domain_name in schema.expr_macros:
            raise _spec_err(
                f"variable name {d.domain_name!r} collides with expression macro {d.domain_name!r}",
                None,
                source_name,
            )
        if users and (d.domain_name in users or d.domain_name in role_set):
            raise _spec_err(f"variable name {d.domain_name!r} collides with a user or role", None, source_name)
        decl_by_domain[d.domain_name] = d
        used_xry_names.add(d.xry_name)
        decls.append(d)

    def _check_container_name(cname: str, kind_label: str) -> None:
        if cname in decl_by_domain:
            raise _spec_err(f"{kind_label} {cname!r} collides with declared variable", None, source_name)
        if cname in reserved_vars:
            raise _spec_err(f"{kind_label} name {cname!r} is reserved in this domain", None, source_name)
        if cname in schema.expr_macros:
            raise _spec_err(
                f"{kind_label} name {cname!r} collides with expression macro {cname!r}", None, source_name
            )
        if users and (cname in users or cname in role_set):
            raise _spec_err(f"{kind_label} name {cname!r} collides with a user or role", None, source_name)

    if states:
        _add_decl(VarDecl("state", "wf_state", "state", tuple(states), tuple(f"st_{s}" for s in states)))
    for f in flags:
        _add_decl(VarDecl(f, f"flg_{f}", "flag"))
    for v in vars_bool:
        _add_decl(VarDecl(v, f"var_{v}", "var"))
    for cname, lo, hi in counters:
        vals = tuple(range(lo, hi + 1))
        _add_decl(VarDecl(cname, f"cnt_{cname}", "counter", vals, vals))
    for iname, lo, hi in ints:
        vals = tuple(range(lo, hi + 1))
        _add_decl(VarDecl(iname, f"int_{iname}", "int", vals, vals))
    for ename, vals in enums:
        _add_decl(VarDecl(ename, f"enm_{ename}", "enum", vals, tuple(f"ev_{v}" for v in vals)))
    u_order = list(users.keys())
    for rname in records:
        rec_vals = ("none", *u_order)
        _add_decl(VarDecl(rname, f"rec_{rname}", "record", rec_vals, tuple(f"u_{u}" for u in rec_vals)))

    for pname, pool in pools.items():
        _check_container_name(pname, "pool")
        if pname in queues or pname in bags:
            raise _spec_err(f"pool {pname!r} collides with queue/bag name", None, source_name)
        for idx in range(pool.size):
            for pf in pool.fields:
                dn = f"{pname}__{idx}__{pf.name}"
                xn = f"pl_{len(pname)}_{pname}__{idx}__{pf.name}"
                if pf.kind == "bool":
                    _add_decl(VarDecl(dn, xn, "var", is_internal=True))
                elif pf.kind == "enum":
                    _add_decl(VarDecl(dn, xn, "enum", pf.values, tuple(f"ev_{v}" for v in pf.values), is_internal=True))
                else:
                    vals = tuple(range(pf.values[0], pf.values[1] + 1))
                    _add_decl(VarDecl(dn, xn, "int", vals, vals, is_internal=True))

    for qname, q in queues.items():
        _check_container_name(qname, "queue")
        if qname in bags:
            raise _spec_err(f"queue {qname!r} collides with bag name", None, source_name)
        len_vals = tuple(range(0, q.cap + 1))
        _add_decl(
            VarDecl(f"{qname}__len", f"q_{len(qname)}_{qname}__len", "int", len_vals, len_vals, is_internal=True, is_container_internal=True)
        )
        slot_vals = ("none", *q.items)
        slot_xvals = tuple(f"ev_{v}" for v in slot_vals)
        for k in range(q.cap):
            _add_decl(
                VarDecl(
                    f"{qname}__slot_{k}",
                    f"q_{len(qname)}_{qname}__slot_{k}",
                    "enum",
                    slot_vals,
                    slot_xvals,
                    is_internal=True,
                    is_container_internal=True,
                )
            )

    for bname, b in bags.items():
        _check_container_name(bname, "bag")
        cnt_vals = tuple(range(0, b.cap + 1))
        _add_decl(
            VarDecl(f"{bname}__len", f"b_{len(bname)}_{bname}__len", "int", cnt_vals, cnt_vals, is_internal=True, is_container_internal=True)
        )
        for item in b.items:
            _add_decl(
                VarDecl(
                    f"{bname}__cnt_{item}",
                    f"b_{len(bname)}_{bname}__cnt_{item}",
                    "int",
                    cnt_vals,
                    cnt_vals,
                    is_internal=True,
                    is_container_internal=True,
                )
            )

    if not decls:
        raise _spec_err("spec declares no state variables", None, source_name)

    state_set = set(states)
    user_set = set(users)
    rec_set = set(records)

    if mode in ("ltl", "ltl_complete") and steps < 1:
        raise _spec_err(f"`mode {mode}` requires `{schema.keywords['steps']} >= 1` for lasso loop detection", *steps_loc)

    used_expr_macros: list[str] = []
    used_effect_macros: list[str] = []
    xry_to_domain: dict[str, str] = {d.xry_name: d.domain_name for d in decls}

    all_spec_idents: set[str] = (
        set(_RESERVED_BASE)
        | set(CANONICAL_KEYWORDS)
        | set(schema.keywords.values())
        | set(decl_by_domain)
        | state_set
        | role_set
        | user_set
        | rec_set
        | set(pools)
        | set(queues)
        | set(bags)
        | set(schema.properties)
        | set(schema.expr_macros)
        | set(schema.effect_macros)
    )
    for sl_item in resolved:
        all_spec_idents.update(_IDENT_RE.findall(sl_item.text))
    for pm_item in schema.properties.values():
        for ts in (pm_item.expr, pm_item.trigger, pm_item.goal):
            if ts:
                all_spec_idents.update(_IDENT_RE.findall(ts))
    for em_item in schema.expr_macros.values():
        all_spec_idents.update(_IDENT_RE.findall(em_item.expr))
    for ef_item in schema.effect_macros.values():
        for cts in ef_item.clauses:
            all_spec_idents.update(_IDENT_RE.findall(cts))
    for def_list in (schema.defaults_assumes, schema.defaults_forbids, schema.defaults_fair):
        for ds in def_list:
            all_spec_idents.update(_IDENT_RE.findall(ds))

    _fresh_bv_counter = [0]

    def _alloc_fresh_bv(prefix: str = "_mbv") -> str:
        while True:
            cand = f"{prefix}{_fresh_bv_counter[0]}"
            _fresh_bv_counter[0] += 1
            if cand not in all_spec_idents:
                all_spec_idents.add(cand)
                return cand

    def _make_expr_parser(
        expr_str: str,
        ln: int | None,
        fn: str | None,
        where: str,
        *,
        allow_next: bool = False,
        allow_actor: bool = False,
        tmap: dict[str, TransitionMeta] | None = None,
        act_names: set[str] | None = None,
        bound_vars: dict[str, tuple[str, int]] | None = None,
    ) -> _ExprParser:
        return _ExprParser(
            expr_str,
            decl_by_domain,
            allow_next=allow_next,
            allow_actor=allow_actor,
            states=state_set,
            roles=role_set,
            users=user_set,
            records=rec_set,
            transition_map=tmap,
            action_xry_names=act_names or set(),
            ln=ln,
            fn=fn,
            where=where,
            pools=pools,
            queues=queues,
            bags=bags,
            bound_vars=bound_vars,
            pools_enabled=bool(schema.features["pools"]),
            queues_enabled=bool(schema.features["queues"]),
            bags_enabled=bool(schema.features["bags"]),
            expr_macros=schema.expr_macros,
            used_expr_macros=used_expr_macros,
            alloc_fresh_bv=_alloc_fresh_bv,
            expr_macro_overrides=expr_macro_overrides,
        )

    def _parse_expr(
        expr_str: str,
        ln: int | None,
        fn: str | None,
        where: str,
        *,
        allow_next: bool = False,
        allow_actor: bool = False,
        tmap: dict[str, TransitionMeta] | None = None,
        act_names: set[str] | None = None,
        bound_vars: dict[str, tuple[str, int]] | None = None,
    ) -> tuple[BoolExpr, set[str]]:
        p = _make_expr_parser(
            expr_str,
            ln,
            fn,
            where,
            allow_next=allow_next,
            allow_actor=allow_actor,
            tmap=tmap,
            act_names=act_names,
            bound_vars=bound_vars,
        )
        return p.parse_full()

    # Initializations (initial state, flags=false, counters=0, records=none, pool/queue/bag defaults, plus explicit init)
    inits: list[BoolExpr] = []
    if initial_state is not None:
        inits.append(StateEq(initial_state, positive=True))
    if schema.features["flags_init_false"]:
        for f in flags:
            inits.append(BoolRef(f, positive=False))
    for cname, lo, hi in counters:
        init_v = 0 if lo <= 0 <= hi else lo
        inits.append(IntCmp("==", IVar(cname), IConst(init_v)))
    for rname in records:
        inits.append(RecEqUser(rname, "none", positive=True))
    for pname, pool in pools.items():
        for idx in range(pool.size):
            for pf in pool.fields:
                if pf.default is None:
                    continue
                dn = f"{pname}__{idx}__{pf.name}"
                if pf.kind == "bool":
                    inits.append(BoolRef(dn, positive=bool(pf.default)))
                elif pf.kind == "enum":
                    inits.append(EnumEq(dn, pf.default, positive=True))
                else:
                    inits.append(IntCmp("==", IVar(dn), IConst(int(pf.default))))
    for qname, q in queues.items():
        inits.append(IntCmp("==", IVar(f"{qname}__len"), IConst(0)))
        for k in range(q.cap):
            inits.append(EnumEq(f"{qname}__slot_{k}", "none", positive=True))
    for bname, b in bags.items():
        inits.append(IntCmp("==", IVar(f"{bname}__len"), IConst(0)))
        for item in b.items:
            inits.append(IntCmp("==", IVar(f"{bname}__cnt_{item}"), IConst(0)))
    for ln, fn, e_str in raw_items["init"]:
        e_ast, _ = _parse_expr(e_str, ln, fn, schema.keywords["init"])
        inits.append(e_ast)

    # Assumptions (`assume` / `rule` + `[defaults].assumes`)
    assumes: list[BoolExpr] = []
    for e_str in schema.defaults_assumes:
        e_ast, _ = _parse_expr(_alpha_rename_template(e_str, _alloc_fresh_bv), None, str(schema.path), "defaults.assumes")
        assumes.append(e_ast)
    for ln, fn, kw_used, e_str in assume_items:
        e_ast, _ = _parse_expr(e_str, ln, fn, kw_used)
        assumes.append(e_ast)

    # Parse `transition` and `action` declarations
    seen_tr_names: set[str] = set()
    seen_inst_names: set[str] = set()
    parsed_transitions: list[
        tuple[int, str | None, str, str, str, str, tuple[str, ...], BoolExpr, list[BoolExpr], set[str], tuple[str, ...]]
    ] = []
    raw_actions: list[tuple[str, ActionDef]] = []  # (parent_name, ActionDef)
    param_tr_instances: dict[str, list[str]] = {}

    def _parse_tr_params(raw_hdr: str, kind_kw: str, ln: int | None, fn: str | None) -> tuple[str, list[tuple[str, str]]]:
        s = raw_hdr.strip()
        if "(" not in s:
            return s, []
        if not schema.features["pools"]:
            raise _spec_err(f"parameterized `{kind_kw}` requires `pools` feature to be enabled", ln, fn)
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(([^()]*)\)", s)
        if not m:
            raise _spec_err(f"invalid parameterized `{kind_kw}` header {s!r}", ln, fn)
        base_name = m.group(1)
        plist_raw = m.group(2).strip()
        if not plist_raw:
            raise _spec_err(f"`{kind_kw}` {base_name!r} parameter list cannot be empty", ln, fn)
        params: list[tuple[str, str]] = []
        seen_pv: set[str] = set()
        for part in plist_raw.split(","):
            mp = re.fullmatch(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s+in\s+([A-Za-z_][A-Za-z0-9_]*)\s*", part)
            if not mp:
                raise _spec_err(f"`{kind_kw}` {base_name!r} parameter must have `<var> in <pool>`, got {part.strip()!r}", ln, fn)
            vname, pname = mp.group(1), mp.group(2)
            _reject_double_underscore(vname, f"`{kind_kw}` parameter", ln, fn)
            if vname in seen_pv:
                raise _spec_err(f"duplicate parameter {vname!r} in `{kind_kw}` {base_name!r}", ln, fn)
            if (
                vname in reserved_vars
                or vname in decl_by_domain
                or vname in pools
                or vname in queues
                or vname in bags
                or vname in schema.expr_macros
                or vname in state_set
                or vname in role_set
                or vname in user_set
                or vname in rec_set
            ):
                raise _spec_err(f"parameter {vname!r} in `{kind_kw}` {base_name!r} collides with reserved or declared symbol", ln, fn)
            if pname not in pools:
                raise _spec_err(
                    f"`{kind_kw}` {base_name!r}: unknown pool {pname!r}" + _did_you_mean(pname, pools), ln, fn
                )
            seen_pv.add(vname)
            params.append((vname, pname))
        return base_name, params

    def _parse_target_list(text: str, what: str, bound_vars: dict[str, tuple[str, int]], ln: int | None, fn: str | None) -> list[str]:
        parts = _split_target_refs(text)
        if not parts:
            raise _spec_err(f"`{what}` expects at least one target", ln, fn)
        return [_resolve_target_ref_name(p, what, pools, bound_vars, ln, fn) for p in parts]

    def _expand_clause_bundle(
        who_label: str,
        clauses: dict[str, str],
        container_ops: list[tuple[str, str]],
        apply_calls: list[str],
        bound_vars: dict[str, tuple[str, int]],
        *,
        allow_actor: bool,
        ln: int | None,
        fn: str | None,
        stack: tuple[str, ...] = (),
    ) -> tuple[dict[str, list[tuple[str, dict[str, tuple[str, int]]]]], list[tuple[str, str]]]:
        grouped: dict[str, list[tuple[str, dict[str, tuple[str, int]]]]] = {}
        local_bvs = dict(bound_vars)
        for k, v in clauses.items():
            grouped.setdefault(k, []).append((v, local_bvs))
        all_cops = list(container_ops)
        apply_kw_surf = schema.keywords.get("apply", "apply")
        for ac in apply_calls:
            parsed_call = _split_balanced_call(ac)
            if parsed_call is None:
                raise _spec_err(f"{who_label}: invalid `{apply_kw_surf}` call {ac!r}", ln, fn)
            ename, raw_args = parsed_call
            if ename not in schema.effect_macros:
                raise _spec_err(
                    f"{who_label}: unknown effect macro {ename!r}" + _did_you_mean(ename, schema.effect_macros),
                    ln,
                    fn,
                )
            if ename in stack:
                chain = " -> ".join([*stack, ename])
                raise _spec_err(f"{who_label}: cyclic `{apply_kw_surf}` reference: {chain}", ln, fn)
            emacro = schema.effect_macros[ename]
            subs = _validate_macro_args(
                ename,
                emacro.params,
                emacro.distinct_params,
                raw_args,
                decl_by_domain=decl_by_domain,
                states=state_set,
                roles=role_set,
                users=user_set,
                records=rec_set,
                pools=pools,
                queues=queues,
                bags=bags,
                bound_vars=local_bvs,
                parse_expr_fn=lambda e_s, w_s: _parse_expr(
                    e_s, ln, fn, w_s, allow_next=True, allow_actor=allow_actor, bound_vars=local_bvs
                ),
                allow_slot_refs=True,
                ln=ln,
                fn=fn,
            )
            if ename not in used_effect_macros:
                used_effect_macros.append(ename)
            if ename in disabled_effect_macros:
                continue

            callee_bvs: dict[str, tuple[str, int]] = {}
            if local_bvs and subs:
                non_bv_lhs = {"state", "actor"} | set(decl_by_domain) | rec_set
                bv_rename = {bv: _alloc_fresh_bv("_cbv") for bv in local_bvs}
                for bv, cbv in bv_rename.items():
                    callee_bvs[cbv] = local_bvs[bv]
                subs = {
                    pk: _rename_caller_bound_vars_in_arg(pv, bv_rename, non_bv_lhs, ln, fn)
                    for pk, pv in subs.items()
                }

            for cl_tmpl in emacro.clauses:
                alpha_cl = _alpha_rename_template(cl_tmpl, _alloc_fresh_bv)
                cl_exp = re.sub(r"\{([^{}]+)\}", lambda m: subs[m.group(1)], alpha_cl)
                sub_cl, sub_cops, sub_applies = _parse_transition_clauses(
                    cl_exp,
                    ln,
                    fn,
                    container_kws=active_container_kws,
                    havoc_kw=schema.keywords.get("havoc"),
                    apply_kw=schema.keywords.get("apply"),
                )
                sub_grouped, sub_all_cops = _expand_clause_bundle(
                    who_label,
                    sub_cl,
                    sub_cops,
                    sub_applies,
                    callee_bvs,
                    allow_actor=allow_actor,
                    ln=ln,
                    fn=fn,
                    stack=(*stack, ename),
                )
                for sk, sv_list in sub_grouped.items():
                    grouped.setdefault(sk, []).extend(sv_list)
                all_cops.extend(sub_all_cops)
        return grouped, all_cops

    def _compile_clauses(
        who_label: str,
        clauses: dict[str, str],
        container_ops: list[tuple[str, str]],
        apply_calls: list[str],
        bound_vars: dict[str, tuple[str, int]],
        *,
        allow_actor: bool,
        allow_records: bool,
        guard_parts: list[BoolExpr],
        eff_parts: list[BoolExpr],
        mod_xry: set[str],
        ln: int | None,
        fn: str | None,
    ) -> list[str]:
        grouped, all_container_ops = _expand_clause_bundle(
            who_label,
            clauses,
            container_ops,
            apply_calls,
            bound_vars,
            allow_actor=allow_actor,
            ln=ln,
            fn=fn,
        )
        for wv, w_bvs in grouped.get("when", ()):
            w_ast, _ = _parse_expr(
                wv,
                ln,
                fn,
                f"{who_label} when",
                allow_next=False,
                allow_actor=allow_actor,
                bound_vars=w_bvs,
            )
            guard_parts.append(w_ast)

        set_bools: set[str] = set()
        for sv, s_bvs in grouped.get("set", ()):
            set_bools.update(_parse_target_list(sv, "set", s_bvs, ln, fn))
        clr_bools: set[str] = set()
        for cv, c_bvs in grouped.get("clear", ()):
            clr_bools.update(_parse_target_list(cv, "clear", c_bvs, ln, fn))
        overlap_b = sorted(set_bools & clr_bools)
        if overlap_b:
            raise _spec_err(f"{who_label} both sets and clears {', '.join(overlap_b)}", ln, fn)
        for bname in sorted(set_bools | clr_bools):
            bd = decl_by_domain.get(bname)
            if bd is None or bd.kind not in ("flag", "var"):
                raise _spec_err(f"{who_label}: unknown boolean {bname!r}", ln, fn)
            mod_xry.add(bd.xry_name)
            eff_parts.append(BoolRef(bname, positive=(bname in set_bools), is_next=True))

        inc_ints = [t for iv, i_bvs in grouped.get("inc", ()) for t in _parse_target_list(iv, "inc", i_bvs, ln, fn)]
        dec_ints = [t for dv, d_bvs in grouped.get("dec", ()) for t in _parse_target_list(dv, "dec", d_bvs, ln, fn)]
        rst_ints = [t for rv, r_bvs in grouped.get("reset", ()) for t in _parse_target_list(rv, "reset", r_bvs, ln, fn)]
        seen_int_ops: set[str] = set()
        for kind_op, lst in (("inc", inc_ints), ("dec", dec_ints), ("reset", rst_ints)):
            for iname in lst:
                if iname in seen_int_ops:
                    raise _spec_err(f"{who_label} modifies counter/int {iname!r} multiple times", ln, fn)
                seen_int_ops.add(iname)
                id_decl = decl_by_domain.get(iname)
                if id_decl is None or id_decl.kind not in ("counter", "int"):
                    raise _spec_err(f"{who_label}: unknown counter/int {iname!r}", ln, fn)
                lo, hi = id_decl.values[0], id_decl.values[-1]
                mod_xry.add(id_decl.xry_name)
                if kind_op == "inc":
                    guard_parts.append(IntCmp("<", IVar(iname), IConst(hi)))
                    eff_parts.append(IntCmp("==", IVar(iname, is_next=True), IBin("+", IVar(iname), IConst(1))))
                elif kind_op == "dec":
                    guard_parts.append(IntCmp(">", IVar(iname), IConst(lo)))
                    eff_parts.append(IntCmp("==", IVar(iname, is_next=True), IBin("-", IVar(iname), IConst(1))))
                else:
                    rval = 0 if lo <= 0 <= hi else lo
                    eff_parts.append(IntCmp("==", IVar(iname, is_next=True), IConst(rval)))

        rec_slots: list[str] = []
        for rv, _r_bvs in grouped.get("record", ()):
            for sname in _parse_ident_list(rv, "record", ln, fn):
                if sname not in rec_slots:
                    rec_slots.append(sname)
        clr_rec_slots: list[str] = []
        for rv, _cr_bvs in grouped.get("clear_record", ()):
            for sname in _parse_ident_list(rv, "clear_record", ln, fn):
                if sname not in clr_rec_slots:
                    clr_rec_slots.append(sname)
        if (rec_slots or clr_rec_slots) and not allow_records:
            raise _spec_err(f"`record`/`clear_record` require at least one `{schema.keywords['user']}`", ln, fn)
        overlap_r = sorted(set(rec_slots) & set(clr_rec_slots))
        if overlap_r:
            raise _spec_err(f"{who_label} both records and clears {', '.join(overlap_r)}", ln, fn)
        for sname in rec_slots + clr_rec_slots:
            if sname not in rec_set:
                raise _spec_err(f"{who_label}: unknown record slot {sname!r}", ln, fn)
            mod_xry.add(decl_by_domain[sname].xry_name)
        for sname in clr_rec_slots:
            eff_parts.append(RecEqUser(sname, "none", positive=True, is_next=True))

        seen_containers: set[str] = set()
        for kw, val in all_container_ops:
            toks = [p for p in val.replace(",", " ").split() if p]
            if not toks:
                raise _spec_err(f"{who_label}: `{kw}` requires a container name", ln, fn)
            cname = toks[0]
            if cname in seen_containers:
                raise _spec_err(f"{who_label} modifies container {cname!r} multiple times", ln, fn)
            seen_containers.add(cname)

            if kw == "enqueue":
                if len(toks) != 2:
                    raise _spec_err(f"{who_label}: `enqueue` needs `<queue|bag> <item>`, got {val!r}", ln, fn)
                item = toks[1]
                if cname in queues:
                    q = queues[cname]
                    if item not in q.items:
                        raise _spec_err(
                            f"{who_label}: unknown item {item!r} for queue {cname!r}" + _did_you_mean(item, q.items),
                            ln,
                            fn,
                        )
                    len_dn = f"{cname}__len"
                    mod_xry.add(decl_by_domain[len_dn].xry_name)
                    guard_parts.append(IntCmp("<", IVar(len_dn), IConst(q.cap)))
                    eff_parts.append(IntCmp("==", IVar(len_dn, is_next=True), IBin("+", IVar(len_dn), IConst(1))))
                    for k in range(q.cap):
                        slot_dn = f"{cname}__slot_{k}"
                        mod_xry.add(decl_by_domain[slot_dn].xry_name)
                        eff_parts.append(
                            BImp(IntCmp("==", IVar(len_dn), IConst(k)), EnumEq(slot_dn, item, positive=True, is_next=True))
                        )
                        eff_parts.append(BImp(IntCmp("!=", IVar(len_dn), IConst(k)), UnchangedExpr((slot_dn,))))
                elif cname in bags:
                    b = bags[cname]
                    if item not in b.items:
                        raise _spec_err(
                            f"{who_label}: unknown item {item!r} for bag {cname!r}" + _did_you_mean(item, b.items),
                            ln,
                            fn,
                        )
                    len_dn = f"{cname}__len"
                    cnt_dn = f"{cname}__cnt_{item}"
                    mod_xry.add(decl_by_domain[len_dn].xry_name)
                    mod_xry.add(decl_by_domain[cnt_dn].xry_name)
                    guard_parts.append(IntCmp("<", IVar(len_dn), IConst(b.cap)))
                    eff_parts.append(IntCmp("==", IVar(len_dn, is_next=True), IBin("+", IVar(len_dn), IConst(1))))
                    eff_parts.append(IntCmp("==", IVar(cnt_dn, is_next=True), IBin("+", IVar(cnt_dn), IConst(1))))
                else:
                    raise _spec_err(
                        f"{who_label}: unknown queue/bag {cname!r}" + _did_you_mean(cname, set(queues) | set(bags)),
                        ln,
                        fn,
                    )
            elif kw == "dequeue":
                if cname in queues:
                    if len(toks) not in (1, 2):
                        raise _spec_err(f"{who_label}: `dequeue` on queue needs `<queue> [<item>]`, got {val!r}", ln, fn)
                    q = queues[cname]
                    len_dn = f"{cname}__len"
                    mod_xry.add(decl_by_domain[len_dn].xry_name)
                    guard_parts.append(IntCmp(">", IVar(len_dn), IConst(0)))
                    if len(toks) == 2:
                        item = toks[1]
                        if item not in q.items:
                            raise _spec_err(
                                f"{who_label}: unknown item {item!r} for queue {cname!r}" + _did_you_mean(item, q.items),
                                ln,
                                fn,
                            )
                        guard_parts.append(EnumEq(f"{cname}__slot_0", item, positive=True))
                    eff_parts.append(IntCmp("==", IVar(len_dn, is_next=True), IBin("-", IVar(len_dn), IConst(1))))
                    for k in range(q.cap - 1):
                        s_cur = f"{cname}__slot_{k}"
                        s_nxt = f"{cname}__slot_{k + 1}"
                        mod_xry.add(decl_by_domain[s_cur].xry_name)
                        eff_parts.append(EnumEqEnum(s_cur, s_nxt, positive=True, is_next1=True, is_next2=False))
                    last_s = f"{cname}__slot_{q.cap - 1}"
                    mod_xry.add(decl_by_domain[last_s].xry_name)
                    eff_parts.append(EnumEq(last_s, "none", positive=True, is_next=True))
                elif cname in bags:
                    if len(toks) != 2:
                        raise _spec_err(f"{who_label}: `dequeue` on bag {cname!r} needs `dequeue {cname} <item>`", ln, fn)
                    item = toks[1]
                    b = bags[cname]
                    if item not in b.items:
                        raise _spec_err(
                            f"{who_label}: unknown item {item!r} for bag {cname!r}" + _did_you_mean(item, b.items),
                            ln,
                            fn,
                        )
                    len_dn = f"{cname}__len"
                    cnt_dn = f"{cname}__cnt_{item}"
                    mod_xry.add(decl_by_domain[len_dn].xry_name)
                    mod_xry.add(decl_by_domain[cnt_dn].xry_name)
                    guard_parts.append(IntCmp(">", IVar(cnt_dn), IConst(0)))
                    guard_parts.append(IntCmp(">", IVar(len_dn), IConst(0)))
                    eff_parts.append(IntCmp("==", IVar(len_dn, is_next=True), IBin("-", IVar(len_dn), IConst(1))))
                    eff_parts.append(IntCmp("==", IVar(cnt_dn, is_next=True), IBin("-", IVar(cnt_dn), IConst(1))))
                else:
                    raise _spec_err(
                        f"{who_label}: unknown queue/bag {cname!r}" + _did_you_mean(cname, set(queues) | set(bags)),
                        ln,
                        fn,
                    )
            elif kw in ("drop", "duplicate"):
                if len(toks) != 2:
                    raise _spec_err(f"{who_label}: `{kw}` needs `<bag> <item>`, got {val!r}", ln, fn)
                if cname not in bags:
                    raise _spec_err(f"{who_label}: unknown bag {cname!r}" + _did_you_mean(cname, bags), ln, fn)
                b = bags[cname]
                item = toks[1]
                if item not in b.items:
                    raise _spec_err(
                        f"{who_label}: unknown item {item!r} for bag {cname!r}" + _did_you_mean(item, b.items),
                        ln,
                        fn,
                    )
                len_dn = f"{cname}__len"
                cnt_dn = f"{cname}__cnt_{item}"
                mod_xry.add(decl_by_domain[len_dn].xry_name)
                mod_xry.add(decl_by_domain[cnt_dn].xry_name)
                if kw == "drop":
                    guard_parts.append(IntCmp(">", IVar(cnt_dn), IConst(0)))
                    guard_parts.append(IntCmp(">", IVar(len_dn), IConst(0)))
                    eff_parts.append(IntCmp("==", IVar(len_dn, is_next=True), IBin("-", IVar(len_dn), IConst(1))))
                    eff_parts.append(IntCmp("==", IVar(cnt_dn, is_next=True), IBin("-", IVar(cnt_dn), IConst(1))))
                else:
                    guard_parts.append(IntCmp(">", IVar(cnt_dn), IConst(0)))
                    guard_parts.append(IntCmp("<", IVar(len_dn), IConst(b.cap)))
                    eff_parts.append(IntCmp("==", IVar(len_dn, is_next=True), IBin("+", IVar(len_dn), IConst(1))))
                    eff_parts.append(IntCmp("==", IVar(cnt_dn, is_next=True), IBin("+", IVar(cnt_dn), IConst(1))))

        structured_mod_xry = set(mod_xry)
        seen_do_xry: set[str] = set()
        seen_do_containers: set[str] = set()
        for dv, d_bvs in grouped.get("do", ()):
            do_p = _make_expr_parser(dv, ln, fn, f"{who_label} do", allow_next=True, bound_vars=d_bvs)
            do_expr, do_mods = do_p.parse_full()
            do_containers = do_p.next_containers
            overlap_struct = sorted(do_mods & structured_mod_xry)
            if overlap_struct:
                dom_nm = xry_to_domain.get(overlap_struct[0], overlap_struct[0])
                raise _spec_err(f"{who_label} updates {dom_nm!r} in both structured clause and `do`", ln, fn)
            overlap_cont = sorted(do_containers & seen_containers)
            if overlap_cont:
                raise _spec_err(
                    f"{who_label} modifies container {overlap_cont[0]!r} in both container clause and `do`", ln, fn
                )
            overlap_do = sorted(do_mods & seen_do_xry)
            if overlap_do:
                dom_nm = xry_to_domain.get(overlap_do[0], overlap_do[0])
                raise _spec_err(f"{who_label} updates {dom_nm!r} in multiple `do` clauses", ln, fn)
            overlap_do_cont = sorted(do_containers & seen_do_containers)
            if overlap_do_cont:
                raise _spec_err(
                    f"{who_label} references `next.{overlap_do_cont[0]}` in multiple `do` clauses", ln, fn
                )
            seen_do_xry.update(do_mods)
            seen_do_containers.update(do_containers)
            mod_xry.update(do_mods)
            eff_parts.append(do_expr)

        if "havoc" in grouped:
            havoc_kw_surf = schema.keywords.get("havoc", "havoc")
            explicit_mod_xry = set(mod_xry)
            havoc_targets = [
                t
                for hv, h_bvs in grouped["havoc"]
                for t in _parse_target_list(hv, havoc_kw_surf, h_bvs, ln, fn)
            ]
            for hname in havoc_targets:
                hd = decl_by_domain.get(hname)
                if (
                    hd is None
                    or hd.is_container_internal
                    or hd.kind not in ("flag", "var", "counter", "int", "enum", "record")
                ):
                    if hname in pools or hname in queues or hname in bags:
                        raise _spec_err(
                            f"{who_label}: `{havoc_kw_surf}` cannot target container/pool {hname!r} directly; use `<pool>[idx].<field>`",
                            ln,
                            fn,
                        )
                    cands = [
                        k
                        for k, d in decl_by_domain.items()
                        if not d.is_internal and d.kind in ("flag", "var", "counter", "int", "enum", "record")
                    ]
                    raise _spec_err(
                        f"{who_label}: `{havoc_kw_surf}` target {hname!r} is not a mutable state variable"
                        + (_did_you_mean(hname, cands) if hd is None else ""),
                        ln,
                        fn,
                    )
                if hd.xry_name in explicit_mod_xry:
                    raise _spec_err(
                        f"{who_label}: variable {hname!r} cannot be both explicitly updated and in `{havoc_kw_surf}`",
                        ln,
                        fn,
                    )
                mod_xry.add(hd.xry_name)

        return rec_slots

    for ln, fn, body in raw_items["transition"]:
        if ":" not in body:
            raise _spec_err(f"`{schema.keywords['transition']}` needs `<name>: <src> -> <dst> ...`", ln, fn)
        tname_raw, rest_tr = body.split(":", 1)
        tname, tr_params = _parse_tr_params(tname_raw, schema.keywords["transition"], ln, fn)
        if not _IDENT_RE.fullmatch(tname):
            raise _spec_err(f"invalid transition name {tname!r}", ln, fn)
        _reject_double_underscore(tname, "transition name", ln, fn)
        if (
            tname in seen_tr_names
            or tname in seen_inst_names
            or tname in decl_by_domain
            or tname in user_set
            or tname in role_set
            or tname in pools
            or tname in queues
            or tname in bags
        ):
            raise _spec_err(f"transition name {tname!r} is already used", ln, fn)
        seen_tr_names.add(tname)

        if "->" not in rest_tr:
            raise _spec_err(f"transition {tname!r} needs `<src> -> <dst>`", ln, fn)
        src_raw, after_arrow = rest_tr.split("->", 1)
        src = src_raw.strip()
        if src != "*" and src not in state_set:
            raise _spec_err(f"transition {tname!r}: unknown source state {src!r}" + _did_you_mean(src, states), ln, fn)
        after_toks = after_arrow.strip().split(None, 1)
        if not after_toks:
            raise _spec_err(f"transition {tname!r}: missing destination state after `->`", ln, fn)
        dst = after_toks[0]
        if dst != "*" and dst not in state_set:
            raise _spec_err(f"transition {tname!r}: unknown target state {dst!r}" + _did_you_mean(dst, states), ln, fn)
        tail = after_toks[1].strip() if len(after_toks) > 1 else ""

        tr_roles: list[str] = []
        havoc_kws = {schema.keywords["havoc"]} if "havoc" in schema.keywords else set()
        apply_kws = {schema.keywords["apply"]} if "apply" in schema.keywords else set()
        if tail.startswith("by ") or tail == "by":
            after_by = tail[2:].strip()
            clause_pos = len(after_by)
            for kw in (_CLAUSE_KEYWORDS - {"havoc", "apply"}) | havoc_kws | apply_kws | active_container_kws:
                m_kw = re.search(rf"(?:^|\s){kw}(?:\s|$)", after_by)
                if m_kw and m_kw.start() < clause_pos:
                    clause_pos = m_kw.start()
            role_part = after_by[:clause_pos].strip()
            tail = after_by[clause_pos:].strip()
            if not roles:
                raise _spec_err(f"transition {tname!r} uses `by` without `{schema.keywords['roles']}`", ln, fn)
            tr_roles = _parse_ident_list(role_part, f"transition {tname} by", ln, fn)
            for r in tr_roles:
                if r not in role_set:
                    raise _spec_err(f"transition {tname!r}: unknown role {r!r}" + _did_you_mean(r, roles), ln, fn)
            if not users and len(tr_roles) > 1:
                raise _spec_err(
                    f"transition {tname!r}: multiple roles in `by` require at least one `{schema.keywords['user']}` declaration",
                    ln,
                    fn,
                )
        elif roles:
            raise _spec_err(f"transition {tname!r} requires `by <role>`", ln, fn)

        clauses, container_ops, apply_calls = _parse_transition_clauses(
            tail,
            ln,
            fn,
            container_kws=active_container_kws,
            havoc_kw=schema.keywords.get("havoc"),
            apply_kw=schema.keywords.get("apply"),
        )
        combos = list(itertools.product(*(range(pools[pn].size) for _vn, pn in tr_params))) if tr_params else [()]
        if len(parsed_transitions) + len(combos) > schema.limits["max_transitions"] and not users:
            raise _spec_err(
                f"too many transitions/actions (>{schema.limits['max_transitions']})",
                ln,
                fn,
            )
        for combo in combos:
            bound = {vn: (pn, idx) for (vn, pn), idx in zip(tr_params, combo)}
            inst_name = tname if not tr_params else f"{tname}__{'__'.join(str(idx) for idx in combo)}"
            if tr_params:
                param_tr_instances.setdefault(tname, []).append(inst_name)
            if inst_name in seen_inst_names or (tr_params and (inst_name in seen_tr_names or inst_name in decl_by_domain)):
                raise _spec_err(f"expanded transition name {inst_name!r} collides", ln, fn)
            seen_inst_names.add(inst_name)

            guard_parts: list[BoolExpr] = []
            if src != "*":
                guard_parts.append(StateEq(src, positive=True))
            eff_parts: list[BoolExpr] = []
            mod_xry: set[str] = set()
            if dst != "*":
                eff_parts.append(StateEq(dst, positive=True, is_next=True))
                mod_xry.add(decl_by_domain["state"].xry_name)

            rec_slots = _compile_clauses(
                f"transition {inst_name}",
                clauses,
                container_ops,
                apply_calls,
                bound,
                allow_actor=bool(users),
                allow_records=bool(users),
                guard_parts=guard_parts,
                eff_parts=eff_parts,
                mod_xry=mod_xry,
                ln=ln,
                fn=fn,
            )
            raw_guard = BAnd(tuple(guard_parts)) if guard_parts else BConst(True)
            parsed_transitions.append(
                (ln, fn, tname, inst_name, src, dst, tuple(tr_roles), raw_guard, eff_parts, mod_xry, tuple(rec_slots))
            )

    for ln, fn, body in raw_items["action"]:
        if ":" not in body:
            raise _spec_err(f"`{schema.keywords['action']}` needs `<name>: <guard> => <effect>`", ln, fn)
        aname_raw, rest_a = body.split(":", 1)
        aname, act_params = _parse_tr_params(aname_raw, schema.keywords["action"], ln, fn)
        if not _IDENT_RE.fullmatch(aname):
            raise _spec_err(f"invalid action name {aname!r}", ln, fn)
        _reject_double_underscore(aname, "action name", ln, fn)
        if (
            aname in seen_tr_names
            or aname in seen_inst_names
            or aname in decl_by_domain
            or aname in user_set
            or aname in role_set
            or aname in pools
            or aname in queues
            or aname in bags
        ):
            raise _spec_err(f"action name {aname!r} is already used", ln, fn)
        seen_tr_names.add(aname)

        combos = list(itertools.product(*(range(pools[pn].size) for _vn, pn in act_params))) if act_params else [()]
        if len(raw_actions) + len(combos) > schema.limits["max_transitions"]:
            raise _spec_err(
                f"too many transitions/actions (>{schema.limits['max_transitions']})",
                ln,
                fn,
            )

        has_arrow = "=>" in rest_a
        if not has_arrow:
            if not rest_a.strip():
                raise _spec_err(f"`{schema.keywords['action']}` needs `<name>: <guard> => <effect>`", ln, fn)
            clauses_a, container_ops_a, apply_calls_a = _parse_transition_clauses(
                rest_a.strip(),
                ln,
                fn,
                container_kws=active_container_kws,
                havoc_kw=schema.keywords.get("havoc"),
                apply_kw=schema.keywords.get("apply"),
            )
            if not clauses_a and not container_ops_a and not apply_calls_a:
                raise _spec_err(f"`{schema.keywords['action']}` needs `<name>: <guard> => <effect>`", ln, fn)

        for combo in combos:
            bound = {vn: (pn, idx) for (vn, pn), idx in zip(act_params, combo)}
            inst_name = aname if not act_params else f"{aname}__{'__'.join(str(idx) for idx in combo)}"
            if act_params:
                param_tr_instances.setdefault(aname, []).append(inst_name)
            if inst_name in seen_inst_names or (act_params and (inst_name in seen_tr_names or inst_name in decl_by_domain)):
                raise _spec_err(f"expanded action name {inst_name!r} collides", ln, fn)
            seen_inst_names.add(inst_name)
            if has_arrow:
                guard_s, eff_s = rest_a.split("=>", 1)
                guard_ast, _ = _parse_expr(guard_s.strip(), ln, fn, f"action {inst_name} guard", bound_vars=bound)
                eff_ast, mod_xry = _parse_expr(
                    eff_s.strip(), ln, fn, f"action {inst_name} effect", allow_next=True, bound_vars=bound
                )
            else:
                g_parts: list[BoolExpr] = []
                e_parts: list[BoolExpr] = []
                m_xry: set[str] = set()
                _compile_clauses(
                    f"action {inst_name}",
                    clauses_a,
                    container_ops_a,
                    apply_calls_a,
                    bound,
                    allow_actor=False,
                    allow_records=False,
                    guard_parts=g_parts,
                    eff_parts=e_parts,
                    mod_xry=m_xry,
                    ln=ln,
                    fn=fn,
                )
                guard_ast = BAnd(tuple(g_parts)) if g_parts else BConst(True)
                eff_ast = BAnd(tuple(e_parts)) if e_parts else BConst(True)
                mod_xry = m_xry
            raw_actions.append((aname, ActionDef(f"act_{inst_name}", inst_name, guard_ast, eff_ast, tuple(sorted(mod_xry)))))

    # Parse `deny` directives
    denied_role_tr: set[tuple[str, str]] = set()
    denied_user_tr: set[tuple[str, str]] = set()
    for ln, fn, body in raw_items["deny"]:
        toks = body.split()
        if len(toks) != 2:
            raise _spec_err(f"`{schema.keywords['deny']}` needs `<role|user> <transition>`", ln, fn)
        who, tname = toks
        if tname not in seen_tr_names:
            raise _spec_err(f"`deny`: unknown transition {tname!r}" + _did_you_mean(tname, seen_tr_names), ln, fn)
        if who in user_set:
            denied_user_tr.add((who, tname))
        elif who in role_set:
            denied_role_tr.add((who, tname))
        else:
            raise _spec_err(
                f"`deny`: unknown role/user {who!r}" + _did_you_mean(who, set(roles) | set(users)), ln, fn
            )

    # Expand transitions into concrete ActionDefs and TransitionMeta
    actions: list[ActionDef] = []
    transition_meta: dict[str, TransitionMeta] = {}
    parent_action_lists: dict[str, list[str]] = {}
    parent_roles: dict[str, tuple[str, ...]] = {}

    for _ln, _fn, tname, inst_name, _src, _dst, tr_roles, raw_guard, eff_parts, mod_xry, rec_slots in parsed_transitions:
        parent_roles[tname] = tr_roles
        if users:
            elig_users: list[str] = []
            tr_role_set = set(tr_roles)
            for u, uroles in users.items():
                if not any(r in tr_role_set for r in uroles):
                    continue
                if any((r, tname) in denied_role_tr for r in uroles) or (u, tname) in denied_user_tr:
                    continue
                elig_users.append(u)
            if not elig_users:
                xname = f"act_{inst_name}"
                actions.append(ActionDef(xname, inst_name, BConst(False), BConst(True), ()))
                transition_meta[inst_name] = TransitionMeta(inst_name, tr_roles, BConst(False), ())
                parent_action_lists.setdefault(tname, [])
            else:
                act_names: list[str] = []
                for u in elig_users:
                    xname = f"act_{len(inst_name)}_{inst_name}__{u}"
                    u_guard = _substitute_actor_in_expr(raw_guard, u)
                    u_eff_parts = list(eff_parts)
                    for slot in rec_slots:
                        u_eff_parts.append(RecEqUser(slot, u, positive=True, is_next=True))
                    u_eff = BAnd(tuple(u_eff_parts)) if u_eff_parts else BConst(True)
                    actions.append(ActionDef(xname, f"{inst_name} by {u}", u_guard, u_eff, tuple(sorted(mod_xry))))
                    act_names.append(xname)
                transition_meta[inst_name] = TransitionMeta(inst_name, tr_roles, raw_guard, tuple(act_names))
                parent_action_lists.setdefault(tname, []).extend(act_names)
        else:
            disabled = any((r, tname) in denied_role_tr for r in tr_roles)
            xname = f"act_{inst_name}"
            guard_fin = BConst(False) if disabled else raw_guard
            eff_fin = BAnd(tuple(eff_parts)) if eff_parts else BConst(True)
            actions.append(ActionDef(xname, inst_name, guard_fin, eff_fin, tuple(sorted(mod_xry))))
            act_tup = (xname,) if not disabled else ()
            transition_meta[inst_name] = TransitionMeta(inst_name, tr_roles, guard_fin, act_tup)
            parent_action_lists.setdefault(tname, []).extend(act_tup)

    for parent_name, ra in raw_actions:
        actions.append(ra)
        transition_meta[ra.label] = TransitionMeta(ra.label, (), ra.guard, (ra.xry_name,))
        parent_action_lists.setdefault(parent_name, []).append(ra.xry_name)

    for pname, act_list in parent_action_lists.items():
        if pname not in transition_meta:
            transition_meta[pname] = TransitionMeta(pname, parent_roles.get(pname, ()), BConst(True), tuple(act_list))

    if len(actions) > schema.limits["max_transitions"]:
        raise _spec_err(
            f"too many transitions/actions ({len(actions)} > max_transitions={schema.limits['max_transitions']})",
            None,
            source_name,
        )

    if schema.features["stutter"]:
        stut_name = "act___stutter"
        while any(a.xry_name == stut_name for a in actions):
            stut_name += "_"
        actions.append(ActionDef(stut_name, "idle", BConst(True), BConst(True), (), is_stutter=True))

    # Raw trans (only when raw_trans feature enabled)
    raw_trans: list[BoolExpr] = []
    for ln, fn, body in raw_items["trans"]:
        e_ast, _ = _parse_expr(body, ln, fn, schema.keywords["trans"], allow_next=True)
        raw_trans.append(e_ast)

    # Properties & defaults
    forbids: list[BoolExpr] = []
    eventuallies: list[BoolExpr] = []
    always_eventuallies: list[tuple[BoolExpr, BoolExpr]] = []
    used_macros: list[str] = []
    skipped_macro_kind = False

    if mode in ("bmc", "induction"):
        for e_str in schema.defaults_forbids:
            e_ast, _ = _parse_expr(_alpha_rename_template(e_str, _alloc_fresh_bv), None, str(schema.path), "defaults.forbids")
            forbids.append(e_ast)
    for ln, fn, body in raw_items["forbid"]:
        e_ast, _ = _parse_expr(body, ln, fn, schema.keywords["forbid"])
        forbids.append(e_ast)
    for ln, fn, body in raw_items["eventually"]:
        e_ast, _ = _parse_expr(body, ln, fn, schema.keywords["eventually"])
        eventuallies.append(e_ast)
    for ln, fn, body in raw_items["always_eventually"]:
        sp = _split_top_level_arrow(body)
        if sp is None:
            raise _spec_err(f"`{schema.keywords['always_eventually']}` needs `<trig> -> <goal>`", ln, fn)
        tr_ast, _ = _parse_expr(sp[0], ln, fn, schema.keywords["always_eventually"])
        gl_ast, _ = _parse_expr(sp[1], ln, fn, schema.keywords["always_eventually"])
        always_eventuallies.append((tr_ast, gl_ast))

    # Property macro calls
    for ln, fn, mname, rest in macro_calls:
        macro = schema.properties[mname]
        body_main = rest
        when_str = "true"
        if macro.optional_when:
            body_main, when_str = _strip_optional_when(rest)

        raw_args: list[str]
        if macro.kind == "always_eventually" and len(macro.params) == 2:
            arrow = _split_top_level_arrow(body_main)
            if arrow is not None:
                raw_args = [arrow[0], arrow[1]]
            elif macro.params[0].kind == "expr" or macro.params[1].kind == "expr":
                raise _spec_err(f"`{mname}` needs `<trig> -> <goal>`", ln, fn)
            else:
                raw_args = body_main.split()
        elif len(macro.params) == 1 and macro.params[0].kind == "expr":
            raw_args = [body_main.strip()]
        else:
            raw_args = body_main.replace(",", " ").split()

        if len(raw_args) != len(macro.params):
            expected = " ".join(f"<{p.name}>" for p in macro.params)
            raise _spec_err(f"`{mname}` expects arguments `{expected}`", ln, fn)

        subs = _validate_macro_args(
            mname,
            macro.params,
            macro.distinct_params,
            raw_args,
            decl_by_domain=decl_by_domain,
            states=state_set,
            roles=role_set,
            users=user_set,
            records=rec_set,
            pools=pools,
            queues=queues,
            bags=bags,
            bound_vars={},
            parse_expr_fn=lambda e_s, w_s: _parse_expr(e_s, ln, fn, w_s),
            allow_slot_refs=False,
            ln=ln,
            fn=fn,
        )

        if macro.optional_when:
            _parse_expr(when_str, ln, fn, f"{mname} when")
            subs["when"] = f"({when_str})"

        def _expand(tmpl: str) -> BoolExpr:
            alpha_t = _alpha_rename_template(tmpl, _alloc_fresh_bv)
            expanded = re.sub(r"\{([^{}]+)\}", lambda m: subs[m.group(1)], alpha_t)
            ast, _ = _parse_expr(expanded, ln, fn, mname)
            return ast

        if mname not in used_macros:
            used_macros.append(mname)
        ev_expr = _expand(macro.expr) if macro.kind in ("forbid", "eventually", "assume", "init") else None
        ae_pair = (_expand(macro.trigger), _expand(macro.goal)) if macro.kind == "always_eventually" else None
        if mname in disabled_macros:
            skipped_macro_kind = True
            continue
        if macro.kind == "forbid":
            assert ev_expr is not None
            forbids.append(ev_expr)
        elif macro.kind == "eventually":
            assert ev_expr is not None
            eventuallies.append(ev_expr)
        elif macro.kind == "assume":
            assert ev_expr is not None
            assumes.append(ev_expr)
        elif macro.kind == "init":
            assert ev_expr is not None
            inits.append(ev_expr)
        else:
            assert ae_pair is not None
            always_eventuallies.append(ae_pair)

    if disabled_macros and skipped_macro_kind:
        if mode in ("bmc", "induction") and not forbids:
            forbids.append(BConst(False))
        elif mode in ("ltl", "ltl_complete") and not (eventuallies or always_eventuallies):
            eventuallies.append(BConst(True))

    # Validate mode vs property constraints matching `.xry` rules
    if mode in ("bmc", "induction"):
        if eventuallies or always_eventuallies:
            raise _spec_err(f"liveness properties require `mode ltl` or `mode ltl_complete` (mode is {mode})", None, source_name)
        for fk in ("fair", "weak_fair", "strong_fair"):
            if raw_items[fk]:
                raise _spec_err(
                    f"`{schema.keywords[fk]}` requires `mode ltl` or `mode ltl_complete` (mode is {mode})",
                    raw_items[fk][0][0],
                    raw_items[fk][0][1],
                )
        if not forbids:
            raise _spec_err(f"`mode {mode}` requires at least one safety property; nothing to verify", None, source_name)
    else:
        if forbids:
            raise _spec_err("safety `forbid` properties require `mode bmc` or `mode induction`", None, source_name)
        if not (eventuallies or always_eventuallies):
            raise _spec_err(f"`mode {mode}` requires at least one liveness property (`eventually` / `always_eventually`)", None, source_name)

    # Parse fairness (`fair`, `weak_fair`, `strong_fair`, `[defaults].fair`, `default_fairness`).
    # Keep `fairs`, `weak_fairs`, `strong_fairs` separated in exact order so Path A (`emit_xry`) and
    # Path B (`build_semantics`) align 1-to-1 with `bmc_compiler.py`'s justice/compassion ordering.
    fairs: list[FairAction | FairExpr] = []
    weak_fairs: list[FairAction | FairImp] = []
    strong_fairs: list[FairAction | FairImp] = []
    action_xry_set = {a.xry_name for a in actions}

    def _resolve_fair_actions(arg: str, ln: int | None, fn: str | None) -> tuple[str, ...] | None:
        """If `arg` is `<transition>`, `<transition>@<user>`, or an xry action name, return matching
        `.xry` action names (empty tuple if defined transition has 0 eligible actions), else None."""
        if "@" in arg:
            tn, un = arg.split("@", 1)
            if tn in param_tr_instances:
                insts = param_tr_instances[tn]
                valid_for_user = [inst for inst in insts if f"act_{len(inst)}_{inst}__{un}" in action_xry_set]
                if not users:
                    raise _spec_err(
                        f"parameterized action/transition {tn!r} does not support `@{un}` without `{schema.keywords['user']}`; "
                        f"use `{tn}` for all instances or `{insts[0]}`",
                        ln,
                        fn,
                    )
                example = (
                    f"{valid_for_user[0]}@{un}"
                    if valid_for_user
                    else (f"{insts[0]}@{un}" if un in user_set else f"{insts[0]}@<user>")
                )
                raise _spec_err(
                    f"parameterized transition {tn!r} cannot use `{tn}@{un}`; "
                    f"use `{tn}` for all instances/users or a concrete expanded instance like `{example}`",
                    ln,
                    fn,
                )
            if tn not in transition_meta:
                raise _spec_err(f"unknown transition {tn!r}" + _did_you_mean(tn, transition_meta), ln, fn)
            if un not in user_set:
                raise _spec_err(f"unknown user {un!r}" + _did_you_mean(un, users), ln, fn)
            xname = f"act_{len(tn)}_{tn}__{un}"
            if xname not in action_xry_set:
                raise _spec_err(f"transition {tn!r} is not executable by {un!r}", ln, fn)
            return (xname,)
        if arg in transition_meta:
            return transition_meta[arg].action_names
        if arg in action_xry_set:
            return (arg,)
        return None

    def _add_fair_named(target_list: list, act_names: tuple[str, ...], kind: str) -> None:
        if not act_names:
            if kind == "fair":
                target_list.append(FairExpr(BConst(False)))
            else:
                target_list.append(FairImp(BConst(False), BConst(False)))
            return
        for an in act_names:
            target_list.append(FairAction(an))

    if mode in ("ltl", "ltl_complete"):
        for fstr in schema.defaults_fair:
            act_names = _resolve_fair_actions(fstr, None, str(schema.path))
            if act_names is not None:
                _add_fair_named(fairs, act_names, "fair")
            else:
                e_ast, _ = _parse_expr(
                    _alpha_rename_template(fstr, _alloc_fresh_bv), None, str(schema.path), "defaults.fair", allow_next=True
                )
                fairs.append(FairExpr(e_ast))

    for ln, fn, body in raw_items["fair"]:
        act_names = _resolve_fair_actions(body, ln, fn)
        if act_names is not None:
            _add_fair_named(fairs, act_names, "fair")
        else:
            e_ast, _ = _parse_expr(body, ln, fn, schema.keywords["fair"], allow_next=True)
            fairs.append(FairExpr(e_ast))

    for ln, fn, body in raw_items["weak_fair"]:
        act_names = _resolve_fair_actions(body, ln, fn)
        if act_names is not None:
            _add_fair_named(weak_fairs, act_names, "weak_fair")
        else:
            sp = _split_top_level_arrow(body)
            if sp is None:
                if _IDENT_RE.fullmatch(body) and body not in decl_by_domain and body not in _RESERVED_BASE:
                    raise _spec_err(
                        f"unknown transition/action {body!r} in `{schema.keywords['weak_fair']}`"
                        + _did_you_mean(body, transition_meta),
                        ln,
                        fn,
                    )
                raise _spec_err(
                    f"`{schema.keywords['weak_fair']}` expects a transition name or `<enabled> -> <taken>`", ln, fn
                )
            en_ast, _ = _parse_expr(sp[0], ln, fn, schema.keywords["weak_fair"], allow_next=True)
            tk_ast, _ = _parse_expr(sp[1], ln, fn, schema.keywords["weak_fair"], allow_next=True)
            weak_fairs.append(FairImp(en_ast, tk_ast))

    for ln, fn, body in raw_items["strong_fair"]:
        act_names = _resolve_fair_actions(body, ln, fn)
        if act_names is not None:
            _add_fair_named(strong_fairs, act_names, "strong_fair")
        else:
            sp = _split_top_level_arrow(body)
            if sp is None:
                if _IDENT_RE.fullmatch(body) and body not in decl_by_domain and body not in _RESERVED_BASE:
                    raise _spec_err(
                        f"unknown transition/action {body!r} in `{schema.keywords['strong_fair']}`"
                        + _did_you_mean(body, transition_meta),
                        ln,
                        fn,
                    )
                raise _spec_err(
                    f"`{schema.keywords['strong_fair']}` expects a transition name or `<enabled> -> <taken>`", ln, fn
                )
            en_ast, _ = _parse_expr(sp[0], ln, fn, schema.keywords["strong_fair"], allow_next=True)
            tk_ast, _ = _parse_expr(sp[1], ln, fn, schema.keywords["strong_fair"], allow_next=True)
            strong_fairs.append(FairImp(en_ast, tk_ast))

    if mode in ("ltl", "ltl_complete") and schema.features["default_fairness"] in ("weak", "strong"):
        df = schema.features["default_fairness"]
        for act in actions:
            if act.is_stutter:
                continue
            if df == "weak":
                weak_fairs.append(FairAction(act.xry_name))
            else:
                strong_fairs.append(FairAction(act.xry_name))

    return DeclarativeSpec(
        schema=schema,
        mode=mode,
        steps=steps,
        decls=tuple(decls),
        decl_by_domain=decl_by_domain,
        states=tuple(states),
        initial_state=initial_state,
        roles=tuple(roles),
        users=users,
        records=tuple(records),
        inits=tuple(inits),
        assumes=tuple(assumes),
        raw_trans=tuple(raw_trans),
        actions=tuple(actions),
        forbids=tuple(forbids),
        eventuallies=tuple(eventuallies),
        always_eventuallies=tuple(always_eventuallies),
        fairs=tuple(fairs),
        weak_fairs=tuple(weak_fairs),
        strong_fairs=tuple(strong_fairs),
        used_macros=tuple(used_macros),
        used_expr_macros=tuple(used_expr_macros),
        used_effect_macros=tuple(used_effect_macros),
    )
