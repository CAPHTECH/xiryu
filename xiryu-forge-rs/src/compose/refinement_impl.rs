use super::*;
use crate::json::Json;
use crate::sha256::sha256_hex;
use refinement_spec::{CachedRefinement, Refinement, Split};

const SCHEMA: &str = "xiryu-compose-partitions/v1";

pub(crate) fn cached_refine(
    model: &Product,
    limits: Limits,
    old: Option<&Json>,
) -> Result<Option<CachedRefinement>, String> {
    let plan = model.plan()?;
    if model.rules.is_empty() {
        return Ok(None);
    }
    let previous = old
        .filter(|cache| cache.get("schema").and_then(Json::as_str) == Some(SCHEMA))
        .and_then(|cache| cache.get("entries"));
    let mut parts = initial_parts(model);
    let mut owners = Vec::new();
    let mut reused = Vec::new();
    for part in &mut parts {
        let domain = part.domain;
        let version = env!("CARGO_PKG_VERSION");
        let key = sha256_hex(format!("{SCHEMA}/{version}/{domain:?}").as_bytes());
        let initial_count = part.count;
        let hint = previous
            .and_then(|entries| entries.get(&domain.name))
            .filter(|entry| entry.get("key").and_then(Json::as_str) == Some(key.as_str()))
            .and_then(|entry| entry.get("blocks"))
            .and_then(Json::as_array);
        if hint.and_then(|blocks| part.reuse(blocks)).is_some() {
            reused.push(domain.name.clone());
        }
        owners.push((initial_count, key));
    }
    let mut result = run(model, &plan, limits, &mut parts)?;
    if result.is_none() && !reused.is_empty() {
        // A finer starting partition can exceed a limit that Q1 would meet.
        reused.clear();
        parts = initial_parts(model);
        result = run(model, &plan, limits, &mut parts)?;
    }
    let Some(report) = result else {
        return Ok(None);
    };
    let mut entries = Vec::new();
    for (part, (initial_count, key)) in parts.into_iter().zip(owners) {
        if part.count > initial_count {
            let blocks = part
                .block
                .into_iter()
                .map(|b| Json::Int(b as i64))
                .collect();
            let entry = Json::Object(vec![
                ("key".into(), Json::Str(key)),
                ("blocks".into(), Json::Array(blocks)),
            ]);
            entries.push((part.domain.name.clone(), entry));
        }
    }
    Ok(Some(CachedRefinement {
        report,
        reused,
        cache: Json::Object(vec![
            ("schema".into(), Json::Str(SCHEMA.into())),
            ("entries".into(), Json::Object(entries)),
        ]),
    }))
}

type Atom = (String, Value);

// The validated owner has no dots, but a column name may have several.
fn local<'a>(d: &'a Domain, (key, value): &Atom) -> Option<impl Fn(usize) -> bool + 'a> {
    let (owner, column) = key.split_once('.')?;
    if owner != d.name {
        return None;
    }
    let values = &d.public[column];
    let value = *value;
    Some(move |s| values[s] == value)
}

struct Partition<'a> {
    domain: &'a Domain,
    starts: Vec<usize>,
    block: Vec<usize>,
    count: usize,
}

impl<'a> Partition<'a> {
    fn new(domain: &'a Domain, model: &Product) -> Self {
        let tests: Vec<_> = model
            .rules
            .iter()
            .flat_map(|r| &r.forbidden)
            .filter_map(|atom| local(domain, atom))
            .collect();
        let mut ids = BTreeMap::new();
        let block = (0..domain.states)
            .map(|s| {
                let key: Vec<_> = tests.iter().map(|test| test(s)).collect();
                let next = ids.len();
                *ids.entry(key).or_insert(next)
            })
            .collect();
        // The initial conjunction factors by owner. Filter before projection.
        let mut starts = domain.initial.clone();
        for test in model.initial.iter().filter_map(|atom| local(domain, atom)) {
            starts.retain(|&s| test(s));
        }
        Self {
            domain,
            starts,
            block,
            count: ids.len(),
        }
    }

    // Each hinted block must have a single parent in the current Q1 partition.
    // Validate the whole vector before replacing any of that partition.
    fn reuse(&mut self, blocks: &[Json]) -> Option<()> {
        if blocks.len() != self.block.len() {
            return None;
        }
        let mut parents = vec![None; blocks.len()];
        let mut block = Vec::with_capacity(blocks.len());
        let mut count = 0;
        for (label, &parent) in blocks.iter().zip(&self.block) {
            let id = usize::try_from(label.as_i64()?).ok()?;
            match parents.get_mut(id)?.replace(parent) {
                None => count += 1,
                Some(old) if old != parent => return None,
                Some(_) => {}
            }
            block.push(id);
        }
        if count <= self.count || parents[..count].contains(&None) {
            return None;
        }
        self.block = block;
        self.count = count;
        Some(())
    }

    fn split(&mut self, source: usize, test: impl Fn(usize) -> bool) -> Result<(), String> {
        let mut moved = false;
        let mut stayed = false;
        for (s, b) in self.block.iter_mut().enumerate() {
            if *b == source {
                if test(s) {
                    *b = self.count;
                    moved = true;
                } else {
                    stayed = true;
                }
            }
        }
        if !moved || !stayed {
            return Err("refinement did not split the source block".into());
        }
        self.count += 1;
        Ok(())
    }
}

// A Boolean column per distinct equality allows even conflicting guard
// equalities to hold existentially. Rule equalities are constant on each block.
fn quotient(model: &Product, parts: &[Partition<'_>]) -> Product {
    let atoms: BTreeSet<_> = model
        .rules
        .iter()
        .flat_map(|r| &r.forbidden)
        .chain(
            model
                .domains
                .iter()
                .flat_map(|d| &d.actions)
                .flat_map(|a| &a.guard),
        )
        .collect();
    let mut names = BTreeMap::new();
    let mut domains = vec![];
    for p in parts {
        let d = p.domain;
        let mut public = BTreeMap::new();
        for &atom in &atoms {
            if let Some(test) = local(d, atom) {
                let column = format!("test{}", public.len());
                names.insert(atom, format!("{}.{column}", d.name));
                let mut values = vec![Value::Bool(false); p.count];
                for (s, &b) in p.block.iter().enumerate() {
                    if test(s) {
                        values[b] = Value::Bool(true);
                    }
                }
                public.insert(column, values);
            }
        }
        let mut initial = vec![];
        let mut seen = BTreeSet::new();
        for &s in &p.starts {
            if seen.insert(p.block[s]) {
                initial.push(p.block[s]);
            }
        }
        let mut actions = d.actions.clone();
        for action in &mut actions {
            let mut edges = BTreeSet::new();
            action.edges.retain_mut(|edge| {
                *edge = (p.block[edge.0], p.block[edge.1]);
                edges.insert(*edge)
            });
        }
        domains.push(Domain {
            name: d.name.clone(),
            states: p.count,
            initial,
            public,
            actions,
        });
    }
    let mut rules = model.rules.clone();
    for atom in rules.iter_mut().flat_map(|r| &mut r.forbidden).chain(
        domains
            .iter_mut()
            .flat_map(|d| &mut d.actions)
            .flat_map(|a| &mut a.guard),
    ) {
        *atom = (names[&*atom].clone(), Value::Bool(true));
    }
    Product {
        domains,
        initial: vec![],
        sync: model.sync.clone(),
        rules,
    }
}

enum Candidate {
    Witness(Trace),
    Spurious(Split),
}

// For a fixed sequence of groups and blocks, all constraints factor by
// owner. Keep all feasible local endpoints and one predecessor per endpoint.
// This avoids enumerating their Cartesian product even for joint steps.
fn concretize(
    model: &Product,
    plan: &Plan<'_>,
    parts: &mut [Partition<'_>],
    path: &Trace,
    target: String,
) -> Result<Candidate, String> {
    let starts: Vec<BTreeMap<usize, usize>> = parts
        .iter()
        .enumerate()
        .map(|(i, p)| {
            p.starts
                .iter()
                .filter(|&&s| p.block[s] == path[0].state[i])
                .map(|&s| (s, s))
                .collect()
        })
        .collect();
    let mut layers = vec![starts];
    for (k, pair) in path.windows(2).enumerate() {
        let group = &plan[&pair[1].actions];
        let mut next = vec![];
        for (i, p) in parts.iter_mut().enumerate() {
            let source = pair[0].state[i];
            let dest = pair[1].state[i];
            let current = &mut layers[k][i];
            let spurious = || {
                Candidate::Spurious(Split {
                    owner: model.domains[i].name.clone(),
                    step: k + 1,
                    target: target.clone(),
                    actions: path.iter().skip(1).map(|s| s.actions.clone()).collect(),
                })
            };
            for test in group
                .iter()
                .flat_map(|(_, a)| &a.guard)
                .filter_map(|atom| local(&model.domains[i], atom))
            {
                current.retain(|&s, _| test(s));
                if current.is_empty() {
                    p.split(source, test)?;
                    return Ok(spurious());
                }
            }
            let mut parents = BTreeMap::new();
            if let Some((_, a)) = group.iter().find(|(owner, _)| *owner == i) {
                for &(s, t) in &a.edges {
                    if current.contains_key(&s) && p.block[t] == dest {
                        parents.entry(t).or_insert(s);
                    }
                }
                if parents.is_empty() {
                    let enabled: BTreeSet<_> = a
                        .edges
                        .iter()
                        .filter_map(|&(s, t)| (p.block[t] == dest).then_some(s))
                        .collect();
                    p.split(source, |s| enabled.contains(&s))?;
                    return Ok(spurious());
                }
            } else if source == dest {
                parents.extend(current.keys().map(|&s| (s, s)));
            } else {
                return Err("abstract step changed an idle owner".into());
            }
            next.push(parents);
        }
        layers.push(next);
    }
    let mut state = layers[path.len() - 1]
        .iter()
        .map(|parents| {
            parents
                .keys()
                .next()
                .copied()
                .ok_or("missing concrete endpoint")
        })
        .collect::<Result<Vec<_>, _>>()?;
    let mut trace = vec![];
    for (step, layer) in path.iter().zip(layers).rev() {
        trace.push(model.step(state.clone(), step.actions.clone()));
        for (s, parents) in state.iter_mut().zip(layer) {
            *s = parents[s];
        }
    }
    trace.reverse();
    model.replay(&trace)?;
    Ok(Candidate::Witness(trace))
}

pub(crate) fn refine(model: &Product, limits: Limits) -> Result<Option<Refinement>, String> {
    let plan = model.plan()?;
    if model.rules.is_empty() {
        return Ok(None);
    }
    run(model, &plan, limits, &mut initial_parts(model))
}

fn initial_parts(model: &Product) -> Vec<Partition<'_>> {
    model
        .domains
        .iter()
        .map(|d| Partition::new(d, model))
        .collect()
}

fn run(
    model: &Product,
    plan: &Plan<'_>,
    limits: Limits,
    parts: &mut [Partition<'_>],
) -> Result<Option<Refinement>, String> {
    let mut round_states = vec![];
    let mut splits = vec![];
    'round: loop {
        let report = quotient(model, parts).graph_report(limits)?;
        if report.status != Status::Complete {
            return Ok(None);
        }
        round_states.push(report.states);
        let mut violations = BTreeMap::new();
        let mut required: BTreeSet<_> = plan
            .iter()
            .flat_map(|(keys, group)| keys.iter().zip(group))
            .filter_map(|(key, (_, a))| a.required.then_some(key))
            .collect();
        // Graph prefixes are breadth first and include self-loops. A replay
        // can discharge several rules and required partners at the same time.
        for path in &report.prefixes {
            let last = path.last().ok_or("empty abstract prefix")?;
            let target = last
                .violations
                .iter()
                .find(|(_, name)| !violations.contains_key(name))
                .map(|(_, name)| format!("rule:{name}"))
                .or_else(|| {
                    last.actions
                        .iter()
                        .find(|name| required.contains(name))
                        .map(|name| format!("require:{name}"))
                });
            let Some(target) = target else { continue };
            match concretize(model, plan, parts, path, target)? {
                Candidate::Spurious(split) => {
                    splits.push(split);
                    continue 'round;
                }
                Candidate::Witness(trace) => {
                    if trace.last().map(|s| &s.violations) != Some(&last.violations) {
                        return Err("concrete and abstract violations disagree".into());
                    }
                    for (_, name) in &last.violations {
                        violations
                            .entry(name.clone())
                            .or_insert_with(|| trace.clone());
                    }
                    for name in &last.actions {
                        required.remove(name);
                    }
                }
            }
        }
        if !required.is_empty() {
            return Ok(None);
        }
        return Ok(Some(Refinement {
            round_states,
            splits,
            violations,
        }));
    }
}
