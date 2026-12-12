//! Refinement obligation solver (`refine`), accelerating `xiryu-forge/refine.py`.
//!
//! Architectural invariant: Every UNSAT obligation is certified by `xiryu-kernel` DRAT
//! proofs (`solver::solve_and_certify`), and every SAT witness is independently
//! replayed by the caller (Python `refine._replay` or native `cli::refine_cmd`).

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;

use crate::cnf::{
    checked_vid, make_and, make_or, sanity_cnf, to_nnf, validate_ast, BoolAst, CnfEmitter,
    CompiledCnf, Decl, DeclKind, EmitterEnv, Spec, Val,
};
use crate::json::Json;
use crate::solver::{solve_and_certify, verify_kernel_protocol, SolveError, SolveOutcome, SolverConfig};

pub struct RefineRequest {
    pub design: Spec,
    pub req: Spec,
    pub mapping_predicates: Vec<BoolAst>,
    pub stop_on_first: bool,
    pub allow_ltl_req: bool,
    pub rank_non_neg: Option<BoolAst>,
    pub rank_decreases: Option<BoolAst>,
}

impl RefineRequest {
    pub fn from_json(j: &Json) -> Result<Self, String> {
        let design_j = j
            .get("design")
            .ok_or_else(|| "missing 'design' in refine request".to_string())?;
        let req_j = j
            .get("req")
            .ok_or_else(|| "missing 'req' in refine request".to_string())?;
        let design = Spec::from_json(design_j)?;
        let req = Spec::from_json(req_j)?;

        let preds_j = j
            .get("mapping_predicates")
            .and_then(Json::as_array)
            .ok_or_else(|| "missing or invalid 'mapping_predicates' in refine request".to_string())?;
        if preds_j.len() != req.num_atoms {
            return Err(format!(
                "mapping_predicates length {} does not match req.num_atoms {}",
                preds_j.len(),
                req.num_atoms
            ));
        }
        let mut mapping_predicates = Vec::with_capacity(preds_j.len());
        for p in preds_j {
            let ast = BoolAst::from_json(p)?;
            validate_ast(&ast, design.num_atoms, design.actions.len())?;
            mapping_predicates.push(ast);
        }

        let stop_on_first = match j.get("stop_on_first") {
            None | Some(Json::Null) => false,
            Some(Json::Bool(b)) => *b,
            Some(_) => return Err("invalid 'stop_on_first' in refine request".to_string()),
        };

        let allow_ltl_req = match j.get("allow_ltl_req") {
            None | Some(Json::Null) => false,
            Some(Json::Bool(b)) => *b,
            Some(_) => return Err("invalid 'allow_ltl_req' in refine request".to_string()),
        };

        let rank_non_neg = match j.get("rank_non_neg") {
            None | Some(Json::Null) => None,
            Some(v) => {
                let ast = BoolAst::from_json(v)?;
                validate_ast(&ast, design.num_atoms, design.actions.len())?;
                Some(ast)
            }
        };
        let rank_decreases = match j.get("rank_decreases") {
            None | Some(Json::Null) => None,
            Some(v) => {
                let ast = BoolAst::from_json(v)?;
                validate_ast(&ast, design.num_atoms, design.actions.len())?;
                Some(ast)
            }
        };
        if rank_non_neg.is_some() != rank_decreases.is_some() {
            return Err(
                "rank_non_neg and rank_decreases must both be provided or both omitted".to_string(),
            );
        }

        Ok(Self {
            design,
            req,
            mapping_predicates,
            stop_on_first,
            allow_ltl_req,
            rank_non_neg,
            rank_decreases,
        })
    }
}

#[derive(Clone, Copy)]
enum JobKind {
    DRuleInit,
    InitialState,
    DRuleStep(Option<usize>),
    MapTotal,
    Init,
    Rule,
    Step(Option<usize>),
    RankNonNeg,
    StutterDecreases(Option<usize>),
}

struct RefineJob {
    name: String,
    kind: JobKind,
}

impl RefineJob {
    fn layers(&self) -> usize {
        match self.kind {
            JobKind::DRuleStep(_) | JobKind::Step(_) | JobKind::StutterDecreases(_) => 2,
            _ => 1,
        }
    }
}

struct DesignOnlyEnv {
    layers: usize,
    width: usize,
}

impl EmitterEnv for DesignOnlyEnv {
    fn lit_id(&self, t: usize, positive: bool, is_next: bool, atom_idx: usize) -> Result<i32, String> {
        let layer = t + usize::from(is_next);
        if t >= self.layers || layer >= self.layers {
            return Err("refine: unexpected design next-state reference".to_string());
        }
        let vid = checked_vid(layer * self.width + atom_idx + 1)?;
        Ok(if positive { vid } else { -vid })
    }

    fn act_id(&self, _t: usize, _positive: bool, _act_idx: usize) -> Result<i32, String> {
        Err("refine: unexpected action reference".to_string())
    }
}

struct MappedConclusionEnv {
    base_layers: usize,
    mapped_ids: Vec<Vec<i32>>,
}

impl EmitterEnv for MappedConclusionEnv {
    fn lit_id(&self, t: usize, positive: bool, is_next: bool, atom_idx: usize) -> Result<i32, String> {
        let layer = t + usize::from(is_next);
        if layer < self.base_layers {
            return Err("refine: unexpected mapped layer".to_string());
        }
        let m_layer = layer - self.base_layers;
        let vid = *self
            .mapped_ids
            .get(m_layer)
            .and_then(|row| row.get(atom_idx))
            .ok_or_else(|| "refine: mapped atom out of range".to_string())?;
        Ok(if positive { vid } else { -vid })
    }

    fn act_id(&self, _t: usize, _positive: bool, _act_idx: usize) -> Result<i32, String> {
        Err("refine: unexpected action reference".to_string())
    }
}

fn domain_exprs(spec: &Spec) -> Vec<BoolAst> {
    let mut out = Vec::new();
    for d in &spec.decls {
        if d.kind == DeclKind::Bool {
            continue;
        }
        let lits: Vec<BoolAst> = d
            .atom_slots
            .iter()
            .map(|&slot| BoolAst::Lit {
                positive: true,
                is_next: false,
                atom_idx: slot,
            })
            .collect();
        out.push(BoolAst::Or(lits));
        for i in 0..d.atom_slots.len() {
            for j in (i + 1)..d.atom_slots.len() {
                out.push(BoolAst::Or(vec![
                    BoolAst::Lit {
                        positive: false,
                        is_next: false,
                        atom_idx: d.atom_slots[i],
                    },
                    BoolAst::Lit {
                        positive: false,
                        is_next: false,
                        atom_idx: d.atom_slots[j],
                    },
                ]));
            }
        }
    }
    out
}

fn require_list<E: EmitterEnv>(
    emitter: &mut CnfEmitter<'_, E>,
    exprs: &[BoolAst],
    layer: usize,
) -> Result<(), String> {
    for expr in exprs {
        let nnf = to_nnf(expr, false);
        emitter.emit_implies(&[], &nnf, layer)?;
    }
    Ok(())
}

/// Deadlock CEGAR. Without a fixed state, search the legal pre-states;
/// given one, search for a legal successor under any enabled action.
pub(crate) fn deadlock_cnf(
    design: &Spec,
    extras: &[BoolAst],
    fixed: Option<&[bool]>,
) -> Result<CompiledCnf, String> {
    let steps = usize::from(fixed.is_some());
    let width = design.num_atoms;
    let env = DesignOnlyEnv {
        layers: steps + 1,
        width,
    };
    let mut emitter = CnfEmitter::new(checked_vid((steps + 1) * width + 1)?, &env);
    if let Some(state) = fixed {
        for (idx, &b) in state.iter().enumerate() {
            emitter.clauses.push(vec![env.lit_id(0, b, false, idx)?]);
        }
    }
    require_list(&mut emitter, &design.rules, steps)?;
    require_list(&mut emitter, extras, 0)?;
    if fixed.is_some() {
        require_list(&mut emitter, &design.transitions, 0)?;
        if !design.actions.is_empty() {
            let act = make_or(
                design
                    .actions
                    .iter()
                    .map(|a| BoolAst::And(vec![a.guard.clone(), a.effect.clone()]))
                    .collect(),
            );
            require_list(&mut emitter, &[act], 0)?;
        }
    }
    Ok(CompiledCnf {
        steps,
        num_atoms: width,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: vec![],
    })
}

fn build_same_ast(num_atoms: usize) -> BoolAst {
    let mut same_items = Vec::with_capacity(num_atoms);
    for atom_idx in 0..num_atoms {
        same_items.push(BoolAst::Iff {
            lhs: Box::new(BoolAst::Lit {
                positive: true,
                is_next: false,
                atom_idx,
            }),
            rhs: Box::new(BoolAst::Lit {
                positive: true,
                is_next: true,
                atom_idx,
            }),
            negated: false,
        });
    }
    make_and(same_items)
}

fn compile_refine_job(
    job: &RefineJob,
    design: &Spec,
    req: &Spec,
    mapping_predicates: &[BoolAst],
    rank_non_neg: Option<&BoolAst>,
    rank_decreases: Option<&BoolAst>,
) -> Result<CompiledCnf, String> {
    if matches!(job.kind, JobKind::InitialState) {
        return sanity_cnf(design);
    }

    let layers = job.layers();
    let width = design.num_atoms;
    let start_id = checked_vid(
        layers
            .checked_mul(width)
            .and_then(|v| v.checked_add(1))
            .ok_or_else(|| "DIMACS variable count overflow".to_string())?,
    )?;

    let design_env = DesignOnlyEnv { layers, width };
    let mut emitter = CnfEmitter::new(start_id, &design_env);

    let design_dom = domain_exprs(design);
    if matches!(job.kind, JobKind::DRuleInit) {
        require_list(&mut emitter, &design_dom, 0)?;
    } else {
        require_list(&mut emitter, &design.rules, 0)?;
    }

    let action_idx = match job.kind {
        JobKind::DRuleStep(ai) | JobKind::Step(ai) | JobKind::StutterDecreases(ai) => Some(ai),
        _ => None,
    };
    if let Some(opt_ai) = action_idx {
        if matches!(job.kind, JobKind::DRuleStep(_)) {
            require_list(&mut emitter, &design_dom, 1)?;
        } else {
            require_list(&mut emitter, &design.rules, 1)?;
        }
        require_list(&mut emitter, &design.transitions, 0)?;
        if let Some(ai) = opt_ai {
            let act = &design.actions[ai];
            emitter.emit_implies(&[], &to_nnf(&act.guard, false), 0)?;
            emitter.emit_implies(&[], &to_nnf(&act.effect, false), 0)?;
        }
    }

    if matches!(job.kind, JobKind::DRuleInit | JobKind::Init) {
        require_list(&mut emitter, &design.inits, 0)?;
    }

    if matches!(job.kind, JobKind::RankNonNeg) {
        let pred = rank_non_neg.ok_or_else(|| "missing rank_non_neg".to_string())?;
        emitter.emit_implies(&[], &to_nnf(pred, true), 0)?;
        let num_vars = usize::try_from(emitter.next_id - 1)
            .map_err(|_| "negative DIMACS variable count".to_string())?;
        return Ok(CompiledCnf {
            steps: layers - 1,
            num_atoms: width,
            num_vars,
            clauses: emitter.clauses,
            loop_vars: Vec::new(),
        });
    }

    if matches!(job.kind, JobKind::StutterDecreases(_)) {
        let pred = rank_decreases.ok_or_else(|| "missing rank_decreases".to_string())?;
        emitter.emit_implies(&[], &to_nnf(pred, true), 0)?;
        let mut mapped_ids = Vec::with_capacity(layers);
        for t in 0..layers {
            let mut row = Vec::with_capacity(req.num_atoms);
            for mpred in mapping_predicates {
                row.push(emitter.tseitin_bool(mpred, t)?);
            }
            mapped_ids.push(row);
        }
        let next_id = emitter.next_id;
        let clauses = emitter.clauses;
        let mapped_env = MappedConclusionEnv {
            base_layers: layers,
            mapped_ids,
        };
        let mut mapped_emitter = CnfEmitter::new(next_id, &mapped_env);
        mapped_emitter.clauses = clauses;
        let same = build_same_ast(req.num_atoms);
        mapped_emitter.emit_implies(&[], &to_nnf(&same, false), layers)?;
        let num_vars = usize::try_from(mapped_emitter.next_id - 1)
            .map_err(|_| "negative DIMACS variable count".to_string())?;
        return Ok(CompiledCnf {
            steps: layers - 1,
            num_atoms: width,
            num_vars,
            clauses: mapped_emitter.clauses,
            loop_vars: Vec::new(),
        });
    }

    let conclusion = match job.kind {
        JobKind::DRuleInit | JobKind::DRuleStep(_) => make_and(design.rules.clone()),
        JobKind::MapTotal => make_and(domain_exprs(req)),
        JobKind::Init => make_and(req.inits.clone()),
        JobKind::Rule => make_and(req.rules.clone()),
        JobKind::Step(_) => {
            let mut step_items = req.transitions.clone();
            if !req.actions.is_empty() {
                let acts: Vec<BoolAst> = req
                    .actions
                    .iter()
                    .map(|a| make_and(vec![a.guard.clone(), a.effect.clone()]))
                    .collect();
                step_items.push(make_or(acts));
            }
            let step = make_and(step_items);
            let same = build_same_ast(req.num_atoms);
            BoolAst::Or(vec![step, same])
        }
        JobKind::InitialState | JobKind::RankNonNeg | JobKind::StutterDecreases(_) => unreachable!(),
    };

    if matches!(job.kind, JobKind::DRuleInit | JobKind::DRuleStep(_)) {
        let neg_conc = to_nnf(&conclusion, true);
        emitter.emit_implies(&[], &neg_conc, layers - 1)?;
        let num_vars = usize::try_from(emitter.next_id - 1)
            .map_err(|_| "negative DIMACS variable count".to_string())?;
        return Ok(CompiledCnf {
            steps: layers - 1,
            num_atoms: width,
            num_vars,
            clauses: emitter.clauses,
            loop_vars: Vec::new(),
        });
    }

    let mut mapped_ids = Vec::with_capacity(layers);
    for t in 0..layers {
        let mut row = Vec::with_capacity(req.num_atoms);
        for pred in mapping_predicates {
            row.push(emitter.tseitin_bool(pred, t)?);
        }
        mapped_ids.push(row);
    }

    let next_id = emitter.next_id;
    let clauses = emitter.clauses;
    let mapped_env = MappedConclusionEnv {
        base_layers: layers,
        mapped_ids,
    };
    let mut mapped_emitter = CnfEmitter::new(next_id, &mapped_env);
    mapped_emitter.clauses = clauses;
    let neg_conc = to_nnf(&conclusion, true);
    mapped_emitter.emit_implies(&[], &neg_conc, layers)?;

    let num_vars = usize::try_from(mapped_emitter.next_id - 1)
        .map_err(|_| "negative DIMACS variable count".to_string())?;
    Ok(CompiledCnf {
        steps: layers - 1,
        num_atoms: width,
        num_vars,
        clauses: mapped_emitter.clauses,
        loop_vars: Vec::new(),
    })
}

pub struct RefineResultRecord {
    pub name: String,
    pub status: &'static str,
    pub trace: Option<Vec<Vec<Val>>>,
}

pub struct RefineOutput {
    pub vacuous: bool,
    pub init_state: Option<Vec<Val>>,
    pub results: Vec<RefineResultRecord>,
}

fn state_to_json(decls: &[Decl], vals: &[Val]) -> Json {
    let pairs: Vec<(String, Json)> = decls
        .iter()
        .zip(vals.iter())
        .map(|(d, v)| (d.name.clone(), v.to_json()))
        .collect();
    Json::Object(pairs)
}

impl RefineOutput {
    pub fn to_json(&self, design: &Spec) -> Json {
        let init_j = match &self.init_state {
            Some(st) => state_to_json(&design.decls, st),
            None => Json::Null,
        };
        let res_j: Vec<Json> = self
            .results
            .iter()
            .map(|r| {
                let trace_j = match &r.trace {
                    Some(steps) => Json::Array(
                        steps
                            .iter()
                            .map(|row| state_to_json(&design.decls, row))
                            .collect(),
                    ),
                    None => Json::Null,
                };
                Json::Object(vec![
                    ("name".to_string(), Json::Str(r.name.clone())),
                    ("status".to_string(), Json::Str(r.status.to_string())),
                    ("trace".to_string(), trace_j),
                ])
            })
            .collect();
        Json::Object(vec![
            ("status".to_string(), Json::Str("OK".to_string())),
            ("vacuous".to_string(), Json::Bool(self.vacuous)),
            ("init_state".to_string(), init_j),
            ("results".to_string(), Json::Array(res_j)),
        ])
    }
}

enum JobEval {
    Unsat,
    Sat(Vec<Vec<Val>>),
    Rejected(String),
}

fn eval_refine_job(
    cfg: &SolverConfig,
    job: &RefineJob,
    req_data: &RefineRequest,
) -> Result<JobEval, SolveError> {
    let compiled = compile_refine_job(
        job,
        &req_data.design,
        &req_data.req,
        &req_data.mapping_predicates,
        req_data.rank_non_neg.as_ref(),
        req_data.rank_decreases.as_ref(),
    )
    .map_err(SolveError::Tool)?;
    match solve_and_certify(cfg, &compiled)? {
        SolveOutcome::Unsat(_) => Ok(JobEval::Unsat),
        SolveOutcome::Rejected(detail) => Ok(JobEval::Rejected(detail)),
        SolveOutcome::Sat(vals) => {
            let mut trace = Vec::with_capacity(job.layers());
            for t in 0..job.layers() {
                trace.push(
                    compiled
                        .decode_state(&req_data.design.decls, &vals, t)
                        .map_err(SolveError::Solver)?,
                );
            }
            Ok(JobEval::Sat(trace))
        }
    }
}

pub fn run_refine(cfg: &SolverConfig, req: &RefineRequest) -> Result<RefineOutput, SolveError> {
    if cfg.is_cancelled() {
        return Err(SolveError::Tool("refinement cancelled".to_string()));
    }
    let mode_ok = matches!(req.req.mode, crate::cnf::Mode::Bmc | crate::cnf::Mode::Induction)
        || (req.allow_ltl_req
            && matches!(req.req.mode, crate::cnf::Mode::Ltl | crate::cnf::Mode::LtlComplete));
    if !mode_ok {
        return Err(SolveError::Tool(format!(
            "requirements must use mode bmc or induction, not {}",
            req.req.mode.as_str()
        )));
    }
    if !cfg.skip_protocol_check {
        verify_kernel_protocol(&cfg.kernel)?;
    }

    let mut jobs: Vec<RefineJob> = Vec::new();
    jobs.push(RefineJob {
        name: "DRuleInit".to_string(),
        kind: JobKind::DRuleInit,
    });
    jobs.push(RefineJob {
        name: "InitialState".to_string(),
        kind: JobKind::InitialState,
    });
    let action_slots: Vec<Option<usize>> = if req.design.actions.is_empty() {
        vec![None]
    } else {
        (0..req.design.actions.len()).map(Some).collect()
    };
    for &opt_ai in &action_slots {
        let aname = opt_ai
            .map(|i| req.design.actions[i].name.as_str())
            .unwrap_or("trans");
        jobs.push(RefineJob {
            name: format!("DRuleStep({aname})"),
            kind: JobKind::DRuleStep(opt_ai),
        });
    }
    jobs.push(RefineJob {
        name: "MapTotal".to_string(),
        kind: JobKind::MapTotal,
    });
    jobs.push(RefineJob {
        name: "Init".to_string(),
        kind: JobKind::Init,
    });
    jobs.push(RefineJob {
        name: "Rule".to_string(),
        kind: JobKind::Rule,
    });
    for &opt_ai in &action_slots {
        let aname = opt_ai
            .map(|i| req.design.actions[i].name.as_str())
            .unwrap_or("trans");
        jobs.push(RefineJob {
            name: format!("Step({aname})"),
            kind: JobKind::Step(opt_ai),
        });
    }
    if req.rank_non_neg.is_some() && req.rank_decreases.is_some() {
        jobs.push(RefineJob {
            name: "RankNonNeg".to_string(),
            kind: JobKind::RankNonNeg,
        });
        for &opt_ai in &action_slots {
            let aname = opt_ai
                .map(|i| req.design.actions[i].name.as_str())
                .unwrap_or("trans");
            jobs.push(RefineJob {
                name: format!("StutterDecreases({aname})"),
                kind: JobKind::StutterDecreases(opt_ai),
            });
        }
    }

    let total = jobs.len();
    let slots: Vec<Mutex<Option<Result<JobEval, SolveError>>>> =
        (0..total).map(|_| Mutex::new(None)).collect();

    if cfg.threads <= 1 || total <= 1 {
        let mut drule_init_unsat = false;
        for idx in 0..total {
            if cfg.is_cancelled() {
                return Err(SolveError::Tool("refinement cancelled".to_string()));
            }
            if idx == 1 && !drule_init_unsat {
                // DRuleInit failed -> never run InitialState check (DRuleInit takes precedence).
                continue;
            }
            let res = eval_refine_job(cfg, &jobs[idx], req);
            let stop_here = match &res {
                Err(_) | Ok(JobEval::Rejected(_)) => true,
                Ok(JobEval::Unsat) => matches!(jobs[idx].kind, JobKind::InitialState),
                Ok(JobEval::Sat(_)) => {
                    if matches!(jobs[idx].kind, JobKind::InitialState) {
                        false
                    } else {
                        matches!(jobs[idx].kind, JobKind::DRuleInit | JobKind::MapTotal)
                            || req.stop_on_first
                    }
                }
            };
            if idx == 0 && matches!(&res, Ok(JobEval::Unsat)) {
                drule_init_unsat = true;
            }
            *slots[idx].lock().unwrap() = Some(res);
            if stop_here {
                break;
            }
        }
    } else {
        let workers = cfg.threads.min(total);
        let next_idx = AtomicUsize::new(0);
        let earliest_stop = AtomicUsize::new(usize::MAX);

        std::thread::scope(|s| {
            for _ in 0..workers {
                s.spawn(|| loop {
                    if cfg.is_cancelled() {
                        break;
                    }
                    let idx = next_idx.fetch_add(1, Ordering::Relaxed);
                    if idx >= total || idx >= earliest_stop.load(Ordering::Acquire) {
                        break;
                    }
                    let res = eval_refine_job(cfg, &jobs[idx], req);
                    let triggers_stop = match &res {
                        Err(_) | Ok(JobEval::Rejected(_)) => true,
                        Ok(JobEval::Unsat) => matches!(jobs[idx].kind, JobKind::InitialState),
                        Ok(JobEval::Sat(_)) => {
                            if matches!(jobs[idx].kind, JobKind::InitialState) {
                                false
                            } else {
                                matches!(jobs[idx].kind, JobKind::DRuleInit | JobKind::MapTotal)
                                    || req.stop_on_first
                            }
                        }
                    };
                    if triggers_stop {
                        earliest_stop.fetch_min(idx, Ordering::AcqRel);
                    }
                    if let Ok(mut g) = slots[idx].lock() {
                        *g = Some(res);
                    }
                });
            }
        });
    }

    if cfg.is_cancelled() {
        return Err(SolveError::Tool("refinement cancelled".to_string()));
    }

    let mut out_results = Vec::with_capacity(total);
    let mut init_state: Option<Vec<Val>> = None;

    for (idx, slot) in slots.into_iter().enumerate() {
        let job = &jobs[idx];
        let Some(res) = slot.into_inner().ok().flatten() else {
            return Err(SolveError::Tool(format!(
                "refine: {}: missing result after worker shutdown",
                job.name
            )));
        };
        let ev = res?;
        match (job.kind, ev) {
            (JobKind::InitialState, JobEval::Rejected(detail)) => {
                return Err(SolveError::Tool(format!(
                    "refine: initial state check: no certified verdict (REJECTED): {detail}"
                )));
            }
            (JobKind::InitialState, JobEval::Unsat) => {
                if cfg.is_cancelled() {
                    return Err(SolveError::Tool("refinement cancelled".to_string()));
                }
                return Ok(RefineOutput {
                    vacuous: true,
                    init_state: None,
                    results: out_results,
                });
            }
            (JobKind::InitialState, JobEval::Sat(mut trace)) => {
                init_state = trace.pop();
            }
            (_, JobEval::Rejected(detail)) => {
                return Err(SolveError::Tool(format!(
                    "refine: {}: no certified verdict (REJECTED): {detail}",
                    job.name
                )));
            }
            (_, JobEval::Unsat) => {
                out_results.push(RefineResultRecord {
                    name: job.name.clone(),
                    status: "UNSAT",
                    trace: None,
                });
            }
            (kind, JobEval::Sat(trace)) => {
                out_results.push(RefineResultRecord {
                    name: job.name.clone(),
                    status: "SAT",
                    trace: Some(trace),
                });
                if matches!(kind, JobKind::DRuleInit | JobKind::MapTotal) || req.stop_on_first {
                    if cfg.is_cancelled() {
                        return Err(SolveError::Tool("refinement cancelled".to_string()));
                    }
                    return Ok(RefineOutput {
                        vacuous: false,
                        init_state,
                        results: out_results,
                    });
                }
            }
        }
    }

    if cfg.is_cancelled() {
        return Err(SolveError::Tool("refinement cancelled".to_string()));
    }
    Ok(RefineOutput {
        vacuous: false,
        init_state,
        results: out_results,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::json::parse_json;

    #[test]
    fn refine_request_and_compile_jobs_sanity() {
        let req_j = parse_json(
            r#"{
                "design":{
                    "mode":"induction","steps":1,
                    "decls":[{"name":"x","kind":"bool","values":[]},{"name":"y","kind":"bool","values":[]}],
                    "atoms":[["x",null],["y",null]],
                    "inits":[["lit",true,false,0],["lit",true,false,1]],
                    "rules":[["iff",["lit",true,false,0],["lit",true,false,1],false]],
                    "transitions":[["iff",["lit",true,true,0],["lit",true,true,1],false]],
                    "actions":[{"name":"flip","guard":["const",true],"effect":["iff",["lit",true,true,0],["lit",false,false,0],false]}],
                    "forbids":[],
                    "eventuallies":[],"always_eventuallies":[],"justices":[],"compassions":[]
                },
                "req":{
                    "mode":"induction","steps":1,
                    "decls":[{"name":"a","kind":"bool","values":[]}],
                    "atoms":[["a",null]],
                    "inits":[["lit",true,false,0]],
                    "rules":[["const",true]],
                    "transitions":[],
                    "actions":[{"name":"step","guard":["const",true],"effect":["iff",["lit",true,true,0],["lit",false,false,0],false]}],
                    "forbids":[],
                    "eventuallies":[],"always_eventuallies":[],"justices":[],"compassions":[]
                },
                "mapping_predicates":[["lit",true,false,0]],
                "stop_on_first":true
            }"#,
        )
        .unwrap();
        let req = RefineRequest::from_json(&req_j).unwrap();
        let job_step = RefineJob {
            name: "Step(flip)".to_string(),
            kind: JobKind::Step(Some(0)),
        };
        let cnf = compile_refine_job(
            &job_step,
            &req.design,
            &req.req,
            &req.mapping_predicates,
            None,
            None,
        )
        .unwrap();
        assert_eq!(cnf.steps, 1);
        assert!(cnf.num_vars >= 4);
        assert!(!cnf.clauses.is_empty());

        let job_drule = RefineJob {
            name: "DRuleInit".to_string(),
            kind: JobKind::DRuleInit,
        };
        let cnf_dr = compile_refine_job(
            &job_drule,
            &req.design,
            &req.req,
            &req.mapping_predicates,
            None,
            None,
        )
        .unwrap();
        assert_eq!(cnf_dr.steps, 0);

        let rank_nn = BoolAst::Const(true);
        let rank_dec = BoolAst::Const(false);
        let job_rnn = RefineJob {
            name: "RankNonNeg".to_string(),
            kind: JobKind::RankNonNeg,
        };
        let cnf_rnn = compile_refine_job(
            &job_rnn,
            &req.design,
            &req.req,
            &req.mapping_predicates,
            Some(&rank_nn),
            Some(&rank_dec),
        )
        .unwrap();
        assert_eq!(cnf_rnn.steps, 0);

        let job_sdec = RefineJob {
            name: "StutterDecreases(flip)".to_string(),
            kind: JobKind::StutterDecreases(Some(0)),
        };
        let cnf_sdec = compile_refine_job(
            &job_sdec,
            &req.design,
            &req.req,
            &req.mapping_predicates,
            Some(&rank_nn),
            Some(&rank_dec),
        )
        .unwrap();
        assert_eq!(cnf_sdec.steps, 1);

        let cfg = SolverConfig {
            cadical: std::path::PathBuf::from("cadical"),
            kernel: std::path::PathBuf::from("xiryu-kernel"),
            threads: 1,
            skip_protocol_check: true,
            cancel: Some(std::sync::Arc::new(std::sync::atomic::AtomicBool::new(true))),
            parent_cancel: None,
        };
        assert!(run_refine(&cfg, &req).is_err());
    }
}
