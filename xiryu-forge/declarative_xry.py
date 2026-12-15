"""Path A `.xry` IR code generator for declarative DSFL specs (physically isolated from Path B)."""
from __future__ import annotations

import re

from declarative_schema import (
    BAnd,
    BConst,
    BIff,
    BImp,
    BNot,
    BOr,
    BoolExpr,
    BoolRef,
    DeclarativeSpec,
    EnumEq,
    EnumEqEnum,
    FairAction,
    IBin,
    IConst,
    INeg,
    IVar,
    IntCmp,
    IntExpr,
    RecEqRec,
    RecEqUser,
    RecHasRole,
    StateEq,
    UnchangedExpr,
    VarDecl,
)

def _int_to_xry(e: IntExpr, decl_by_domain: dict[str, VarDecl]) -> str:
    if isinstance(e, IConst):
        return str(e.value)
    if isinstance(e, IVar):
        d = decl_by_domain[e.name]
        return f"next.{d.xry_name}" if e.is_next else d.xry_name
    if isinstance(e, INeg):
        # Signs and a `+` / `-` chain under them need no group of their own: `--(x)`, `-(x + 1)`
        # (Issue #126: the `.xry` depth follows the source).
        if isinstance(e.sub, INeg):
            return f"-{_int_to_xry(e.sub, decl_by_domain)}"
        return f"-({_int_chain(e.sub, decl_by_domain)})"
    if isinstance(e, IBin):
        return f"({_int_chain(e, decl_by_domain)})"
    raise TypeError(f"unexpected IntExpr {e!r}")


def _int_chain(e: IntExpr, decl_by_domain: dict[str, VarDecl]) -> str:
    """`a + b - c` for a left-deep `+` / `-` chain, without parentheses around its left operands
    (both associate to the left in `.xry`), so the `.xry` depth follows the source (Issue #126)."""
    if isinstance(e, IBin):
        return f"{_int_chain(e.lhs, decl_by_domain)} {e.op} {_int_to_xry(e.rhs, decl_by_domain)}"
    return _int_to_xry(e, decl_by_domain)


def _same_op_chain(e: BoolExpr, spec: DeclarativeSpec) -> str:
    """A `not` / `->` / `<->` chain without parentheses around its nested same-operator parts:
    `not not a`, `a -> b -> c` (right-associative), `a <-> b <-> c` (left-associative), as `.xry`
    parses them; one group in all (Issue #126)."""
    if isinstance(e, BNot):
        return f"not {_same_op_chain(e.sub, spec) if isinstance(e.sub, BNot) else _expr_to_xry(e.sub, spec)}"
    if isinstance(e, BImp):
        rhs = _same_op_chain(e.rhs, spec) if isinstance(e.rhs, BImp) else _expr_to_xry(e.rhs, spec)
        return f"{_expr_to_xry(e.lhs, spec)} -> {rhs}"
    if isinstance(e, BIff):
        lhs = _same_op_chain(e.lhs, spec) if isinstance(e.lhs, BIff) else _expr_to_xry(e.lhs, spec)
        return f"{lhs} <-> {_expr_to_xry(e.rhs, spec)}"
    raise TypeError(f"unexpected chain {e!r}")


def _expr_to_xry(e: BoolExpr, spec: DeclarativeSpec) -> str:
    decls = spec.decl_by_domain
    if isinstance(e, BConst):
        return "true" if e.value else "false"
    if isinstance(e, StateEq):
        ref = f"{'next.' if e.is_next else ''}{decls['state'].xry_name}"
        op = "==" if e.positive else "!="
        return f"{ref}{op}st_{e.state}"
    if isinstance(e, BoolRef):
        ref = f"{'next.' if e.is_next else ''}{decls[e.name].xry_name}"
        return ref if e.positive else f"not {ref}"
    if isinstance(e, EnumEq):
        ref = f"{'next.' if e.is_next else ''}{decls[e.var].xry_name}"
        op = "==" if e.positive else "!="
        return f"{ref}{op}ev_{e.value}"
    if isinstance(e, EnumEqEnum):
        d1 = decls[e.var1]
        d2 = decls[e.var2]
        r1 = f"{'next.' if e.is_next1 else ''}{d1.xry_name}"
        r2 = f"{'next.' if e.is_next2 else ''}{d2.xry_name}"
        terms = [f"({r1}=={xv} and {r2}=={xv})" for xv in d1.xry_values]
        joined = "(" + " or ".join(terms) + ")"
        return joined if e.positive else f"(not {joined})"
    if isinstance(e, RecEqUser):
        ref = f"{'next.' if e.is_next else ''}{decls[e.slot].xry_name}"
        op = "==" if e.positive else "!="
        return f"{ref}{op}u_{e.user}"
    if isinstance(e, RecEqRec):
        d1 = decls[e.slot1]
        d2 = decls[e.slot2]
        r1 = f"{'next.' if e.is_next1 else ''}{d1.xry_name}"
        r2 = f"{'next.' if e.is_next2 else ''}{d2.xry_name}"
        terms = [f"({r1}=={xv} and {r2}=={xv})" for xv in d1.xry_values]
        joined = "(" + " or ".join(terms) + ")"
        return joined if e.positive else f"(not {joined})"
    if isinstance(e, RecHasRole):
        d = decls[e.slot]
        ref = f"{'next.' if e.is_next else ''}{d.xry_name}"
        holders = [f"{ref}==u_{u}" for u in spec.users if e.role in spec.users[u]]
        if not holders:
            return "false" if e.positive else "true"
        joined = "(" + " or ".join(holders) + ")"
        return joined if e.positive else f"(not {joined})"
    if isinstance(e, IntCmp):
        # A comparison is an atom in `.xry`: no group of its own (Issue #126).
        return f"{_int_chain(e.lhs, decls)} {e.op} {_int_chain(e.rhs, decls)}"
    if isinstance(e, UnchangedExpr):
        xnames = ", ".join(decls[n].xry_name for n in e.names)
        return f"unchanged({xnames})"
    if isinstance(e, (BNot, BImp, BIff)):
        return f"({_same_op_chain(e, spec)})"
    if isinstance(e, BAnd):
        if not e.items:
            return "true"
        return "(" + " and ".join(_expr_to_xry(x, spec) for x in e.items) + ")"
    if isinstance(e, BOr):
        if not e.items:
            return "false"
        return "(" + " or ".join(_expr_to_xry(x, spec) for x in e.items) + ")"
    raise TypeError(f"unexpected BoolExpr {e!r}")


def emit_xry(spec: DeclarativeSpec) -> str:
    """Lower a DeclarativeSpec independently to `.xry` IR (Path A)."""
    lines: list[str] = [f"mode {spec.mode}", f"steps {spec.steps}"]
    for d in spec.decls:
        if d.kind in ("flag", "var"):
            lines.append(f"var {d.xry_name}")
        elif d.kind in ("counter", "int"):
            lines.append(f"int {d.xry_name} {d.values[0]}..{d.values[-1]}")
        else:
            lines.append(f"enum {d.xry_name} = " + " | ".join(d.xry_values))

    for e in spec.inits:
        lines.append(f"init {_expr_to_xry(e, spec)}")
    for e in spec.assumes:
        lines.append(f"rule {_expr_to_xry(e, spec)}")
    for e in spec.raw_trans:
        lines.append(f"trans {_expr_to_xry(e, spec)}")

    if spec.actions:
        for act in spec.actions:
            g = _expr_to_xry(act.guard, spec)
            ef = _expr_to_xry(act.effect, spec)
            mod_set = set(act.modified)
            unframed_container = [
                d.xry_name
                for d in spec.decls
                if d.is_container_internal
                and d.xry_name not in mod_set
                and re.search(rf"\bnext\.{re.escape(d.xry_name)}\b", ef)
            ]
            if unframed_container:
                ef = f"({ef} and unchanged({', '.join(unframed_container)}))"
            havoc_tauts: list[str] = []
            for d in spec.decls:
                if d.is_container_internal or d.xry_name not in mod_set:
                    continue
                if re.search(rf"\bnext\.{re.escape(d.xry_name)}\b", ef):
                    continue
                if re.search(rf"\bunchanged\([^)]*\b{re.escape(d.xry_name)}\b", ef):
                    continue
                if d.kind in ("flag", "var"):
                    havoc_tauts.append(f"(next.{d.xry_name} or not next.{d.xry_name})")
                elif d.kind in ("counter", "int"):
                    lo = d.values[0]
                    havoc_tauts.append(f"(next.{d.xry_name} == {lo} or next.{d.xry_name} != {lo})")
                else:
                    xv0 = d.xry_values[0]
                    havoc_tauts.append(f"(next.{d.xry_name}=={xv0} or next.{d.xry_name}!={xv0})")
            if havoc_tauts:
                taut_str = " and ".join(havoc_tauts)
                ef = taut_str if ef == "true" else f"({ef} and {taut_str})"
            lines.append(f"action {act.xry_name}: {g} => {ef}")
    elif not spec.raw_trans:
        lines.append("trans false")

    for e in spec.forbids:
        lines.append(f"forbid {_expr_to_xry(e, spec)}")
    for e in spec.eventuallies:
        lines.append(f"eventually {_expr_to_xry(e, spec)}")
    for tr, gl in spec.always_eventuallies:
        lines.append(f"always_eventually {_expr_to_xry(tr, spec)} -> {_expr_to_xry(gl, spec)}")
    for f in spec.fairs:
        if isinstance(f, FairAction):
            lines.append(f"fair {f.action_name}")
        else:
            lines.append(f"fair {_expr_to_xry(f.expr, spec)}")
    for wf in spec.weak_fairs:
        if isinstance(wf, FairAction):
            lines.append(f"weak_fair {wf.action_name}")
        else:
            lines.append(f"weak_fair {_expr_to_xry(wf.enabled, spec)} -> {_expr_to_xry(wf.taken, spec)}")
    for sf in spec.strong_fairs:
        if isinstance(sf, FairAction):
            lines.append(f"strong_fair {sf.action_name}")
        else:
            lines.append(f"strong_fair {_expr_to_xry(sf.enabled, spec)} -> {_expr_to_xry(sf.taken, spec)}")
    return "\n".join(lines) + "\n"
