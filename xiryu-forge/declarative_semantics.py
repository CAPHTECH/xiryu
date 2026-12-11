"""Path B `BSemantics` builder, explicit BFS explorer, and dual-path + 1-step DRAT TV verification pipeline."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import bmc_compiler as bc
import domain_tv
import runner
from declarative_expr import _cmp_int_domain
from declarative_parser import parse_declarative_spec
from declarative_schema import (
    BAnd,
    BConst,
    BIff,
    BImp,
    BNot,
    BOr,
    BoolExpr,
    BoolRef,
    DEFAULT_EXPLICIT_MAX_STATES,
    DeclarativeSchema,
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
    load_declarative_schema,
)
from runner import XiryuError, _read_input

_REAL_PARSE_DECL_SPEC = parse_declarative_spec
_REAL_VALIDATE_TRANSLATION = domain_tv.validate_translation

def _b_not(e: Any) -> Any:
    if isinstance(e, bool):
        return not e
    return ["not", e]


def _b_and(items: list[Any]) -> Any:
    flat: list[Any] = []
    for x in items:
        if x is False:
            return False
        if x is True:
            continue
        if isinstance(x, list) and x and x[0] == "and":
            flat.extend(x[1:])
        else:
            flat.append(x)
    if not flat:
        return True
    return flat[0] if len(flat) == 1 else ["and", *flat]


def _b_or(items: list[Any]) -> Any:
    flat: list[Any] = []
    for x in items:
        if x is True:
            return True
        if x is False:
            continue
        if isinstance(x, list) and x and x[0] == "or":
            flat.extend(x[1:])
        else:
            flat.append(x)
    if not flat:
        return False
    return flat[0] if len(flat) == 1 else ["or", *flat]


def _collect_int_vars_domain(e: IntExpr, out: list[tuple[bool, str]]) -> None:
    if isinstance(e, IVar):
        key = (e.is_next, e.name)
        if key not in out:
            out.append(key)
    elif isinstance(e, INeg):
        _collect_int_vars_domain(e.sub, out)
    elif isinstance(e, IBin):
        _collect_int_vars_domain(e.lhs, out)
        _collect_int_vars_domain(e.rhs, out)


def _eval_int_domain(e: IntExpr, env: dict[tuple[bool, str], int]) -> int:
    if isinstance(e, IConst):
        return e.value
    if isinstance(e, IVar):
        return env[(e.is_next, e.name)]
    if isinstance(e, INeg):
        return -_eval_int_domain(e.sub, env)
    if isinstance(e, IBin):
        lv = _eval_int_domain(e.lhs, env)
        rv = _eval_int_domain(e.rhs, env)
        return lv + rv if e.op == "+" else lv - rv
    raise TypeError(f"unexpected IntExpr {e!r}")


def _lower_int_cmp_to_b(e: IntCmp, spec: DeclarativeSpec) -> Any:
    vars_used: list[tuple[bool, str]] = []
    _collect_int_vars_domain(e.lhs, vars_used)
    _collect_int_vars_domain(e.rhs, vars_used)
    if not vars_used:
        return _cmp_int_domain(e.op, _eval_int_domain(e.lhs, {}), _eval_int_domain(e.rhs, {}))

    product = 1
    ranges: list[tuple[int, ...]] = []
    for _is_nxt, vname in vars_used:
        vals = spec.decl_by_domain[vname].values
        ranges.append(vals)
        product *= len(vals)
        if product > bc.MAX_INT_CMP_PRODUCT:
            raise bc.XrySpecError(
                f"integer comparison covers {product} combinations (> MAX_INT_CMP_PRODUCT={bc.MAX_INT_CMP_PRODUCT})"
            )

    # Enumerate satisfying combinations as a DNF (matches exact no-wrap bounded int semantics).
    sat_conj: list[Any] = []

    def enum_combos(idx: int, env: dict[tuple[bool, str], int], atoms: list[Any]) -> None:
        if idx == len(vars_used):
            if _cmp_int_domain(e.op, _eval_int_domain(e.lhs, env), _eval_int_domain(e.rhs, env)):
                sat_conj.append(_b_and(list(atoms)))
            return
        is_nxt, vname = vars_used[idx]
        layer = "next" if is_nxt else "cur"
        xname = spec.decl_by_domain[vname].xry_name
        for val in ranges[idx]:
            env[(is_nxt, vname)] = val
            atoms.append([layer, xname, val])
            enum_combos(idx + 1, env, atoms)
            atoms.pop()
            del env[(is_nxt, vname)]

    enum_combos(0, {}, [])
    return _b_or(sat_conj)


def _unchanged_var_b(d: VarDecl) -> Any:
    if d.kind in ("flag", "var"):
        return _b_or([
            _b_and([["cur", d.xry_name, True], ["next", d.xry_name, True]]),
            _b_and([["cur", d.xry_name, False], ["next", d.xry_name, False]]),
        ])
    return _b_or([
        _b_and([["cur", d.xry_name, xv], ["next", d.xry_name, xv]])
        for xv in d.xry_values
    ])


def _expr_to_b(e: BoolExpr, spec: DeclarativeSpec) -> Any:
    decls = spec.decl_by_domain
    if isinstance(e, BConst):
        return e.value
    if isinstance(e, StateEq):
        layer = "next" if e.is_next else "cur"
        atom = [layer, decls["state"].xry_name, f"st_{e.state}"]
        return atom if e.positive else _b_not(atom)
    if isinstance(e, BoolRef):
        layer = "next" if e.is_next else "cur"
        return [layer, decls[e.name].xry_name, e.positive]
    if isinstance(e, EnumEq):
        layer = "next" if e.is_next else "cur"
        atom = [layer, decls[e.var].xry_name, f"ev_{e.value}"]
        return atom if e.positive else _b_not(atom)
    if isinstance(e, EnumEqEnum):
        d1 = decls[e.var1]
        d2 = decls[e.var2]
        l1 = "next" if e.is_next1 else "cur"
        l2 = "next" if e.is_next2 else "cur"
        disj = _b_or([_b_and([[l1, d1.xry_name, xv], [l2, d2.xry_name, xv]]) for xv in d1.xry_values])
        return disj if e.positive else _b_not(disj)
    if isinstance(e, RecEqUser):
        layer = "next" if e.is_next else "cur"
        atom = [layer, decls[e.slot].xry_name, f"u_{e.user}"]
        return atom if e.positive else _b_not(atom)
    if isinstance(e, RecEqRec):
        d1 = decls[e.slot1]
        d2 = decls[e.slot2]
        l1 = "next" if e.is_next1 else "cur"
        l2 = "next" if e.is_next2 else "cur"
        disj = _b_or([_b_and([[l1, d1.xry_name, xv], [l2, d2.xry_name, xv]]) for xv in d1.xry_values])
        return disj if e.positive else _b_not(disj)
    if isinstance(e, RecHasRole):
        d = decls[e.slot]
        layer = "next" if e.is_next else "cur"
        holders = [[layer, d.xry_name, f"u_{u}"] for u in spec.users if e.role in spec.users[u]]
        disj = _b_or(holders)
        return disj if e.positive else _b_not(disj)
    if isinstance(e, IntCmp):
        return _lower_int_cmp_to_b(e, spec)
    if isinstance(e, UnchangedExpr):
        return _b_and([_unchanged_var_b(decls[n]) for n in e.names])
    if isinstance(e, BNot):
        return _b_not(_expr_to_b(e.sub, spec))
    if isinstance(e, BAnd):
        return _b_and([_expr_to_b(x, spec) for x in e.items])
    if isinstance(e, BOr):
        return _b_or([_expr_to_b(x, spec) for x in e.items])
    if isinstance(e, BImp):
        return _b_or([_b_not(_expr_to_b(e.lhs, spec)), _expr_to_b(e.rhs, spec)])
    if isinstance(e, BIff):
        lb = _expr_to_b(e.lhs, spec)
        rb = _expr_to_b(e.rhs, spec)
        return _b_or([_b_and([lb, rb]), _b_and([_b_not(lb), _b_not(rb)])])
    raise TypeError(f"unexpected BoolExpr {e!r}")


def build_semantics(spec: DeclarativeSpec) -> dict[str, Any]:
    """Independently lower a DeclarativeSpec into `domain_tv.BSemantics` JSON data (Path B)."""
    vars_json: list[dict[str, Any]] = []
    for d in spec.decls:
        if d.kind in ("flag", "var"):
            vars_json.append({"name": d.xry_name, "kind": "bool", "label": d.domain_name})
        elif d.kind in ("counter", "int"):
            vars_json.append({"name": d.xry_name, "kind": "int", "values": list(d.values), "label": d.domain_name})
        else:
            vars_json.append(
                {
                    "name": d.xry_name,
                    "kind": "enum",
                    "values": list(d.xry_values),
                    "label": d.domain_name,
                    "value_labels": list(d.values),
                }
            )

    init_b = _b_and([_expr_to_b(e, spec) for e in spec.inits])
    assume_b = _b_and([_expr_to_b(e, spec) for e in spec.assumes])
    trans_b = _b_and([_expr_to_b(e, spec) for e in spec.raw_trans])

    trs_json: list[dict[str, Any]] = []
    for act in spec.actions:
        mod_set = set(act.modified)
        frames = [_unchanged_var_b(d) for d in spec.decls if d.xry_name not in mod_set]
        rel = _b_and([trans_b, _expr_to_b(act.guard, spec), _expr_to_b(act.effect, spec), *frames])
        trs_json.append({"name": act.xry_name, "label": act.label, "rel": rel})

    out: dict[str, Any] = {
        "mode": spec.mode,
        "horizon": spec.steps,
        "vars": vars_json,
        "init": init_b,
        "assume": assume_b,
        "transitions": trs_json,
    }
    if spec.mode in ("bmc", "induction"):
        out["bad"] = _b_or([_expr_to_b(e, spec) for e in spec.forbids])
    else:
        act_map = {a.xry_name: a for a in spec.actions}
        justices_b: list[Any] = []
        for f in spec.fairs:
            if isinstance(f, FairAction):
                justices_b.append(["action", f.action_name])
            else:
                justices_b.append(_expr_to_b(f.expr, spec))
        for wf in spec.weak_fairs:
            if isinstance(wf, FairAction):
                guard_b = _expr_to_b(act_map[wf.action_name].guard, spec)
                justices_b.append(_b_or([_b_not(guard_b), ["action", wf.action_name]]))
            else:
                justices_b.append(_b_or([_b_not(_expr_to_b(wf.enabled, spec)), _expr_to_b(wf.taken, spec)]))
        compassions_b: list[list[Any]] = []
        for sf in spec.strong_fairs:
            if isinstance(sf, FairAction):
                guard_b = _expr_to_b(act_map[sf.action_name].guard, spec)
                compassions_b.append([guard_b, ["action", sf.action_name]])
            else:
                compassions_b.append([_expr_to_b(sf.enabled, spec), _expr_to_b(sf.taken, spec)])

        out["bad"] = False
        out["eventuallies"] = [_expr_to_b(e, spec) for e in spec.eventuallies]
        out["always_eventuallies"] = [[_expr_to_b(tr, spec), _expr_to_b(gl, spec)] for tr, gl in spec.always_eventuallies]
        out["justices"] = justices_b
        out["compassions"] = compassions_b
    return out


_REAL_BUILD_SEMANTICS = build_semantics


# ------------------------------------------------------------------ Verification Pipeline
def _cross_check_explicit(
    pipe_res: runner.VerifyResult,
    sem: domain_tv.BSemantics,
    final_steps: int,
    max_states: int,
    timeout_s: float,
) -> tuple[domain_tv.ExploreResult | None, str | None]:
    """Run budgeted explicit-state cross-check (`explore`, `explore_induction`, `explore_ltl`).
    Returns `(exp_res, mismatch_msg)` where `exp_res is None` means over budget."""
    import sys

    old_limit = sys.getrecursionlimit()
    if old_limit < 2000:
        sys.setrecursionlimit(2000)
    try:
        deadline = time.monotonic() + timeout_s if timeout_s > 0 else time.monotonic()
        if sem.mode == "bmc":
            exp = domain_tv.explore(sem, max_states=max_states, deadline=deadline)
        elif sem.mode == "induction":
            exp = domain_tv.explore_induction(sem, max_states=max_states, deadline=deadline)
        else:
            exp = domain_tv.explore_ltl(sem, max_states=max_states, deadline=deadline)
    except domain_tv.ExploreBudget:
        return None, None
    finally:
        if old_limit < 2000:
            sys.setrecursionlimit(old_limit)

    st = pipe_res.status
    pipe_depth = (len(pipe_res.trace) - 1) if pipe_res.trace else None

    if sem.mode == "bmc":
        if st == "VERIFIED" and exp.status == "VERIFIED":
            return exp, None
        if st == "VACUOUS" and exp.status == "VACUOUS":
            return exp, None
        if st == "VIOLATION" and exp.status == "VIOLATION":
            if pipe_depth != exp.depth:
                return exp, (
                    f"shallowest violation depth differs (pipeline=step {pipe_depth}, explicit explore=step {exp.depth})"
                )
            return exp, None
        return exp, f"declarative pipeline={st}, explicit explore={exp.status}"

    if sem.mode == "induction":
        if st == "VERIFIED" and exp.status == "VERIFIED":
            return exp, None
        if st == "VACUOUS" and exp.status == "VACUOUS":
            return exp, None
        if st == "VIOLATION" and exp.status == "VIOLATION":
            if pipe_depth != exp.depth:
                return exp, (
                    f"shallowest violation depth differs (pipeline=step {pipe_depth}, explicit explore=step {exp.depth})"
                )
            return exp, None
        if st == "INCONCLUSIVE":
            if exp.status == "VACUOUS":
                return exp, "declarative pipeline=INCONCLUSIVE, explicit explore=VACUOUS"
            if exp.status == "VIOLATION" and exp.depth is not None and exp.depth <= final_steps:
                return exp, (
                    f"k-induction reported INCONCLUSIVE at steps={final_steps} but explicit explore found "
                    f"VIOLATION at depth {exp.depth}"
                )
            return exp, None
        return exp, f"declarative pipeline={st}, explicit explore={exp.status}"

    # ltl / ltl_complete
    if st == "VACUOUS":
        if pipe_res.phase == "sanity":
            if exp.status != "VACUOUS":
                return exp, f"declarative pipeline=VACUOUS (init), explicit explore={exp.status}"
            return exp, None
        # fair_run vacuity checks exact lasso of length `steps`, whereas unbounded fair SCCs may have another period.
        return exp, None
    if st == "VIOLATION":
        if exp.status == "VIOLATION":
            return exp, None
        return exp, f"declarative pipeline=VIOLATION, explicit explore={exp.status}"
    if st == "INCONCLUSIVE":
        if exp.status == "VACUOUS":
            return exp, "declarative pipeline=INCONCLUSIVE, explicit explore=VACUOUS"
        return exp, None
    if st == "VERIFIED":
        if sem.mode == "ltl_complete" and exp.status != "VERIFIED":
            return exp, f"declarative pipeline=VERIFIED (complete LTL), explicit explore={exp.status}"
        if exp.status == "VACUOUS":
            return exp, "declarative pipeline=VERIFIED (bounded LTL), explicit explore=VACUOUS"
        return exp, None
    return exp, f"unexpected status {st}"


def _verify_one_declarative(
    schema: DeclarativeSchema,
    spec_text: str,
    *,
    base_dir: Path | None,
    source_name: str | None,
    emit_xry_path: Path | None,
    auto_steps: int | None,
    require_reference: bool,
    reference_timeout: float,
    max_states: int,
    disabled_macros: frozenset[str] = frozenset(),
    expr_macro_overrides: dict[str, bool] | None = None,
    disabled_effect_macros: frozenset[str] = frozenset(),
    meta_out: dict[str, Any] | None = None,
) -> runner.VerifyResult:
    import sys
    import domain_engine
    from declarative_xry import emit_xry

    if math.isnan(reference_timeout) or reference_timeout < 0.0:
        raise XiryuError("--reference-timeout must be a non-negative number (not NaN)")

    if (
        meta_out is None
        and runner._forge_hooks_unpatched()
        and parse_declarative_spec is _REAL_PARSE_DECL_SPEC
        and build_semantics is _REAL_BUILD_SEMANTICS
        and domain_tv._solve_obligation_ex is domain_tv._REAL_SOLVE_OBLIGATION_EX
        and domain_tv.validate_translation is _REAL_VALIDATE_TRANSLATION
    ):
        import rust_bridge

        forge_bin = rust_bridge.active_forge_bin()
        if forge_bin is not None:
            cadical_path = runner.find_cadical()
            kernel_path = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
            data = rust_bridge.decl_check_rust(
                schema.path,
                spec_text,
                cadical_path,
                kernel_path,
                base_dir=base_dir,
                source_name=source_name,
                auto_steps=auto_steps,
                require_reference=require_reference,
                reference_timeout_s=reference_timeout,
                max_states=max_states,
                disabled_macros=disabled_macros,
                expr_macro_overrides=expr_macro_overrides,
                disabled_effect_macros=disabled_effect_macros,
                include_xry=emit_xry_path is not None,
                forge_bin_path=forge_bin,
            )
            for progress_line in data.get("auto_steps_log", ()):
                print(progress_line, file=sys.stderr)
            if data["status"] == "REJECTED":
                return runner.VerifyResult(
                    status="REJECTED",
                    mode=data["mode"],
                    phase=data["phase"],
                    detail=data["detail"],
                    steps=data.get("steps"),
                )
            if emit_xry_path is not None and data["status"] in ("VERIFIED", "VIOLATION"):
                try:
                    emit_xry_path.parent.mkdir(parents=True, exist_ok=True)
                    emit_xry_path.write_text(data["xry"], encoding="utf-8")
                except OSError as e:
                    raise XiryuError(f"cannot write --emit-xry {emit_xry_path}: {e.strerror or e}") from e
            return domain_engine.DomainVerifyResult(
                status=data["status"],
                mode=data["mode"],
                phase=data["phase"],
                trace=None,
                loop_start=None,
                detail=data["detail"],
                translator_trace=data["translator_trace"],
                translator_loop_start=data["translator_loop_start"],
                reference_witness=data["reference_witness"],
                witness_title=data["witness_title"],
                assurance=data["assurance"],
                tv_status=data["tv_status"],
                steps=data.get("steps"),
            )

    decl_spec = parse_declarative_spec(
        schema,
        spec_text,
        base_dir=base_dir,
        source_name=source_name,
        disabled_macros=disabled_macros,
        expr_macro_overrides=expr_macro_overrides,
        disabled_effect_macros=disabled_effect_macros,
    )
    if meta_out is not None:
        meta_out["used_macros"] = decl_spec.used_macros
        meta_out["used_expr_macros"] = decl_spec.used_expr_macros
        meta_out["used_effect_macros"] = decl_spec.used_effect_macros
    if auto_steps is not None:
        if auto_steps < 0:
            raise XiryuError("--auto-steps must be a non-negative integer")
        if decl_spec.mode not in ("ltl_complete", "induction"):
            raise XiryuError("--auto-steps is only supported for `mode induction` and `mode ltl_complete`")
        start_st = max(decl_spec.steps, 1 if decl_spec.mode == "ltl_complete" else 0)
        if auto_steps < start_st:
            raise XiryuError(f"--auto-steps ({auto_steps}) must be >= starting steps ({start_st})")

    xry_text = emit_xry(decl_spec)
    parsed_xry = bc.parse_spec(xry_text)
    sem_obj = build_semantics(decl_spec)
    sem_base = domain_tv.parse_semantics(sem_obj)

    tv = domain_tv.validate_translation(sem_base, parsed_xry)
    if tv.status == domain_tv.TV_FAIL:
        raise domain_engine.DomainMismatchError(
            f"DOMAIN MISMATCH: 1-step translation validation failed on {source_name or '<spec>'} "
            f"(declarative domain '{schema.name}'): {tv.reason}"
        )
    if tv.status != domain_tv.TV_PASS:
        raise XiryuError(f"translation validation did not complete on {source_name or '<spec>'}: {tv.reason}")

    if auto_steps is None:
        pipe_res = runner.verify_spec(parsed_xry)
        final_steps = decl_spec.steps
    else:
        start_st = max(decl_spec.steps, 1 if decl_spec.mode == "ltl_complete" else 0)
        pipe_res = None
        final_steps = start_st
        for cur in range(start_st, auto_steps + 1):
            final_steps = cur
            pipe_res = runner.verify_spec(replace(parsed_xry, steps=cur))
            if pipe_res.status == "VERIFIED" and decl_spec.mode == "induction":
                pipe_res = replace(pipe_res, detail=f"{pipe_res.detail} at steps={cur} (--auto-steps)")
            if (
                pipe_res.status == "INCONCLUSIVE"
                or (pipe_res.status == "VACUOUS" and pipe_res.phase == "fair_run")
            ) and cur < auto_steps:
                print(
                    f"[xiryu] steps={cur}: {pipe_res.status} ({pipe_res.phase}), trying steps={cur + 1}...",
                    file=sys.stderr,
                )
                continue
            break
        assert pipe_res is not None
        if final_steps != decl_spec.steps:
            # Keep `emit_xry_path` output consistent if user passed `--emit-xry`.
            decl_spec = replace(decl_spec, steps=final_steps)
            xry_text = emit_xry(decl_spec)

    if pipe_res.status == "REJECTED":
        return pipe_res

    sem_final = replace(sem_base, horizon=final_steps)
    if meta_out is not None:
        meta_out["decl_spec"] = decl_spec
        meta_out["sem_final"] = sem_final

    # Confirm any VIOLATION trace against Side B semantics; render INCONCLUSIVE witnesses in domain terms.
    witness: list[dict] | None = None
    witness_title: str | None = None
    if pipe_res.status == "VIOLATION":
        if pipe_res.trace is None:
            raise XiryuError(f"internal error: VIOLATION without trace on {source_name or '<spec>'}")
        try:
            if decl_spec.mode in ("ltl", "ltl_complete"):
                witness = domain_tv.replay_lasso(sem_final, pipe_res.trace, pipe_res.loop_start)
                witness_title = "Counterexample lasso (confirmed in domain terms):"
            else:
                witness = domain_tv.replay_trace(sem_final, pipe_res.trace)
                witness_title = "Counterexample (confirmed in domain terms):"
        except ValueError as e:
            raise XiryuError(f"failed to replay counterexample against domain semantics: {e}") from e
    elif pipe_res.status == "INCONCLUSIVE" and pipe_res.trace:
        witness = domain_tv.format_domain_trace(sem_final, pipe_res.trace, pipe_res.loop_start)
        witness_title = runner.COMPLETENESS_TITLE if pipe_res.phase == "ltl_completeness" else runner.CTI_TITLE

    exp, mismatch = _cross_check_explicit(pipe_res, sem_final, final_steps, max_states, reference_timeout)
    if mismatch is not None:
        raise domain_engine.DomainMismatchError(
            f"DOMAIN MISMATCH on {source_name or '<spec>'} (declarative domain '{schema.name}'): {mismatch}"
        )

    is_verdict = pipe_res.status in ("VERIFIED", "VIOLATION")
    if exp is None:
        if require_reference:
            return domain_engine.DomainVerifyResult(
                status="INCONCLUSIVE",
                mode=decl_spec.mode,
                phase="explicit_budget",
                translator_trace=pipe_res.trace,
                translator_loop_start=pipe_res.loop_start,
                assurance="none",
                tv_status=tv.status,
                steps=final_steps,
                detail=(
                    f"explicit search exceeded budget (max_states={max_states}, timeout={reference_timeout:g}s) "
                    f"under --require-reference; pipeline said {pipe_res.status}; 1-step TV passed ({tv.summary()})"
                ),
            )
        if is_verdict:
            assurance = "declarative_tv"
            exp_note = f"explicit search skipped (over budget; {tv.summary()})"
        else:
            assurance = "none"
            exp_note = f"explicit search skipped (over budget; 1-step TV passed; {tv.summary()})"
    elif decl_spec.mode == "ltl" and exp.status == "VIOLATION" and pipe_res.status == "VERIFIED":
        return domain_engine.DomainVerifyResult(
            status="INCONCLUSIVE",
            mode=decl_spec.mode,
            phase="bounded_ltl_beyond_bound",
            trace=None,
            loop_start=None,
            translator_trace=pipe_res.trace,
            translator_loop_start=pipe_res.loop_start,
            assurance="none",
            tv_status=tv.status,
            steps=final_steps,
            detail=(
                f"NO LASSO WITHIN {final_steps} STEPS (bounded LTL), but explicit search found an infinite fair "
                f"counterexample beyond this bound ({exp.states} states); increase `{schema.keywords['steps']}` "
                f"or use `mode ltl_complete`; 1-step TV passed ({tv.summary()})"
            ),
        )
    elif pipe_res.status == "VACUOUS" and pipe_res.phase == "fair_run" and exp.status != "VACUOUS":
        assurance = "none"
        exp_note = (
            f"no fair lasso of exact length {final_steps} (explicit search ran over {exp.states} states "
            f"and found fair cycles at another period; 1-step TV passed; {tv.summary()})"
        )
    elif not is_verdict:
        assurance = "none"
        if pipe_res.status == "VACUOUS":
            exp_note = f"cross-checked by explicit search ({exp.states} states); 1-step TV passed ({tv.summary()})"
        else:
            exp_note = (
                f"explicit search ran ({exp.states} states, reported {exp.status}); "
                f"1-step TV passed ({tv.summary()})"
            )
    else:
        assurance = "declarative_tv_explore"
        exp_note = f"cross-checked by explicit search ({exp.states} states); 1-step TV passed ({tv.summary()})"

    if emit_xry_path is not None and is_verdict:
        try:
            emit_xry_path.parent.mkdir(parents=True, exist_ok=True)
            emit_xry_path.write_text(xry_text, encoding="utf-8")
        except OSError as e:
            raise XiryuError(f"cannot write --emit-xry {emit_xry_path}: {e.strerror or e}") from e

    detail = f"{pipe_res.detail}; {exp_note}" if pipe_res.detail else exp_note
    return domain_engine.DomainVerifyResult(
        status=pipe_res.status,
        mode=decl_spec.mode,
        phase=pipe_res.phase,
        trace=None,
        loop_start=None,
        detail=detail,
        translator_trace=pipe_res.trace,
        translator_loop_start=pipe_res.loop_start,
        reference_witness=witness,
        witness_title=witness_title,
        assurance=assurance,
        tv_status=tv.status,
        steps=final_steps,
    )


def verify_declarative_specs(
    schema_path: Path,
    spec_paths: list[Path],
    *,
    emit_xry: Path | None = None,
    auto_steps: int | None = None,
    verbose: bool = False,
    require_reference: bool = False,
    reference_timeout: float = 60.0,
    max_states: int = DEFAULT_EXPLICIT_MAX_STATES,
) -> list[tuple[Path, runner.VerifyResult | None, BaseException | None]]:
    """Verify one or more spec files against a declarative DSFL schema."""
    import domain_engine

    schema = load_declarative_schema(schema_path)
    out: list[tuple[Path, runner.VerifyResult | None, BaseException | None]] = []
    for sp in spec_paths:
        try:
            text = _read_input(sp)
            base_dir, source_name = runner.include_base(sp)
            if source_name is None:
                source_name = str(sp)
            res = _verify_one_declarative(
                schema,
                text,
                base_dir=base_dir,
                source_name=source_name,
                emit_xry_path=emit_xry,
                auto_steps=auto_steps,
                require_reference=require_reference,
                reference_timeout=reference_timeout,
                max_states=max_states,
            )
            out.append((sp, res, None))
        except (bc.XrySpecError, domain_engine.DomainMismatchError, XiryuError) as e:
            out.append((sp, None, e))
        except Exception as e:
            out.append((sp, None, XiryuError(f"{type(e).__name__}: {e}")))
    return out


@dataclass(frozen=True)
class ReachabilityExploreResult:
    """Result of explicit BFS reachability exploration over Path B `BSemantics`."""

    explored_states: int
    truncated: bool
    reached_wf_states: frozenset[str]
    fired_actions: frozenset[str]


def explore_reachability(
    sem: domain_tv.BSemantics,
    *,
    max_states: int = DEFAULT_EXPLICIT_MAX_STATES,
    timeout_s: float = 30.0,
    max_depth: int | None = None,
    respect_bmc_horizon: bool = True,
) -> ReachabilityExploreResult:
    """Explore reachable states and fired transitions over Path B `BSemantics` via explicit BFS."""
    import sys

    names = [v.name for v in sem.vars]
    has_wf = "wf_state" in names
    key = lambda st: tuple(st[n] for n in names)  # noqa: E731
    deadline = time.monotonic() + timeout_s if timeout_s > 0 else time.monotonic()
    bound = max_depth if max_depth is not None else (sem.horizon if respect_bmc_horizon and sem.mode == "bmc" else None)

    seen: set[tuple] = set()
    reached_wf: set[str] = set()
    frontier: list[dict] = []
    fired_actions: set[str] = set()
    truncated = False

    old_limit = sys.getrecursionlimit()
    if old_limit < 2000:
        sys.setrecursionlimit(2000)
    try:
        init_expr = domain_tv._fold(("and", (sem.init, sem.assume)))
        init_states = domain_tv._models(sem, init_expr, "cur", max_states, deadline=deadline)
        for st in init_states:
            k = key(st)
            if k in seen:
                continue
            if len(seen) >= max_states:
                raise domain_tv.ExploreBudget(f"more than {max_states} states")
            seen.add(k)
            if has_wf:
                reached_wf.add(st["wf_state"])
            frontier.append(st)

        depth = 0
        while frontier and (bound is None or depth < bound):
            depth += 1
            domain_tv._check_deadline(deadline)
            nxt: list[dict] = []
            for st in frontier:
                domain_tv._check_deadline(deadline)
                for t in sem.transitions:
                    res = domain_tv._subst(t.rel, "cur", st)
                    for st2 in domain_tv._models(sem, res, "next", max_states, deadline=deadline):
                        if not domain_tv.eval_b(sem.assume, st2, None):
                            continue
                        # Record firing even when `st2` was already visited (cycles / self-loops).
                        fired_actions.add(t.name)
                        k2 = key(st2)
                        if k2 in seen:
                            continue
                        if len(seen) >= max_states:
                            raise domain_tv.ExploreBudget(f"more than {max_states} states")
                        seen.add(k2)
                        if has_wf:
                            reached_wf.add(st2["wf_state"])
                        nxt.append(st2)
            frontier = nxt
    except domain_tv.ExploreBudget:
        truncated = True
    finally:
        if old_limit < 2000:
            sys.setrecursionlimit(old_limit)

    return ReachabilityExploreResult(
        explored_states=len(seen),
        truncated=truncated,
        reached_wf_states=frozenset(reached_wf),
        fired_actions=frozenset(fired_actions),
    )
