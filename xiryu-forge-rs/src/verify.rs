//! Spec verification (`verify-spec`) with exact shortest-depth and LTL parity,
//! executing independent phases in parallel while preserving exact deterministic output.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;

use crate::cnf::{
    build_ltl_completeness_cnf, build_ltl_lasso_cnf, build_safety, run_scoped_workers, sanity_cnf,
    CompiledCnf, CompProp, Mode, Spec, Val,
};
use crate::json::Json;
use crate::solver::{solve_and_certify, verify_kernel_protocol, SolveError, SolveOutcome, SolverConfig};

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct SolverEvidenceStats {
    pub drat_checked_obligations: usize,
    pub sat_witnesses_checked: usize,
    pub rejected_obligations: usize,
}

pub struct VerifyOutput {
    pub status: &'static str,
    pub mode: &'static str,
    pub phase: String,
    pub trace: Option<Vec<Vec<Val>>>,
    pub loop_start: Option<usize>,
    pub detail: String,
    pub solver_stats: SolverEvidenceStats,
}

impl VerifyOutput {
    pub fn to_json(&self, spec: &Spec) -> Json {
        let trace_j = match &self.trace {
            Some(steps) => {
                let rows: Vec<Json> = steps
                    .iter()
                    .map(|row| {
                        let pairs: Vec<(String, Json)> = spec
                            .decls
                            .iter()
                            .zip(row.iter())
                            .map(|(d, v)| (d.name.clone(), v.to_json()))
                            .collect();
                        Json::Object(pairs)
                    })
                    .collect();
                Json::Array(rows)
            }
            None => Json::Null,
        };
        let loop_j = match self.loop_start {
            Some(l) => Json::Int(l as i64),
            None => Json::Null,
        };
        Json::Object(vec![
            ("status".to_string(), Json::Str(self.status.to_string())),
            ("mode".to_string(), Json::Str(self.mode.to_string())),
            ("phase".to_string(), Json::Str(self.phase.clone())),
            ("trace".to_string(), trace_j),
            ("loop_start".to_string(), loop_j),
            ("detail".to_string(), Json::Str(self.detail.clone())),
        ])
    }
}

fn eval_single_phase(
    cfg: &SolverConfig,
    spec: &Spec,
    phase_name: &'static str,
    compiled: CompiledCnf,
) -> Result<Option<VerifyOutput>, SolveError> {
    let mode_s = spec.mode.as_str();
    match solve_and_certify(cfg, &compiled)? {
        SolveOutcome::Unsat(_) => Ok(None),
        SolveOutcome::Rejected(detail) => Ok(Some(VerifyOutput {
            status: "REJECTED",
            mode: mode_s,
            phase: phase_name.to_string(),
            trace: None,
            loop_start: None,
            detail,
            solver_stats: SolverEvidenceStats::default(),
        })),
        SolveOutcome::Sat(vals) => {
            let (trace, loop_start) = compiled
                .decode_trace(&spec.decls, &vals)
                .map_err(SolveError::Solver)?;
            if phase_name == "inductive_step" {
                Ok(Some(VerifyOutput {
                    status: "INCONCLUSIVE",
                    mode: mode_s,
                    phase: phase_name.to_string(),
                    trace: Some(trace),
                    loop_start: None,
                    detail: format!(
                        "k-induction step failed (k={}): no violation within {} steps \
                         from init (kernel-certified), but no unbounded proof either. The trace above \
                         is a counterexample to induction (CTI) and may start from an unreachable \
                         state. Add a helper `forbid` that excludes its Step 0, or increase `steps`.",
                        spec.steps + 1,
                        spec.steps
                    ),
                    solver_stats: SolverEvidenceStats::default(),
                }))
            } else if phase_name == "ltl_completeness" {
                Ok(Some(VerifyOutput {
                    status: "INCONCLUSIVE",
                    mode: mode_s,
                    phase: phase_name.to_string(),
                    trace: Some(trace),
                    loop_start: None,
                    detail: format!(
                        "no fair lasso within {} steps (kernel-certified), but a simple product \
                         path of length {} exists; increase `steps` (or pass `--auto-steps`) \
                         for an unbounded LTL proof.",
                        spec.steps, spec.steps
                    ),
                    solver_stats: SolverEvidenceStats::default(),
                }))
            } else {
                Ok(Some(VerifyOutput {
                    status: "VIOLATION",
                    mode: mode_s,
                    phase: phase_name.to_string(),
                    trace: Some(trace),
                    loop_start,
                    detail: String::new(),
                    solver_stats: SolverEvidenceStats::default(),
                }))
            }
        }
    }
}

/// Returns `(unsat_prefix_count, first_terminal)` in deterministic slot order.
fn run_phases_parallel<F>(
    cfg: &SolverConfig,
    total: usize,
    build_and_eval: F,
) -> Result<(usize, Option<VerifyOutput>), SolveError>
where
    F: Fn(usize) -> Result<Option<VerifyOutput>, SolveError> + Sync,
{
    if cfg.is_cancelled() {
        return Err(SolveError::Tool("verification cancelled".to_string()));
    }
    if total == 0 {
        return Ok((0, None));
    }
    if cfg.threads <= 1 || total == 1 {
        let mut unsat_prefix = 0usize;
        for idx in 0..total {
            if cfg.is_cancelled() {
                return Err(SolveError::Tool("verification cancelled".to_string()));
            }
            if let Some(term) = build_and_eval(idx)? {
                return Ok((unsat_prefix, Some(term)));
            }
            unsat_prefix += 1;
        }
        return Ok((unsat_prefix, None));
    }

    let workers = cfg.threads.min(total);
    let next_idx = AtomicUsize::new(0);
    let earliest_term = AtomicUsize::new(usize::MAX);
    let slots: Vec<Mutex<Option<Result<Option<VerifyOutput>, SolveError>>>> =
        (0..total).map(|_| Mutex::new(None)).collect();

    run_scoped_workers(workers, || loop {
        let idx = next_idx.fetch_add(1, Ordering::Relaxed);
        if idx >= total {
            break;
        }
        if idx >= earliest_term.load(Ordering::Acquire) || cfg.is_cancelled() {
            break;
        }
        let res = build_and_eval(idx);
        let is_non_unsat = matches!(&res, Ok(Some(_)) | Err(_));
        if is_non_unsat {
            earliest_term.fetch_min(idx, Ordering::AcqRel);
        }
        if let Ok(mut guard) = slots[idx].lock() {
            *guard = Some(res);
        }
    });

    let mut unsat_prefix = 0usize;
    for slot in slots {
        let Some(res) = slot.into_inner().ok().flatten() else {
            continue;
        };
        match res {
            Ok(None) => unsat_prefix += 1,
            Ok(Some(term)) => return Ok((unsat_prefix, Some(term))),
            Err(e) => return Err(e),
        }
    }
    if cfg.is_cancelled() {
        return Err(SolveError::Tool("verification cancelled".to_string()));
    }
    Ok((unsat_prefix, None))
}

fn finish_terminal_stats(
    mut term: VerifyOutput,
    drat_checked_obligations: usize,
    sat_before: usize,
) -> VerifyOutput {
    let rejected = usize::from(term.status == "REJECTED");
    let sat = sat_before + usize::from(term.status != "REJECTED");
    term.solver_stats = SolverEvidenceStats {
        drat_checked_obligations,
        sat_witnesses_checked: sat,
        rejected_obligations: rejected,
    };
    term
}

pub fn verify_spec(cfg: &SolverConfig, spec: &Spec) -> Result<VerifyOutput, SolveError> {
    if !cfg.skip_protocol_check {
        verify_kernel_protocol(&cfg.kernel)?;
    }

    let mode_s = spec.mode.as_str();
    let sanity = sanity_cnf(spec).map_err(SolveError::Tool)?;
    match solve_and_certify(cfg, &sanity)? {
        SolveOutcome::Sat(_) => {}
        SolveOutcome::Rejected(detail) => {
            return Ok(VerifyOutput {
                status: "REJECTED",
                mode: mode_s,
                phase: "sanity".to_string(),
                trace: None,
                loop_start: None,
                detail,
                solver_stats: SolverEvidenceStats {
                    drat_checked_obligations: 0,
                    sat_witnesses_checked: 0,
                    rejected_obligations: 1,
                },
            });
        }
        SolveOutcome::Unsat(sanity_detail) => {
            return Ok(VerifyOutput {
                status: "VACUOUS",
                mode: mode_s,
                phase: "sanity".to_string(),
                trace: None,
                loop_start: None,
                detail: format!(
                    "init + rule constraints are contradictory (no initial state exists; \
                     kernel-certified: {sanity_detail}), so VERIFIED would be meaningless"
                ),
                solver_stats: SolverEvidenceStats {
                    drat_checked_obligations: 1,
                    sat_witnesses_checked: 0,
                    rejected_obligations: 0,
                },
            });
        }
    }

    let mut drat_checked = 0usize;
    let mut sat_checked = 1usize; // `sanity` SAT witness was checked against every clause

    if matches!(spec.mode, Mode::Ltl | Mode::LtlComplete) {
        let fair = build_ltl_lasso_cnf(spec, false).map_err(SolveError::Tool)?;
        match solve_and_certify(cfg, &fair)? {
            SolveOutcome::Sat(_) => {
                sat_checked += 1;
            }
            SolveOutcome::Rejected(detail) => {
                return Ok(VerifyOutput {
                    status: "REJECTED",
                    mode: mode_s,
                    phase: "fair_run".to_string(),
                    trace: None,
                    loop_start: None,
                    detail,
                    solver_stats: SolverEvidenceStats {
                        drat_checked_obligations: drat_checked,
                        sat_witnesses_checked: sat_checked,
                        rejected_obligations: 1,
                    },
                });
            }
            SolveOutcome::Unsat(fair_detail) => {
                return Ok(VerifyOutput {
                    status: "VACUOUS",
                    mode: mode_s,
                    phase: "fair_run".to_string(),
                    trace: None,
                    loop_start: None,
                    detail: format!(
                        "no fair infinite run (lasso) with {} transitions exists from init \
                         (kernel-certified: {fair_detail}), so nothing was checked against the property \
                         and VERIFIED would be meaningless. Causes: fairness that cannot hold on any \
                         loop, every run deadlocks, or `steps` too small for a fair loop. Check \
                         fair/weak_fair/strong_fair, rule and deadlocks, or increase `steps`.",
                        spec.steps
                    ),
                    solver_stats: SolverEvidenceStats {
                        drat_checked_obligations: drat_checked + 1,
                        sat_witnesses_checked: sat_checked,
                        rejected_obligations: 0,
                    },
                });
            }
        }

        let lasso = build_ltl_lasso_cnf(spec, true).map_err(SolveError::Tool)?;
        if let Some(term) = eval_single_phase(cfg, spec, "ltl_lasso", lasso)? {
            return Ok(finish_terminal_stats(term, drat_checked, sat_checked));
        }
        drat_checked += 1;
        if spec.mode == Mode::LtlComplete {
            let ev_count = spec.eventuallies.len();
            let total_comp = ev_count + spec.always_eventuallies.len();
            let (unsat_prefix, term) = run_phases_parallel(cfg, total_comp, |idx| {
                let cnf = if idx < ev_count {
                    build_ltl_completeness_cnf(spec, CompProp::Eventually(&spec.eventuallies[idx]))
                } else {
                    let (ref tr, ref gl) = spec.always_eventuallies[idx - ev_count];
                    build_ltl_completeness_cnf(spec, CompProp::AlwaysEventually(tr, gl))
                }
                .map_err(SolveError::Tool)?;
                eval_single_phase(cfg, spec, "ltl_completeness", cnf)
            })?;
            drat_checked += unsat_prefix;
            if let Some(term) = term {
                return Ok(finish_terminal_stats(term, drat_checked, sat_checked));
            }
        }
    } else {
        let base_count = spec.steps + 1;
        let has_ind = spec.mode == Mode::Induction;
        let total = base_count + usize::from(has_ind);
        let base_name = if spec.mode == Mode::Bmc { "bmc" } else { "base_case" };

        let (unsat_prefix, term) = run_phases_parallel(cfg, total, |idx| {
            if idx < base_count {
                let cnf = build_safety(spec, idx, true, false).map_err(SolveError::Tool)?;
                eval_single_phase(cfg, spec, base_name, cnf)
            } else {
                let cnf = build_safety(spec, spec.steps + 1, false, true).map_err(SolveError::Tool)?;
                eval_single_phase(cfg, spec, "inductive_step", cnf)
            }
        })?;
        drat_checked += unsat_prefix;
        if let Some(term) = term {
            return Ok(finish_terminal_stats(term, drat_checked, sat_checked));
        }
    }

    let detail = match spec.mode {
        Mode::Induction => "INFINITE-STEP VERIFIED (k-Induction)".to_string(),
        Mode::LtlComplete => format!("INFINITE-STEP VERIFIED (complete LTL, steps={})", spec.steps),
        Mode::Ltl => format!("NO LASSO WITHIN {} STEPS (bounded LTL)", spec.steps),
        Mode::Bmc => format!("VERIFIED UP TO {} STEPS (BMC)", spec.steps),
    };
    Ok(VerifyOutput {
        status: "VERIFIED",
        mode: mode_s,
        phase: String::new(),
        trace: None,
        loop_start: None,
        detail,
        solver_stats: SolverEvidenceStats {
            drat_checked_obligations: drat_checked,
            sat_witnesses_checked: sat_checked,
            rejected_obligations: 0,
        },
    })
}

#[test]
fn serial_verification_stops_building_at_the_first_terminal_phase() {
    let cfg = SolverConfig {
        cadical: Default::default(),
        kernel: Default::default(),
        threads: 1,
        skip_protocol_check: false,
        cancel: None,
        parent_cancel: None,
    };
    let built = Mutex::new(Vec::new());
    let result = run_phases_parallel(&cfg, 32, |depth| {
        built.lock().unwrap().push(depth);
        Ok((depth == 2).then(|| VerifyOutput {
            status: "VIOLATION",
            mode: "induction",
            phase: "base_case".into(),
            trace: None,
            loop_start: None,
            detail: String::new(),
            solver_stats: SolverEvidenceStats::default(),
        }))
    });
    assert!(matches!(result, Ok((2, Some(_)))));
    assert_eq!(built.into_inner().unwrap(), [0, 1, 2]);
}
