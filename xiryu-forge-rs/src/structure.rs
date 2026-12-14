//! Parallel CNF+DRAT batch solver (`solve_cnf_batch`) and explicit BFS/Tarjan-SCC engine
//! (`structure_bfs`) accelerating `xiryu-forge/structure_audit.py`.

use std::collections::HashMap;
use std::collections::HashSet;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Mutex;

use crate::cnf::CompiledCnf;
use crate::explore::{fold, models, subst, ExploreError, Layer};
use crate::json::Json;
use crate::solver::{solve_and_certify, verify_kernel_protocol, SolveError, SolveOutcome, SolverConfig};
use crate::tv::{eval_b, BExpr, BSemantics};

// ------------------------------------------------------------------ Batch CNF+DRAT Solver

pub struct BatchProblem {
    pub compiled: CompiledCnf,
}

pub enum BatchOutput {
    Ok(Vec<Option<Vec<bool>>>),
    Rejected { index: usize, detail: String },
}

impl BatchOutput {
    pub fn to_json(&self) -> Json {
        match self {
            BatchOutput::Rejected { index, detail } => Json::Object(vec![
                ("status".to_string(), Json::Str("REJECTED".to_string())),
                ("index".to_string(), Json::Int(*index as i64)),
                ("detail".to_string(), Json::Str(detail.clone())),
            ]),
            BatchOutput::Ok(rows) => {
                let items: Vec<Json> = rows
                    .iter()
                    .enumerate()
                    .map(|(idx, row)| {
                        let asg = match row {
                            None => Json::Null,
                            Some(vals) => {
                                Json::Array(vals.iter().copied().map(Json::Bool).collect())
                            }
                        };
                        Json::Object(vec![
                            ("index".to_string(), Json::Int(idx as i64)),
                            ("assignment".to_string(), asg),
                        ])
                    })
                    .collect();
                Json::Object(vec![
                    ("status".to_string(), Json::Str("OK".to_string())),
                    ("results".to_string(), Json::Array(items)),
                ])
            }
        }
    }
}

pub fn parse_batch_problems(j: &Json) -> Result<Vec<BatchProblem>, String> {
    let arr = j
        .get("problems")
        .and_then(Json::as_array)
        .ok_or_else(|| "missing or invalid 'problems' array".to_string())?;
    let mut out = Vec::with_capacity(arr.len());
    for (p_idx, item) in arr.iter().enumerate() {
        let nv_i = item
            .get("num_vars")
            .and_then(Json::as_i64)
            .ok_or_else(|| format!("problem {p_idx}: missing or invalid 'num_vars'"))?;
        let num_vars =
            usize::try_from(nv_i).map_err(|_| format!("problem {p_idx}: negative num_vars {nv_i}"))?;
        let clauses_j = item
            .get("clauses")
            .and_then(Json::as_array)
            .ok_or_else(|| format!("problem {p_idx}: missing 'clauses' array"))?;
        let mut clauses = Vec::with_capacity(clauses_j.len());
        for (c_idx, cl_j) in clauses_j.iter().enumerate() {
            let lits_j = cl_j
                .as_array()
                .ok_or_else(|| format!("problem {p_idx} clause {c_idx}: expected array"))?;
            let mut cl = Vec::with_capacity(lits_j.len());
            for lit_j in lits_j {
                let lv = lit_j
                    .as_i64()
                    .ok_or_else(|| format!("problem {p_idx} clause {c_idx}: non-integer literal"))?;
                if lv == 0 {
                    return Err(format!("problem {p_idx} clause {c_idx}: literal cannot be 0"));
                }
                let lit = i32::try_from(lv)
                    .map_err(|_| format!("problem {p_idx} clause {c_idx}: literal {lv} overflows i32"))?;
                let var = lit.unsigned_abs() as usize;
                if var > num_vars {
                    return Err(format!(
                        "problem {p_idx} clause {c_idx}: variable {var} out of range 1..{num_vars}"
                    ));
                }
                cl.push(lit);
            }
            clauses.push(cl);
        }
        out.push(BatchProblem {
            compiled: CompiledCnf {
                steps: 0,
                num_atoms: 0,
                num_vars,
                clauses,
                loop_vars: Vec::new(),
            },
        });
    }
    Ok(out)
}

pub fn solve_cnf_batch(cfg: &SolverConfig, problems: &[BatchProblem]) -> Result<BatchOutput, SolveError> {
    if cfg.is_cancelled() {
        return Err(SolveError::Tool("structure solve cancelled".to_string()));
    }
    if problems.is_empty() {
        return Ok(BatchOutput::Ok(Vec::new()));
    }
    if !cfg.skip_protocol_check {
        verify_kernel_protocol(&cfg.kernel)?;
    }

    let total = problems.len();
    enum OneRes {
        Unsat,
        Sat(Vec<bool>),
        Rejected(String),
    }

    let slots: Vec<Mutex<Option<Result<OneRes, SolveError>>>> =
        (0..total).map(|_| Mutex::new(None)).collect();

    let eval_one = |compiled: &CompiledCnf| -> Result<OneRes, SolveError> {
        match solve_and_certify(cfg, compiled)? {
            SolveOutcome::Unsat(kout) => {
                if !kout.contains("VERIFIED") {
                    Ok(OneRes::Rejected(
                        "xiryu-kernel exited 0 without VERIFIED confirmation".to_string(),
                    ))
                } else {
                    Ok(OneRes::Unsat)
                }
            }
            SolveOutcome::Rejected(detail) => Ok(OneRes::Rejected(if detail.is_empty() {
                "xiryu-kernel rejected DRAT proof".to_string()
            } else {
                detail
            })),
            SolveOutcome::Sat(vals) => Ok(OneRes::Sat(vals[1..=compiled.num_vars].to_vec())),
        }
    };

    if cfg.threads <= 1 || total == 1 {
        for (idx, p) in problems.iter().enumerate() {
            if cfg.is_cancelled() {
                return Err(SolveError::Tool("structure solve cancelled".to_string()));
            }
            let r = eval_one(&p.compiled);
            let stop = matches!(&r, Err(_) | Ok(OneRes::Rejected(_)));
            *slots[idx].lock().unwrap() = Some(r);
            if stop {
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
                    let r = eval_one(&problems[idx].compiled);
                    if matches!(&r, Err(_) | Ok(OneRes::Rejected(_))) {
                        earliest_stop.fetch_min(idx, Ordering::AcqRel);
                    }
                    if let Ok(mut g) = slots[idx].lock() {
                        *g = Some(r);
                    }
                });
            }
        });
    }

    if cfg.is_cancelled() {
        return Err(SolveError::Tool("structure solve cancelled".to_string()));
    }

    let mut results = Vec::with_capacity(total);
    for (idx, slot) in slots.into_iter().enumerate() {
        let Some(res) = slot.into_inner().ok().flatten() else {
            return Err(SolveError::Tool(format!(
                "structure solve: missing result for problem {idx}"
            )));
        };
        match res? {
            OneRes::Rejected(detail) => return Ok(BatchOutput::Rejected { index: idx, detail }),
            OneRes::Unsat => results.push(None),
            OneRes::Sat(vals) => results.push(Some(vals)),
        }
    }

    Ok(BatchOutput::Ok(results))
}

// ------------------------------------------------------------------ Explicit BFS & Tarjan SCC

pub struct StructureBfsRequest {
    pub sem: BSemantics,
    pub has_declared_actions: bool,
    pub max_states: usize,
    pub fallback_init_state: Vec<usize>,
    pub terminal_bexpr: BExpr,
    pub has_explicit_terminal: bool,
    pub comm_pairs: Vec<(usize, usize)>,
    pub need_reachability: bool,
}

impl StructureBfsRequest {
    pub fn from_json(j: &Json) -> Result<Self, String> {
        Self::from_json_at(j, 0)
    }

    /// `depth`: JSON nesting of this request object in its document (see `Spec::from_json_at`).
    pub fn from_json_at(j: &Json, depth: usize) -> Result<Self, String> {
        let sem_j = j
            .get("semantics")
            .ok_or_else(|| "missing 'semantics' in structure_bfs".to_string())?;
        let sem = BSemantics::from_json_at(sem_j, depth + 1)?;
        let var_by_name: HashMap<String, usize> = sem
            .vars
            .iter()
            .enumerate()
            .map(|(i, v)| (v.name.clone(), i))
            .collect();

        let has_declared_actions = j
            .get("has_declared_actions")
            .and_then(Json::as_bool)
            .ok_or_else(|| "missing 'has_declared_actions'".to_string())?;
        let max_states = j
            .get("max_states")
            .and_then(Json::as_i64)
            .and_then(|v| if v >= 1 { usize::try_from(v).ok() } else { None })
            .ok_or_else(|| "invalid 'max_states'".to_string())?;
        let fb_arr = j
            .get("fallback_init_state")
            .and_then(Json::as_array)
            .ok_or_else(|| "missing 'fallback_init_state'".to_string())?;
        if fb_arr.len() != sem.vars.len() {
            return Err("fallback_init_state length mismatch".to_string());
        }
        let mut fallback_init_state = Vec::with_capacity(fb_arr.len());
        for (vi, item) in fb_arr.iter().enumerate() {
            let idx = item
                .as_i64()
                .and_then(|v| usize::try_from(v).ok())
                .ok_or_else(|| format!("invalid fallback_init_state[{vi}]"))?;
            if idx >= sem.vars[vi].values.len() {
                return Err(format!("fallback_init_state[{vi}] out of bounds"));
            }
            fallback_init_state.push(idx);
        }

        let term_j = j
            .get("terminal_bexpr")
            .ok_or_else(|| "missing 'terminal_bexpr'".to_string())?;
        let terminal_bexpr = BExpr::from_json(term_j, &var_by_name, &sem.vars, None)?;
        let has_explicit_terminal = j
            .get("has_explicit_terminal")
            .and_then(Json::as_bool)
            .unwrap_or(false);

        let pairs_j = j
            .get("comm_pairs")
            .and_then(Json::as_array)
            .ok_or_else(|| "missing 'comm_pairs'".to_string())?;
        let mut comm_pairs = Vec::with_capacity(pairs_j.len());
        for pair_j in pairs_j {
            let p = pair_j
                .as_array()
                .ok_or_else(|| "comm_pairs item must be [a, b]".to_string())?;
            if p.len() != 2 {
                return Err("comm_pairs item must have length 2".to_string());
            }
            let a = p[0]
                .as_i64()
                .and_then(|v| usize::try_from(v).ok())
                .ok_or_else(|| "invalid comm_pairs index".to_string())?;
            let b = p[1]
                .as_i64()
                .and_then(|v| usize::try_from(v).ok())
                .ok_or_else(|| "invalid comm_pairs index".to_string())?;
            if a >= sem.transitions.len() || b >= sem.transitions.len() {
                return Err("comm_pairs index out of range".to_string());
            }
            comm_pairs.push((a, b));
        }
        let need_reachability = j
            .get("need_reachability")
            .and_then(Json::as_bool)
            .unwrap_or(false);

        Ok(Self {
            sem,
            has_declared_actions,
            max_states,
            fallback_init_state,
            terminal_bexpr,
            has_explicit_terminal,
            comm_pairs,
            need_reachability,
        })
    }
}

pub struct TrapSample {
    pub kind: String,
    pub total_len: usize,
    pub states: Vec<Vec<usize>>,
}

pub struct PairSummary {
    pub a: usize,
    pub b: usize,
    pub rel_eq: Option<bool>,
    pub asym_state: Option<(Vec<usize>, bool)>, // (state, ab_first)
    pub has_reachable_2step: bool,
}

pub struct StructureBfsOutput {
    pub num_states: usize,
    pub num_vars: usize,
    pub truncated: bool,
    pub scc_count: usize,
    pub bottom_scc_count: usize,
    pub deadlock_count: usize,
    pub deadlock_samples: Vec<Vec<usize>>,
    pub trap_scc_count: usize,
    pub trap_samples: Vec<TrapSample>,
    pub info_absorbing_sizes: Vec<usize>,
    pub pair_results: Vec<PairSummary>,
    pub reachable_flat: Option<Vec<usize>>,
}

fn state_indices_to_json(st: &[usize]) -> Json {
    Json::Array(st.iter().map(|&v| Json::Int(v as i64)).collect())
}

impl StructureBfsOutput {
    pub fn to_json(&self) -> Json {
        let dl_j = Json::Array(
            self.deadlock_samples
                .iter()
                .map(|st| state_indices_to_json(st))
                .collect(),
        );
        let trap_j = Json::Array(
            self.trap_samples
                .iter()
                .map(|t| {
                    Json::Object(vec![
                        ("kind".to_string(), Json::Str(t.kind.clone())),
                        ("total_len".to_string(), Json::Int(t.total_len as i64)),
                        (
                            "states".to_string(),
                            Json::Array(t.states.iter().map(|st| state_indices_to_json(st)).collect()),
                        ),
                    ])
                })
                .collect(),
        );
        let info_j = Json::Array(
            self.info_absorbing_sizes
                .iter()
                .map(|&n| Json::Int(n as i64))
                .collect(),
        );
        let pairs_j = Json::Array(
            self.pair_results
                .iter()
                .map(|p| {
                    let rel_j = match p.rel_eq {
                        Some(b) => Json::Bool(b),
                        None => Json::Null,
                    };
                    let asym_j = match &p.asym_state {
                        Some((st, ab_first)) => Json::Object(vec![
                            ("state".to_string(), state_indices_to_json(st)),
                            ("ab_first".to_string(), Json::Bool(*ab_first)),
                        ]),
                        None => Json::Null,
                    };
                    Json::Object(vec![
                        (
                            "pair".to_string(),
                            Json::Array(vec![Json::Int(p.a as i64), Json::Int(p.b as i64)]),
                        ),
                        ("rel_eq".to_string(), rel_j),
                        ("asym_witness".to_string(), asym_j),
                        (
                            "has_reachable_2step".to_string(),
                            Json::Bool(p.has_reachable_2step),
                        ),
                    ])
                })
                .collect(),
        );
        let reach_j = match &self.reachable_flat {
            Some(flat) => Json::Array(flat.iter().map(|&v| Json::Int(v as i64)).collect()),
            None => Json::Null,
        };
        Json::Object(vec![
            ("status".to_string(), Json::Str("OK".to_string())),
            ("num_states".to_string(), Json::Int(self.num_states as i64)),
            ("num_vars".to_string(), Json::Int(self.num_vars as i64)),
            ("truncated".to_string(), Json::Bool(self.truncated)),
            ("scc_count".to_string(), Json::Int(self.scc_count as i64)),
            (
                "bottom_scc_count".to_string(),
                Json::Int(self.bottom_scc_count as i64),
            ),
            (
                "deadlock_count".to_string(),
                Json::Int(self.deadlock_count as i64),
            ),
            ("deadlock_samples".to_string(), dl_j),
            (
                "trap_scc_count".to_string(),
                Json::Int(self.trap_scc_count as i64),
            ),
            ("trap_samples".to_string(), trap_j),
            ("info_absorbing_sizes".to_string(), info_j),
            ("pair_results".to_string(), pairs_j),
            ("reachable_flat".to_string(), reach_j),
        ])
    }
}

/// Iterative Tarjan SCC matching `structure_audit.iterative_tarjan_scc` node & edge order.
pub fn iterative_tarjan_scc(num_nodes: usize, adj: &[Vec<usize>]) -> Vec<Vec<usize>> {
    let mut index = 0usize;
    let mut indices = vec![-1isize; num_nodes];
    let mut lowlink = vec![0usize; num_nodes];
    let mut on_stack = vec![false; num_nodes];
    let mut stack: Vec<usize> = Vec::new();
    let mut sccs: Vec<Vec<usize>> = Vec::new();
    let mut call_stack: Vec<(usize, usize)> = Vec::new();

    for start in 0..num_nodes {
        if indices[start] != -1 {
            continue;
        }
        indices[start] = index as isize;
        lowlink[start] = index;
        index += 1;
        stack.push(start);
        on_stack[start] = true;
        call_stack.push((start, 0));

        while let Some((v, ei)) = call_stack.last_mut() {
            let v = *v;
            let cur_ei = *ei;
            if cur_ei < adj[v].len() {
                let w = adj[v][cur_ei];
                *ei += 1;
                if indices[w] == -1 {
                    indices[w] = index as isize;
                    lowlink[w] = index;
                    index += 1;
                    stack.push(w);
                    on_stack[w] = true;
                    call_stack.push((w, 0));
                } else if on_stack[w] && (indices[w] as usize) < lowlink[v] {
                    lowlink[v] = indices[w] as usize;
                }
            } else {
                call_stack.pop();
                if let Some(&(parent, _)) = call_stack.last() {
                    if lowlink[v] < lowlink[parent] {
                        lowlink[parent] = lowlink[v];
                    }
                }
                if lowlink[v] == indices[v] as usize {
                    let mut comp = Vec::new();
                    while let Some(w) = stack.pop() {
                        on_stack[w] = false;
                        comp.push(w);
                        if w == v {
                            break;
                        }
                    }
                    sccs.push(comp);
                }
            }
        }
    }
    sccs
}

fn eval_b_err(msg: String) -> ExploreError {
    ExploreError::Tool(msg)
}

pub fn run_structure_bfs(
    req: &StructureBfsRequest,
    cancel: Option<&AtomicBool>,
) -> Result<StructureBfsOutput, ExploreError> {
    let is_cancelled = || cancel.is_some_and(|c| c.load(Ordering::Acquire));
    if is_cancelled() {
        return Err(ExploreError::Tool("structure BFS cancelled".to_string()));
    }

    let sem = &req.sem;
    let num_vars = sem.vars.len();
    let max_states = req.max_states;

    let mut states: Vec<Vec<usize>> = Vec::new();
    let mut idx_by_key: HashMap<Vec<usize>, usize> = HashMap::new();
    let mut init_nodes: HashSet<usize> = HashSet::new();
    let mut expanded: Vec<bool> = Vec::new();
    let mut adj_all: Vec<Vec<usize>> = Vec::new();
    let mut adj_by_action: Vec<Vec<Vec<usize>>> = if req.has_declared_actions {
        vec![Vec::new(); sem.transitions.len()]
    } else {
        Vec::new()
    };
    let mut truncated = false;

    let add_state = |st: Vec<usize>,
                     states: &mut Vec<Vec<usize>>,
                     idx_by_key: &mut HashMap<Vec<usize>, usize>,
                     expanded: &mut Vec<bool>,
                     adj_all: &mut Vec<Vec<usize>>,
                     adj_by_action: &mut Vec<Vec<Vec<usize>>>,
                     truncated: &mut bool|
     -> Option<usize> {
        if let Some(&existing) = idx_by_key.get(&st) {
            return Some(existing);
        }
        if states.len() >= max_states {
            *truncated = true;
            return None;
        }
        let idx = states.len();
        idx_by_key.insert(st.clone(), idx);
        states.push(st);
        expanded.push(false);
        adj_all.push(Vec::new());
        for lst in adj_by_action.iter_mut() {
            lst.push(Vec::new());
        }
        Some(idx)
    };

    let init_formula = fold(&BExpr::And(vec![sem.init.clone(), sem.assume.clone()]));
    match models(sem, &init_formula, Layer::Cur, max_states, None) {
        Err(ExploreError::Budget(_)) => {
            if let Some(idx0) = add_state(
                req.fallback_init_state.clone(),
                &mut states,
                &mut idx_by_key,
                &mut expanded,
                &mut adj_all,
                &mut adj_by_action,
                &mut truncated,
            ) {
                init_nodes.insert(idx0);
            }
            truncated = true;
        }
        Err(e) => return Err(e),
        Ok(init_models) => {
            let mut queue: Vec<usize> = Vec::new();
            for st in init_models {
                let Some(idx) = add_state(
                    st,
                    &mut states,
                    &mut idx_by_key,
                    &mut expanded,
                    &mut adj_all,
                    &mut adj_by_action,
                    &mut truncated,
                ) else {
                    break;
                };
                if init_nodes.insert(idx) {
                    queue.push(idx);
                }
            }

            let mut qpos = 0usize;
            while qpos < queue.len() && !truncated {
                if (qpos & 63) == 0 && is_cancelled() {
                    return Err(ExploreError::Tool("structure BFS cancelled".to_string()));
                }
                let u = queue[qpos];
                qpos += 1;
                let st_u = states[u].clone();
                let mut seen_all_u: HashSet<usize> = HashSet::new();

                for (ti, bt) in sem.transitions.iter().enumerate() {
                    let sub_rel = subst(&bt.rel, Some(Layer::Cur), &st_u);
                    match models(sem, &sub_rel, Layer::Next, max_states, None) {
                        Err(ExploreError::Budget(_)) => {
                            truncated = true;
                            break;
                        }
                        Err(e) => return Err(e),
                        Ok(succ_models) => {
                            let mut seen_act_u: HashSet<usize> = HashSet::new();
                            for st_v in succ_models {
                                let Some(v) = add_state(
                                    st_v,
                                    &mut states,
                                    &mut idx_by_key,
                                    &mut expanded,
                                    &mut adj_all,
                                    &mut adj_by_action,
                                    &mut truncated,
                                ) else {
                                    break;
                                };
                                if req.has_declared_actions && seen_act_u.insert(v) {
                                    adj_by_action[ti][u].push(v);
                                }
                                if seen_all_u.insert(v) {
                                    adj_all[u].push(v);
                                }
                            }
                            if truncated {
                                break;
                            }
                        }
                    }
                }
                if !truncated {
                    expanded[u] = true;
                }
                while queue.len() < states.len() {
                    queue.push(queue.len());
                }
            }
        }
    }

    if is_cancelled() {
        return Err(ExploreError::Tool("structure BFS cancelled".to_string()));
    }

    let num_states = states.len();
    let sccs = iterative_tarjan_scc(num_states, &adj_all);

    let mut deadlock_nodes = Vec::new();
    for u in 0..num_states {
        if expanded[u]
            && adj_all[u].is_empty()
            && !eval_b(&req.terminal_bexpr, &states[u], None, None, &sem.transitions)
                .map_err(eval_b_err)?
        {
            deadlock_nodes.push(u);
        }
    }

    let deadlock_samples: Vec<Vec<usize>> = deadlock_nodes
        .iter()
        .take(3)
        .map(|&u| states[u].clone())
        .collect();

    let mut bottom_scc_count = 0usize;
    let mut trap_sccs: Vec<Vec<usize>> = Vec::new();
    let mut info_absorbing_sizes: Vec<usize> = Vec::new();

    if !truncated {
        let mut scc_of = vec![0usize; num_states];
        for (cid, comp) in sccs.iter().enumerate() {
            for &u in comp {
                scc_of[u] = cid;
            }
        }

        for (cid, comp) in sccs.iter().enumerate() {
            let is_bottom = comp
                .iter()
                .all(|&u| adj_all[u].iter().all(|&v| scc_of[v] == cid));
            if !is_bottom {
                continue;
            }
            bottom_scc_count += 1;
            if req.has_explicit_terminal {
                let mut has_term = false;
                for &u in comp {
                    if eval_b(&req.terminal_bexpr, &states[u], None, None, &sem.transitions)
                        .map_err(eval_b_err)?
                    {
                        has_term = true;
                        break;
                    }
                }
                if !has_term {
                    trap_sccs.push(comp.clone());
                }
            } else {
                let is_deadlock = comp.len() == 1 && adj_all[comp[0]].is_empty();
                let is_non_initial_sink = comp.iter().all(|u| !init_nodes.contains(u));
                if is_deadlock || is_non_initial_sink {
                    trap_sccs.push(comp.clone());
                } else if comp.len() > 1 && info_absorbing_sizes.len() < 2 {
                    info_absorbing_sizes.push(comp.len());
                }
            }
        }
    }

    let trap_samples: Vec<TrapSample> = trap_sccs
        .iter()
        .take(3)
        .map(|comp| {
            let kind = if comp.len() == 1 && adj_all[comp[0]].is_empty() {
                "1-state non-terminal deadlock".to_string()
            } else if comp.len() == 1 {
                "1-state absorbing self-loop".to_string()
            } else {
                format!("{}-state absorbing livelock cycle", comp.len())
            };
            let sample_states: Vec<Vec<usize>> = comp
                .iter()
                .rev()
                .take(3)
                .map(|&u| states[u].clone())
                .collect();
            TrapSample {
                kind,
                total_len: comp.len(),
                states: sample_states,
            }
        })
        .collect();

    let has_expanded = expanded.iter().any(|&e| e);
    let mut pair_results = Vec::with_capacity(req.comm_pairs.len());
    if req.has_declared_actions {
        for &(ai, bi) in &req.comm_pairs {
            let adj_a = &adj_by_action[ai];
            let adj_b = &adj_by_action[bi];

            let rel_eq = if !truncated {
                let mut all_eq = true;
                for u in 0..num_states {
                    let ab: HashSet<usize> = adj_a[u]
                        .iter()
                        .flat_map(|&v| adj_b[v].iter().copied())
                        .collect();
                    let ba: HashSet<usize> = adj_b[u]
                        .iter()
                        .flat_map(|&w| adj_a[w].iter().copied())
                        .collect();
                    if ab != ba {
                        all_eq = false;
                        break;
                    }
                }
                Some(all_eq)
            } else {
                None
            };

            let mut asym_state: Option<(Vec<usize>, bool)> = None;
            if has_expanded {
                for u in 0..num_states {
                    if !expanded[u]
                        || adj_a[u].iter().any(|&v| !expanded[v])
                        || adj_b[u].iter().any(|&w| !expanded[w])
                    {
                        continue;
                    }
                    let ab: HashSet<usize> = adj_a[u]
                        .iter()
                        .flat_map(|&v| adj_b[v].iter().copied())
                        .collect();
                    let ba: HashSet<usize> = adj_b[u]
                        .iter()
                        .flat_map(|&w| adj_a[w].iter().copied())
                        .collect();
                    if ab != ba {
                        let ab_first = !ab.is_empty() && ba.is_empty();
                        asym_state = Some((states[u].clone(), ab_first));
                        break;
                    }
                }
            }

            let has_reachable_2step = (0..num_states).any(|u| {
                expanded[u] && adj_a[u].iter().any(|&v| expanded[v] && !adj_b[v].is_empty())
            });

            pair_results.push(PairSummary {
                a: ai,
                b: bi,
                rel_eq,
                asym_state,
                has_reachable_2step,
            });
        }
    }

    let reachable_flat = if req.need_reachability {
        let mut flat = Vec::with_capacity(num_states * num_vars);
        for st in &states {
            flat.extend_from_slice(st);
        }
        Some(flat)
    } else {
        None
    };

    Ok(StructureBfsOutput {
        num_states,
        num_vars,
        truncated,
        scc_count: sccs.len(),
        bottom_scc_count,
        deadlock_count: deadlock_nodes.len(),
        deadlock_samples,
        trap_scc_count: trap_sccs.len(),
        trap_samples,
        info_absorbing_sizes,
        pair_results,
        reachable_flat,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::json::parse_json;

    #[test]
    fn batch_parser_validates_bounds() {
        let ok_j = parse_json(r#"{"problems":[{"num_vars":2,"clauses":[[1,-2],[]]}]}"#).unwrap();
        let probs = parse_batch_problems(&ok_j).unwrap();
        assert_eq!(probs.len(), 1);
        assert_eq!(probs[0].compiled.num_vars, 2);

        let bad_j = parse_json(r#"{"problems":[{"num_vars":1,"clauses":[[2]]}]}"#).unwrap();
        assert!(parse_batch_problems(&bad_j).is_err());

        let zero_j = parse_json(r#"{"problems":[{"num_vars":1,"clauses":[[0]]}]}"#).unwrap();
        assert!(parse_batch_problems(&zero_j).is_err());
    }

    #[test]
    fn structure_bfs_deadlock_trap_and_truncation() {
        let req_j = parse_json(
            r#"{
                "semantics":{
                    "mode":"bmc","horizon":0,
                    "vars":[{"name":"pc","kind":"enum","values":["s0","s1","s2"]}],
                    "init":["cur","pc","s0"],
                    "assume":["const",true],
                    "bad":["const",false],
                    "transitions":[
                        {"name":"go","label":"go","rel":["and",[["cur","pc","s0"],["next","pc","s1"]]]},
                        {"name":"loop","label":"loop","rel":["and",[["cur","pc","s1"],["next","pc","s2"]]]},
                        {"name":"back","label":"back","rel":["and",[["cur","pc","s2"],["next","pc","s1"]]]}
                    ],
                    "eventuallies":[],"always_eventuallies":[],"justices":[],"compassions":[]
                },
                "has_declared_actions":true,
                "max_states":100,
                "fallback_init_state":[0],
                "terminal_bexpr":["const",false],
                "has_explicit_terminal":false,
                "comm_pairs":[[0,1]],
                "need_reachability":true
            }"#,
        )
        .unwrap();
        let req = StructureBfsRequest::from_json(&req_j).unwrap();
        let out = run_structure_bfs(&req, None).unwrap();
        assert_eq!(out.num_states, 3);
        assert!(!out.truncated);
        assert_eq!(out.deadlock_count, 0);
        assert_eq!(out.trap_scc_count, 1);
        assert_eq!(out.trap_samples[0].kind, "2-state absorbing livelock cycle");
        assert!(out.pair_results[0].asym_state.is_some());
        assert!(out.pair_results[0].has_reachable_2step);
        assert_eq!(out.reachable_flat.unwrap().len(), 3);

        // Truncated case
        let trunc_req_j = parse_json(
            &req_j
                .to_json_string()
                .replace("\"max_states\":100", "\"max_states\":2"),
        )
        .unwrap();
        let trunc_req = StructureBfsRequest::from_json(&trunc_req_j).unwrap();
        let trunc_out = run_structure_bfs(&trunc_req, None).unwrap();
        assert!(trunc_out.truncated);
        assert_eq!(trunc_out.num_states, 2);
        assert!(trunc_out.pair_results[0].rel_eq.is_none());
    }
}
