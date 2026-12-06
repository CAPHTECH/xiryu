"""One-step, stuttering safety refinement between finite .xry systems."""

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Iterator, cast

import bmc_compiler as bc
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


def parse_mapping(text: str, design: bc.Spec, req: bc.Spec, source: str | None = None) -> StateMap:
    """Parse state-only, typed mapping expressions and lower their abstract atoms."""
    ddecls = {d.name: d for d in design.decls}
    rdecls = {d.name: d for d in req.decls}
    recipes = {}
    predicates = {}
    for line, raw in enumerate(text.removeprefix("\ufeff").splitlines(), 1):
        raw = raw.strip()
        if not raw or raw.startswith("#"):
            continue
        name, sep, rhs = raw.partition(":=")
        name, rhs = name.strip(), rhs.strip()
        if not sep or not rhs:
            raise bc._spec_error("Expected `<requirement variable> := <expression>`", line, source)
        if name not in rdecls:
            raise bc._spec_error(f"Unknown requirement variable {name!r}", line, source)
        if name in recipes:
            raise bc._spec_error(f"Duplicate mapping for {name!r}", line, source)
        decl = rdecls[name]
        if decl.kind == "bool":
            if rhs.startswith("case") and rhs[4:].lstrip().startswith("("):
                raise bc._spec_error("case is only allowed for enum mappings; expected a boolean expression",
                                     line, source)
            expr = bc._parse_expr(rhs, ddecls, False, "mapping", line, source)
            predicates[name, None] = expr
        elif decl.kind == "int":
            parser = bc._ExprParser(bc._tokenize_expr(rhs, line, source), ddecls,
                                    False, "mapping", line, source)
            expr = parser.parse_int_expr()
            if parser.peek() is not None:
                raise bc._spec_error(f"Unexpected trailing token {parser.peek()!r}", line, source)
            for value in decl.values:
                predicates[name, value] = bc._lower_int_cmp(
                    "==", expr, bc.IntConst(value), ddecls, line, source,
                )
        else:
            words = rhs.split(maxsplit=1)
            if words[0] != "case" or len(words) != 2:
                raise bc._spec_error("Expected `case (<condition>) -> <value> | ...`", line, source)
            branches = []
            for branch in words[1].split("|"):
                # The last arrow separates the result; earlier arrows are boolean operators.
                cond, arrow, value = branch.rpartition("->")
                cond, value = cond.strip(), value.strip()
                if not arrow or not (cond.startswith("(") and cond.endswith(")")):
                    raise bc._spec_error("Expected `(<condition>) -> <value>`", line, source)
                if value not in decl.values:
                    raise bc._spec_error(f"Unknown enum value {value!r} for {name!r}", line, source)
                branches.append((bc._parse_expr(cond, ddecls, False, "mapping", line, source), value))
            expr = tuple(branches)
            for value in decl.values:
                predicates[name, value] = bc._make_or(tuple(cond for cond, v in expr if v == value))
        recipes[name] = expr
    missing = rdecls.keys() - recipes.keys()
    if missing:
        raise bc._spec_error(f"Missing mapping for: {', '.join(sorted(missing))}", file=source)
    return StateMap(tuple((d, recipes[d.name]) for d in req.decls), predicates)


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


def run(design_path: Path, req_path: Path, map_path: Path) -> int:
    design = runner._parse(runner._read_input(design_path), design_path.parent, str(design_path))
    req = runner._parse(runner._read_input(req_path), req_path.parent, str(req_path))
    try:
        mapping = parse_mapping(runner._read_input(map_path), design, req, str(map_path))
    except bc.XrySpecError:
        raise
    except ValueError as e:
        raise bc.XrySpecError(f"{map_path}: invalid mapping: {e}") from e
    for result in obligations(design, req, mapping):
        if result.design is not None:
            lines = [f"REFINEMENT VIOLATION: {result.name}"]
            for i, (label, state) in enumerate(zip(("s", "s'"), result.design)):
                lines.append(f"  {label} = {json.dumps(state, sort_keys=True)}")
                if result.mapped is not None:
                    lines.append(f"  map({label}) = {json.dumps(result.mapped[i], sort_keys=True)}")
            if result.name == "DRuleInit":
                lines.append("  This initial state does not satisfy the design rules.")
            elif result.mapped is None:
                lines.append("  Design rules are not inductive; strengthen them with an inductive invariant, "
                             "or revise the initial states or transitions.")
            print("\n".join(lines))
            return 1
    print("REFINES")
    return 0
