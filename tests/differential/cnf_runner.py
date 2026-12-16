"""Test-only driver for injected Python CNF faults and lazy CNF construction probes."""
import runner
from runner import VerifyResult, _solve_and_certify


def verify_spec(spec) -> VerifyResult:
    compiler = runner.compiler
    mode, steps = spec.mode, spec.steps

    # Vacuity check first: init + rules at step 0 must be satisfiable. SAT is the good
    # outcome here; UNSAT means every verdict below would be vacuously VERIFIED. That
    # UNSAT claim is certified by the kernel like every other one.
    sanity_status, _, _, sanity_detail = _solve_and_certify(compiler.sanity_cnf(spec))
    if sanity_status == "REJECTED":
        return VerifyResult(status="REJECTED", mode=mode, phase="sanity", detail=sanity_detail)
    if sanity_status == "UNSAT":
        return VerifyResult(
            status="VACUOUS",
            mode=mode,
            phase="sanity",
            detail=(
                "init + rule constraints are contradictory (no initial state exists; "
                f"kernel-certified: {sanity_detail}), so VERIFIED would be meaningless"
            ),
        )

    # ltl / ltl_complete: a fair infinite run must exist within the bound, otherwise "no
    # fair lasso violates the property" is vacuous (contradictory or unreachable fairness,
    # or every run deadlocks). SAT is the good outcome; UNSAT is kernel-certified.
    if mode in ("ltl", "ltl_complete"):
        fair_status, _, _, fair_detail = _solve_and_certify(compiler.fair_run_cnf(spec))
        if fair_status == "REJECTED":
            return VerifyResult(status="REJECTED", mode=mode, phase="fair_run", detail=fair_detail)
        if fair_status == "UNSAT":
            return VerifyResult(
                status="VACUOUS",
                mode=mode,
                phase="fair_run",
                detail=(
                    f"no fair infinite run (lasso) with {steps} transitions exists from init "
                    f"(kernel-certified: {fair_detail}), so nothing was checked against the property "
                    "and VERIFIED would be meaningless. Causes: fairness that cannot hold on any "
                    "loop, every run deadlocks, or `steps` too small for a fair loop. Check "
                    "fair/weak_fair/strong_fair, rule and deadlocks, or increase `steps`."
                ),
            )

    # Build, solve and discard one phase at a time; stop at the first terminal result
    # (iter_phases is lazy, so deeper phases are never constructed after it).
    for phase_name, compiled in compiler.iter_phases(spec):
        status, trace, loop_start, detail = _solve_and_certify(compiled)
        del compiled
        if status == "UNSAT":
            continue
        if status == "REJECTED":
            return VerifyResult(status="REJECTED", mode=mode, phase=phase_name, detail=detail)
        if phase_name == "inductive_step":
            # All base cases 0..steps were UNSAT (kernel-certified), so no forbidden state
            # is reachable within `steps`; the model is only a counterexample to induction.
            return VerifyResult(
                status="INCONCLUSIVE",
                mode=mode,
                phase=phase_name,
                trace=trace,
                detail=(
                    f"k-induction step failed (k={steps + 1}): no violation within {steps} steps "
                    "from init (kernel-certified), but no unbounded proof either. The trace above "
                    "is a counterexample to induction (CTI) and may start from an unreachable "
                    "state. Add a helper `forbid` that excludes its Step 0, or increase `steps`."
                ),
            )
        if phase_name == "ltl_completeness":
            return VerifyResult(
                status="INCONCLUSIVE",
                mode=mode,
                phase=phase_name,
                trace=trace,
                detail=(
                    f"no fair lasso within {steps} steps (kernel-certified), but a simple product "
                    f"path of length {steps} exists; increase `steps` (or pass `--auto-steps`) "
                    "for an unbounded LTL proof."
                ),
            )
        return VerifyResult(
            status="VIOLATION", mode=mode, phase=phase_name, trace=trace, loop_start=loop_start
        )
    if mode == "induction":
        msg = "INFINITE-STEP VERIFIED (k-Induction)"
    elif mode == "ltl_complete":
        msg = f"INFINITE-STEP VERIFIED (complete LTL, steps={steps})"
    elif mode == "ltl":
        msg = f"NO LASSO WITHIN {steps} STEPS (bounded LTL)"
    else:
        msg = f"VERIFIED UP TO {steps} STEPS (BMC)"
    return VerifyResult(status="VERIFIED", mode=mode, detail=msg)
