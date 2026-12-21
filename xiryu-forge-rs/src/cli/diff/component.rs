//! Reuse diff's translation validation and deterministic Path B exploration.
//! Interleaving and synchronizing steps only restrict local histories.
use super::*;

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

pub(in crate::cli) fn load(path: &Path, domain: &str) -> Result<Local, String> {
    const CAP: usize = 4096;
    let schema = load_schema_by_arg(domain).map_err(message)?;
    let cfg = check_solver().map_err(message)?;
    let m = Model::load(&cfg, path, &schema).map_err(|e| match e {
        LoadErr::Cli(e) => message(e),
        LoadErr::Rejected(m) => format!("translation proof rejected: {m}"),
    })?;
    if !matches!(m.spec.mode, Mode::Bmc | Mode::Induction)
        || !m.decl.raw_trans.is_empty()
        || !m.decl.fairs.is_empty()
        || !m.decl.weak_fairs.is_empty()
        || !m.decl.strong_fairs.is_empty()
        || !m.decl.eventuallies.is_empty()
        || !m.decl.always_eventuallies.is_empty()
        || m.decl.decls.iter().any(|v| v.is_internal)
    {
        return Err("compose requires a scalar safety model with named operations".into());
    }
    let mut columns = BTreeMap::new();
    for d in &m.decl.decls {
        let mut values = d.values.clone();
        if let VarValues::Strings(names) = &mut values {
            names.sort();
        }
        columns.insert(decl_expr::display_name(d), values);
    }
    // Include unreachable forbidden valuations too. A later version might
    // reach them after removing the old property and changing a guard.
    let bad = models(&m.sem, &m.sem.bad, Layer::Cur, CAP, None)
        .map_err(|e| format!("local safety enumeration: {e:?}"))?
        .iter()
        .map(|s| m.state_json(s))
        .collect();
    let mut states: Vec<_> = m
        .initial(CAP)
        .map_err(|e| format!("{e:?}"))?
        .into_iter()
        .collect();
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
    let mut i = 0;
    while i < states.len() {
        if states.len() > CAP || states.len().saturating_mul(edges.len()) > 100_000 {
            return Err("local component exceeds 4096 states or 100000 state/action pairs".into());
        }
        for (label, pairs) in &mut edges {
            if let Some(next) = m
                .successor(&states[i], label, CAP)
                .map_err(|e| format!("{e:?}"))?
            {
                let target = *ids.entry(next.clone()).or_insert_with(|| {
                    states.push(next);
                    states.len() - 1
                });
                pairs.push((i, target));
            }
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
