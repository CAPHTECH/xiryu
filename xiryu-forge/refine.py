"""One-step, stuttering safety refinement between finite .xry systems."""

from dataclasses import dataclass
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


@dataclass(frozen=True)
class StateMap:
    # Keep the concrete recipes for SAT replay, separately from their atom predicates.
    recipes: tuple[tuple[bc.Decl, object], ...]
    predicates: dict[tuple, object]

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


def parse_mapping(
    text: str,
    design: bc.Spec,
    req: bc.Spec,
    source: str | None = None,
    *,
    design_decl: dd.DeclarativeSpec | None = None,
    req_decl: dd.DeclarativeSpec | None = None,
) -> StateMap:
    """Parse state-only, typed mapping expressions and lower their abstract atoms."""
    ddecls = {d.name: d for d in design.decls}
    rdecls = {d.name: d for d in req.decls}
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
            req_display_by_xry[d.name] = d.name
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
        parser = bc._ExprParser(
            bc._tokenize_expr(rhs_expr, line_no, source), ddecls, False, "mapping", line_no, source
        )
        expr_node = parser.parse_int_expr()
        if parser.peek() is not None:
            raise bc._spec_error(f"Unexpected trailing token {parser.peek()!r}", line_no, source)
        return expr_node

    recipes = {}
    predicates = {}
    for line, raw in enumerate(text.removeprefix("\ufeff").splitlines(), 1):
        raw = raw.split("#", 1)[0].strip()
        if not raw:
            continue
        name, sep, rhs = raw.partition(":=")
        name, rhs = name.strip(), rhs.strip()
        if not sep or not rhs:
            raise bc._spec_error("Expected `<requirement variable> := <expression>`", line, source)
        if name not in req_lhs_lookup:
            raise bc._spec_error(f"Unknown requirement variable {name!r}", line, source)
        decl, req_vd = req_lhs_lookup[name]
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
    return StateMap(tuple((d, recipes[d.name]) for d in req.decls), predicates)


parse_refinement_map = parse_mapping


@dataclass(frozen=True)
class Obligation:
    kind: str
    action: bc.Action | None = None

    @property
    def name(self) -> str:
        if self.is_step:
            return f"{self.kind}({self.action.name if self.action is not None else 'trans'})"
        return self.kind

    @property
    def is_step(self) -> bool:
        return self.kind in ("Step", "DRuleStep")


class VacuousDesign(runner.XiryuError):
    """There is no initial state to refine."""


@dataclass(frozen=True)
class Result:
    name: str
    # None means the obligation was proved; otherwise a validated and replayed witness.
    design: list[dict] | None = None
    mapped: list[dict] | None = None


def _domain(spec: bc.Spec) -> tuple:
    return tuple(expr for d in spec.decls if d.kind != "bool" for expr in bc._exactly_one(d.name, d.values))


def _step_premise(spec: bc.Spec, action: bc.Action | None) -> tuple:
    return tuple(spec.transitions) + ((action.guard, action.effect) if action is not None else ())


def _holds(exprs, current, nxt=None) -> bool:
    return all(_eval_a(expr, current, nxt) for expr in exprs)


def _compile(job: Obligation, design: bc.Spec, req: bc.Spec, mapping: StateMap) -> bc.CompiledCNF:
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
        conclusion = _mapped_conclusion(job, req, images, all(valid for _, valid in mapped))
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


def obligations(design: bc.Spec, req: bc.Spec, mapping: StateMap) -> Iterator[Result]:
    """Check induction, initial satisfiability and refinement; CLI stops at the first failure."""
    if req.mode not in ("bmc", "induction"):
        raise bc.XrySpecError(f"requirements must use mode bmc or induction, not {req.mode}")
    actions = design.actions or (None,)
    jobs = [Obligation("DRuleInit"), *(Obligation("DRuleStep", a) for a in actions),
            Obligation("MapTotal"), Obligation("Init"), Obligation("Rule"),
            *(Obligation("Step", a) for a in actions)]
    for job in jobs:
        status, trace, _, detail = runner._solve_and_certify(_compile(job, design, req, mapping))
        if status == "UNSAT":
            yield Result(job.name)
            if job.kind == "DRuleInit":
                # Give a failed base case precedence over vacuity (e.g. rule false).
                _check_nonvacuous(design)
            continue
        if status != "SAT" or trace is None:
            raise runner.XiryuError(f"refine: {job.name}: no certified verdict ({status}): {detail}")
        yield Result(job.name, trace, _replay(job, design, req, mapping, trace))
        if job.kind in ("DRuleInit", "MapTotal"):
            return


def _resolve_declarative_schema(domain: str, flag_name: str = "--domain") -> dd.DeclarativeSchema:
    schema_path = dd.is_declarative_domain(domain)
    if schema_path is None:
        if (dd.DOMAINS_DIR / domain).is_dir() or Path(domain).is_dir():
            raise runner.XiryuError(
                f"`refine {flag_name}` received Python DSFL {domain!r}; "
                "`refine --domain` supports declarative .toml DSFLs only"
            )
        raise runner.XiryuError(
            f"unknown domain {domain!r}; `refine --domain` supports declarative .toml DSFLs"
        )
    return dd.load_declarative_schema(schema_path)


def _load_spec_input(
    spec_path: Path,
    domain: str | None,
    flag_name: str,
) -> tuple[bc.Spec, dd.DeclarativeSpec | None]:
    text = runner._read_input(spec_path)
    if domain is None:
        return runner._parse(text, spec_path.parent, str(spec_path)), None
    schema = _resolve_declarative_schema(domain, flag_name)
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


def _format_state_for_output(state: dict, decl_spec: dd.DeclarativeSpec | None) -> dict:
    if decl_spec is None:
        return state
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


def _format_obligation_name(name: str, design_decl: dd.DeclarativeSpec | None) -> str:
    if design_decl is None:
        return name
    act_labels = {a.xry_name: a.label for a in design_decl.actions}
    for prefix in ("Step(", "DRuleStep("):
        if name.startswith(prefix) and name.endswith(")"):
            inner = name[len(prefix) : -1]
            if inner in act_labels:
                return f"{prefix}{act_labels[inner]})"
    return name


def run(
    design_path: Path,
    req_path: Path,
    map_path: Path,
    *,
    domain: str | None = None,
    design_domain: str | None = None,
    req_domain: str | None = None,
) -> int:
    if domain is not None:
        _resolve_declarative_schema(domain, "--domain")
    eff_design_domain = design_domain if design_domain is not None else domain
    eff_req_domain = req_domain if req_domain is not None else domain
    design_flag = "--design-domain" if design_domain is not None else "--domain"
    req_flag = "--req-domain" if req_domain is not None else "--domain"

    design, design_decl = _load_spec_input(design_path, eff_design_domain, design_flag)
    req, req_decl = _load_spec_input(req_path, eff_req_domain, req_flag)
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
    for result in obligations(design, req, mapping):
        if result.design is not None:
            ob_name = _format_obligation_name(result.name, design_decl)
            lines = [f"REFINEMENT VIOLATION: {ob_name}"]
            for i, (label, state) in enumerate(zip(("s", "s'"), result.design)):
                shown_s = _format_state_for_output(state, design_decl)
                lines.append(f"  {label} = {json.dumps(shown_s, sort_keys=True)}")
                if result.mapped is not None:
                    shown_m = _format_state_for_output(result.mapped[i], req_decl)
                    lines.append(f"  map({label}) = {json.dumps(shown_m, sort_keys=True)}")
            if result.name == "DRuleInit":
                lines.append("  This initial state does not satisfy the design rules.")
            elif result.mapped is None:
                lines.append("  Design rules are not inductive; strengthen them with an inductive invariant, "
                             "or revise the initial states or transitions.")
            print("\n".join(lines))
            return 1
    print("REFINES")
    return 0
