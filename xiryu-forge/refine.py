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
    for line, raw in enumerate(text.splitlines(), 1):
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
        if self.kind == "Step":
            return f"Step({self.action.name if self.action is not None else 'trans'})"
        return self.kind


@dataclass(frozen=True)
class Result:
    name: str
    # None means the obligation was proved; otherwise a validated and replayed witness.
    design: list[dict] | None = None
    mapped: list[dict] | None = None


def _compile(job: Obligation, design: bc.Spec, req: bc.Spec, mapping: StateMap) -> bc.CompiledCNF:
    layers = 2 if job.kind == "Step" else 1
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

    for t in range(layers):
        # parse_spec places each enum/int exactly-one constraint in spec.rules.
        require(design.rules, t)
        for atom, expr in mapping.predicates.items():
            mapped_ids[t, atom] = emitter._tseitin_bool(expr, t)

    if job.kind == "MapTotal":
        conclusion = bc._make_and(tuple(
            expr for d in req.decls if d.kind != "bool" for expr in bc._exactly_one(d.name, d.values)
        ))
    elif job.kind == "Init":
        require(design.inits, 0)
        conclusion = bc._make_and(tuple(req.inits))
    elif job.kind == "Rule":
        conclusion = bc._make_and(tuple(req.rules))
    else:
        require(design.transitions, 0)
        if job.action is not None:
            require((job.action.guard, job.action.effect), 0)
        actions = bc._make_or(tuple(bc.AndNode((a.guard, a.effect)) for a in req.actions))
        step = bc._make_and(tuple(req.transitions) + ((actions,) if req.actions else ()))
        same = bc._make_and(tuple(
            bc.IffNode(bc.LitNode(True, False, atom), bc.LitNode(True, True, atom)) for atom in req.atoms
        ))
        conclusion = bc.OrNode((step, same))

    # Logical time `layers` is the mapped current state, not another design state.
    # Assert failure without requiring abstract one-hot constraints as premises:
    # MapTotal is checked separately before relying on the map for other jobs.
    emitter.emit_implies([], bc._to_nnf(conclusion, neg=True), layers)
    return bc.CompiledCNF(layers - 1, design.decls, design.atoms, emitter.next_id - 1, clauses)


def _replay(job: Obligation, design: bc.Spec, req: bc.Spec, mapping: StateMap, trace: list[dict]) -> list[dict]:
    s = trace[0]
    s2 = trace[1] if job.kind == "Step" else None
    mapped = [mapping.evaluate(st) for st in trace]
    images = [image for image, _ in mapped]

    def holds(exprs, current, nxt=None):
        return all(_eval_a(expr, current, nxt) for expr in exprs)

    premise = all(holds(design.rules, st) for st in trace)
    total = all(valid for _, valid in mapped)
    r = images[0]
    if job.kind == "MapTotal":
        conclusion = total
    elif not total:
        raise runner.XiryuError(f"refine: internal error: non-total map after proving MapTotal ({job.name})")
    elif job.kind == "Init":
        premise &= holds(design.inits, s)
        conclusion = holds(req.inits, r)
    elif job.kind == "Rule":
        conclusion = holds(req.rules, r)
    else:
        premise &= holds(design.transitions, s, s2)
        if job.action is not None:
            premise &= holds((job.action.guard, job.action.effect), s, s2)
        r2 = images[1]
        conclusion = r == r2 or (
            holds(req.transitions, r, r2) and (
                not req.actions or any(holds((a.guard, a.effect), r, r2) for a in req.actions)
            )
        )
    if not premise or conclusion:
        raise runner.XiryuError(f"refine: internal error: SAT model did not replay as a violation of {job.name}")
    return images


def obligations(design: bc.Spec, req: bc.Spec, mapping: StateMap) -> Iterator[Result]:
    """Check each obligation after MapTotal; consumers may stop at the first violation."""
    jobs = [Obligation("MapTotal"), Obligation("Init"), Obligation("Rule")]
    jobs.extend(Obligation("Step", a) for a in (design.actions or (None,)))
    for job in jobs:
        status, trace, _, detail = runner._solve_and_certify(_compile(job, design, req, mapping))
        if status == "UNSAT":
            yield Result(job.name)
            continue
        if status != "SAT" or trace is None:
            raise runner.XiryuError(f"refine: {job.name}: no certified verdict ({status}): {detail}")
        yield Result(job.name, trace, _replay(job, design, req, mapping, trace))
        if job.kind == "MapTotal":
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
            print(f"REFINEMENT VIOLATION: {result.name}")
            assert result.mapped is not None
            for label, state, image in zip(("s", "s'"), result.design, result.mapped):
                print(f"  {label} = {json.dumps(state, sort_keys=True)}")
                print(f"  map({label}) = {json.dumps(image, sort_keys=True)}")
            return 1
    print("REFINES")
    return 0
