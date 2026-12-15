"""One-step, stuttering safety refinement between finite .xry systems."""

from dataclasses import dataclass, replace
import json
from pathlib import Path
import re
from typing import Iterator, cast

import bmc_compiler as bc
import declarative_domain as dd
import domain_engine
import domain_tv
from domain_tv import _eval_a
import runner
import rust_bridge


@dataclass(frozen=True)
class StateMap:
    # Keep the concrete recipes for SAT replay, separately from their atom predicates.
    recipes: tuple[tuple[bc.Decl, object], ...]
    predicates: dict[tuple, object]
    rank_expr: object | None = None

    def evaluate(self, state: dict) -> tuple[dict, bool]:
        image = {}
        total = True
        for decl, expr in self.recipes:
            if decl.kind == "bool":
                value = _eval_a(expr, state, None)
            elif decl.kind == "int":
                value = bc._eval_int(expr, {(False, n): v for n, v in state.items()})
                total &= value in decl.values
            else:
                branches = cast(tuple[tuple[object, str], ...], expr)
                active = {v for cond, v in branches if _eval_a(cond, state, None)}
                matches = [v for v in decl.values if v in active]
                total &= len(matches) == 1
                value = matches[0] if len(matches) == 1 else {"matches": matches}
            image[decl.name] = value
        return image, total

    def evaluate_rank(self, state: dict) -> int | None:
        if self.rank_expr is None:
            return None
        return bc._eval_int(self.rank_expr, {(False, n): v for n, v in state.items()})


def _decl_display_name(vd: dd.VarDecl) -> str:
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


def _reconstruct_containers(
    spec: dd.DeclarativeSpec,
) -> tuple[dict[str, dd.PoolDef], dict[str, dd.QueueDef], dict[str, dd.BagDef]]:
    pool_sizes: dict[str, int] = {}
    pool_fields: dict[str, list[dd.PoolFieldDef]] = {}
    q_caps: dict[str, int] = {}
    q_items: dict[str, tuple[str, ...]] = {}
    b_caps: dict[str, int] = {}
    b_items: dict[str, list[str]] = {}

    for vd in spec.decls:
        if not vd.is_internal:
            continue
        if (m := re.fullmatch(r"pl_(\d+)_(.+)", vd.xry_name)) is not None:
            plen = int(m.group(1))
            rest = m.group(2)
            pname = rest[:plen]
            idx_s, fname = rest[plen + 2 :].split("__", 1)
            idx = int(idx_s)
            pool_sizes[pname] = max(pool_sizes.get(pname, 0), idx + 1)
            if idx == 0:
                if vd.kind in ("flag", "var"):
                    pf = dd.PoolFieldDef(fname, "bool")
                elif vd.kind == "enum":
                    pf = dd.PoolFieldDef(fname, "enum", vd.values)
                else:
                    pf = dd.PoolFieldDef(fname, "int", (vd.values[0], vd.values[-1]))
                pool_fields.setdefault(pname, []).append(pf)
        elif (m := re.fullmatch(r"q_(\d+)_(.+)", vd.xry_name)) is not None:
            qlen = int(m.group(1))
            rest = m.group(2)
            qname = rest[:qlen]
            tail = rest[qlen + 2 :]
            if tail == "len":
                q_caps[qname] = int(vd.values[-1])
            elif tail == "slot_0":
                q_items[qname] = tuple(str(x) for x in vd.values[1:])
        elif (m := re.fullmatch(r"b_(\d+)_(.+)", vd.xry_name)) is not None:
            blen = int(m.group(1))
            rest = m.group(2)
            bname = rest[:blen]
            tail = rest[blen + 2 :]
            if tail == "len":
                b_caps[bname] = int(vd.values[-1])
            elif tail.startswith("cnt_"):
                b_items.setdefault(bname, []).append(tail[4:])

    pools = {
        pname: dd.PoolDef(pname, sz, tuple(pool_fields[pname]), {pf.name: pf for pf in pool_fields[pname]})
        for pname, sz in pool_sizes.items()
    }
    queues = {qname: dd.QueueDef(qname, cap, q_items.get(qname, ())) for qname, cap in q_caps.items()}
    bags = {bname: dd.BagDef(bname, cap, tuple(b_items.get(bname, ()))) for bname, cap in b_caps.items()}
    return pools, queues, bags


def _make_domain_expr_parser(
    expr_str: str,
    design_decl: dd.DeclarativeSpec,
    containers: tuple[dict[str, dd.PoolDef], dict[str, dd.QueueDef], dict[str, dd.BagDef]],
    line: int,
    source: str | None,
) -> dd._ExprParser:
    pools, queues, bags = containers
    return dd._ExprParser(
        expr_str,
        design_decl.decl_by_domain,
        allow_next=False,
        allow_actor=False,
        states=set(design_decl.states),
        roles=set(design_decl.roles),
        users=set(design_decl.users),
        records=set(design_decl.records),
        transition_map=None,
        action_xry_names=set(),
        ln=line,
        fn=source,
        where="mapping",
        pools=pools,
        queues=queues,
        bags=bags,
        pools_enabled=bool(design_decl.schema.features.get("pools")),
        queues_enabled=bool(design_decl.schema.features.get("queues")),
        bags_enabled=bool(design_decl.schema.features.get("bags")),
        expr_macros=design_decl.schema.expr_macros,
    )


def _reject_internal_names(text: str, where: str, line: int | None, source: str | None) -> None:
    """An internal map-cell / action-instance name (`@0.1`, `@a0.1`) written in a refine input is a
    SPEC ERROR: inputs name map cells `m[key]` (Issue #119; converted to internal names here, once)."""
    internal = bc._INTERNAL_NAME_RE.search(text)
    if internal is not None:
        # Reported as written: `_publicized` leaves this message alone.
        raise bc._InternalNameSpecError(
            bc._spec_error(
                f"{internal.group(0)!r} is an internal name and cannot be written in {where}; "
                "write a map cell as `m[key]`",
                line,
                source,
            ).args[0]
        )


def _resolve_map_cell(name: str, spec: bc.Spec, line: int, source: str | None) -> str | None:
    """The internal name of the map cell `m[k]` of `spec` written as a mapping left side, resolved
    with the spec's own key rules (`m[007]` is `m[7]` for integer keys); None if `name` is not a
    single `m[k]` token. An unknown map or key is a SPEC ERROR."""
    tokens = bc._tokenize_expr(name, line, source)
    if len(tokens) != 1 or not tokens[0].endswith("]") or tokens[0].startswith("next."):
        return None
    maps = {mi.name: mi for mi in spec.maps}
    decls = {d.name: d for d in spec.decls}
    return bc._resolve_map_tokens(tokens, decls, maps, {}, line, source)[0]


def _design_decl_table(design: bc.Spec) -> dict:
    """Design declarations by name, carrying the design's maps so expressions resolve `m[k]`."""
    table = bc._DeclTable({mi.name: mi for mi in design.maps})
    table.update((d.name, d) for d in design.decls)
    return table


def _publicized(e: Exception, spec: bc.Spec) -> Exception:
    """`e` with the internal names of `spec` in its message shown as public names (`m[key]`,
    `a(key)`); `e` itself when its message has none, or when it reports an internal name the user
    wrote (shown as written)."""
    if isinstance(e, bc._InternalNameSpecError):
        return e
    text = str(e)
    shown = bc.publicize_text(text, spec.public_names)
    return e if shown == text else type(e)(shown)


def parse_mapping(
    text: str,
    design: bc.Spec,
    req: bc.Spec,
    source: str | None = None,
    *,
    design_decl: dd.DeclarativeSpec | None = None,
    req_decl: dd.DeclarativeSpec | None = None,
) -> StateMap:
    """Parse state-only, typed mapping expressions and lower their abstract atoms.

    Map cells are written `m[key]` on both sides and resolved to internal names here, once. The
    right sides are design expressions: their messages are shown with the design's public names.
    Messages about the left sides are written with the requirement's public names directly."""
    try:
        return _parse_mapping(text, design, req, source, design_decl=design_decl, req_decl=req_decl)
    except bc.XrySpecError as e:
        raise _publicized(e, design) from None


def _parse_mapping(
    text: str,
    design: bc.Spec,
    req: bc.Spec,
    source: str | None,
    *,
    design_decl: dd.DeclarativeSpec | None,
    req_decl: dd.DeclarativeSpec | None,
) -> StateMap:
    ddecls = _design_decl_table(design)
    design_maps = ddecls.maps
    rdecls = {d.name: d for d in req.decls}
    req_maps = {mi.name: mi for mi in req.maps}
    design_containers = _reconstruct_containers(design_decl) if design_decl is not None else None

    req_lhs_lookup: dict[str, tuple[bc.Decl, dd.VarDecl | None]] = {}
    req_display_by_xry: dict[str, str] = {}
    if req_decl is not None:
        for vd in req_decl.decls:
            disp = _decl_display_name(vd)
            req_display_by_xry[vd.xry_name] = disp
            bdecl = rdecls[vd.xry_name]
            req_lhs_lookup[disp] = (bdecl, vd)
            req_lhs_lookup.setdefault(vd.domain_name, (bdecl, vd))
        for vd in req_decl.decls:
            req_lhs_lookup.setdefault(vd.xry_name, (rdecls[vd.xry_name], vd))
    else:
        for d in req.decls:
            req_display_by_xry[d.name] = bc.public_name(req, d.name)
            if d.name not in req.public_names:
                req_lhs_lookup[d.name] = (d, None)

    def _parse_bool_rhs(rhs_expr: str, line_no: int) -> object:
        if design_decl is not None:
            assert design_containers is not None
            ep = _make_domain_expr_parser(rhs_expr, design_decl, design_containers, line_no, source)
            dom_ast, _ = ep.parse_full()
            rhs_expr = dd._expr_to_xry(dom_ast, design_decl)
        return bc._parse_expr(rhs_expr, ddecls, False, "mapping", line_no, source)

    def _parse_int_rhs(rhs_expr: str, line_no: int) -> object:
        if design_decl is not None:
            assert design_containers is not None
            ep = _make_domain_expr_parser(rhs_expr, design_decl, design_containers, line_no, source)
            if not ep.toks:
                raise ep._err("empty integer expression")
            int_ast = ep._parse_int_expr()
            if ep.pos != len(ep.toks):
                raise ep._err(f"unexpected trailing token {ep.toks[ep.pos].text!r}")
            rhs_expr = dd._int_to_xry(int_ast, design_decl.decl_by_domain)
        tokens = bc._tokenize_expr(rhs_expr, line_no, source)
        # Resolve `m[k]` tokens even when the design has no maps, as boolean right sides do: `x[a]`
        # on a plain `x` is "not a map" rather than an unsupported token (Issue #127).
        if any(t.endswith("]") for t in tokens):
            tokens = bc._resolve_map_tokens(tokens, ddecls, design_maps, {}, line_no, source)
        parser = bc._ExprParser(tokens, ddecls, False, "mapping", line_no, source, maps=design_maps)
        expr_node = parser.parse_int_expr()
        if parser.peek() is not None:
            raise bc._spec_error(f"Unexpected trailing token {parser.peek()!r}", line_no, source)
        return expr_node

    recipes = {}
    predicates = {}
    rank_expr = None
    for line, raw in enumerate(text.removeprefix("\ufeff").splitlines(), 1):
        raw = raw.split("#", 1)[0].strip()
        if not raw:
            continue
        _reject_internal_names(raw, "a mapping", line, source)
        name, sep, rhs = raw.partition(":=")
        name, rhs = name.strip(), rhs.strip()
        if not sep or not rhs:
            raise bc._spec_error("Expected `<requirement variable> := <expression>`", line, source)
        # `rank` is the ranking function unless the requirement declares something named `rank`:
        # a variable (mapped as usual) or a map / set (a bare map name, a SPEC ERROR below).
        # `@rank` is always the ranking function.
        if name == "@rank" or (name == "rank" and "rank" not in req_lhs_lookup and "rank" not in req_maps):
            if rank_expr is not None:
                raise bc._spec_error("Duplicate ranking function `rank`", line, source)
            if rhs.split(maxsplit=1)[0] == "case":
                raise bc._spec_error(
                    "case is only allowed for enum mappings; expected an integer expression for `rank`",
                    line,
                    source,
                )
            rank_expr = _parse_int_rhs(rhs, line)
            continue
        entry = None
        if req_decl is None and req_maps:
            if name in req_maps:
                raise bc._spec_error(
                    f"{name!r} is a map; map each of its cells `{name}[key]` separately", line, source
                )
            cell = _resolve_map_cell(name, req, line, source)
            if cell is not None:
                # Messages below show the resolved public name (`m[7]` for `m[007]`).
                name = bc.public_name(req, cell)
                entry = (rdecls[cell], None)
        if entry is None:
            if name not in req_lhs_lookup:
                raise bc._spec_error(f"Unknown requirement variable {name!r}", line, source)
            entry = req_lhs_lookup[name]
        decl, req_vd = entry
        if decl.name in recipes:
            raise bc._spec_error(f"Duplicate mapping for {name!r}", line, source)
        if decl.kind == "bool":
            if rhs.startswith("case") and rhs[4:].lstrip().startswith("("):
                raise bc._spec_error("case is only allowed for enum mappings; expected a boolean expression",
                                     line, source)
            expr = _parse_bool_rhs(rhs, line)
            predicates[decl.name, None] = expr
        elif decl.kind == "int":
            expr = _parse_int_rhs(rhs, line)
            for value in decl.values:
                predicates[decl.name, value] = bc._lower_int_cmp(
                    "==", expr, bc.IntConst(value), ddecls, line, source,
                )
        else:
            words = rhs.split(maxsplit=1)
            if words[0] != "case" or len(words) != 2:
                raise bc._spec_error("Expected `case (<condition>) -> <value> | ...`", line, source)
            val_lookup: dict[str, str]
            if req_vd is not None:
                val_lookup = {str(dv): str(xv) for dv, xv in zip(req_vd.values, req_vd.xry_values)}
                for xv in req_vd.xry_values:
                    val_lookup.setdefault(str(xv), str(xv))
            else:
                val_lookup = {str(v): str(v) for v in decl.values}
            branches = []
            for branch in words[1].split("|"):
                # The last arrow separates the result; earlier arrows are boolean operators.
                cond, arrow, value = branch.rpartition("->")
                cond, value = cond.strip(), value.strip()
                if not arrow or not (cond.startswith("(") and cond.endswith(")")):
                    raise bc._spec_error("Expected `(<condition>) -> <value>`", line, source)
                if value not in val_lookup:
                    raise bc._spec_error(f"Unknown enum value {value!r} for {name!r}", line, source)
                branches.append((_parse_bool_rhs(cond, line), val_lookup[value]))
            expr = tuple(branches)
            for value in decl.values:
                predicates[decl.name, value] = bc._make_or(tuple(cond for cond, v in expr if v == value))
        recipes[decl.name] = expr
    missing = [req_display_by_xry[k] for k in (rdecls.keys() - recipes.keys())]
    if missing:
        raise bc._spec_error(f"Missing mapping for: {', '.join(sorted(missing))}", file=source)
    return StateMap(tuple((d, recipes[d.name]) for d in req.decls), predicates, rank_expr=rank_expr)


parse_refinement_map = parse_mapping


@dataclass(frozen=True)
class Obligation:
    kind: str
    action: bc.Action | None = None

    @property
    def name(self) -> str:
        if self.kind in ("Step", "DRuleStep", "StutterDecreases"):
            return f"{self.kind}({self.action.name if self.action is not None else 'trans'})"
        return self.kind

    @property
    def is_step(self) -> bool:
        return self.kind in ("Step", "DRuleStep", "StutterDecreases")


class VacuousDesign(runner.XiryuError):
    """There is no initial state to refine."""


@dataclass(frozen=True)
class Result:
    name: str
    # None means the obligation was proved; otherwise a validated and replayed witness.
    design: list[dict] | None = None
    mapped: list[dict] | None = None
    loop_start: int | None = None
    ranks: tuple[int, ...] | None = None


def _domain(spec: bc.Spec) -> tuple:
    return tuple(expr for d in spec.decls if d.kind != "bool" for expr in bc._exactly_one(d.name, d.values))


def _step_premise(spec: bc.Spec, action: bc.Action | None) -> tuple:
    return tuple(spec.transitions) + ((action.guard, action.effect) if action is not None else ())


def _holds(exprs, current, nxt=None) -> bool:
    return all(_eval_a(expr, current, nxt) for expr in exprs)


def _shift_int_expr_to_next(expr):
    if isinstance(expr, bc.IntConst):
        return expr
    if isinstance(expr, bc.IntVar):
        return bc.IntVar(True, expr.name)
    if isinstance(expr, bc.IntBinOp):
        return bc.IntBinOp(expr.op, _shift_int_expr_to_next(expr.lhs), _shift_int_expr_to_next(expr.rhs))
    raise TypeError(f"Unexpected IntExpr: {expr!r}")


def _int_expr_bounds(expr, ddecls: dict[str, bc.Decl]) -> tuple[int, int]:
    if isinstance(expr, bc.IntConst):
        return expr.value, expr.value
    if isinstance(expr, bc.IntVar):
        vals = ddecls[expr.name].values
        return min(vals), max(vals)
    if isinstance(expr, bc.IntBinOp):
        l_lo, l_hi = _int_expr_bounds(expr.lhs, ddecls)
        r_lo, r_hi = _int_expr_bounds(expr.rhs, ddecls)
        if expr.op == "+":
            return l_lo + r_lo, l_hi + r_hi
        return l_lo - r_hi, l_hi - r_lo
    raise TypeError(f"Unexpected IntExpr: {expr!r}")


def _compile_rank_predicates(rank_expr: object, design: bc.Spec) -> tuple[object, object]:
    ddecls = {d.name: d for d in design.decls}
    rank_non_neg = bc._lower_int_cmp(">=", rank_expr, bc.IntConst(0), ddecls, 1, None)
    rank_next = _shift_int_expr_to_next(rank_expr)
    vars_list: list[tuple[bool, str]] = []
    bc._collect_int_vars(rank_next, vars_list)
    bc._collect_int_vars(rank_expr, vars_list)
    prod = 1
    for _, vname in vars_list:
        prod *= len(ddecls[vname].values)
    if prod <= bc.MAX_INT_CMP_PRODUCT:
        rank_decreases = bc._lower_int_cmp("<", rank_next, rank_expr, ddecls, 1, None)
    else:
        lo, hi = _int_expr_bounds(rank_expr, ddecls)
        if hi - lo > 512:
            raise bc.XryLimitError("Ranking expression value span > 512")
        # Decompose rank(s') < rank(s) via threshold v: ∃v in [lo+1..hi]. rank(s) >= v ∧ rank(s') < v.
        rank_decreases = bc._make_or(tuple(
            bc.AndNode((
                bc._lower_int_cmp(">=", rank_expr, bc.IntConst(v), ddecls, 1, None),
                bc._lower_int_cmp("<", rank_next, bc.IntConst(v), ddecls, 1, None),
            ))
            for v in range(lo + 1, hi + 1)
        ))
    return rank_non_neg, rank_decreases


def _compile(
    job: Obligation,
    design: bc.Spec,
    req: bc.Spec,
    mapping: StateMap,
    *,
    rank_predicates: tuple[object, object] | None = None,
) -> bc.CompiledCNF:
    layers = 2 if job.is_step else 1
    width = len(design.atoms)
    slots = {atom: i for i, atom in enumerate(design.atoms, 1)}
    mapped_ids: dict[tuple, int] = {}
    clauses: list[list[int]] = []

    def lit_id(t, lit):
        layer = t + lit.is_next
        if t < layers:
            if layer >= layers:
                raise runner.XiryuError("refine: unexpected design next-state reference")
            var = layer * width + slots[lit.atom]
        else:
            var = mapped_ids[layer - layers, lit.atom]
        return var if lit.positive else -var

    def act_id(_t, _node):
        raise runner.XiryuError("refine: unexpected action reference")

    emitter = bc._CNFEmitter(layers * width + 1, lit_id, act_id, clauses)

    def require(exprs, layer):
        for expr in exprs:
            emitter.emit_implies([], bc._to_nnf(expr), layer)

    # spec.rules includes the domain clauses. For rule induction, take only
    # Dom at the endpoint under test; never assume the rule we want to prove.
    require(_domain(design) if job.kind == "DRuleInit" else design.rules, 0)
    if job.is_step:
        require(_domain(design) if job.kind == "DRuleStep" else design.rules, 1)
        require(_step_premise(design, job.action), 0)
    if job.kind in ("DRuleInit", "Init"):
        require(design.inits, 0)

    if job.kind == "RankNonNeg":
        assert rank_predicates is not None
        emitter.emit_implies([], bc._to_nnf(rank_predicates[0], neg=True), 0)
        return bc.CompiledCNF(layers - 1, design.decls, design.atoms, emitter.next_id - 1, clauses)

    if job.kind == "StutterDecreases":
        assert rank_predicates is not None
        emitter.emit_implies([], bc._to_nnf(rank_predicates[1], neg=True), 0)
        for t in range(layers):
            for atom, expr in mapping.predicates.items():
                mapped_ids[t, atom] = emitter._tseitin_bool(expr, t)
        same = bc._make_and(tuple(
            bc.IffNode(bc.LitNode(True, False, atom), bc.LitNode(True, True, atom)) for atom in req.atoms
        ))
        emitter.emit_implies([], bc._to_nnf(same), layers)
        return bc.CompiledCNF(layers - 1, design.decls, design.atoms, emitter.next_id - 1, clauses)

    conclusion_layer = layers  # mapped current state, not another design state
    if job.kind in ("DRuleInit", "DRuleStep"):
        conclusion_layer = layers - 1
        # Dom already holds at this layer, so this is equivalent to checking only user rules.
        conclusion = bc._make_and(tuple(design.rules))
    elif job.kind == "MapTotal":
        conclusion = bc._make_and(_domain(req))
    elif job.kind == "Init":
        conclusion = bc._make_and(tuple(req.inits))
    elif job.kind == "Rule":
        conclusion = bc._make_and(tuple(req.rules))
    else:
        actions = bc._make_or(tuple(bc.AndNode((a.guard, a.effect)) for a in req.actions))
        step = bc._make_and(tuple(req.transitions) + ((actions,) if req.actions else ()))
        same = bc._make_and(tuple(
            bc.IffNode(bc.LitNode(True, False, atom), bc.LitNode(True, True, atom)) for atom in req.atoms
        ))
        conclusion = bc.OrNode((step, same))

    if conclusion_layer == layers:
        for t in range(layers):
            for atom, expr in mapping.predicates.items():
                mapped_ids[t, atom] = emitter._tseitin_bool(expr, t)
    # No abstract one-hot constraints as premises: MapTotal is checked separately.
    emitter.emit_implies([], bc._to_nnf(conclusion, neg=True), conclusion_layer)
    return bc.CompiledCNF(layers - 1, design.decls, design.atoms, emitter.next_id - 1, clauses)


def _replay(job: Obligation, design: bc.Spec, req: bc.Spec, mapping: StateMap,
            trace: list[dict]) -> list[dict] | None:
    s = trace[0]
    s2 = trace[1] if job.is_step else None
    images = None
    if job.kind == "DRuleInit":
        premise = _holds(_domain(design), s) and _holds(design.inits, s)
        conclusion = _holds(design.rules, s)
    elif job.kind == "DRuleStep":
        premise = (_holds(design.rules, s) and _holds(_domain(design), s2)
                   and _holds(_step_premise(design, job.action), s, s2))
        conclusion = _holds(design.rules, s2)
    else:
        premise = all(_holds(design.rules, st) for st in trace)
        mapped = [mapping.evaluate(st) for st in trace]
        images = [image for image, _ in mapped]
        all_total = all(valid for _, valid in mapped)
        if job.kind == "RankNonNeg":
            if not all_total:
                raise runner.XiryuError(f"refine: internal error: non-total map after proving MapTotal ({job.name})")
            rv = mapping.evaluate_rank(s)
            conclusion = rv is not None and rv >= 0
        elif job.kind == "StutterDecreases":
            if not all_total:
                raise runner.XiryuError(f"refine: internal error: non-total map after proving MapTotal ({job.name})")
            premise &= _holds(_step_premise(design, job.action), s, s2) and (images[0] == images[1])
            r0 = mapping.evaluate_rank(s)
            r1 = mapping.evaluate_rank(s2)
            conclusion = r0 is not None and r1 is not None and r1 < r0
        else:
            conclusion = _mapped_conclusion(job, req, images, all_total)
            if job.kind == "Init":
                premise &= _holds(design.inits, s)
            elif job.is_step:
                premise &= _holds(_step_premise(design, job.action), s, s2)
    if not premise or conclusion:
        raise runner.XiryuError(f"refine: internal error: SAT model did not replay as a violation of {job.name}")
    return images


def _mapped_conclusion(job: Obligation, req: bc.Spec, images: list[dict], total: bool) -> bool:
    if job.kind == "MapTotal":
        return total
    if not total:
        raise runner.XiryuError(f"refine: internal error: non-total map after proving MapTotal ({job.name})")
    r = images[0]
    if job.kind == "Init":
        return _holds(req.inits, r)
    if job.kind == "Rule":
        return _holds(req.rules, r)
    r2 = images[1]
    return r == r2 or (
        _holds(req.transitions, r, r2) and (
            not req.actions or any(_holds((a.guard, a.effect), r, r2) for a in req.actions)
        )
    )


def _check_nonvacuous(design: bc.Spec) -> None:
    status, trace, _, detail = runner._solve_and_certify(bc.sanity_cnf(design))
    if status == "UNSAT":
        raise VacuousDesign("refine: vacuous design: no legal initial state (init and rules are inconsistent)")
    if status != "SAT" or trace is None:
        raise runner.XiryuError(f"refine: initial state check: no certified verdict ({status}): {detail}")
    if len(trace) != 1 or not _holds(design.inits + design.rules, trace[0]):
        raise runner.XiryuError("refine: internal error: initial state SAT model did not replay")


def _rank_tuple(job: Obligation, mapping: StateMap, trace: list[dict]) -> tuple[int, ...] | None:
    if job.kind not in ("RankNonNeg", "StutterDecreases"):
        return None
    vals = []
    for st in trace:
        rv = mapping.evaluate_rank(st)
        assert rv is not None
        vals.append(rv)
    return tuple(vals)


def _collect_lit_vars(node) -> tuple[set[str], bool]:
    vnames: set[str] = set()
    has_act = False
    for sub in bc._walk_ast(node):
        if isinstance(sub, bc.LitNode):
            vnames.add(sub.atom[0])
        elif isinstance(sub, bc.ActionTaken):
            has_act = True
    return vnames, has_act


def _iter_and_conjuncts(expr) -> Iterator[object]:
    if isinstance(expr, bc.AndNode):
        for item in expr.items:
            yield from _iter_and_conjuncts(item)
    else:
        yield expr


def _active_vars_for_action(design: bc.Spec, action: bc.Action | None, *, generalize: bool) -> set[str]:
    if not generalize:
        return {d.name for d in design.decls}
    decls_by_name = {d.name: d for d in design.decls}
    active: set[str] = set()
    for expr in design.transitions:
        cvars, _ = _collect_lit_vars(expr)
        active.update(cvars)
    if action is None:
        return active
    guard_vars, _ = _collect_lit_vars(action.guard)
    active.update(guard_vars)
    for conj in _iter_and_conjuncts(action.effect):
        cvars, has_act = _collect_lit_vars(conj)
        if has_act or len(cvars) > 1:
            active.update(cvars)
            continue
        if not cvars:
            continue
        (vname,) = tuple(cvars)
        if vname in active:
            continue
        decl = decls_by_name[vname]
        domain_vals = (False, True) if decl.kind == "bool" else decl.values
        if not all(_eval_a(conj, {vname: val}, {vname: val}) for val in domain_vals):
            active.add(vname)
    return active


def _state_negated_cube(design: bc.Spec, state: dict, vnames: set[str]) -> object:
    decls_by_name = {d.name: d for d in design.decls}
    lits = []
    for vname in sorted(vnames):
        decl = decls_by_name[vname]
        if decl.kind == "bool":
            lits.append(bc.LitNode(not bool(state[vname]), False, (vname, None)))
        else:
            lits.append(bc.LitNode(False, False, (vname, state[vname])))
    return bc._make_or(tuple(lits))


def _compile_one_layer_constraints(design: bc.Spec, extras: list[object]) -> bc.CompiledCNF:
    width = len(design.atoms)
    slots = {atom: i for i, atom in enumerate(design.atoms, 1)}
    clauses: list[list[int]] = []

    def lit_id(t, lit):
        if t != 0 or lit.is_next:
            raise runner.XiryuError("refine: unexpected next-state reference in 1-layer deadlock check")
        var = slots[lit.atom]
        return var if lit.positive else -var

    def act_id(_t, _node):
        raise runner.XiryuError("refine: unexpected action reference")

    emitter = bc._CNFEmitter(width + 1, lit_id, act_id, clauses)
    for expr in design.rules:
        emitter.emit_implies([], bc._to_nnf(expr), 0)
    for expr in extras:
        emitter.emit_implies([], bc._to_nnf(expr), 0)
    return bc.CompiledCNF(0, design.decls, design.atoms, emitter.next_id - 1, clauses)


def _compile_inner_poststate_cnf(design: bc.Spec, state: dict) -> bc.CompiledCNF:
    layers = 2
    width = len(design.atoms)
    slots = {atom: i for i, atom in enumerate(design.atoms, 1)}
    clauses: list[list[int]] = []

    def lit_id(t, lit):
        layer = t + lit.is_next
        if t >= layers or layer >= layers:
            raise runner.XiryuError("refine: unexpected layer reference in post-state check")
        var = layer * width + slots[lit.atom]
        return var if lit.positive else -var

    def act_id(_t, _node):
        raise runner.XiryuError("refine: unexpected action reference")

    emitter = bc._CNFEmitter(layers * width + 1, lit_id, act_id, clauses)
    for d in design.decls:
        if d.kind == "bool":
            vid = slots[d.name, None]
            clauses.append([vid] if state[d.name] else [-vid])
        else:
            for val in d.values:
                vid = slots[d.name, val]
                clauses.append([vid] if state[d.name] == val else [-vid])
    for expr in design.rules:
        emitter.emit_implies([], bc._to_nnf(expr), 1)
    for expr in design.transitions:
        emitter.emit_implies([], bc._to_nnf(expr), 0)
    if design.actions:
        act_step = bc._make_or(tuple(bc.AndNode((a.guard, a.effect)) for a in design.actions))
        emitter.emit_implies([], bc._to_nnf(act_step), 0)
    return bc.CompiledCNF(1, design.decls, design.atoms, emitter.next_id - 1, clauses)


def _check_deadlock_free(
    design: bc.Spec,
    mapping: StateMap,
    *,
    terminal_expr: object | None,
    all_drule_steps_proved: bool,
    max_states: int,
) -> Result:
    terminal = bc.BoolConst(False) if terminal_expr is None else terminal_expr
    neg_terminal = bc._neg_ast(terminal)

    # Layer 1A: 1-step DRAT-certified guard partition check when actions exist.
    if design.actions:
        guard_miss = _compile_one_layer_constraints(
            design,
            [neg_terminal, *(bc._neg_ast(a.guard) for a in design.actions)],
        )
        st, tr, _, detail = runner._solve_and_certify(guard_miss)
        if st == "SAT":
            if tr is None or len(tr) != 1 or not _holds(design.rules, tr[0]) or _eval_a(terminal, tr[0], None):
                raise runner.XiryuError("refine: internal error: DeadlockFree guard SAT model did not replay")
            if any(_eval_a(a.guard, tr[0], None) for a in design.actions):
                raise runner.XiryuError("refine: internal error: DeadlockFree guard witness satisfies a guard")
            img, total = mapping.evaluate(tr[0])
            if not total:
                raise runner.XiryuError("refine: internal error: non-total map after proving MapTotal (DeadlockFree)")
            return Result("DeadlockFree", [tr[0]], [img])
        if st != "UNSAT":
            raise runner.XiryuError(f"refine: DeadlockFree: no certified verdict ({st}): {detail}")

    # Layer 1B: sound frame-generalized preimage-blocked 2QBF CEGAR.
    act_slots: tuple[bc.Action | None, ...] = design.actions if design.actions else (None,)
    active_by_act = {
        (None if a is None else a.name): _active_vars_for_action(
            design, a, generalize=all_drule_steps_proved
        )
        for a in act_slots
    }
    blocked_cubes: list[object] = []

    for _ in range(max_states):
        outer_cnf = _compile_one_layer_constraints(design, [neg_terminal, *blocked_cubes])
        st_out, tr_out, _, det_out = runner._solve_and_certify(outer_cnf)
        if st_out == "UNSAT":
            return Result("DeadlockFree")
        if st_out != "SAT" or tr_out is None or len(tr_out) != 1:
            raise runner.XiryuError(f"refine: DeadlockFree: no certified verdict ({st_out}): {det_out}")
        s = tr_out[0]
        if not _holds(design.rules, s) or _eval_a(terminal, s, None):
            raise runner.XiryuError("refine: internal error: DeadlockFree CEGAR outer witness did not replay")

        inner_cnf = _compile_inner_poststate_cnf(design, s)
        st_in, tr_in, _, det_in = runner._solve_and_certify(inner_cnf)
        if st_in == "UNSAT":
            image, total = mapping.evaluate(s)
            if not total:
                raise runner.XiryuError("refine: internal error: non-total map after proving MapTotal (DeadlockFree)")
            return Result("DeadlockFree", [s], [image])
        if st_in != "SAT" or tr_in is None or len(tr_in) != 2 or tr_in[0] != s:
            raise runner.XiryuError(f"refine: DeadlockFree inner check: no certified verdict ({st_in}): {det_in}")
        s2 = tr_in[1]
        if not _holds(design.rules, s2):
            raise runner.XiryuError("refine: internal error: DeadlockFree inner witness fails rules(s')")
        hit_act_name: str | None = None
        matched = False
        for a in act_slots:
            if _holds(_step_premise(design, a), s, s2):
                hit_act_name = None if a is None else a.name
                matched = True
                break
        if not matched:
            raise runner.XiryuError("refine: internal error: DeadlockFree inner witness fails transition relation")
        blocked_cubes.append(_state_negated_cube(design, s, active_by_act[hit_act_name]))

    raise runner.XiryuError(f"refine: DeadlockFree CEGAR exceeded --max-states={max_states}; no verdict")


def _shift_bool_ast_to_next(node):
    if isinstance(node, bc.BoolConst):
        return node
    if isinstance(node, bc.LitNode):
        return bc.LitNode(node.positive, True, node.atom)
    if isinstance(node, bc.ActionTaken):
        return node
    if isinstance(node, bc.NotNode):
        return bc.NotNode(_shift_bool_ast_to_next(node.sub))
    if isinstance(node, bc.AndNode):
        return bc.AndNode(tuple(_shift_bool_ast_to_next(x) for x in node.items))
    if isinstance(node, bc.OrNode):
        return bc.OrNode(tuple(_shift_bool_ast_to_next(x) for x in node.items))
    if isinstance(node, bc.ImpNode):
        return bc.ImpNode(_shift_bool_ast_to_next(node.lhs), _shift_bool_ast_to_next(node.rhs))
    if isinstance(node, bc.IffNode):
        return bc.IffNode(_shift_bool_ast_to_next(node.lhs), _shift_bool_ast_to_next(node.rhs), node.negated)
    raise TypeError(f"Unexpected AST node: {node!r}")


def _pullback_ast(node, predicates: dict[tuple, object]):
    if isinstance(node, bc.BoolConst):
        return node
    if isinstance(node, bc.LitNode):
        base = predicates[node.atom]
        pulled = _shift_bool_ast_to_next(base) if node.is_next else base
        return pulled if node.positive else bc._neg_ast(pulled)
    if isinstance(node, bc.ActionTaken):
        raise runner.XiryuError("refine --check-liveness: unexpected action reference in requirement LTL property")
    if isinstance(node, bc.NotNode):
        return bc.NotNode(_pullback_ast(node.sub, predicates))
    if isinstance(node, bc.AndNode):
        return bc.AndNode(tuple(_pullback_ast(x, predicates) for x in node.items))
    if isinstance(node, bc.OrNode):
        return bc.OrNode(tuple(_pullback_ast(x, predicates) for x in node.items))
    if isinstance(node, bc.ImpNode):
        return bc.ImpNode(_pullback_ast(node.lhs, predicates), _pullback_ast(node.rhs, predicates))
    if isinstance(node, bc.IffNode):
        return bc.IffNode(_pullback_ast(node.lhs, predicates), _pullback_ast(node.rhs, predicates), node.negated)
    raise TypeError(f"Unexpected AST node: {node!r}")


def _edge_satisfies_fair(expr, design: bc.Spec, s0: dict, s1: dict) -> bool:
    if not design.actions:
        return _eval_a(expr, s0, s1)
    return any(
        _holds(_step_premise(design, a), s0, s1) and _eval_a(expr, s0, s1, action=a.name)
        for a in design.actions
    )


def _replay_liveness_lasso(
    design: bc.Spec,
    req: bc.Spec,
    mapping: StateMap,
    trace: list[dict] | None,
    loop_start: int | None,
) -> list[dict]:
    if (
        not trace
        or loop_start is None
        or not (0 <= loop_start < len(trace) - 1)
        or trace[-1] != trace[loop_start]
    ):
        raise runner.XiryuError("refine: internal error: malformed Liveness lasso trace")
    if not _holds(design.inits, trace[0]) or not all(_holds(design.rules, st) for st in trace):
        raise runner.XiryuError("refine: internal error: Liveness lasso fails design init or rules")
    for t in range(len(trace) - 1):
        if not _holds(design.transitions, trace[t], trace[t + 1]):
            raise runner.XiryuError("refine: internal error: Liveness lasso fails design trans")
        if design.actions and not any(
            _holds((a.guard, a.effect), trace[t], trace[t + 1]) for a in design.actions
        ):
            raise runner.XiryuError("refine: internal error: Liveness lasso step matches no action")
    for justice in design.justices:
        if not any(_edge_satisfies_fair(justice, design, trace[t], trace[t + 1]) for t in range(loop_start, len(trace) - 1)):
            raise runner.XiryuError("refine: internal error: Liveness lasso violates design fair/weak_fair constraint")
    for en, tk in design.compassions:
        if any(_edge_satisfies_fair(en, design, trace[t], trace[t + 1]) for t in range(loop_start, len(trace) - 1)):
            if not any(_edge_satisfies_fair(tk, design, trace[t], trace[t + 1]) for t in range(loop_start, len(trace) - 1)):
                raise runner.XiryuError("refine: internal error: Liveness lasso violates design strong_fair constraint")

    mapped = [mapping.evaluate(st) for st in trace]
    if any(not valid for _, valid in mapped):
        raise runner.XiryuError("refine: internal error: non-total map in Liveness lasso")
    images = [img for img, _ in mapped]

    violated = False
    for goal in req.eventuallies:
        if all(not _eval_a(goal, img, None) for img in images):
            violated = True
            break
    if not violated:
        n = len(images)
        for trig, goal in req.always_eventuallies:
            for t0 in range(n - 1):
                if not _eval_a(trig, images[t0], None):
                    continue
                tail_start = t0 if t0 < loop_start else loop_start
                if all(not _eval_a(goal, images[t], None) for t in range(tail_start, n)):
                    violated = True
                    break
            if violated:
                break
    if not violated:
        raise runner.XiryuError("refine: internal error: Liveness lasso does not violate any requirement LTL goal")
    return images


def _check_liveness(
    design: bc.Spec,
    req: bc.Spec,
    mapping: StateMap,
    *,
    liveness_steps: int | None,
) -> Result:
    if liveness_steps is not None and liveness_steps < 1:
        raise runner.XiryuError("--liveness-steps must be >= 1")
    pulled_ev = [_pullback_ast(goal, mapping.predicates) for goal in req.eventuallies]
    pulled_ae = [
        (_pullback_ast(trig, mapping.predicates), _pullback_ast(goal, mapping.predicates))
        for trig, goal in req.always_eventuallies
    ]
    start_k = max(1, design.steps, req.steps)
    max_k = liveness_steps if liveness_steps is not None else max(16, start_k)
    if max_k < start_k:
        start_k = max_k
    pullback_spec = bc.Spec(
        mode="ltl_complete",
        steps=start_k,
        decls=design.decls,
        atoms=design.atoms,
        inits=design.inits,
        rules=design.rules,
        transitions=design.transitions,
        forbids=[],
        eventuallies=pulled_ev,
        always_eventuallies=pulled_ae,
        actions=design.actions,
        justices=design.justices,
        compassions=design.compassions,
    )
    for cur in range(start_k, max_k + 1):
        res = runner.verify_spec(replace(pullback_spec, steps=cur))
        if res.status == "VERIFIED":
            return Result("Liveness")
        if res.status == "VIOLATION":
            mapped = _replay_liveness_lasso(design, req, mapping, res.trace, res.loop_start)
            return Result("Liveness", res.trace, mapped, loop_start=res.loop_start)
        if res.status == "REJECTED":
            raise runner.XiryuError(f"refine: Liveness: no certified verdict (REJECTED): {res.detail}")
        if (res.status == "INCONCLUSIVE" or (res.status == "VACUOUS" and res.phase == "fair_run")) and cur < max_k:
            continue
        raise runner.XiryuError(f"refine: Liveness: {res.status} at steps={cur} ({res.phase}): {res.detail}")
    raise runner.XiryuError(f"refine: Liveness: exhausted --liveness-steps={max_k}")


def obligations(
    design: bc.Spec,
    req: bc.Spec,
    mapping: StateMap,
    *,
    stop_on_first: bool = False,
    allow_ltl_req: bool = False,
    check_deadlock_free: bool = False,
    terminal_expr: object | None = None,
    max_states: int = 50000,
    check_liveness: bool = False,
    liveness_steps: int | None = None,
) -> Iterator[Result]:
    """Check induction, initial satisfiability, refinement, enabledness, and liveness."""
    if max_states < 1:
        raise runner.XiryuError("--max-states must be >= 1")
    if terminal_expr is not None and not check_deadlock_free:
        raise runner.XiryuError("--terminal requires --check-deadlock-free / --check-enabledness")
    if liveness_steps is not None and not check_liveness:
        raise runner.XiryuError("--liveness-steps requires --check-liveness")
    if check_liveness and req.mode not in ("ltl", "ltl_complete"):
        raise bc.XrySpecError(
            f"refine --check-liveness requires requirements with mode ltl or ltl_complete, not {req.mode}"
        )
    eff_allow_ltl = allow_ltl_req or check_liveness
    allowed_modes = ("bmc", "induction", "ltl", "ltl_complete") if eff_allow_ltl else ("bmc", "induction")
    if req.mode not in allowed_modes:
        raise bc.XrySpecError(f"requirements must use mode bmc or induction, not {req.mode}")
    rank_predicates = _compile_rank_predicates(mapping.rank_expr, design) if mapping.rank_expr is not None else None
    drule_step_failed = False

    def _run_extra_checks() -> Iterator[Result]:
        if check_deadlock_free:
            dl_res = _check_deadlock_free(
                design,
                mapping,
                terminal_expr=terminal_expr,
                all_drule_steps_proved=not drule_step_failed,
                max_states=max_states,
            )
            yield dl_res
            if dl_res.design is not None and stop_on_first:
                return
        if check_liveness:
            yield _check_liveness(design, req, mapping, liveness_steps=liveness_steps)

    if runner._forge_hooks_unpatched():
        forge_bin = rust_bridge.active_forge_bin()
        if forge_bin is not None:
            rust_gen = rust_bridge.refine_obligations_rust(
                design,
                req,
                mapping,
                stop_on_first=stop_on_first,
                allow_ltl_req=eff_allow_ltl,
                rank_predicates=rank_predicates,
                forge_bin_path=forge_bin,
            )
            if rust_gen is not None:
                for res in rust_gen:
                    if res.name.startswith("DRuleStep(") and res.design is not None:
                        drule_step_failed = True
                    yield res
                    if res.design is not None and (stop_on_first or res.name in ("DRuleInit", "MapTotal")):
                        return
                yield from _run_extra_checks()
                return
    actions = design.actions or (None,)
    jobs = [Obligation("DRuleInit"), *(Obligation("DRuleStep", a) for a in actions),
            Obligation("MapTotal"), Obligation("Init"), Obligation("Rule"),
            *(Obligation("Step", a) for a in actions)]
    if rank_predicates is not None:
        jobs.append(Obligation("RankNonNeg"))
        jobs.extend(Obligation("StutterDecreases", a) for a in actions)
    for job in jobs:
        status, trace, _, detail = runner._solve_and_certify(
            _compile(job, design, req, mapping, rank_predicates=rank_predicates)
        )
        if status == "UNSAT":
            yield Result(job.name)
            if job.kind == "DRuleInit":
                # Give a failed base case precedence over vacuity (e.g. rule false).
                _check_nonvacuous(design)
            continue
        if status != "SAT" or trace is None:
            raise runner.XiryuError(f"refine: {job.name}: no certified verdict ({status}): {detail}")
        if job.kind == "DRuleStep":
            drule_step_failed = True
        mapped = _replay(job, design, req, mapping, trace)
        yield Result(job.name, trace, mapped, ranks=_rank_tuple(job, mapping, trace))
        if job.kind in ("DRuleInit", "MapTotal") or stop_on_first:
            return
    yield from _run_extra_checks()


def _load_spec_input(
    spec_path: Path,
    domain: str | None,
    flag_name: str,
) -> tuple[bc.Spec, dd.DeclarativeSpec | None]:
    text = runner._read_input(spec_path)
    if domain is None:
        return runner._parse(text, spec_path.parent, str(spec_path)), None
    schema = dd.resolve_declarative_schema(domain, f"refine {flag_name}")
    base_dir, _ = runner.include_base(spec_path)
    decl_spec = dd.parse_declarative_spec(schema, text, base_dir=base_dir, source_name=str(spec_path))
    xry_text = dd.emit_xry(decl_spec)
    parsed_xry = bc.parse_spec(xry_text, source_name=str(spec_path))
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


def _format_state_for_output(state: dict, decl_spec: dd.DeclarativeSpec | None, spec: bc.Spec) -> dict:
    """A design or requirement state as shown: keyed by public names (`m[key]` for map cells of
    `spec`; display names of a declarative spec)."""
    if decl_spec is None:
        return {bc.public_name(spec, name): value for name, value in state.items()}
    out = {}
    for vd in decl_spec.decls:
        disp = _decl_display_name(vd)
        raw_val = state[vd.xry_name]
        if vd.kind in ("state", "enum", "record"):
            rev = {str(xv): str(dv) for dv, xv in zip(vd.values, vd.xry_values)}
            if isinstance(raw_val, dict) and "matches" in raw_val:
                out[disp] = {"matches": [rev.get(str(m), m) for m in raw_val["matches"]]}
            else:
                out[disp] = rev.get(str(raw_val), raw_val)
        else:
            out[disp] = raw_val
    return out


def _format_obligation_name(name: str, design_decl: dd.DeclarativeSpec | None, design: bc.Spec) -> str:
    """An obligation name as shown: `Step(a(key))` for an instance of an indexed design action."""
    if design_decl is None:
        for prefix in ("Step(", "DRuleStep(", "StutterDecreases("):
            if name.startswith(prefix) and name.endswith(")"):
                return f"{prefix}{bc.public_name(design, name[len(prefix):-1])})"
        return name
    act_labels = {a.xry_name: a.label for a in design_decl.actions}
    for prefix in ("Step(", "DRuleStep(", "StutterDecreases("):
        if name.startswith(prefix) and name.endswith(")"):
            inner = name[len(prefix) : -1]
            if inner in act_labels:
                return f"{prefix}{act_labels[inner]})"
    return name


def _walk_domain_bool(node: dd.BoolExpr):
    yield node
    if isinstance(node, dd.BNot):
        yield from _walk_domain_bool(node.sub)
    elif isinstance(node, (dd.BAnd, dd.BOr)):
        for ch in node.items:
            yield from _walk_domain_bool(ch)
    elif isinstance(node, (dd.BImp, dd.BIff)):
        yield from _walk_domain_bool(node.lhs)
        yield from _walk_domain_bool(node.rhs)


def _parse_terminal_exprs(
    terminals: list[str] | tuple[str, ...] | None,
    design: bc.Spec,
    design_decl: dd.DeclarativeSpec | None,
) -> object | None:
    if not terminals:
        return None
    ddecls = _design_decl_table(design)
    design_containers = _reconstruct_containers(design_decl) if design_decl is not None else None
    parsed = []
    for raw_t in terminals:
        raw = raw_t.strip()
        if not raw:
            raise bc.XrySpecError("--terminal: empty expression")
        _reject_internal_names(raw, "--terminal", 1, None)
        if design_decl is not None:
            assert design_containers is not None
            ep = _make_domain_expr_parser(raw, design_decl, design_containers, 1, None)
            dom_ast, _ = ep.parse_full()
            if any(isinstance(n, dd.UnchangedExpr) for n in _walk_domain_bool(dom_ast)):
                raise bc.XrySpecError("--terminal: `unchanged(...)` is not allowed in --terminal")
            raw = dd._expr_to_xry(dom_ast, design_decl)
        try:
            parsed.append(bc._parse_expr(raw, ddecls, False, "--terminal", 1, None))
        except bc.XrySpecError as e:
            raise _publicized(e, design) from None
    return bc._make_or(tuple(parsed))


def run(
    design_path: Path,
    req_path: Path,
    map_path: Path,
    *,
    domain: str | None = None,
    design_domain: str | None = None,
    req_domain: str | None = None,
    check_deadlock_free: bool = False,
    terminals: list[str] | tuple[str, ...] | None = None,
    max_states: int = 50000,
    check_liveness: bool = False,
    liveness_steps: int | None = None,
) -> int:
    if terminals and not check_deadlock_free:
        raise runner.XiryuError("--terminal requires --check-deadlock-free / --check-enabledness")
    if max_states < 1:
        raise runner.XiryuError("--max-states must be >= 1")
    if liveness_steps is not None and not check_liveness:
        raise runner.XiryuError("--liveness-steps requires --check-liveness")
    if liveness_steps is not None and liveness_steps < 1:
        raise runner.XiryuError("--liveness-steps must be >= 1")
    if domain is not None:
        dd.resolve_declarative_schema(domain, "refine --domain")
    eff_design_domain = design_domain if design_domain is not None else domain
    eff_req_domain = req_domain if req_domain is not None else domain
    design_flag = "--design-domain" if design_domain is not None else "--domain"
    req_flag = "--req-domain" if req_domain is not None else "--domain"

    design, design_decl = _load_spec_input(design_path, eff_design_domain, design_flag)
    req, req_decl = _load_spec_input(req_path, eff_req_domain, req_flag)
    terminal_expr = _parse_terminal_exprs(terminals, design, design_decl)
    try:
        mapping = parse_mapping(
            runner._read_input(map_path),
            design,
            req,
            str(map_path),
            design_decl=design_decl,
            req_decl=req_decl,
        )
    except bc.XrySpecError:
        raise
    except ValueError as e:
        raise bc.XrySpecError(f"{map_path}: invalid mapping: {e}") from e
    results = obligations(
        design,
        req,
        mapping,
        stop_on_first=True,
        check_deadlock_free=check_deadlock_free,
        terminal_expr=terminal_expr,
        max_states=max_states,
        check_liveness=check_liveness,
        liveness_steps=liveness_steps,
    )
    while True:
        try:
            result = next(results, None)
        except (bc.XrySpecError, runner.XiryuError) as e:
            # Messages name design obligations (`Step(<action>)`): show them by public names.
            raise _publicized(e, design) from None
        if result is None:
            break
        if result.design is not None:
            ob_name = _format_obligation_name(result.name, design_decl, design)
            lines = [f"REFINEMENT VIOLATION: {ob_name}"]
            if result.name == "Liveness":
                lines.append(f"  Lasso trace (loop back to step {result.loop_start}):")
                assert result.mapped is not None
                for step_idx, (st, mp_st) in enumerate(zip(result.design, result.mapped)):
                    shown_s = _format_state_for_output(st, design_decl, design)
                    shown_m = _format_state_for_output(mp_st, req_decl, req)
                    lines.append(
                        f"  step {step_idx}: s = {json.dumps(shown_s, sort_keys=True)}"
                        f" | map(s) = {json.dumps(shown_m, sort_keys=True)}"
                    )
            else:
                for i, (label, state) in enumerate(zip(("s", "s'"), result.design)):
                    shown_s = _format_state_for_output(state, design_decl, design)
                    lines.append(f"  {label} = {json.dumps(shown_s, sort_keys=True)}")
                    if result.mapped is not None:
                        shown_m = _format_state_for_output(result.mapped[i], req_decl, req)
                        lines.append(f"  map({label}) = {json.dumps(shown_m, sort_keys=True)}")
                    if result.ranks is not None:
                        lines.append(f"  rank({label}) = {result.ranks[i]}")
                if result.name == "DRuleInit":
                    lines.append("  This initial state does not satisfy the design rules.")
                elif result.name == "DeadlockFree":
                    lines.append("  This legal non-terminal design state has no valid post-state.")
                elif result.mapped is None:
                    lines.append("  Design rules are not inductive; strengthen them with an inductive invariant, "
                                 "or revise the initial states or transitions.")
            print("\n".join(lines))
            return 1
    print("REFINES")
    return 0
