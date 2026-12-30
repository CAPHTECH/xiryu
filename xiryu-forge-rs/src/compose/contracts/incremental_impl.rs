use super::incremental_spec::Incremental;
use super::*;
use crate::json::Json;
use crate::sha256::sha256_hex;
use std::collections::BTreeSet;

const SCHEMA: &str = "xiryu-compose-cache/v1";

pub(crate) fn incremental(
    model: &Product,
    limits: Limits,
    old: Option<&Json>,
) -> Result<Option<Incremental>, String> {
    let previous = old
        .filter(|cache| cache.get("schema").and_then(Json::as_str) == Some(SCHEMA))
        .and_then(|cache| cache.get("entries"));
    let mut entries = Vec::new();
    let mut checked = Vec::new();
    let mut reused = Vec::new();
    let reduction = strategy_impl::projections(model, |owner, projection| {
        // Debug covers the entire projection. A representation change simply
        // invalidates this disposable cache.
        let version = env!("CARGO_PKG_VERSION");
        let input = format!("{SCHEMA}/{version}/{limits:?}/{projection:?}");
        let key = sha256_hex(input.as_bytes());
        let paths = previous
            .and_then(|entries| entries.get(&owner))
            .filter(|entry| entry.get("key").and_then(Json::as_str) == Some(key.as_str()))
            .and_then(|entry| entry.get("paths"))
            .filter(|paths| verifies(projection, limits, paths).is_some());

        let (states, paths) = if let Some(paths) = paths {
            reused.push(owner.clone());
            (0, paths.clone())
        } else {
            let report = projection.graph_report(limits)?;
            if !report.safe() {
                return Ok(None);
            }
            checked.push(owner.clone());
            (report.states, witnesses(projection, &report.prefixes))
        };
        let entry = Json::Object(vec![
            ("key".into(), Json::Str(key)),
            ("paths".into(), paths),
        ]);
        entries.push((owner, entry));
        Ok(Some(states))
    })?;
    Ok(reduction.map(|reduction| Incremental {
        reduction,
        checked,
        reused,
        cache: Json::Object(vec![
            ("schema".into(), Json::Str(SCHEMA.into())),
            ("entries".into(), Json::Object(entries)),
        ]),
    }))
}

fn required(projection: &Product) -> BTreeSet<String> {
    let mut names = BTreeSet::new();
    for domain in &projection.domains {
        for action in &domain.actions {
            if action.required {
                names.insert(format!("{}.{}", domain.name, action.name));
            }
        }
    }
    names
}

fn witnesses(projection: &Product, prefixes: &[Trace]) -> Json {
    let mut missing = required(projection);
    let mut paths = Vec::new();
    // Each explored edge ends one prefix, including loops and atomic steps.
    for trace in prefixes {
        let Some(last) = trace.last() else { continue };
        let before = missing.len();
        for action in &last.actions {
            missing.remove(action);
        }
        if missing.len() < before {
            paths.push(Json::Array(trace.iter().map(encode_step).collect()));
            if missing.is_empty() {
                break;
            }
        }
    }
    Json::Array(paths)
}

fn encode_step(step: &Step) -> Json {
    Json::Array(vec![
        Json::Array(step.actions.iter().cloned().map(Json::Str).collect()),
        Json::Array(step.state.iter().map(|&i| Json::Int(i as i64)).collect()),
    ])
}

fn verifies(projection: &Product, limits: Limits, paths: &Json) -> Option<()> {
    let mut missing = required(projection);
    for path in paths.as_array()? {
        let steps = path.as_array()?;
        if steps.len() < 2 || steps.len() - 1 > limits.depth {
            return None;
        }
        let trace: Trace = steps
            .iter()
            .map(|s| decode_step(projection, s))
            .collect::<Option<_>>()?;
        projection.replay(&trace).ok()?;
        for step in trace.iter().skip(1) {
            for action in &step.actions {
                missing.remove(action);
            }
        }
    }
    missing.is_empty().then_some(())
}

fn decode_step(projection: &Product, step: &Json) -> Option<Step> {
    let [actions, state] = step.as_array()? else {
        return None;
    };
    let indices = state.as_array()?;
    if indices.len() != projection.domains.len() {
        return None;
    }
    let mut state = Vec::with_capacity(indices.len());
    for (value, domain) in indices.iter().zip(&projection.domains) {
        let index = usize::try_from(value.as_i64()?).ok()?;
        if index >= domain.states {
            return None;
        }
        state.push(index);
    }
    let actions = actions
        .as_array()?
        .iter()
        .map(|a| a.as_str().map(str::to_owned))
        .collect::<Option<_>>()?;
    Some(projection.step(state, actions))
}
