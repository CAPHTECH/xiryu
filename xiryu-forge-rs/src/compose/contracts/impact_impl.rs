use super::impact_spec::{Impact, Scope};
use super::*;
use crate::json::Json;
use crate::sha256::sha256_hex;

const SCHEMA: &str = "xiryu-compose-impact-cache/v1";

fn projections(model: &Product) -> Option<BTreeMap<Vec<String>, Product>> {
    if model.rules.is_empty() || initial(model).is_none() {
        return None;
    }
    let mut scopes = BTreeMap::<Vec<String>, Product>::new();
    let mut add = |local: Product| {
        if local.domains.len() == model.domains.len() {
            return None;
        }
        let mut owners: Vec<_> = local.domains.iter().map(|d| d.name.clone()).collect();
        owners.sort();
        if let Some(scope) = scopes.get_mut(&owners) {
            scope.rules.extend(local.rules);
            // Equal owner sets preserve the same domain and action order.
            for (d, other) in scope.domains.iter_mut().zip(local.domains) {
                for (a, source) in d.actions.iter_mut().zip(other.actions) {
                    a.required |= source.required;
                }
            }
        } else {
            scopes.insert(owners, local);
        }
        Some(())
    };
    for rule in &model.rules {
        let observed = reads(&rule.forbidden).next()?;
        let name = match &rule.kind {
            Kind::Safety => observed,
            Kind::Assumption(owner) | Kind::Guarantee(owner) => owner,
        };
        add(projection(model, name, vec![rule.clone()], false))?;
    }
    for d in &model.domains {
        if d.actions.iter().any(|a| a.required) {
            add(projection(model, &d.name, vec![], true))?;
        }
    }
    Some(scopes)
}

fn required(model: &Product) -> BTreeSet<String> {
    let mut names = BTreeSet::new();
    for d in &model.domains {
        for a in &d.actions {
            if a.required {
                names.insert(format!("{}.{}", d.name, a.name));
            }
        }
    }
    names
}

pub(crate) fn impact(
    model: &Product,
    limits: Limits,
    cache: Option<&Json>,
) -> Result<Option<Impact>, String> {
    model.plan()?;
    let Some(scopes) = projections(model) else {
        return Ok(None);
    };
    let previous = cache
        .filter(|c| c.get("schema").and_then(Json::as_str) == Some(SCHEMA))
        .and_then(|c| c.get("entries"));
    let mut entries = Vec::new();
    let mut checked = Vec::new();
    let mut reused = Vec::new();
    for (owners, local) in scopes {
        let version = env!("CARGO_PKG_VERSION");
        let input = format!("{SCHEMA}/{version}/{limits:?}/{local:?}");
        let key = sha256_hex(input.as_bytes());
        let hit = previous
            .and_then(|entries| entries.get(&key))
            .filter(|rows| validates(&local, limits, rows))
            .and_then(Json::as_array);
        let (dest, rows) = if let Some(rows) = hit {
            (&mut reused, rows.to_vec())
        } else {
            let report = local.graph_report(limits)?;
            if !report.safe() {
                return Ok(None);
            }
            (&mut checked, certificate(&report.prefixes))
        };
        dest.push(Scope {
            owners,
            rules: local.rules.iter().map(|r| r.name.clone()).collect(),
            required: required(&local).into_iter().collect(),
            states: rows.len(),
        });
        entries.push((key, Json::Array(rows)));
    }
    Ok(Some(Impact {
        checked,
        reused,
        cache: Json::Object(vec![
            ("schema".into(), Json::Str(SCHEMA.into())),
            ("entries".into(), Json::Object(entries)),
        ]),
    }))
}

// Graph exploration emits prefixes in breadth-first order, including revisits.
fn certificate(prefixes: &[Trace]) -> Vec<Json> {
    let mut seen = BTreeSet::new();
    let mut rows = Vec::new();
    for path in prefixes {
        let Some((end, prior)) = path.split_last() else {
            continue;
        };
        if seen.insert(&end.state) {
            rows.push(Json::Array(vec![
                Json::Int(prior.len() as i64),
                Json::Array(end.state.iter().map(|&s| Json::Int(s as i64)).collect()),
            ]));
        }
    }
    rows
}

fn distances(model: &Product, rows: &Json) -> Option<BTreeMap<Vec<usize>, usize>> {
    let mut result = BTreeMap::new();
    for row in rows.as_array()? {
        let [distance, state] = row.as_array()? else {
            return None;
        };
        let distance = usize::try_from(distance.as_i64()?).ok()?;
        let indices = state.as_array()?;
        if indices.len() != model.domains.len() {
            return None;
        }
        let mut state = Vec::with_capacity(indices.len());
        for (value, domain) in indices.iter().zip(&model.domains) {
            let index = usize::try_from(value.as_i64()?).ok()?;
            if index >= domain.states {
                return None;
            }
            state.push(index);
        }
        if result.insert(state, distance).is_some() {
            return None;
        }
    }
    Some(result)
}

pub(super) fn validates(model: &Product, limits: Limits, rows: &Json) -> bool {
    let Ok(plan) = model.plan() else { return false };
    let Some(dist) = distances(model, rows) else {
        return false;
    };
    let mut remaining = limits.tuples;
    let mut witnessed = BTreeSet::new();
    let starts = model.domains.iter().map(|d| d.initial.clone()).collect();
    for start in tuples(starts) {
        if remaining == 0 {
            return false;
        }
        remaining -= 1;
        let step = model.step(start, vec![]);
        if matches(&step.observations, &model.initial) {
            if dist.get(&step.state) != Some(&0) {
                return false;
            }
            witnessed.insert(step.state);
        }
    }
    if witnessed.is_empty() {
        return false;
    }

    // A tight incoming edge certifies a path by induction on distance.
    // Checking every enabled edge excludes shorter paths and missing states.
    let mut missing = required(model);
    for (state, &depth) in &dist {
        let step = model.step(state.clone(), vec![]);
        if !step.violations.is_empty() {
            return false;
        }
        for (names, group) in &plan {
            for target in successors(&step, group) {
                if depth >= limits.depth || remaining == 0 {
                    return false;
                }
                remaining -= 1;
                let Some(&next) = dist.get(&target) else {
                    return false;
                };
                if next > depth + 1 {
                    return false;
                }
                if next == depth + 1 {
                    witnessed.insert(target);
                }
                for name in names {
                    missing.remove(name);
                }
            }
        }
    }
    witnessed.len() == dist.len() && missing.is_empty()
}
