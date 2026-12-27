//! Reuse diff's translation validation and Path B exploration with container
//! support and finite import budgets enforced by `ComposeImportPolicy`.
use super::*;
use crate::compose::import_impl::DefaultComposeImportPolicy;
use crate::compose::import_spec::{
    ComponentShapeSummary, ComposeImportBudget, ComposeImportPolicy, DeclVarSummary,
};

pub(in crate::cli) struct Local {
    pub states: Vec<Json>,
    pub initial: usize,
    pub edges: BTreeMap<String, Vec<(usize, usize)>>,
    pub columns: BTreeMap<String, VarValues>,
    pub bad: Vec<Json>,
}

fn message(e: CliErr) -> String {
    match e {
        CliErr::Spec(m) | CliErr::Msg(m) => m,
    }
}

pub(in crate::cli) fn load(owner: &str, path: &Path, domain: &str) -> Result<Local, String> {
    let policy = DefaultComposeImportPolicy;
    let budget = ComposeImportBudget::default();
    let schema = load_schema_by_arg(domain).map_err(message)?;
    let cfg = check_solver().map_err(message)?;
    let m = Model::load(&cfg, path, &schema).map_err(|e| match e {
        LoadErr::Cli(e) => message(e),
        LoadErr::Rejected(m) => format!("translation proof rejected: {m}"),
    })?;
    let shape = ComponentShapeSummary {
        is_safety_mode: matches!(m.spec.mode, Mode::Bmc | Mode::Induction),
        has_raw_trans: !m.decl.raw_trans.is_empty(),
        has_temporal_or_fairness: !m.decl.fairs.is_empty()
            || !m.decl.weak_fairs.is_empty()
            || !m.decl.strong_fairs.is_empty()
            || !m.decl.eventuallies.is_empty()
            || !m.decl.always_eventuallies.is_empty(),
        vars: m
            .decl
            .effective_decls()
            .iter()
            .map(|v| DeclVarSummary {
                display_name: decl_expr::display_name(v),
                is_internal: v.is_internal,
                is_container_internal: v.is_container_internal,
            })
            .collect(),
    };
    policy
        .validate_component_shape(owner, &shape)
        .map_err(|e| e.to_string())?;
    let mut columns = BTreeMap::new();
    for d in m.decl.effective_decls() {
        let mut values = d.values.clone();
        if let VarValues::Strings(names) = &mut values {
            names.sort();
        }
        columns.insert(decl_expr::display_name(&d), values);
    }
    // Include unreachable forbidden valuations too. A later version might
    // reach them after removing the old property and changing a guard.
    let bad_cap = budget.max_bad_valuations.saturating_add(1);
    let bad_states = match models(&m.sem, &m.sem.bad, Layer::Cur, bad_cap, None) {
        Ok(s) => s,
        Err(ExploreError::Budget(msg)) => {
            return Err(policy
                .check_budget(budget, 0, 0, bad_cap, 0)
                .err()
                .map(|e| e.to_string())
                .unwrap_or(msg));
        }
        Err(e) => return Err(format!("local safety enumeration: {e:?}")),
    };
    policy
        .check_budget(budget, 0, 0, bad_states.len(), 0)
        .map_err(|e| e.to_string())?;
    let bad: Vec<Json> = bad_states.iter().map(|s| m.state_json(s)).collect();
    let state_cap = budget.max_local_states.saturating_add(1);
    let mut states: Vec<_> = match m.initial(state_cap) {
        Ok(s) => s.into_iter().collect(),
        Err(SearchError::Budget(msg)) => {
            return Err(policy
                .check_budget(budget, state_cap, 0, bad.len(), 0)
                .err()
                .map(|e| e.to_string())
                .unwrap_or(msg));
        }
        Err(e) => return Err(format!("{e:?}")),
    };
    policy
        .check_budget(budget, states.len(), 0, bad.len(), 0)
        .map_err(|e| e.to_string())?;
    let initial = states.len();
    if initial == 0 {
        return Err("no admissible local initial state".into());
    }
    let mut ids: BTreeMap<_, _> = states
        .iter()
        .cloned()
        .enumerate()
        .map(|(i, s)| (s, i))
        .collect();
    let mut edges: BTreeMap<String, Vec<_>> =
        m.actions.keys().map(|k| (k.clone(), vec![])).collect();
    let action_count = edges.len();
    let branch_cap = budget.max_branching_per_step.saturating_add(1);
    let mut i = 0;
    while i < states.len() {
        policy
            .check_budget(budget, states.len(), action_count, bad.len(), 0)
            .map_err(|e| e.to_string())?;
        for (label, pairs) in &mut edges {
            let nexts = match m.successors(&states[i], label, budget.max_branching_per_step) {
                Ok(n) => n,
                Err(SearchError::Budget(msg)) => {
                    return Err(policy
                        .check_budget(budget, states.len(), action_count, bad.len(), branch_cap)
                        .err()
                        .map(|e| e.to_string())
                        .unwrap_or(msg));
                }
                Err(e) => return Err(format!("{e:?}")),
            };
            policy
                .check_budget(budget, states.len(), action_count, bad.len(), nexts.len())
                .map_err(|e| e.to_string())?;
            for next in nexts {
                let target = *ids.entry(next.clone()).or_insert_with(|| {
                    states.push(next);
                    states.len() - 1
                });
                pairs.push((i, target));
            }
            policy
                .check_budget(budget, states.len(), action_count, bad.len(), 0)
                .map_err(|e| e.to_string())?;
        }
        i += 1;
    }
    Ok(Local {
        states: states.iter().map(|s| m.state_json(s)).collect(),
        initial,
        edges,
        columns,
        bad,
    })
}
