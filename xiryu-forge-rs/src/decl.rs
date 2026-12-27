//! Declarative TOML DSFL engine CLI & serve handlers (`decl-compile`, `decl-check`, `decl-gate`).
//! Orchestrates `xiryu-decl-ir` + Path A (`xiryu-decl-xry` -> `xry_parser`) + Path B (`xiryu-decl-semantics` -> `tv`),
//! 1-step DRAT TV certification, SAT/DRAT verification, Side B witness replay, and explicit cross-checking.

use std::collections::{HashMap, HashSet};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::{Duration, Instant};

use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
use xiryu_decl_ir::schema::load_declarative_schema_from_source;
use xiryu_decl_ir::step_macro_impl::DefaultStepMacroPlanner;
use xiryu_decl_ir::step_macro_spec::{
    StepMacroExampleSummary, StepMacroObservabilityInput, StepMacroPlanner, StepMacroProbeKind,
    StepMacroProbeResult,
};
use xiryu_decl_ir::{DeclError, DeclErrorKind, DeclarativeSchema, DeclarativeSpec};
use xiryu_decl_semantics::{build_semantics, SemExpr, SemObject, SemVal};
use xiryu_decl_xry::emit_xry_checked;

use crate::cnf::{DeclKind, Mode, Spec, Val};
use crate::evidence::{decl_evidence, DeclTvEvidence, ExplicitOutcome};
use crate::explore::{check_deadline, fold, models, run_explore, subst, ExploreError, Layer};
use crate::json::{parse_json, Json};
use crate::solver::{verify_kernel_protocol, SolverConfig};
use crate::tv::{eval_b, validate_translation, BExpr, BSemantics, BTransition, BVar};
use crate::verify::{verify_spec, VerifyOutput};
use crate::xry_parser::parse_xry_spec;

mod metadata;

pub const DEFAULT_EXPLICIT_MAX_STATES: usize = 50_000;
const CTI_TITLE: &str = "Counterexample-to-Induction (CTI) Trace (Step 0 may be unreachable):";
const COMPLETENESS_TITLE: &str = "Simple Product Path Witness (completeness bound not yet reached):";

#[derive(Debug)]
pub(crate) enum DeclRunErr {
    Schema(String),
    Spec(String),
    Annotation(String),
    Limit(String),
    DomainMismatch(String),
    Solver(String),
    Tool(String),
}

impl DeclRunErr {
    pub(crate) fn from_decl(e: DeclError) -> Self {
        match e.kind {
            DeclErrorKind::Schema => DeclRunErr::Schema(e.message),
            DeclErrorKind::Limit => DeclRunErr::Limit(e.message),
            DeclErrorKind::Spec => DeclRunErr::Spec(e.message),
        }
    }

    pub(crate) fn to_json_pair(&self) -> (bool, Json) {
        let (kind, msg) = match self {
            DeclRunErr::Schema(m) => ("schema", m.as_str()),
            DeclRunErr::Spec(m) => ("spec", m.as_str()),
            DeclRunErr::Annotation(m) => ("annotation", m.as_str()),
            DeclRunErr::Limit(m) => ("limit", m.as_str()),
            DeclRunErr::DomainMismatch(m) => ("domain_mismatch", m.as_str()),
            DeclRunErr::Solver(m) => ("solver", m.as_str()),
            DeclRunErr::Tool(m) => ("tool", m.as_str()),
        };
        (
            false,
            Json::Object(vec![
                ("error_kind".to_string(), Json::Str(kind.to_string())),
                ("message".to_string(), Json::Str(msg.to_string())),
            ]),
        )
    }

    pub(crate) fn message(&self) -> &str {
        match self {
            DeclRunErr::Schema(m)
            | DeclRunErr::Spec(m)
            | DeclRunErr::Annotation(m)
            | DeclRunErr::Limit(m)
            | DeclRunErr::DomainMismatch(m)
            | DeclRunErr::Solver(m)
            | DeclRunErr::Tool(m) => m,
        }
    }
}

/// Convert Path B `SemVal` to `cnf::Val`.
fn sem_val_to_val(v: &SemVal) -> Val {
    match v {
        SemVal::Bool(b) => Val::Bool(*b),
        SemVal::Str(s) => Val::Enum(s.clone()),
        SemVal::Int(n) => Val::Int(*n),
    }
}

/// Convert Path B `SemExpr` directly into `tv::BExpr` without JSON serialization overhead.
pub(crate) fn sem_expr_to_bexpr(
    e: &SemExpr,
    var_by_name: &HashMap<&str, usize>,
    vars: &[BVar],
    trans_by_name: &HashMap<&str, usize>,
) -> Result<BExpr, String> {
    match e {
        SemExpr::Const(b) => Ok(BExpr::Const(*b)),
        SemExpr::Cur(vname, val) | SemExpr::Next(vname, val) => {
            let is_next = matches!(e, SemExpr::Next(_, _));
            let &vi = var_by_name
                .get(vname.as_str())
                .ok_or_else(|| format!("unknown semantics var {vname:?}"))?;
            let target = sem_val_to_val(val);
            let vali = vars[vi]
                .values
                .iter()
                .position(|x| x == &target)
                .ok_or_else(|| format!("invalid value {val:?} for var {vname:?}"))?;
            if is_next {
                Ok(BExpr::Next(vi, vali))
            } else {
                Ok(BExpr::Cur(vi, vali))
            }
        }
        SemExpr::Action(aname) => {
            let &ai = trans_by_name
                .get(aname.as_str())
                .ok_or_else(|| format!("unknown semantics transition {aname:?}"))?;
            Ok(BExpr::Action(ai))
        }
        SemExpr::Not(sub) => Ok(BExpr::Not(Box::new(sem_expr_to_bexpr(
            sub,
            var_by_name,
            vars,
            trans_by_name,
        )?))),
        SemExpr::And(items) => {
            let mut out = Vec::with_capacity(items.len());
            for it in items {
                out.push(sem_expr_to_bexpr(it, var_by_name, vars, trans_by_name)?);
            }
            Ok(BExpr::And(out))
        }
        SemExpr::Or(items) => {
            let mut out = Vec::with_capacity(items.len());
            for it in items {
                out.push(sem_expr_to_bexpr(it, var_by_name, vars, trans_by_name)?);
            }
            Ok(BExpr::Or(out))
        }
    }
}

#[derive(Debug, Clone)]
pub(crate) struct VarDisplayMeta {
    pub(crate) label: String,
    pub(crate) value_labels: Vec<String>,
}

/// Convert `SemObject` directly to `tv::BSemantics` plus display metadata (`label`, `value_labels`).
pub(crate) fn sem_object_to_tv(sem: &SemObject) -> Result<(BSemantics, Vec<VarDisplayMeta>), String> {
    let mode = Mode::parse(&sem.mode)?;
    let mut vars = Vec::with_capacity(sem.vars.len());
    let mut meta = Vec::with_capacity(sem.vars.len());
    let mut var_by_name: HashMap<&str, usize> = HashMap::with_capacity(sem.vars.len());

    for (vi, sv) in sem.vars.iter().enumerate() {
        let kind = match sv.kind.as_str() {
            "bool" => DeclKind::Bool,
            "enum" => DeclKind::Enum,
            "int" => DeclKind::Int,
            other => return Err(format!("invalid sem var kind {other:?}")),
        };
        let values = if kind == DeclKind::Bool {
            vec![Val::Bool(true), Val::Bool(false)]
        } else {
            sv.values.iter().map(sem_val_to_val).collect()
        };
        var_by_name.insert(sv.name.as_str(), vi);
        vars.push(BVar {
            name: sv.name.clone(),
            kind,
            values,
        });
        meta.push(VarDisplayMeta {
            label: sv.label.clone(),
            value_labels: sv.value_labels.clone(),
        });
    }

    let trans_by_name: HashMap<&str, usize> = sem
        .transitions
        .iter()
        .enumerate()
        .map(|(i, t)| (t.name.as_str(), i))
        .collect();

    let mut transitions = Vec::with_capacity(sem.transitions.len());
    for st in &sem.transitions {
        let rel = sem_expr_to_bexpr(&st.rel, &var_by_name, &vars, &trans_by_name)?;
        transitions.push(BTransition {
            name: st.name.clone(),
            label: st.label.clone(),
            rel,
        });
    }

    let conv = |e: &SemExpr| sem_expr_to_bexpr(e, &var_by_name, &vars, &trans_by_name);
    let conv_list = |list: &[SemExpr]| -> Result<Vec<BExpr>, String> {
        list.iter().map(conv).collect()
    };
    let conv_pairs = |pairs: &[(SemExpr, SemExpr)]| -> Result<Vec<(BExpr, BExpr)>, String> {
        let mut out = Vec::with_capacity(pairs.len());
        for (a, b) in pairs {
            out.push((conv(a)?, conv(b)?));
        }
        Ok(out)
    };

    let init = conv(&sem.init)?;
    let assume = conv(&sem.assume)?;
    let bad = conv(&sem.bad)?;
    let eventuallies = conv_list(&sem.eventuallies)?;
    let always_eventuallies = conv_pairs(&sem.always_eventuallies)?;
    let justices = conv_list(&sem.justices)?;
    let compassions = conv_pairs(&sem.compassions)?;

    let bsem = BSemantics {
        mode,
        horizon: sem.horizon,
        vars,
        init,
        assume,
        bad,
        transitions,
        eventuallies,
        always_eventuallies,
        justices,
        compassions,
    };
    Ok((bsem, meta))
}

/// Map decoded trace values (`Spec.decls` order) into indexed state vectors (`BSemantics.vars` order).
fn map_trace_to_sem_indices(
    spec: &Spec,
    sem: &BSemantics,
    trace: &[Vec<Val>],
) -> Result<Vec<Vec<usize>>, String> {
    let decl_idx_by_name: HashMap<&str, usize> = spec
        .decls
        .iter()
        .enumerate()
        .map(|(i, d)| (d.name.as_str(), i))
        .collect();
    let mut bvar_to_decl: Vec<usize> = Vec::with_capacity(sem.vars.len());
    for bv in &sem.vars {
        let &di = decl_idx_by_name
            .get(bv.name.as_str())
            .ok_or_else(|| "trace states do not match the domain state variables".to_string())?;
        bvar_to_decl.push(di);
    }
    if sem.vars.len() != spec.decls.len() {
        return Err("trace states do not match the domain state variables".to_string());
    }

    let mut out = Vec::with_capacity(trace.len());
    for row in trace {
        let mut s = Vec::with_capacity(sem.vars.len());
        for (vi, bv) in sem.vars.iter().enumerate() {
            let v = &row[bvar_to_decl[vi]];
            let vali = bv
                .values
                .iter()
                .position(|x| x == v)
                .ok_or_else(|| format!("invalid trace value {:?} for {}", v, bv.name))?;
            s.push(vali);
        }
        out.push(s);
    }
    Ok(out)
}

fn domain_state_json(
    sem: &BSemantics,
    meta: &[VarDisplayMeta],
    s: &[usize],
    step_idx: usize,
    loop_mark: bool,
    transition_label: Option<String>,
) -> Json {
    let mut pairs: Vec<(String, Json)> = Vec::with_capacity(meta.len() + 4);
    pairs.push(("step".to_string(), Json::Int(step_idx as i64)));
    if loop_mark {
        pairs.push(("loop_start".to_string(), Json::Bool(true)));
    }
    if let Some(tr_lbl) = transition_label {
        pairs.push(("transition".to_string(), Json::Str(tr_lbl)));
    }
    let mut trues: Vec<Json> = Vec::new();
    let mut nested: Vec<(String, Json)> = Vec::new();
    for (vi, bv) in sem.vars.iter().enumerate() {
        let vali = s[vi];
        let label = &meta[vi].label;
        let fields = if crate::cli::agent::names_a_step_field(label) { &mut nested } else { &mut pairs };
        match bv.kind {
            DeclKind::Bool => {
                if matches!(bv.values[vali], Val::Bool(true)) {
                    trues.push(Json::Str(label.clone()));
                }
            }
            DeclKind::Enum => {
                let disp = meta[vi]
                    .value_labels
                    .get(vali)
                    .cloned()
                    .unwrap_or_else(|| match &bv.values[vali] {
                        Val::Enum(st) => st.clone(),
                        _ => String::new(),
                    });
                fields.push((label.clone(), Json::Str(disp)));
            }
            DeclKind::Int => {
                let Val::Int(n) = bv.values[vali] else { unreachable!() };
                fields.push((label.clone(), Json::Int(n)));
            }
        }
    }
    if !nested.is_empty() {
        pairs.push((crate::cli::agent::WITNESS_VARIABLES.to_string(), Json::Object(nested)));
    }
    pairs.push(("true".to_string(), Json::Array(trues)));
    Json::Object(pairs)
}

fn replay_trace_b(
    sem: &BSemantics,
    meta: &[VarDisplayMeta],
    states: &[Vec<usize>],
) -> Result<Vec<Json>, String> {
    if states.is_empty() {
        return Err("empty trace".to_string());
    }
    if !eval_b(&sem.init, &states[0], None, None, &sem.transitions)? {
        return Err("step 0 is not an initial state of the independent semantics".to_string());
    }
    let mut out = Vec::with_capacity(states.len());
    for (i, st) in states.iter().enumerate() {
        if !eval_b(&sem.assume, st, None, None, &sem.transitions)? {
            return Err(format!("step {i} violates the assumptions of the independent semantics"));
        }
        let tr_lbl = if i > 0 {
            let mut fired = Vec::new();
            for t in &sem.transitions {
                if eval_b(&t.rel, &states[i - 1], Some(st), None, &sem.transitions)? {
                    fired.push(t.label.as_str());
                }
            }
            if fired.is_empty() {
                return Err(format!("step {i} is not a transition of the independent semantics"));
            }
            Some(fired.join(" | "))
        } else {
            None
        };
        out.push(domain_state_json(sem, meta, st, i, false, tr_lbl));
    }
    if !eval_b(&sem.bad, states.last().unwrap(), None, None, &sem.transitions)? {
        return Err("the last step is not a bad state of the independent semantics".to_string());
    }
    Ok(out)
}

fn replay_assign_fair_actions(
    sem: &BSemantics,
    states: &[Vec<usize>],
    loop_start: usize,
    matches: &[Vec<usize>],
) -> Result<Option<Vec<usize>>, String> {
    let n_steps = states.len() - 1;
    let mut chosen: Vec<usize> = matches.iter().map(|m| m[0]).collect();
    if sem.justices.is_empty() && sem.compassions.is_empty() {
        return Ok(Some(chosen));
    }
    let n_j = sem.justices.len();
    let n_c = sem.compassions.len();
    let j_words = n_j.div_ceil(64);
    let c_words = n_c.div_ceil(64);
    let mut full_j = vec![0u64; j_words];
    for ji in 0..n_j {
        full_j[ji / 64] |= 1u64 << (ji % 64);
    }

    type CandMasks = (usize, Vec<u64>, Vec<u64>, Vec<u64>);
    let mut step_cands: Vec<Vec<CandMasks>> = Vec::with_capacity(n_steps - loop_start);
    for k in loop_start..n_steps {
        let s0 = &states[k];
        let s1 = &states[k + 1];
        let mut opts = Vec::new();
        let mut seen_masks: HashSet<(Vec<u64>, Vec<u64>, Vec<u64>)> = HashSet::new();
        for &ti in &matches[k] {
            let tr_name = sem.transitions[ti].name.as_str();
            let mut jm = vec![0u64; j_words];
            for (ji, jexpr) in sem.justices.iter().enumerate() {
                if eval_b(jexpr, s0, Some(s1), Some(tr_name), &sem.transitions)? {
                    jm[ji / 64] |= 1u64 << (ji % 64);
                }
            }
            let mut em = vec![0u64; c_words];
            let mut tm = vec![0u64; c_words];
            for (ci, (en, tk)) in sem.compassions.iter().enumerate() {
                if eval_b(en, s0, Some(s1), Some(tr_name), &sem.transitions)? {
                    em[ci / 64] |= 1u64 << (ci % 64);
                }
                if eval_b(tk, s0, Some(s1), Some(tr_name), &sem.transitions)? {
                    tm[ci / 64] |= 1u64 << (ci % 64);
                }
            }
            if seen_masks.insert((jm.clone(), em.clone(), tm.clone())) {
                opts.push((ti, jm, em, tm));
            }
        }
        step_cands.push(opts);
    }

    let mut budget = 50_000usize;
    let mut picked: Vec<usize> = matches[loop_start..].iter().map(|m| m[0]).collect();

    #[allow(clippy::too_many_arguments)]
    fn dfs(
        pos: usize,
        j_mask: &[u64],
        e_mask: &[u64],
        t_mask: &[u64],
        full_j: &[u64],
        step_cands: &[Vec<CandMasks>],
        budget: &mut usize,
        picked: &mut [usize],
    ) -> bool {
        *budget = budget.saturating_sub(1);
        if *budget == 0 {
            return false;
        }
        if pos == step_cands.len() {
            return j_mask == full_j
                && e_mask
                    .iter()
                    .zip(t_mask.iter())
                    .all(|(&e, &t)| (e & !t) == 0);
        }
        for (ti, jm, em, tm) in &step_cands[pos] {
            picked[pos] = *ti;
            let nj: Vec<u64> = j_mask.iter().zip(jm.iter()).map(|(&a, &b)| a | b).collect();
            let ne: Vec<u64> = e_mask.iter().zip(em.iter()).map(|(&a, &b)| a | b).collect();
            let nt: Vec<u64> = t_mask.iter().zip(tm.iter()).map(|(&a, &b)| a | b).collect();
            if dfs(pos + 1, &nj, &ne, &nt, full_j, step_cands, budget, picked) {
                return true;
            }
        }
        false
    }

    let j0 = vec![0u64; j_words];
    let e0 = vec![0u64; c_words];
    let t0 = vec![0u64; c_words];
    if dfs(0, &j0, &e0, &t0, &full_j, &step_cands, &mut budget, &mut picked) {
        for (offset, k) in (loop_start..n_steps).enumerate() {
            chosen[k] = picked[offset];
        }
        Ok(Some(chosen))
    } else {
        Ok(None)
    }
}

fn replay_lasso_b(
    sem: &BSemantics,
    meta: &[VarDisplayMeta],
    states: &[Vec<usize>],
    loop_start: Option<usize>,
) -> Result<Vec<Json>, String> {
    if states.is_empty() {
        return Err("empty trace".to_string());
    }
    let Some(ls) = loop_start.filter(|&l| l < states.len() - 1) else {
        return Err(format!("invalid loop_start {loop_start:?} for trace of length {}", states.len()));
    };
    if states.last().unwrap() != &states[ls] {
        return Err(format!("lasso end step {} does not equal loop_start step {ls}", states.len() - 1));
    }
    if !eval_b(&sem.init, &states[0], None, None, &sem.transitions)? {
        return Err("step 0 is not an initial state of the independent semantics".to_string());
    }
    for (i, st) in states.iter().enumerate() {
        if !eval_b(&sem.assume, st, None, None, &sem.transitions)? {
            return Err(format!("step {i} violates the assumptions of the independent semantics"));
        }
    }
    let mut matches: Vec<Vec<usize>> = Vec::with_capacity(states.len() - 1);
    for i in 1..states.len() {
        let mut fired = Vec::new();
        for (ti, t) in sem.transitions.iter().enumerate() {
            if eval_b(&t.rel, &states[i - 1], Some(&states[i]), None, &sem.transitions)? {
                fired.push(ti);
            }
        }
        if fired.is_empty() {
            return Err(format!("step {i} is not a transition of the independent semantics"));
        }
        matches.push(fired);
    }
    let Some(fair_choice) = replay_assign_fair_actions(sem, states, ls, &matches)? else {
        return Err("lasso loop does not satisfy the fairness constraints of the independent semantics".to_string());
    };

    let mut violated = false;
    for goal in &sem.eventuallies {
        let mut any_sat = false;
        for st in states {
            if eval_b(goal, st, None, None, &sem.transitions)? {
                any_sat = true;
                break;
            }
        }
        if !any_sat {
            violated = true;
            break;
        }
    }
    if !violated {
        let n_steps = states.len() - 1;
        'outer: for (trig, goal) in &sem.always_eventuallies {
            for t in 0..n_steps {
                if eval_b(trig, &states[t], None, None, &sem.transitions)? {
                    let tail_start = if t < ls { t } else { ls };
                    let mut goal_sat = false;
                    for k in tail_start..states.len() {
                        if eval_b(goal, &states[k], None, None, &sem.transitions)? {
                            goal_sat = true;
                            break;
                        }
                    }
                    if !goal_sat {
                        violated = true;
                        break 'outer;
                    }
                }
            }
        }
    }
    if !violated {
        return Err("lasso trace does not violate any liveness property of the independent semantics".to_string());
    }

    let has_fairness = !sem.justices.is_empty() || !sem.compassions.is_empty();
    let mut out = Vec::with_capacity(states.len());
    for (i, st) in states.iter().enumerate() {
        let tr_lbl = if i > 0 {
            let m = &matches[i - 1];
            if m.len() == 1 {
                Some(sem.transitions[m[0]].label.clone())
            } else if i - 1 >= ls && has_fairness {
                Some(sem.transitions[fair_choice[i - 1]].label.clone())
            } else {
                let lbls: Vec<&str> = m.iter().map(|&ti| sem.transitions[ti].label.as_str()).collect();
                Some(lbls.join(" | "))
            }
        } else {
            None
        };
        out.push(domain_state_json(sem, meta, st, i, i == ls, tr_lbl));
    }
    Ok(out)
}

fn format_domain_trace_b(
    sem: &BSemantics,
    meta: &[VarDisplayMeta],
    states: &[Vec<usize>],
    loop_start: Option<usize>,
) -> Result<Vec<Json>, String> {
    let mut out = Vec::with_capacity(states.len());
    for (i, st) in states.iter().enumerate() {
        let tr_lbl = if i > 0 {
            let mut fired = Vec::new();
            for t in &sem.transitions {
                if eval_b(&t.rel, &states[i - 1], Some(st), None, &sem.transitions)? {
                    fired.push(t.label.as_str());
                }
            }
            if fired.is_empty() {
                None
            } else {
                Some(fired.join(" | "))
            }
        } else {
            None
        };
        out.push(domain_state_json(
            sem,
            meta,
            st,
            i,
            loop_start == Some(i),
            tr_lbl,
        ));
    }
    Ok(out)
}

pub(crate) struct ReachabilityResult {
    pub(crate) explored_states: usize,
    pub(crate) truncated: bool,
    pub(crate) reached_wf_states: HashSet<String>,
    pub(crate) fired_actions: HashSet<String>,
}

pub(crate) fn explore_reachability_b(
    sem: &BSemantics,
    max_states: usize,
    timeout_s: f64,
    max_depth: Option<usize>,
    respect_bmc_horizon: bool,
) -> Result<ReachabilityResult, ExploreError> {
    let deadline = if timeout_s > 0.0 {
        Some(Instant::now() + Duration::from_secs_f64(timeout_s))
    } else {
        Some(Instant::now())
    };
    let bound = max_depth.or_else(|| {
        if respect_bmc_horizon && sem.mode == Mode::Bmc {
            Some(sem.horizon)
        } else {
            None
        }
    });

    let wf_idx = sem.vars.iter().position(|v| v.name == "wf_state");
    let mut seen: HashSet<Vec<usize>> = HashSet::new();
    let mut frontier: Vec<Vec<usize>> = Vec::new();
    let mut reached_wf_states: HashSet<String> = HashSet::new();
    let mut fired_actions: HashSet<String> = HashSet::new();
    let mut truncated = false;

    let mut record_wf = |st: &[usize]| {
        if let Some(wi) = wf_idx {
            if let Some(Val::Enum(ref s)) = sem.vars[wi].values.get(st[wi]) {
                reached_wf_states.insert(s.clone());
            }
        }
    };

    let res: Result<(), ExploreError> = (|| {
        let init_expr = fold(&BExpr::And(vec![sem.init.clone(), sem.assume.clone()]));
        for st in models(sem, &init_expr, Layer::Cur, max_states, deadline)? {
            if seen.contains(&st) {
                continue;
            }
            if seen.len() >= max_states {
                return Err(ExploreError::Budget(format!("more than {max_states} states")));
            }
            record_wf(&st);
            seen.insert(st.clone());
            frontier.push(st);
        }

        let mut depth = 0usize;
        while !frontier.is_empty() && bound.map_or(true, |b| depth < b) {
            depth += 1;
            check_deadline(deadline)?;
            let mut nxt: Vec<Vec<usize>> = Vec::new();
            for st in &frontier {
                check_deadline(deadline)?;
                for t in &sem.transitions {
                    let rel_sub = subst(&t.rel, Some(Layer::Cur), st);
                    for st2 in models(sem, &rel_sub, Layer::Next, max_states, deadline)? {
                        if !eval_b(&sem.assume, &st2, None, None, &sem.transitions)
                            .map_err(ExploreError::Tool)?
                        {
                            continue;
                        }
                        fired_actions.insert(t.name.clone());
                        if seen.contains(&st2) {
                            continue;
                        }
                        if seen.len() >= max_states {
                            return Err(ExploreError::Budget(format!("more than {max_states} states")));
                        }
                        record_wf(&st2);
                        seen.insert(st2.clone());
                        nxt.push(st2);
                    }
                }
            }
            frontier = nxt;
        }
        Ok(())
    })();

    if let Err(e) = res {
        match e {
            ExploreError::Budget(_) => truncated = true,
            ExploreError::Tool(_) => return Err(e),
        }
    }
    Ok(ReachabilityResult {
        explored_states: seen.len(),
        truncated,
        reached_wf_states,
        fired_actions,
    })
}

#[derive(Clone, Copy)]
pub(crate) enum ExplicitCheck {
    Completed {
        states: usize,
        status: &'static str,
        depth: Option<usize>,
    },
    Truncated(&'static str),
}

fn classify_budget_reason(msg: &str) -> &'static str {
    if msg.contains("timed out") {
        "timeout"
    } else if msg.contains("assignments") {
        "assignment_limit"
    } else {
        "state_limit"
    }
}

pub(crate) fn cross_check_explicit(
    pipe_res: &VerifyOutput,
    sem: &BSemantics,
    final_steps: usize,
    max_states: usize,
    timeout_s: Option<f64>,
) -> Result<ExplicitCheck, DeclRunErr> {
    let explore_mode = match sem.mode {
        Mode::Bmc => "explore",
        Mode::Induction => "explore_induction",
        Mode::Ltl | Mode::LtlComplete => "explore_ltl",
    };
    let timeout_ms = match timeout_s {
        None => None,
        Some(t) if !t.is_finite() => {
            if t.is_nan() || t.is_sign_positive() {
                None
            } else {
                Some(0)
            }
        }
        Some(t) if t > 0.0 => Some((t * 1000.0).min(u64::MAX as f64) as u64),
        Some(_) => Some(0),
    };
    let exp = match run_explore(sem, explore_mode, max_states, timeout_ms) {
        Ok(o) => o,
        Err(ExploreError::Budget(m)) => return Ok(ExplicitCheck::Truncated(classify_budget_reason(&m))),
        Err(ExploreError::Tool(m)) => return Err(DeclRunErr::Tool(m)),
    };

    let st = pipe_res.status;
    let pipe_depth = pipe_res.trace.as_ref().map(|t| t.len() - 1);

    let mismatch: Option<String> = match sem.mode {
        Mode::Bmc => {
            if (st == "VERIFIED" && exp.status == "VERIFIED")
                || (st == "VACUOUS" && exp.status == "VACUOUS")
            {
                None
            } else if st == "VIOLATION" && exp.status == "VIOLATION" {
                if pipe_depth != exp.depth {
                    Some(format!(
                        "shallowest violation depth differs (pipeline=step {pipe_depth:?}, explicit explore=step {:?})",
                        exp.depth
                    ))
                } else {
                    None
                }
            } else {
                Some(format!("declarative pipeline={st}, explicit explore={}", exp.status))
            }
        }
        Mode::Induction => {
            if (st == "VERIFIED" && exp.status == "VERIFIED")
                || (st == "VACUOUS" && exp.status == "VACUOUS")
            {
                None
            } else if st == "VIOLATION" && exp.status == "VIOLATION" {
                if pipe_depth != exp.depth {
                    Some(format!(
                        "shallowest violation depth differs (pipeline=step {pipe_depth:?}, explicit explore=step {:?})",
                        exp.depth
                    ))
                } else {
                    None
                }
            } else if st == "INCONCLUSIVE" {
                if exp.status == "VACUOUS" {
                    Some("declarative pipeline=INCONCLUSIVE, explicit explore=VACUOUS".to_string())
                } else if exp.status == "VIOLATION" && exp.depth.is_some_and(|d| d <= final_steps) {
                    Some(format!(
                        "k-induction reported INCONCLUSIVE at steps={final_steps} but explicit explore found VIOLATION at depth {}",
                        exp.depth.unwrap()
                    ))
                } else {
                    None
                }
            } else {
                Some(format!("declarative pipeline={st}, explicit explore={}", exp.status))
            }
        }
        Mode::Ltl | Mode::LtlComplete => {
            if st == "VACUOUS" {
                if pipe_res.phase == "sanity" && exp.status != "VACUOUS" {
                    Some(format!("declarative pipeline=VACUOUS (init), explicit explore={}", exp.status))
                } else {
                    None
                }
            } else if st == "VIOLATION" {
                if exp.status == "VIOLATION" {
                    None
                } else {
                    Some(format!("declarative pipeline=VIOLATION, explicit explore={}", exp.status))
                }
            } else if st == "INCONCLUSIVE" {
                if exp.status == "VACUOUS" {
                    Some("declarative pipeline=INCONCLUSIVE, explicit explore=VACUOUS".to_string())
                } else {
                    None
                }
            } else if st == "VERIFIED" {
                if sem.mode == Mode::LtlComplete && exp.status != "VERIFIED" {
                    Some(format!(
                        "declarative pipeline=VERIFIED (complete LTL), explicit explore={}",
                        exp.status
                    ))
                } else if exp.status == "VACUOUS" {
                    Some("declarative pipeline=VERIFIED (bounded LTL), explicit explore=VACUOUS".to_string())
                } else {
                    None
                }
            } else {
                Some(format!("unexpected status {st}"))
            }
        }
    };

    if let Some(m) = mismatch {
        return Err(DeclRunErr::DomainMismatch(m));
    }
    Ok(ExplicitCheck::Completed {
        states: exp.states,
        status: exp.status,
        depth: exp.depth,
    })
}

pub(crate) struct DeclFail {
    pub(crate) err: DeclRunErr,
    pub(crate) evidence: Option<Json>,
}

impl DeclFail {
    fn plain(err: DeclRunErr) -> Self {
        Self {
            err,
            evidence: None,
        }
    }

    fn with_evidence(err: DeclRunErr, evidence: Option<Json>) -> Self {
        Self { err, evidence }
    }
}

pub(crate) struct CheckMeta {
    pub(crate) decl_spec: DeclarativeSpec,
    pub(crate) sem_final: BSemantics,
    pub(crate) result_json: Json,
    pub(crate) status: String,
    pub(crate) detail: String,
    pub(crate) auto_steps_log: Vec<String>,
}

pub(crate) struct CheckParams<'a> {
    pub(crate) base_dir: Option<&'a Path>,
    pub(crate) source_name: Option<&'a str>,
    pub(crate) auto_steps: Option<usize>,
    pub(crate) require_reference: bool,
    pub(crate) reference_timeout_s: Option<f64>,
    pub(crate) max_states: usize,
    pub(crate) disabled_macros: HashSet<String>,
    pub(crate) expr_macro_overrides: HashMap<String, bool>,
    pub(crate) disabled_effect_macros: HashSet<String>,
    pub(crate) disabled_step_macros: HashSet<String>,
    pub(crate) neutralized_step_macros: HashSet<String>,
    pub(crate) include_xry: bool,
    pub(crate) include_evidence: bool,
}

impl Default for CheckParams<'_> {
    fn default() -> Self {
        Self {
            base_dir: None,
            source_name: None,
            auto_steps: None,
            require_reference: false,
            reference_timeout_s: Some(60.0),
            max_states: DEFAULT_EXPLICIT_MAX_STATES,
            disabled_macros: HashSet::new(),
            expr_macro_overrides: HashMap::new(),
            disabled_effect_macros: HashSet::new(),
            disabled_step_macros: HashSet::new(),
            neutralized_step_macros: HashSet::new(),
            include_xry: false,
            include_evidence: false,
        }
    }
}

pub(crate) fn verify_one_decl(
    cfg: &SolverConfig,
    schema: &DeclarativeSchema,
    spec_text: &str,
    params: &CheckParams<'_>,
) -> Result<CheckMeta, DeclRunErr> {
    verify_one_decl_with_evidence(cfg, schema, spec_text, params).map_err(|f| f.err)
}

pub(crate) fn verify_one_decl_with_evidence(
    cfg: &SolverConfig,
    schema: &DeclarativeSchema,
    spec_text: &str,
    params: &CheckParams<'_>,
) -> Result<CheckMeta, DeclFail> {
    let popts = ParseOptions {
        base_dir: params.base_dir,
        source_name: params.source_name,
        disabled_macros: params.disabled_macros.clone(),
        expr_macro_overrides: params.expr_macro_overrides.clone(),
        disabled_effect_macros: params.disabled_effect_macros.clone(),
        disabled_step_macros: params.disabled_step_macros.clone(),
        neutralized_step_macros: params.neutralized_step_macros.clone(),
        needs_steps: false,
    };
    let mut decl_spec = match parse_declarative_spec(schema, spec_text, &popts) {
        Ok(s) => s,
        Err(e) => {
            let ev = params.include_evidence.then(|| {
                decl_evidence(
                    "failed",
                    &DeclTvEvidence::NotRun,
                    false,
                    None,
                    None,
                    None,
                    false,
                    false,
                    &ExplicitOutcome::NotRun,
                )
            });
            return Err(DeclFail::with_evidence(DeclRunErr::from_decl(e), ev));
        }
    };
    let src_label = params.source_name.unwrap_or("<spec>");

    if let Some(auto_steps) = params.auto_steps {
        if decl_spec.mode != "ltl_complete" && decl_spec.mode != "induction" {
            let ev = params.include_evidence.then(|| {
                decl_evidence(
                    "executed",
                    &DeclTvEvidence::NotRun,
                    false,
                    None,
                    Some(&decl_spec),
                    None,
                    false,
                    false,
                    &ExplicitOutcome::NotRun,
                )
            });
            return Err(DeclFail::with_evidence(
                DeclRunErr::Tool(
                    "--auto-steps is only supported for `mode induction` and `mode ltl_complete`"
                        .to_string(),
                ),
                ev,
            ));
        }
        let start_st = decl_spec.steps.max(if decl_spec.mode == "ltl_complete" { 1 } else { 0 });
        if auto_steps < start_st {
            let ev = params.include_evidence.then(|| {
                decl_evidence(
                    "executed",
                    &DeclTvEvidence::NotRun,
                    false,
                    None,
                    Some(&decl_spec),
                    None,
                    false,
                    false,
                    &ExplicitOutcome::NotRun,
                )
            });
            return Err(DeclFail::with_evidence(
                DeclRunErr::Tool(format!(
                    "--auto-steps ({auto_steps}) must be >= starting steps ({start_st})"
                )),
                ev,
            ));
        }
    }

    let lowering_fail = |err: DeclRunErr, decl: &DeclarativeSpec| -> DeclFail {
        let ev = params.include_evidence.then(|| {
            decl_evidence(
                "executed",
                &DeclTvEvidence::LoweringError,
                false,
                None,
                Some(decl),
                None,
                false,
                false,
                &ExplicitOutcome::NotRun,
            )
        });
        DeclFail::with_evidence(err, ev)
    };
    let mut xry_text = emit_xry_checked(&decl_spec)
        .map_err(|e| lowering_fail(DeclRunErr::from_decl(e), &decl_spec))?;
    let parsed_xry = parse_xry_spec(&xry_text)
        .map_err(|m| lowering_fail(DeclRunErr::Spec(m), &decl_spec))?;
    let sem_obj = build_semantics(&decl_spec)
        .map_err(|e| lowering_fail(DeclRunErr::from_decl(e), &decl_spec))?;
    let (mut sem_base, display_meta) = sem_object_to_tv(&sem_obj)
        .map_err(|m| lowering_fail(DeclRunErr::Tool(m), &decl_spec))?;

    let tv_res = match validate_translation(cfg, &sem_base, &parsed_xry) {
        Ok(res) => res,
        Err(e) => {
            let err = match e {
                crate::solver::SolveError::Solver(m) => DeclRunErr::Solver(m),
                crate::solver::SolveError::Tool(m) => DeclRunErr::Tool(m),
            };
            let ev = params.include_evidence.then(|| {
                decl_evidence(
                    "executed",
                    &DeclTvEvidence::Error {
                        obligations_checked: 0,
                        kernel_rejected: false,
                    },
                    false,
                    Some(&parsed_xry),
                    Some(&decl_spec),
                    None,
                    false,
                    false,
                    &ExplicitOutcome::NotRun,
                )
            });
            return Err(DeclFail::with_evidence(err, ev));
        }
    };
    let tv_ev = match tv_res.status {
        "PASS" => DeclTvEvidence::Pass {
            obligations_checked: tv_res.obligations_checked(),
        },
        "FAIL" => {
            let ev_fail = DeclTvEvidence::Fail {
                obligations_checked: tv_res.obligations_checked(),
            };
            let ev = params.include_evidence.then(|| {
                decl_evidence(
                    "executed",
                    &ev_fail,
                    false,
                    Some(&parsed_xry),
                    Some(&decl_spec),
                    None,
                    false,
                    false,
                    &ExplicitOutcome::NotRun,
                )
            });
            return Err(DeclFail::with_evidence(
                DeclRunErr::DomainMismatch(format!(
                    "DOMAIN MISMATCH: 1-step translation validation failed on {src_label} (declarative domain '{}'): {}",
                    schema.name, tv_res.reason
                )),
                ev,
            ));
        }
        // Declarative `.xry` lowering never introduces auxiliary state or action references
        // outside action/fairness directives, so NOT_APPLICABLE is unreachable under valid
        // lowering; keep it as a non-verdict tool error matching `declarative_semantics.py`.
        "NOT_APPLICABLE" => {
            let ev = params.include_evidence.then(|| {
                decl_evidence(
                    "executed",
                    &DeclTvEvidence::NotApplicable,
                    false,
                    Some(&parsed_xry),
                    Some(&decl_spec),
                    None,
                    false,
                    false,
                    &ExplicitOutcome::NotRun,
                )
            });
            return Err(DeclFail::with_evidence(
                DeclRunErr::Tool(format!(
                    "translation validation not applicable on {src_label} (declarative specs require 1-step TV PASS): {}",
                    tv_res.reason
                )),
                ev,
            ));
        }
        _ => {
            let ev_err = DeclTvEvidence::Error {
                obligations_checked: tv_res.obligations_checked(),
                kernel_rejected: tv_res.has_rejected(),
            };
            let ev = params.include_evidence.then(|| {
                decl_evidence(
                    "executed",
                    &ev_err,
                    false,
                    Some(&parsed_xry),
                    Some(&decl_spec),
                    None,
                    false,
                    false,
                    &ExplicitOutcome::NotRun,
                )
            });
            return Err(DeclFail::with_evidence(
                DeclRunErr::Tool(format!(
                    "translation validation did not complete on {src_label}: {}",
                    tv_res.reason
                )),
                ev,
            ));
        }
    };
    let tv_summary = tv_res.summary();

    let mut auto_steps_log: Vec<String> = Vec::new();
    let mut final_xry = parsed_xry.clone();
    let (mut pipe_res, final_steps) = if let Some(auto_steps) = params.auto_steps {
        let start_st = decl_spec.steps.max(if decl_spec.mode == "ltl_complete" { 1 } else { 0 });
        let mut last_res: Option<VerifyOutput> = None;
        let mut last_st = start_st;
        for cur in start_st..=auto_steps {
            last_st = cur;
            let mut stepped = parsed_xry.clone();
            stepped.steps = cur;
            let mut r = match verify_spec(cfg, &stepped) {
                Ok(r) => r,
                Err(e) => {
                    let err = match e {
                        crate::solver::SolveError::Solver(m) => DeclRunErr::Solver(m),
                        crate::solver::SolveError::Tool(m) => DeclRunErr::Tool(m),
                    };
                    let ev = params.include_evidence.then(|| {
                        decl_evidence(
                            "executed",
                            &tv_ev,
                            true,
                            Some(&stepped),
                            Some(&decl_spec),
                            None,
                            true,
                            false,
                            &ExplicitOutcome::NotRun,
                        )
                    });
                    return Err(DeclFail::with_evidence(err, ev));
                }
            };
            if r.status == "VERIFIED" && decl_spec.mode == "induction" {
                r.detail = format!("{} at steps={cur} (--auto-steps)", r.detail);
            }
            let retry = (r.status == "INCONCLUSIVE" || (r.status == "VACUOUS" && r.phase == "fair_run"))
                && cur < auto_steps;
            if retry {
                auto_steps_log.push(format!(
                    "[xiryu] steps={cur}: {} ({}), trying steps={}...",
                    r.status, r.phase, cur + 1
                ));
            }
            last_res = Some(r);
            if !retry {
                break;
            }
        }
        if last_st != decl_spec.steps {
            decl_spec.steps = last_st;
            xry_text = emit_xry_checked(&decl_spec)
                .map_err(|e| lowering_fail(DeclRunErr::from_decl(e), &decl_spec))?;
            final_xry.steps = last_st;
        }
        (last_res.unwrap(), last_st)
    } else {
        let r = match verify_spec(cfg, &parsed_xry) {
            Ok(r) => r,
            Err(e) => {
                let err = match e {
                    crate::solver::SolveError::Solver(m) => DeclRunErr::Solver(m),
                    crate::solver::SolveError::Tool(m) => DeclRunErr::Tool(m),
                };
                let ev = params.include_evidence.then(|| {
                    decl_evidence(
                        "executed",
                        &tv_ev,
                        true,
                        Some(&parsed_xry),
                        Some(&decl_spec),
                        None,
                        true,
                        false,
                        &ExplicitOutcome::NotRun,
                    )
                });
                return Err(DeclFail::with_evidence(err, ev));
            }
        };
        (r, decl_spec.steps)
    };

    sem_base.horizon = final_steps;

    let translator_trace_kind = crate::cli::check_json::trace_kind(pipe_res.status, &pipe_res.phase);
    let build_res_json = |status: &str,
                          mode_s: &str,
                          phase: &str,
                          detail: &str,
                          trace_j: Json,
                          loop_j: Json,
                          witness: Option<Vec<Json>>,
                          witness_title: Option<&str>,
                          assurance: &str,
                          ev: Option<Json>|
     -> Json {
        let mut pairs = vec![
            ("status".to_string(), Json::Str(status.to_string())),
            ("mode".to_string(), Json::Str(mode_s.to_string())),
            ("phase".to_string(), Json::Str(phase.to_string())),
            // Effective `steps` bound actually checked (after --auto-steps); drives the Scope line.
            ("steps".to_string(), Json::Int(final_steps as i64)),
            ("detail".to_string(), Json::Str(detail.to_string())),
            ("translator_trace".to_string(), trace_j),
            (
                "translator_trace_kind".to_string(),
                Json::Str(translator_trace_kind.to_string()),
            ),
            ("translator_loop_start".to_string(), loop_j),
            (
                "reference_witness".to_string(),
                witness.map(Json::Array).unwrap_or(Json::Null),
            ),
            (
                "witness_title".to_string(),
                witness_title
                    .map(|s| Json::Str(s.to_string()))
                    .unwrap_or(Json::Null),
            ),
            ("assurance".to_string(), Json::Str(assurance.to_string())),
            ("tv_status".to_string(), Json::Str(tv_res.status.to_string())),
            (
                "used_macros".to_string(),
                Json::Array(decl_spec.used_macros.iter().cloned().map(Json::Str).collect()),
            ),
            (
                "used_expr_macros".to_string(),
                Json::Array(
                    decl_spec
                        .used_expr_macros
                        .iter()
                        .cloned()
                        .map(Json::Str)
                        .collect(),
                ),
            ),
            (
                "used_effect_macros".to_string(),
                Json::Array(
                    decl_spec
                        .used_effect_macros
                        .iter()
                        .cloned()
                        .map(Json::Str)
                        .collect(),
                ),
            ),
            (
                "used_step_macros".to_string(),
                Json::Array(
                    decl_spec
                        .used_step_macros
                        .iter()
                        .cloned()
                        .map(Json::Str)
                        .collect(),
                ),
            ),
            (
                "auto_steps_log".to_string(),
                Json::Array(auto_steps_log.iter().cloned().map(Json::Str).collect()),
            ),
        ];
        if params.include_xry {
            pairs.push(("xry".to_string(), Json::Str(xry_text.clone())));
        }
        if let Some(ev_json) = ev {
            pairs.push(("evidence".to_string(), ev_json));
        }
        Json::Object(pairs)
    };

    let raw_v_json = pipe_res.to_json(&parsed_xry);
    let trace_j = raw_v_json.get("trace").cloned().unwrap_or(Json::Null);
    let loop_j = raw_v_json.get("loop_start").cloned().unwrap_or(Json::Null);

    if pipe_res.status == "REJECTED" {
        let ev = params.include_evidence.then(|| {
            decl_evidence(
                "executed",
                &tv_ev,
                true,
                Some(&final_xry),
                Some(&decl_spec),
                Some(&pipe_res),
                false,
                false,
                &ExplicitOutcome::NotRun,
            )
        });
        let j = build_res_json(
            pipe_res.status,
            &decl_spec.mode,
            &pipe_res.phase,
            &pipe_res.detail,
            trace_j,
            loop_j,
            None,
            None,
            "none",
            ev,
        );
        return Ok(CheckMeta {
            decl_spec,
            sem_final: sem_base,
            result_json: j,
            status: pipe_res.status.to_string(),
            detail: pipe_res.detail,
            auto_steps_log,
        });
    }

    let mut witness: Option<Vec<Json>> = None;
    let mut witness_title: Option<&'static str> = None;
    let mut semantics_replayed = false;
    let replay_fail = |msg: String| -> DeclFail {
        let ev = params.include_evidence.then(|| {
            decl_evidence(
                "executed",
                &tv_ev,
                true,
                Some(&final_xry),
                Some(&decl_spec),
                Some(&pipe_res),
                true,
                false,
                &ExplicitOutcome::NotRun,
            )
        });
        DeclFail::with_evidence(DeclRunErr::Tool(msg), ev)
    };
    if pipe_res.status == "VIOLATION" {
        let Some(ref tr) = pipe_res.trace else {
            return Err(replay_fail(format!(
                "internal error: VIOLATION without trace on {src_label}"
            )));
        };
        let states = map_trace_to_sem_indices(&parsed_xry, &sem_base, tr).map_err(|e| {
            replay_fail(format!(
                "failed to replay counterexample against domain semantics: {e}"
            ))
        })?;
        if decl_spec.mode == "ltl" || decl_spec.mode == "ltl_complete" {
            witness = Some(
                replay_lasso_b(&sem_base, &display_meta, &states, pipe_res.loop_start).map_err(|e| {
                    replay_fail(format!(
                        "failed to replay counterexample against domain semantics: {e}"
                    ))
                })?,
            );
            witness_title = Some("Counterexample lasso (confirmed in domain terms):");
        } else {
            witness = Some(replay_trace_b(&sem_base, &display_meta, &states).map_err(|e| {
                replay_fail(format!(
                    "failed to replay counterexample against domain semantics: {e}"
                ))
            })?);
            witness_title = Some("Counterexample (confirmed in domain terms):");
        }
        semantics_replayed = true;
    } else if pipe_res.status == "INCONCLUSIVE" {
        if let Some(ref tr) = pipe_res.trace {
            let states = map_trace_to_sem_indices(&parsed_xry, &sem_base, tr)
                .map_err(replay_fail)?;
            witness = Some(
                format_domain_trace_b(&sem_base, &display_meta, &states, pipe_res.loop_start)
                    .map_err(replay_fail)?,
            );
            witness_title = Some(if pipe_res.phase == "ltl_completeness" {
                COMPLETENESS_TITLE
            } else {
                CTI_TITLE
            });
        }
    }

    let exp = match cross_check_explicit(
        &pipe_res,
        &sem_base,
        final_steps,
        params.max_states,
        params.reference_timeout_s,
    ) {
        Ok(x) => x,
        Err(e) => {
            let (err, exp_out) = match e {
                DeclRunErr::DomainMismatch(m) => (
                    DeclRunErr::DomainMismatch(format!(
                        "DOMAIN MISMATCH on {src_label} (declarative domain '{}'): {m}",
                        schema.name
                    )),
                    ExplicitOutcome::Mismatch,
                ),
                other => (other, ExplicitOutcome::Error),
            };
            let ev = params.include_evidence.then(|| {
                decl_evidence(
                    "executed",
                    &tv_ev,
                    true,
                    Some(&final_xry),
                    Some(&decl_spec),
                    Some(&pipe_res),
                    false,
                    semantics_replayed,
                    &exp_out,
                )
            });
            return Err(DeclFail::with_evidence(err, ev));
        }
    };

    let is_verdict = pipe_res.status == "VERIFIED" || pipe_res.status == "VIOLATION";
    let (exp_states, exp_status, _exp_depth) = match exp {
        ExplicitCheck::Truncated(cutoff_reason) => {
            let ev = params.include_evidence.then(|| {
                decl_evidence(
                    "executed",
                    &tv_ev,
                    true,
                    Some(&final_xry),
                    Some(&decl_spec),
                    Some(&pipe_res),
                    false,
                    semantics_replayed,
                    &ExplicitOutcome::Truncated {
                        reason: cutoff_reason,
                        forced_no_verdict: params.require_reference,
                    },
                )
            });
            if params.require_reference {
                let tout_str = match params.reference_timeout_s {
                    Some(t) => format!("{t}s"),
                    None => "infs".to_string(),
                };
                let detail = format!(
                    "explicit search exceeded budget (max_states={}, timeout={tout_str}) under --require-reference; pipeline said {}; 1-step TV passed ({tv_summary})",
                    params.max_states, pipe_res.status
                );
                let j = build_res_json(
                    "INCONCLUSIVE",
                    &decl_spec.mode,
                    "explicit_budget",
                    &detail,
                    trace_j,
                    loop_j,
                    None,
                    None,
                    "none",
                    ev,
                );
                return Ok(CheckMeta {
                    decl_spec,
                    sem_final: sem_base,
                    result_json: j,
                    status: "INCONCLUSIVE".to_string(),
                    detail,
                    auto_steps_log,
                });
            }
            let (assurance, exp_note) = if is_verdict {
                (
                    "declarative_tv",
                    format!("explicit search skipped (over budget; {tv_summary})"),
                )
            } else {
                (
                    "none",
                    format!("explicit search skipped (over budget; 1-step TV passed; {tv_summary})"),
                )
            };
            let detail = if pipe_res.detail.is_empty() {
                exp_note
            } else {
                format!("{}; {exp_note}", pipe_res.detail)
            };
            let j = build_res_json(
                pipe_res.status,
                &decl_spec.mode,
                &pipe_res.phase,
                &detail,
                trace_j,
                loop_j,
                witness,
                witness_title,
                assurance,
                ev,
            );
            return Ok(CheckMeta {
                decl_spec,
                sem_final: sem_base,
                result_json: j,
                status: pipe_res.status.to_string(),
                detail,
                auto_steps_log,
            });
        }
        ExplicitCheck::Completed {
            states,
            status,
            depth,
        } => (states, status, depth),
    };

    let is_beyond_bound =
        decl_spec.mode == "ltl" && exp_status == "VIOLATION" && pipe_res.status == "VERIFIED";
    let exp_done_ev = params.include_evidence.then(|| {
        decl_evidence(
            "executed",
            &tv_ev,
            true,
            Some(&final_xry),
            Some(&decl_spec),
            Some(&pipe_res),
            false,
            semantics_replayed,
            &ExplicitOutcome::Completed {
                states: exp_states,
                verdict: exp_status,
                beyond_bound: is_beyond_bound,
            },
        )
    });

    if is_beyond_bound {
        let detail = format!(
            "NO LASSO WITHIN {final_steps} STEPS (bounded LTL), but explicit search found an infinite fair counterexample beyond this bound ({exp_states} states); increase `{}` or use `mode ltl_complete`; 1-step TV passed ({tv_summary})",
            schema.keywords["steps"]
        );
        let j = build_res_json(
            "INCONCLUSIVE",
            &decl_spec.mode,
            "bounded_ltl_beyond_bound",
            &detail,
            trace_j,
            loop_j,
            None,
            None,
            "none",
            exp_done_ev,
        );
        return Ok(CheckMeta {
            decl_spec,
            sem_final: sem_base,
            result_json: j,
            status: "INCONCLUSIVE".to_string(),
            detail,
            auto_steps_log,
        });
    }

    let (assurance, exp_note) =
        if pipe_res.status == "VACUOUS" && pipe_res.phase == "fair_run" && exp_status != "VACUOUS" {
            (
                "none",
                format!(
                    "no fair lasso of exact length {final_steps} (explicit search ran over {exp_states} states and found fair cycles at another period; 1-step TV passed; {tv_summary})"
                ),
            )
        } else if !is_verdict {
            let note = if pipe_res.status == "VACUOUS" {
                format!("cross-checked by explicit search ({exp_states} states); 1-step TV passed ({tv_summary})")
            } else {
                format!(
                    "explicit search ran ({exp_states} states, reported {exp_status}); 1-step TV passed ({tv_summary})"
                )
            };
            ("none", note)
        } else {
            (
                "declarative_tv_explore",
                format!("cross-checked by explicit search ({exp_states} states); 1-step TV passed ({tv_summary})"),
            )
        };

    pipe_res.detail = if pipe_res.detail.is_empty() {
        exp_note
    } else {
        format!("{}; {exp_note}", pipe_res.detail)
    };
    let final_detail = pipe_res.detail.clone();
    let j = build_res_json(
        pipe_res.status,
        &decl_spec.mode,
        &pipe_res.phase,
        &final_detail,
        trace_j,
        loop_j,
        witness,
        witness_title,
        assurance,
        exp_done_ev,
    );
    Ok(CheckMeta {
        decl_spec,
        sem_final: sem_base,
        result_json: j,
        status: pipe_res.status.to_string(),
        detail: final_detail,
        auto_steps_log,
    })
}

fn parse_string_set(j: Option<&Json>) -> Result<HashSet<String>, DeclRunErr> {
    let Some(val) = j else {
        return Ok(HashSet::new());
    };
    if matches!(val, Json::Null) {
        return Ok(HashSet::new());
    }
    let arr = val
        .as_array()
        .ok_or_else(|| DeclRunErr::Tool("expected string array".to_string()))?;
    let mut out = HashSet::with_capacity(arr.len());
    for item in arr {
        let s = item
            .as_str()
            .ok_or_else(|| DeclRunErr::Tool("expected string entry in array".to_string()))?;
        out.insert(s.to_string());
    }
    Ok(out)
}

fn parse_bool_map(j: Option<&Json>) -> Result<HashMap<String, bool>, DeclRunErr> {
    let Some(val) = j else {
        return Ok(HashMap::new());
    };
    if matches!(val, Json::Null) {
        return Ok(HashMap::new());
    }
    let Json::Object(entries) = val else {
        return Err(DeclRunErr::Tool("expected object for expr_macro_overrides".to_string()));
    };
    let mut out = HashMap::with_capacity(entries.len());
    for (k, v) in entries {
        let b = v
            .as_bool()
            .ok_or_else(|| DeclRunErr::Tool("expr_macro_overrides values must be bool".to_string()))?;
        out.insert(k.clone(), b);
    }
    Ok(out)
}

pub(crate) fn load_schema_from_payload(payload: &Json) -> Result<DeclarativeSchema, DeclRunErr> {
    let source = payload
        .get("schema_source")
        .and_then(Json::as_str)
        .ok_or_else(|| DeclRunErr::Tool("missing 'schema_source'".to_string()))?;
    let templates_dir = payload
        .get("templates_dir")
        .and_then(Json::as_str)
        .map(PathBuf::from);
    load_declarative_schema_from_source(source, None, templates_dir.as_deref())
        .map_err(DeclRunErr::from_decl)
}

pub fn handle_decl_schema(payload: &Json) -> Json {
    match load_schema_from_payload(payload) {
        Ok(s) => metadata::schema(&s),
        // A malformed clause in a schema macro is a schema error at this boundary.
        Err(DeclRunErr::Spec(m)) => DeclRunErr::Schema(m).to_json_pair().1,
        Err(e) => e.to_json_pair().1,
    }
}

/// Compile a declarative `.dsl` spec into Path A `.xry` and Path B Python `semantics` JSON.
pub fn handle_decl_compile(payload: &Json) -> (bool, Json) {
    let res: Result<Json, DeclRunErr> = (|| {
        let schema = load_schema_from_payload(payload)?;
        let spec_text = payload
            .get("spec_text")
            .and_then(Json::as_str)
            .ok_or_else(|| DeclRunErr::Tool("missing 'spec_text'".to_string()))?;
        let base_dir = payload.get("base_dir").and_then(Json::as_str).map(PathBuf::from);
        let source_name = payload.get("source_name").and_then(Json::as_str);
        let disabled_macros = parse_string_set(payload.get("disabled_macros"))?;
        let expr_macro_overrides = parse_bool_map(payload.get("expr_macro_overrides"))?;
        let disabled_effect_macros = parse_string_set(payload.get("disabled_effect_macros"))?;

        let opts = ParseOptions {
            base_dir: base_dir.as_deref(),
            source_name,
            disabled_macros,
            expr_macro_overrides,
            disabled_effect_macros,
            disabled_step_macros: HashSet::new(),
            neutralized_step_macros: HashSet::new(),
            needs_steps: false,
        };
        let decl_spec = parse_declarative_spec(&schema, spec_text, &opts).map_err(DeclRunErr::from_decl)?;
        let xry = emit_xry_checked(&decl_spec).map_err(DeclRunErr::from_decl)?;
        let sem_obj = build_semantics(&decl_spec).map_err(DeclRunErr::from_decl)?;
        let sem_json = parse_json(&sem_obj.to_python_json()).map_err(DeclRunErr::Tool)?;

        let metadata = (payload.get("include_metadata").and_then(Json::as_bool) == Some(true))
            .then(|| metadata::spec(&decl_spec));
        let mut fields = vec![
            ("ok".to_string(), Json::Bool(true)),
            ("xry".to_string(), Json::Str(xry)),
            ("semantics".to_string(), sem_json),
            ("mode".to_string(), Json::Str(decl_spec.mode)),
            ("steps".to_string(), Json::Int(decl_spec.steps as i64)),
            (
                "used_macros".to_string(),
                Json::Array(decl_spec.used_macros.into_iter().map(Json::Str).collect()),
            ),
            (
                "used_expr_macros".to_string(),
                Json::Array(
                    decl_spec
                        .used_expr_macros
                        .into_iter()
                        .map(Json::Str)
                        .collect(),
                ),
            ),
            (
                "used_effect_macros".to_string(),
                Json::Array(
                    decl_spec
                        .used_effect_macros
                        .into_iter()
                        .map(Json::Str)
                        .collect(),
                ),
            ),
            (
                "used_step_macros".to_string(),
                Json::Array(
                    decl_spec
                        .used_step_macros
                        .into_iter()
                        .map(Json::Str)
                        .collect(),
                ),
            ),
        ];
        if let Some(m) = metadata {
            fields.push(("metadata".into(), m));
        }
        Ok(Json::Object(fields))
    })();
    match res {
        Ok(j) => (true, j),
        // Preserve XryLimitError for the Python adapter, just as spec-ir does.
        Err(DeclRunErr::Spec(m))
            if payload.get("include_metadata").and_then(Json::as_bool) == Some(true)
                && m.contains("Expression nesting depth ") =>
        {
            DeclRunErr::Limit(m).to_json_pair()
        }
        Err(e) => e.to_json_pair(),
    }
}

/// Full declarative single-spec check (`_verify_one_declarative`).
pub fn handle_decl_check(cfg: &SolverConfig, payload: &Json) -> (bool, Json) {
    let include_evidence = payload
        .get("include_evidence")
        .and_then(Json::as_bool)
        .unwrap_or(false);
    let mut extracted_frontend_origins: Vec<String> = Vec::new();
    let res: Result<Json, DeclFail> = (|| -> Result<Json, DeclFail> {
        if !cfg.skip_protocol_check {
            verify_kernel_protocol(&cfg.kernel).map_err(|e| match e {
                crate::solver::SolveError::Solver(m) => DeclRunErr::Solver(m),
                crate::solver::SolveError::Tool(m) => DeclRunErr::Tool(m),
            })?;
        }
        let schema = load_schema_from_payload(payload)?;
        let spec_text = payload
            .get("spec_text")
            .and_then(Json::as_str)
            .ok_or_else(|| DeclRunErr::Tool("missing 'spec_text'".to_string()))?;
        let base_dir = payload.get("base_dir").and_then(Json::as_str).map(PathBuf::from);
        let source_name = payload.get("source_name").and_then(Json::as_str);
        let auto_steps = match payload.get("auto_steps") {
            None | Some(Json::Null) => None,
            Some(Json::Int(n)) if *n >= 0 => Some(*n as usize),
            Some(_) => {
                return Err(DeclRunErr::Tool(
                    "--auto-steps must be a non-negative integer".to_string(),
                )
                .into())
            }
        };
        let require_reference = payload
            .get("require_reference")
            .and_then(Json::as_bool)
            .unwrap_or(false);
        let reference_timeout_s = match payload.get("reference_timeout_s") {
            None => Some(60.0),
            Some(Json::Null) => None,
            Some(Json::Float(f)) => {
                if f.is_nan() || *f < 0.0 {
                    return Err(DeclRunErr::Tool(
                        "--reference-timeout must be a non-negative number (not NaN)".to_string(),
                    )
                    .into());
                }
                if !f.is_finite() {
                    None
                } else {
                    Some(*f)
                }
            }
            Some(Json::Int(n)) => {
                if *n < 0 {
                    return Err(DeclRunErr::Tool(
                        "--reference-timeout must be a non-negative number (not NaN)".to_string(),
                    )
                    .into());
                }
                Some(*n as f64)
            }
            Some(_) => {
                return Err(DeclRunErr::Tool(
                    "invalid 'reference_timeout_s' (expected float or null)".to_string(),
                )
                .into())
            }
        };
        let max_states = match payload.get("max_states") {
            None | Some(Json::Null) => DEFAULT_EXPLICIT_MAX_STATES,
            Some(Json::Int(n)) if *n >= 0 => *n as usize,
            Some(_) => {
                return Err(DeclRunErr::Tool(
                    "--max-states must be a non-negative integer".to_string(),
                )
                .into())
            }
        };
        let include_xry = payload
            .get("include_xry")
            .and_then(Json::as_bool)
            .unwrap_or(false);

        let params = CheckParams {
            base_dir: base_dir.as_deref(),
            source_name,
            auto_steps,
            require_reference,
            reference_timeout_s,
            max_states,
            disabled_macros: parse_string_set(payload.get("disabled_macros"))?,
            expr_macro_overrides: parse_bool_map(payload.get("expr_macro_overrides"))?,
            disabled_effect_macros: parse_string_set(payload.get("disabled_effect_macros"))?,
            disabled_step_macros: HashSet::new(),
            neutralized_step_macros: HashSet::new(),
            include_xry,
            include_evidence,
        };
        let has_macro_overrides = !params.disabled_macros.is_empty()
            || !params.expr_macro_overrides.is_empty()
            || !params.disabled_effect_macros.is_empty();
        let spec_annotations = match crate::annotations::read_dsl_annotations(
            spec_text,
            &schema,
            base_dir.as_deref(),
            source_name,
        ) {
            Ok(anns) => Some(anns),
            Err(crate::annotations::DslAnnotationError::Annotation(ae)) => {
                let ev = include_evidence.then(|| {
                    decl_evidence(
                        "failed",
                        &DeclTvEvidence::NotRun,
                        false,
                        None,
                        None,
                        None,
                        false,
                        false,
                        &ExplicitOutcome::NotRun,
                    )
                });
                return Err(DeclFail::with_evidence(
                    DeclRunErr::Annotation(ae.to_string()),
                    ev,
                ));
            }
            Err(crate::annotations::DslAnnotationError::Spec(_)) if has_macro_overrides => None,
            Err(crate::annotations::DslAnnotationError::Spec(se)) => {
                let ev = include_evidence.then(|| {
                    decl_evidence(
                        "failed",
                        &DeclTvEvidence::NotRun,
                        false,
                        None,
                        None,
                        None,
                        false,
                        false,
                        &ExplicitOutcome::NotRun,
                    )
                });
                return Err(DeclFail::with_evidence(DeclRunErr::from_decl(se), ev));
            }
        };
        if let Some(ref anns) = spec_annotations {
            use crate::meta_origin_impl::DefaultMetaOriginPolicy;
            use crate::meta_origin_spec::MetaOriginPolicy;
            let extracted = DefaultMetaOriginPolicy
                .extract_spec_origin(anns)
                .map_err(|e| DeclRunErr::Annotation(e.to_string()))?;
            extracted_frontend_origins = extracted.frontend_origins;
        }
        let mut meta = verify_one_decl_with_evidence(cfg, &schema, spec_text, &params)?;
        if !extracted_frontend_origins.is_empty() {
            if let Json::Object(ref mut pairs) = meta.result_json {
                pairs.push((
                    "frontend_origins".to_string(),
                    Json::Array(
                        extracted_frontend_origins
                            .iter()
                            .cloned()
                            .map(Json::Str)
                            .collect(),
                    ),
                ));
            }
        }
        if include_evidence {
            let spec_sha = crate::sha256::sha256_hex(spec_text.as_bytes());
            let code_refs = spec_annotations
                .as_ref()
                .map(crate::evidence::extract_code_refs)
                .unwrap_or_default();
            let status = meta
                .result_json
                .get("status")
                .and_then(Json::as_str)
                .unwrap_or("ERROR")
                .to_owned();
            let mode = meta
                .result_json
                .get("mode")
                .and_then(Json::as_str)
                .map(str::to_owned);
            let steps = meta.decl_spec.steps;
            if let Json::Object(ref mut pairs) = meta.result_json {
                if let Some((_, ev)) = pairs.iter_mut().find(|(k, _)| k == "evidence") {
                    crate::evidence::attach_bridge_metadata(
                        ev,
                        &status,
                        mode.as_deref(),
                        Some(steps),
                        Some(&spec_sha),
                        &code_refs,
                    );
                    crate::evidence::apply_frontend_origins(ev, &extracted_frontend_origins);
                }
            }
        }
        Ok(meta.result_json)
    })();
    match res {
        Ok(j) => (true, j),
        Err(fail) => {
            let ev = fail.evidence.or_else(|| {
                (include_evidence && !matches!(fail.err, DeclRunErr::Schema(_))).then(|| {
                    decl_evidence(
                        "not_run",
                        &DeclTvEvidence::NotRun,
                        false,
                        None,
                        None,
                        None,
                        true,
                        false,
                        &ExplicitOutcome::NotRun,
                    )
                })
            });
            let (ok, mut resp) = fail.err.to_json_pair();
            if !extracted_frontend_origins.is_empty() {
                if let Json::Object(ref mut pairs) = resp {
                    if !pairs.iter().any(|(k, _)| k == "frontend_origins") {
                        pairs.push((
                            "frontend_origins".to_string(),
                            Json::Array(
                                extracted_frontend_origins
                                    .iter()
                                    .cloned()
                                    .map(Json::Str)
                                    .collect(),
                            ),
                        ));
                    }
                }
            }
            if let (Json::Object(ref mut pairs), Some(mut ev)) = (&mut resp, ev) {
                let status_label = match fail.err {
                    DeclRunErr::Spec(_) => "SPEC ERROR",
                    DeclRunErr::Annotation(_) => "ANNOTATION ERROR",
                    DeclRunErr::DomainMismatch(_) => "DOMAIN MISMATCH",
                    _ => "ERROR",
                };
                let spec_sha = payload
                    .get("spec_text")
                    .and_then(Json::as_str)
                    .map(|t| crate::sha256::sha256_hex(t.as_bytes()));
                crate::evidence::attach_bridge_metadata(
                    &mut ev,
                    status_label,
                    None,
                    None,
                    spec_sha.as_deref(),
                    &[],
                );
                crate::evidence::apply_frontend_origins(&mut ev, &extracted_frontend_origins);
                pairs.push(("evidence".to_string(), ev));
            }
            (ok, resp)
        }
    }
}

impl From<DeclRunErr> for DeclFail {
    fn from(err: DeclRunErr) -> Self {
        Self::plain(err)
    }
}

fn expr_verdict_flipped(orig_expect: &str, mut_status: &str) -> bool {
    match orig_expect {
        "VERIFIED" => mut_status == "VIOLATION" || mut_status == "VACUOUS",
        "VIOLATION" => mut_status == "VERIFIED" || mut_status == "VACUOUS",
        "VACUOUS" => mut_status == "VERIFIED" || mut_status == "VIOLATION",
        _ => mut_status != orig_expect,
    }
}

/// Full declarative schema validation gate (`run_declarative_gate`).
pub fn handle_decl_gate(cfg: &SolverConfig, payload: &Json) -> (bool, Json) {
    let res: Result<Json, DeclRunErr> = (|| {
        if !cfg.skip_protocol_check {
            verify_kernel_protocol(&cfg.kernel).map_err(|e| match e {
                crate::solver::SolveError::Solver(m) => DeclRunErr::Solver(m),
                crate::solver::SolveError::Tool(m) => DeclRunErr::Tool(m),
            })?;
        }
        let schema = load_schema_from_payload(payload)?;
        let schema_path_str = schema.path.to_string_lossy().into_owned();
        let schema_dir = schema
            .path
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .map(Path::to_path_buf);
        let schema_file_label = schema
            .path
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_else(|| schema.name.clone());

        let mut logs: Vec<String> = Vec::new();
        let mut failures: Vec<String> = Vec::new();
        let mut examples_passed = 0usize;
        let mut log_line = |msg: String| {
            logs.push(msg);
        };
        log_line(format!(
            "[domain] Checking declarative DSFL '{}' ({schema_path_str})...",
            schema.name
        ));

        let mut passed_expects: HashSet<String> = HashSet::new();
        let mut used_in_examples: HashSet<String> = HashSet::new();
        let mut used_expr_in_examples: HashSet<String> = HashSet::new();
        let mut used_effect_in_examples: HashSet<String> = HashSet::new();
        let mut examples_by_expr_macro: HashMap<String, Vec<usize>> = HashMap::new();
        let mut examples_by_effect_macro: HashMap<String, Vec<usize>> = HashMap::new();
        let mut step_macro_example_summaries: Vec<StepMacroExampleSummary> = Vec::new();
        let mut examples_by_step_macro: HashMap<String, Vec<usize>> = HashMap::new();
        let mut violation_examples_by_macro: HashMap<String, Vec<usize>> = HashMap::new();
        let mut verified_examples_by_macro: HashMap<String, Vec<usize>> = HashMap::new();
        let mut verified_meta_by_example: HashMap<String, (DeclarativeSpec, BSemantics)> = HashMap::new();

        if schema.examples.is_empty() {
            let msg = "declarative schema must define [[examples]] with at least one VERIFIED and one VIOLATION case".to_string();
            log_line(format!("[domain]   FAIL: {msg}"));
            failures.push(msg);
        }

        for (ex_idx, ex) in schema.examples.iter().enumerate() {
            if cfg.is_cancelled() {
                return Err(DeclRunErr::Tool("verification cancelled".to_string()));
            }
            let sname = format!("{schema_file_label}#example:{}", ex.name);
            if ex.expect == "SPEC ERROR" {
                let err_res: Result<(), String> = (|| {
                    let opts = ParseOptions {
                        base_dir: schema_dir.as_deref(),
                        source_name: Some(&sname),
                        ..Default::default()
                    };
                    let decl_spec = parse_declarative_spec(&schema, &ex.spec, &opts)
                        .map_err(|e| e.message)?;
                    let xry = emit_xry_checked(&decl_spec).map_err(|e| e.message)?;
                    let _ = parse_xry_spec(&xry)?;
                    let sem_obj = build_semantics(&decl_spec).map_err(|e| e.message)?;
                    let _ = sem_object_to_tv(&sem_obj)?;
                    Ok(())
                })();
                match err_res {
                    Err(e) => {
                        if let Some(ref sub) = ex.expect_error {
                            if !e.contains(sub) {
                                let msg = format!(
                                    "example {:?}: SPEC ERROR {:?} missing expected substring {:?}",
                                    ex.name, e, sub
                                );
                                log_line(format!("[domain]   FAIL: {msg}"));
                                failures.push(msg);
                                continue;
                            }
                        }
                        examples_passed += 1;
                        passed_expects.insert("SPEC ERROR".to_string());
                        log_line(format!("[domain]   example {}: ok (expected SPEC ERROR)", ex.name));
                    }
                    Ok(()) => {
                        let msg = format!(
                            "example {:?}: expected SPEC ERROR, but spec parsed and lowered cleanly",
                            ex.name
                        );
                        log_line(format!("[domain]   FAIL: {msg}"));
                        failures.push(msg);
                    }
                }
                continue;
            }

            let params = CheckParams {
                base_dir: schema_dir.as_deref(),
                source_name: Some(&sname),
                auto_steps: ex.auto_steps,
                require_reference: false,
                max_states: DEFAULT_EXPLICIT_MAX_STATES,
                ..Default::default()
            };
            let meta = match verify_one_decl(cfg, &schema, &ex.spec, &params) {
                Ok(m) => m,
                Err(e) => {
                    if cfg.is_cancelled() {
                        return Err(e);
                    }
                    let msg = format!(
                        "example {:?}: expected {}, failed with {}",
                        ex.name,
                        ex.expect,
                        e.message()
                    );
                    log_line(format!("[domain]   FAIL: {msg}"));
                    failures.push(msg);
                    continue;
                }
            };

            if meta.status != ex.expect {
                let msg = format!(
                    "example {:?}: expected {}, got {} ({})",
                    ex.name, ex.expect, meta.status, meta.detail
                );
                log_line(format!("[domain]   FAIL: {msg}"));
                failures.push(msg);
                continue;
            }

            examples_passed += 1;
            passed_expects.insert(ex.expect.clone());
            for mname in &meta.decl_spec.used_macros {
                used_in_examples.insert(mname.clone());
                if ex.expect == "VIOLATION" {
                    violation_examples_by_macro
                        .entry(mname.clone())
                        .or_default()
                        .push(ex_idx);
                } else if ex.expect == "VERIFIED" {
                    verified_examples_by_macro
                        .entry(mname.clone())
                        .or_default()
                        .push(ex_idx);
                }
            }
            for em in &meta.decl_spec.used_expr_macros {
                used_expr_in_examples.insert(em.clone());
                examples_by_expr_macro.entry(em.clone()).or_default().push(ex_idx);
            }
            for efm in &meta.decl_spec.used_effect_macros {
                used_effect_in_examples.insert(efm.clone());
                examples_by_effect_macro
                    .entry(efm.clone())
                    .or_default()
                    .push(ex_idx);
            }
            for sm in &meta.decl_spec.used_step_macros {
                examples_by_step_macro
                    .entry(sm.clone())
                    .or_default()
                    .push(ex_idx);
            }
            step_macro_example_summaries.push(StepMacroExampleSummary {
                name: ex.name.clone(),
                expect: ex.expect.clone(),
                passed: true,
                used_step_macros: meta.decl_spec.used_step_macros.clone(),
            });
            if ex.expect == "VERIFIED" {
                verified_meta_by_example.insert(ex.name.clone(), (meta.decl_spec, meta.sem_final));
            }
            log_line(format!(
                "[domain]   example {}: ok ({}; {})",
                ex.name, meta.status, meta.detail
            ));
        }

        if cfg.is_cancelled() {
            return Err(DeclRunErr::Tool("verification cancelled".to_string()));
        }

        if !schema.examples.is_empty()
            && !(passed_expects.contains("VERIFIED") && passed_expects.contains("VIOLATION"))
        {
            let mut missing = Vec::new();
            if !passed_expects.contains("VERIFIED") {
                missing.push("VERIFIED");
            }
            if !passed_expects.contains("VIOLATION") {
                missing.push("VIOLATION");
            }
            let msg = format!(
                "[[examples]] must pass at least one VERIFIED and one VIOLATION case (missing: {})",
                missing.join(", ")
            );
            log_line(format!("[domain]   FAIL: {msg}"));
            failures.push(msg);
        }

        for pname in &schema.own_properties {
            if cfg.is_cancelled() {
                return Err(DeclRunErr::Tool("verification cancelled".to_string()));
            }
            if !used_in_examples.contains(pname) {
                let msg = format!("custom macro '{pname}' is not exercised by any passing [[examples]] entry");
                log_line(format!("[domain]   FAIL: {msg}"));
                failures.push(msg);
                continue;
            }
            let macro_obj = &schema.properties[pname];
            if macro_obj.kind == "assume" || macro_obj.kind == "init" {
                let ver_idxs = verified_examples_by_macro
                    .get(pname)
                    .map(Vec::as_slice)
                    .unwrap_or(&[]);
                if ver_idxs.is_empty() {
                    let msg = format!(
                        "custom macro '{pname}' ({}) has no VERIFIED example confirming it is non-vacuous",
                        macro_obj.kind
                    );
                    log_line(format!("[domain]   FAIL: {msg}"));
                    failures.push(msg);
                    continue;
                }
                let mut caught = false;
                let mut frozen_only = false;
                for &ex_idx in ver_idxs {
                    if cfg.is_cancelled() {
                        return Err(DeclRunErr::Tool("verification cancelled".to_string()));
                    }
                    let vex = &schema.examples[ex_idx];
                    let sname = format!("{schema_file_label}#macro_check:{pname}:{}", vex.name);
                    let mut disabled = HashSet::new();
                    disabled.insert(pname.clone());
                    let params = CheckParams {
                        base_dir: schema_dir.as_deref(),
                        source_name: Some(&sname),
                        auto_steps: vex.auto_steps,
                        require_reference: false,
                        max_states: DEFAULT_EXPLICIT_MAX_STATES,
                        disabled_macros: disabled,
                        ..Default::default()
                    };
                    let mut_res = verify_one_decl(cfg, &schema, &vex.spec, &params)?;
                    if mut_res.status != "VERIFIED" {
                        if let Some((vex_decl, vex_sem)) = verified_meta_by_example.get(&vex.name) {
                            let all_acts = vex_decl.effective_action_entries();
                            let non_stutter: Vec<&str> = all_acts
                                .iter()
                                .filter(|(_, _, is_st)| !is_st)
                                .map(|(xry, _, _)| xry.as_str())
                                .collect();
                            if !non_stutter.is_empty() {
                                let md = if vex_sem.mode == Mode::Bmc {
                                    Some(vex_sem.horizon.max(1))
                                } else {
                                    None
                                };
                                let reach = explore_reachability_b(
                                    vex_sem,
                                    DEFAULT_EXPLICIT_MAX_STATES,
                                    30.0,
                                    md,
                                    true,
                                )
                                .map_err(|e| DeclRunErr::Tool(e.message().to_string()))?;
                                let fired_non_stutter = non_stutter
                                    .iter()
                                    .any(|an| reach.fired_actions.contains(*an));
                                if !fired_non_stutter && !reach.truncated {
                                    frozen_only = true;
                                    continue;
                                }
                            }
                        }
                        caught = true;
                        break;
                    }
                }
                if !caught {
                    let msg = if frozen_only {
                        format!("custom macro '{pname}' freezes all transitions (possible violation masking)")
                    } else {
                        format!(
                            "custom macro '{pname}' appears vacuous/dead: disabling it did not change its VERIFIED example"
                        )
                    };
                    log_line(format!("[domain]   FAIL: {msg}"));
                    failures.push(msg);
                }
                continue;
            }

            let viol_idxs = violation_examples_by_macro
                .get(pname)
                .map(Vec::as_slice)
                .unwrap_or(&[]);
            if viol_idxs.is_empty() {
                let msg = format!(
                    "custom macro '{pname}' has no VIOLATION example confirming it is non-vacuous"
                );
                log_line(format!("[domain]   FAIL: {msg}"));
                failures.push(msg);
                continue;
            }
            let mut caught = false;
            for &ex_idx in viol_idxs {
                if cfg.is_cancelled() {
                    return Err(DeclRunErr::Tool("verification cancelled".to_string()));
                }
                let vex = &schema.examples[ex_idx];
                let sname = format!("{schema_file_label}#macro_check:{pname}:{}", vex.name);
                let mut disabled = HashSet::new();
                disabled.insert(pname.clone());
                let params = CheckParams {
                    base_dir: schema_dir.as_deref(),
                    source_name: Some(&sname),
                    auto_steps: vex.auto_steps,
                    require_reference: false,
                    max_states: DEFAULT_EXPLICIT_MAX_STATES,
                    disabled_macros: disabled,
                    ..Default::default()
                };
                let mut_res = verify_one_decl(cfg, &schema, &vex.spec, &params)?;
                if mut_res.status != "VIOLATION" {
                    caught = true;
                    break;
                }
            }
            if !caught {
                let msg = format!(
                    "custom macro '{pname}' appears vacuous/dead: disabling it did not change its VIOLATION example"
                );
                log_line(format!("[domain]   FAIL: {msg}"));
                failures.push(msg);
            }
        }

        for ename in &schema.own_expr_macros {
            if cfg.is_cancelled() {
                return Err(DeclRunErr::Tool("verification cancelled".to_string()));
            }
            if !used_expr_in_examples.contains(ename) {
                let msg = format!(
                    "expression macro '{ename}' is not exercised by any passing [[examples]] entry"
                );
                log_line(format!("[domain]   FAIL: {msg}"));
                failures.push(msg);
                continue;
            }
            let exs_em = examples_by_expr_macro
                .get(ename)
                .map(Vec::as_slice)
                .unwrap_or(&[]);
            let mut flipped_true = false;
            let mut flipped_false = false;
            for ov_val in [true, false] {
                for &ex_idx in exs_em {
                    if cfg.is_cancelled() {
                        return Err(DeclRunErr::Tool("verification cancelled".to_string()));
                    }
                    let ex_item = &schema.examples[ex_idx];
                    let sname = format!(
                        "{schema_file_label}#expr_macro_check:{ename}={ov_val}:{}",
                        ex_item.name
                    );
                    let mut overrides = HashMap::new();
                    overrides.insert(ename.clone(), ov_val);
                    let params = CheckParams {
                        base_dir: schema_dir.as_deref(),
                        source_name: Some(&sname),
                        auto_steps: ex_item.auto_steps,
                        require_reference: false,
                        max_states: DEFAULT_EXPLICIT_MAX_STATES,
                        expr_macro_overrides: overrides,
                        ..Default::default()
                    };
                    let mut_res = verify_one_decl(cfg, &schema, &ex_item.spec, &params)?;
                    if expr_verdict_flipped(&ex_item.expect, &mut_res.status) {
                        if ov_val {
                            flipped_true = true;
                        } else {
                            flipped_false = true;
                        }
                        break;
                    }
                }
            }
            if !(flipped_true && flipped_false) {
                let msg = format!("expr macro '{ename}' is vacuous/non-load-bearing on [[examples]]");
                log_line(format!("[domain]   FAIL: {msg}"));
                failures.push(msg);
            }
        }

        for efname in &schema.own_effect_macros {
            if cfg.is_cancelled() {
                return Err(DeclRunErr::Tool("verification cancelled".to_string()));
            }
            if !used_effect_in_examples.contains(efname) {
                let msg = format!(
                    "effect macro '{efname}' is not exercised by any passing [[examples]] entry"
                );
                log_line(format!("[domain]   FAIL: {msg}"));
                failures.push(msg);
                continue;
            }
            let exs_ef = examples_by_effect_macro
                .get(efname)
                .map(Vec::as_slice)
                .unwrap_or(&[]);
            let mut flipped_eff = false;
            for &ex_idx in exs_ef {
                if cfg.is_cancelled() {
                    return Err(DeclRunErr::Tool("verification cancelled".to_string()));
                }
                let ex_item = &schema.examples[ex_idx];
                let sname = format!(
                    "{schema_file_label}#effect_macro_check:{efname}:{}",
                    ex_item.name
                );
                let mut disabled_eff = HashSet::new();
                disabled_eff.insert(efname.clone());
                let params = CheckParams {
                    base_dir: schema_dir.as_deref(),
                    source_name: Some(&sname),
                    auto_steps: ex_item.auto_steps,
                    require_reference: false,
                    max_states: DEFAULT_EXPLICIT_MAX_STATES,
                    disabled_effect_macros: disabled_eff,
                    ..Default::default()
                };
                let mut_res = verify_one_decl(cfg, &schema, &ex_item.spec, &params)?;
                if (ex_item.expect == "VERIFIED" && mut_res.status == "VIOLATION")
                    || (ex_item.expect == "VIOLATION" && mut_res.status == "VERIFIED")
                {
                    flipped_eff = true;
                    break;
                }
            }
            if !flipped_eff {
                let msg = format!("effect macro '{efname}' has no observable effect on [[examples]]");
                log_line(format!("[domain]   FAIL: {msg}"));
                failures.push(msg);
            }
        }

        if !schema.own_step_macros.is_empty() {
            let mut step_macro_probes: Vec<StepMacroProbeResult> = Vec::new();
            let mut seen_sm: HashSet<&str> = HashSet::new();
            for smname in &schema.own_step_macros {
                if !seen_sm.insert(smname.as_str()) {
                    continue;
                }
                if cfg.is_cancelled() {
                    return Err(DeclRunErr::Tool("verification cancelled".to_string()));
                }
                let exs_sm = examples_by_step_macro
                    .get(smname)
                    .map(Vec::as_slice)
                    .unwrap_or(&[]);
                let mut flipped_sm = false;
                for &ex_idx in exs_sm {
                    if cfg.is_cancelled() {
                        return Err(DeclRunErr::Tool("verification cancelled".to_string()));
                    }
                    let ex_item = &schema.examples[ex_idx];
                    // Probe 1: Drop macro expansion
                    {
                        let sname = format!(
                            "{schema_file_label}#step_macro_drop:{smname}:{}",
                            ex_item.name
                        );
                        let mut disabled_sm = HashSet::new();
                        disabled_sm.insert(smname.clone());
                        let params = CheckParams {
                            base_dir: schema_dir.as_deref(),
                            source_name: Some(&sname),
                            auto_steps: ex_item.auto_steps,
                            require_reference: false,
                            max_states: DEFAULT_EXPLICIT_MAX_STATES,
                            disabled_step_macros: disabled_sm,
                            ..Default::default()
                        };
                        let mutated_status = match verify_one_decl(cfg, &schema, &ex_item.spec, &params) {
                            Ok(m) => m.status,
                            Err(e) if cfg.is_cancelled() => return Err(e),
                            Err(DeclRunErr::Spec(_)) => "SPEC ERROR".to_string(),
                            Err(e) => return Err(e),
                        };
                        let did_flip = (ex_item.expect == "VERIFIED" && mutated_status == "VIOLATION")
                            || (ex_item.expect == "VIOLATION" && mutated_status == "VERIFIED");
                        step_macro_probes.push(StepMacroProbeResult {
                            example_name: ex_item.name.clone(),
                            macro_name: smname.clone(),
                            probe_kind: StepMacroProbeKind::Drop,
                            original_expect: ex_item.expect.clone(),
                            mutated_status,
                        });
                        if did_flip {
                            flipped_sm = true;
                            break;
                        }
                    }
                    // Probe 2: Mutate (neutralize leaf steps to `true => true`, preserving PC labels)
                    {
                        let sname = format!(
                            "{schema_file_label}#step_macro_mutate:{smname}:{}",
                            ex_item.name
                        );
                        let mut neutralized_sm = HashSet::new();
                        neutralized_sm.insert(smname.clone());
                        let params = CheckParams {
                            base_dir: schema_dir.as_deref(),
                            source_name: Some(&sname),
                            auto_steps: ex_item.auto_steps,
                            require_reference: false,
                            max_states: DEFAULT_EXPLICIT_MAX_STATES,
                            neutralized_step_macros: neutralized_sm,
                            ..Default::default()
                        };
                        let mutated_status = match verify_one_decl(cfg, &schema, &ex_item.spec, &params) {
                            Ok(m) => m.status,
                            Err(e) if cfg.is_cancelled() => return Err(e),
                            Err(DeclRunErr::Spec(_)) => "SPEC ERROR".to_string(),
                            Err(e) => return Err(e),
                        };
                        let did_flip = (ex_item.expect == "VERIFIED" && mutated_status == "VIOLATION")
                            || (ex_item.expect == "VIOLATION" && mutated_status == "VERIFIED");
                        step_macro_probes.push(StepMacroProbeResult {
                            example_name: ex_item.name.clone(),
                            macro_name: smname.clone(),
                            probe_kind: StepMacroProbeKind::Mutate,
                            original_expect: ex_item.expect.clone(),
                            mutated_status,
                        });
                        if did_flip {
                            flipped_sm = true;
                            break;
                        }
                    }
                }
                let _ = flipped_sm;
            }

            let sm_planner = DefaultStepMacroPlanner;
            let sm_report = sm_planner.evaluate_observability(&StepMacroObservabilityInput {
                own_step_macros: schema.own_step_macros.clone(),
                examples: step_macro_example_summaries,
                probes: step_macro_probes,
            });
            for failure in sm_report.failures {
                log_line(format!("[domain]   FAIL: {}", failure.detail));
                failures.push(failure.detail);
            }
        }

        let passed = failures.is_empty();
        if passed {
            log_line(format!(
                "[domain] Declarative gate PASSED: {} ({examples_passed}/{} examples verified with 1-step DRAT TV)",
                schema.name,
                schema.examples.len()
            ));
        } else {
            log_line(format!(
                "[domain] Declarative gate FAILED: {} ({} failure(s))",
                schema.name,
                failures.len()
            ));
        }

        let report = Json::Object(vec![
            ("domain".to_string(), Json::Str(schema.name)),
            ("schema".to_string(), Json::Str(schema_path_str)),
            ("examples_total".to_string(), Json::Int(schema.examples.len() as i64)),
            ("examples_passed".to_string(), Json::Int(examples_passed as i64)),
            ("failures".to_string(), Json::Array(failures.into_iter().map(Json::Str).collect())),
        ]);

        Ok(Json::Object(vec![
            ("ok".to_string(), Json::Bool(true)),
            ("passed".to_string(), Json::Bool(passed)),
            ("report".to_string(), report),
            ("logs".to_string(), Json::Array(logs.into_iter().map(Json::Str).collect())),
        ]))
    })();

    match res {
        Ok(j) => (true, j),
        Err(e) => e.to_json_pair(),
    }
}

// ------------------------------------------------------------------ Standalone CLI runners

fn find_on_path(bin: &str) -> Option<PathBuf> {
    let path_var = env::var_os("PATH")?;
    for dir in env::split_paths(&path_var) {
        let cand = dir.join(bin);
        if cand.is_file() {
            return Some(cand);
        }
    }
    None
}

fn auto_discover_cadical() -> Result<PathBuf, String> {
    if let Some(p) = env::var_os("XIRYU_CADICAL").filter(|s| !s.is_empty()) {
        let pb = PathBuf::from(p);
        if pb.is_file() {
            return Ok(pb);
        }
        return Err(format!("XIRYU_CADICAL not found: {}", pb.display()));
    }
    let cad_bin = format!("cadical{}", std::env::consts::EXE_SUFFIX);
    // Single release archive layout (Issue #24): `cadical` ships next to `xiryu-forge`.
    if let Some(dir) = env::current_exe().ok().as_deref().and_then(Path::parent) {
        let sib = dir.join(&cad_bin);
        if sib.is_file() {
            return Ok(sib);
        }
    }
    find_on_path(&cad_bin).ok_or_else(|| {
        "cadical not found (set XIRYU_CADICAL or install cadical on PATH)".to_string()
    })
}

fn auto_discover_kernel() -> Result<PathBuf, String> {
    if let Some(p) = env::var_os("XIRYU_KERNEL").filter(|s| !s.is_empty()) {
        let pb = PathBuf::from(p);
        if pb.is_file() {
            return Ok(pb);
        }
        return Err(format!("XIRYU_KERNEL not found: {}", pb.display()));
    }
    let ker_bin = format!("xiryu-kernel{}", std::env::consts::EXE_SUFFIX);
    if let Ok(exe) = env::current_exe() {
        if let Some(dir) = exe.parent() {
            let sib = dir.join(&ker_bin);
            if sib.is_file() {
                return Ok(sib);
            }
            // Only probe direct workspace checkout layout (`.../xiryu-forge-rs/target/<profile>/xiryu-forge`).
            let in_forge_target = dir
                .parent()
                .and_then(|t| t.file_name().zip(t.parent()))
                .is_some_and(|(tname, cr)| {
                    tname == "target" && cr.file_name().is_some_and(|n| n == "xiryu-forge-rs")
                });
            if in_forge_target {
                if let Some(repo_root) = dir.parent().and_then(|t| t.parent()).and_then(|cr| cr.parent()) {
                    for prof in ["release", "debug"] {
                        let cand = repo_root.join(format!("xiryu-kernel/target/{prof}/{ker_bin}"));
                        if cand.is_file() {
                            return Ok(cand);
                        }
                    }
                }
            }
        }
    }
    find_on_path(&ker_bin).ok_or_else(|| {
        "xiryu-kernel not found (build xiryu-kernel or set XIRYU_KERNEL or put on PATH)".to_string()
    })
}

pub(crate) fn make_cli_solver_config(
    cadical: Option<PathBuf>,
    kernel: Option<PathBuf>,
    threads: usize,
) -> Result<SolverConfig, String> {
    let cad = match cadical {
        Some(p) => p,
        None => auto_discover_cadical()?,
    };
    let ker = match kernel {
        Some(p) => p,
        None => auto_discover_kernel()?,
    };
    Ok(SolverConfig {
        cadical: cad,
        kernel: ker,
        threads: threads.clamp(1, 32),
        skip_protocol_check: false,
        cancel: None,
        parent_cancel: None,
    })
}

pub fn run_decl_gate_cli(args: &[String]) -> ExitCode {
    let mut cadical = None;
    let mut kernel = None;
    let mut threads = 4usize;
    let mut target: Option<String> = None;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--cadical" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-gate: missing --cadical value");
                    return ExitCode::from(2);
                };
                cadical = Some(PathBuf::from(v));
            }
            "--kernel" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-gate: missing --kernel value");
                    return ExitCode::from(2);
                };
                kernel = Some(PathBuf::from(v));
            }
            "--threads" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-gate: missing --threads value");
                    return ExitCode::from(2);
                };
                match v.parse::<usize>() {
                    Ok(n) if n >= 1 => threads = n,
                    _ => {
                        eprintln!("decl-gate: invalid --threads value {v:?}");
                        return ExitCode::from(2);
                    }
                }
            }
            s if s.starts_with('-') => {
                eprintln!("decl-gate: unknown flag {s:?}");
                return ExitCode::from(2);
            }
            s => {
                if target.is_some() {
                    eprintln!("decl-gate: expected a single <schema-name-or-toml>");
                    return ExitCode::from(2);
                }
                target = Some(s.to_string());
            }
        }
        i += 1;
    }
    let Some(schema_source) = target else {
        eprintln!("Usage: xiryu-forge decl-gate [--cadical P] [--kernel P] [--threads N] <schema-name-or-toml>");
        return ExitCode::from(2);
    };
    let cfg = match make_cli_solver_config(cadical, kernel, threads) {
        Ok(c) => c,
        Err(m) => {
            eprintln!("decl-gate error: {m}");
            return ExitCode::from(2);
        }
    };
    let payload = Json::Object(vec![("schema_source".to_string(), Json::Str(schema_source))]);
    let (ok, resp) = handle_decl_gate(&cfg, &payload);
    if !ok {
        let msg = resp.get("message").and_then(Json::as_str).unwrap_or("error");
        eprintln!("decl-gate error: {msg}");
        return ExitCode::from(2);
    }
    if let Some(arr) = resp.get("logs").and_then(Json::as_array) {
        for item in arr {
            if let Some(line) = item.as_str() {
                println!("{line}");
            }
        }
    }
    if resp.get("passed").and_then(Json::as_bool) == Some(true) {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}

pub fn run_decl_check_cli(args: &[String]) -> ExitCode {
    let mut cadical = None;
    let mut kernel = None;
    let mut threads = 4usize;
    let mut domain: Option<String> = None;
    let mut auto_steps: Option<usize> = None;
    let mut emit_xry_path: Option<PathBuf> = None;
    let mut require_reference = false;
    let mut reference_timeout = 60.0f64;
    let mut max_states = DEFAULT_EXPLICIT_MAX_STATES;
    let mut spec_path_str: Option<String> = None;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--domain" => {
                i += 1;
                domain = args.get(i).cloned();
            }
            "--cadical" => {
                i += 1;
                cadical = args.get(i).map(PathBuf::from);
            }
            "--kernel" => {
                i += 1;
                kernel = args.get(i).map(PathBuf::from);
            }
            "--threads" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-check: missing --threads value");
                    return ExitCode::from(2);
                };
                match v.parse::<usize>() {
                    Ok(n) if n >= 1 => threads = n,
                    _ => {
                        eprintln!("decl-check: invalid --threads value {v:?}");
                        return ExitCode::from(2);
                    }
                }
            }
            "--auto-steps" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-check: missing --auto-steps value");
                    return ExitCode::from(2);
                };
                match v.parse::<usize>() {
                    Ok(n) => auto_steps = Some(n),
                    Err(_) => {
                        eprintln!("decl-check: invalid --auto-steps {v:?}");
                        return ExitCode::from(2);
                    }
                }
            }
            "--emit-xry" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-check: missing --emit-xry value");
                    return ExitCode::from(2);
                };
                emit_xry_path = Some(PathBuf::from(v));
            }
            "--require-reference" => require_reference = true,
            "--reference-timeout" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-check: missing --reference-timeout value");
                    return ExitCode::from(2);
                };
                match v.parse::<f64>() {
                    Ok(t) if !t.is_nan() && t >= 0.0 => reference_timeout = t,
                    Ok(_) => {
                        eprintln!("decl-check: --reference-timeout must be a non-negative number (not NaN)");
                        return ExitCode::from(2);
                    }
                    Err(_) => {
                        eprintln!("decl-check: invalid --reference-timeout {v:?}");
                        return ExitCode::from(2);
                    }
                }
            }
            "--max-states" => {
                i += 1;
                let Some(v) = args.get(i) else {
                    eprintln!("decl-check: missing --max-states value");
                    return ExitCode::from(2);
                };
                match v.parse::<usize>() {
                    Ok(n) => max_states = n,
                    Err(_) => {
                        eprintln!("decl-check: invalid --max-states {v:?}");
                        return ExitCode::from(2);
                    }
                }
            }
            s if s.starts_with('-') => {
                eprintln!("decl-check: unknown flag {s:?}");
                return ExitCode::from(2);
            }
            s => {
                if spec_path_str.is_some() {
                    eprintln!("decl-check: unexpected extra argument {s:?}");
                    return ExitCode::from(2);
                }
                spec_path_str = Some(s.to_string());
            }
        }
        i += 1;
    }

    let Some(schema_source) = domain else {
        eprintln!("Usage: xiryu-forge decl-check --domain <name-or-toml> [--auto-steps N] [--emit-xry PATH] <spec.dsl>");
        return ExitCode::from(2);
    };
    let Some(spec_path) = spec_path_str else {
        eprintln!("decl-check: missing <spec.dsl>");
        return ExitCode::from(2);
    };
    let sp = PathBuf::from(&spec_path);
    let spec_text = match fs::read_to_string(&sp) {
        Ok(t) => t,
        Err(e) => {
            eprintln!("decl-check: cannot read {spec_path}: {e}");
            return ExitCode::from(2);
        }
    };
    let base_dir = sp.parent().filter(|p| !p.as_os_str().is_empty()).map(|p| p.to_string_lossy().into_owned());
    let cfg = match make_cli_solver_config(cadical, kernel, threads) {
        Ok(c) => c,
        Err(m) => {
            eprintln!("decl-check error: {m}");
            return ExitCode::from(2);
        }
    };
    let want_xry = emit_xry_path.is_some();
    let timeout_j = if !reference_timeout.is_finite() {
        Json::Null
    } else {
        Json::Float(reference_timeout)
    };
    let payload = Json::Object(vec![
        ("schema_source".to_string(), Json::Str(schema_source)),
        ("spec_text".to_string(), Json::Str(spec_text)),
        (
            "base_dir".to_string(),
            base_dir.map(Json::Str).unwrap_or(Json::Null),
        ),
        ("source_name".to_string(), Json::Str(spec_path.clone())),
        (
            "auto_steps".to_string(),
            auto_steps.map(|n| Json::Int(n as i64)).unwrap_or(Json::Null),
        ),
        ("require_reference".to_string(), Json::Bool(require_reference)),
        ("reference_timeout_s".to_string(), timeout_j),
        ("max_states".to_string(), Json::Int(max_states as i64)),
        ("include_xry".to_string(), Json::Bool(want_xry)),
    ]);

    let (ok, resp) = handle_decl_check(&cfg, &payload);
    if !ok {
        let ekind = resp.get("error_kind").and_then(Json::as_str).unwrap_or("error");
        let msg = resp.get("message").and_then(Json::as_str).unwrap_or("unknown");
        eprintln!("[xiryu] Error ({ekind}): {msg}");
        return ExitCode::from(2);
    }

    if let Some(arr) = resp.get("auto_steps_log").and_then(Json::as_array) {
        for item in arr {
            if let Some(line) = item.as_str() {
                eprintln!("{line}");
            }
        }
    }

    let status = resp.get("status").and_then(Json::as_str).unwrap_or("UNKNOWN");
    let assurance = resp.get("assurance").and_then(Json::as_str).unwrap_or("none");
    let detail = resp.get("detail").and_then(Json::as_str).unwrap_or("");
    let is_verdict = status == "VERIFIED" || status == "VIOLATION";
    if is_verdict {
        if let (Some(ep), Some(xry)) = (emit_xry_path, resp.get("xry").and_then(Json::as_str)) {
            if let Some(parent) = ep.parent().filter(|p| !p.as_os_str().is_empty()) {
                let _ = fs::create_dir_all(parent);
            }
            if let Err(e) = fs::write(&ep, xry) {
                eprintln!("[xiryu] Error writing --emit-xry {}: {e}", ep.display());
                return ExitCode::from(2);
            }
        }
    }

    let suffix = if assurance == "declarative_tv" {
        " (TV-only; explicit search skipped)"
    } else {
        ""
    };
    // Built whole before it is written (see `cli::tools::print_check_result_opts`).
    let mut text = format!("[xiryu] Result: {status}{suffix}\n");
    if status != "REJECTED" {
        let assurance_line = match assurance {
            "declarative_tv_explore" => {
                "declarative+tv+explore (shared declarative frontend lowered to .xry and BSemantics; 1-step DRAT TV passed and explicit-state explore() agreed)"
            }
            "declarative_tv" => {
                "declarative+tv (shared declarative frontend lowered to .xry and BSemantics; 1-step DRAT TV passed; explicit-state explore() skipped or over budget)"
            }
            "none" => "none (not a verdict)",
            other => other,
        };
        text.push_str(&format!("[xiryu] Assurance: {assurance_line}\n"));
    }
    if let Some(wt) = resp.get("witness_title").and_then(Json::as_str) {
        text.push_str(&format!("{wt}\n"));
        if let Some(steps) = resp.get("reference_witness").and_then(Json::as_array) {
            for s in steps {
                text.push_str(&format!("  {}\n", s.to_json_string()));
            }
        }
    }
    if !detail.is_empty() {
        text.push_str(&format!("[xiryu] Detail: {detail}\n"));
    }
    print!("{text}");

    match status {
        "VERIFIED" => ExitCode::SUCCESS,
        "VIOLATION" => ExitCode::from(1),
        "INCONCLUSIVE" | "VACUOUS" => ExitCode::from(3),
        "REJECTED" => ExitCode::from(4),
        _ => ExitCode::from(2),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn replay_lasso_handles_over_64_fairness_constraints() {
        let mut vars = Vec::new();
        vars.push(BVar {
            name: "s".to_string(),
            kind: DeclKind::Bool,
            values: vec![Val::Bool(true), Val::Bool(false)],
        });
        let justices: Vec<BExpr> = (0..70)
            .map(|i| {
                if i < 68 {
                    BExpr::Const(true)
                } else {
                    BExpr::Action(0)
                }
            })
            .collect();
        let compassions: Vec<(BExpr, BExpr)> = (0..70)
            .map(|i| {
                if i == 69 {
                    (BExpr::Const(true), BExpr::Action(0))
                } else {
                    (BExpr::Const(false), BExpr::Const(false))
                }
            })
            .collect();
        let sem = BSemantics {
            mode: Mode::LtlComplete,
            horizon: 1,
            vars,
            init: BExpr::Cur(0, 1),
            assume: BExpr::Const(true),
            bad: BExpr::Const(false),
            transitions: vec![BTransition {
                name: "a0".to_string(),
                label: "a0".to_string(),
                rel: BExpr::Const(true),
            }],
            eventuallies: vec![BExpr::Cur(0, 0)],
            always_eventuallies: Vec::new(),
            justices,
            compassions,
        };
        let meta = vec![VarDisplayMeta {
            label: "s".to_string(),
            value_labels: Vec::new(),
        }];
        let states = vec![vec![1usize], vec![1usize]];
        let w = replay_lasso_b(&sem, &meta, &states, Some(0)).unwrap();
        assert_eq!(w.len(), 2);
    }
}
