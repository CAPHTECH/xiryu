//! Safety by reachable component contracts and an interface implication (#183).
//! No assumption is used to restrict the transition system.
use super::*;

#[cfg(test)]
mod impact_conformance;
mod impact_impl;
pub(crate) mod impact_spec;
pub(crate) use impact_impl::impact;

#[cfg(test)]
mod incremental_conformance;
mod incremental_impl;
pub(crate) mod incremental_spec;
pub(crate) use incremental_impl::incremental;

#[cfg(test)]
mod strategy_conformance;
mod strategy_impl;
pub(crate) mod strategy_spec;
pub(crate) use strategy_impl::reduce;

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Obligation {
    /// Every reachable state satisfying this owner's assumptions meets its guarantees.
    Local(String),
    /// Establish the owner's assumptions from actual initial states and steps.
    Environment(String),
    /// Every required operation of this owner can occur.
    Enabled(String),
    /// The guarantees imply this cross-domain safety rule on public valuations.
    Business(String),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Failure {
    EmptyInitial,
    ContradictoryAssumptions,
    AssumptionConsistencyLimit,
    Blocked(Vec<String>),
    Local(String),
    Environment(String),
    InsufficientGuarantees(String),
    Limit(Obligation, Status),
}

#[derive(Debug)]
pub struct Assessment {
    pub checked: Vec<Obligation>,
    pub reused: Vec<Obligation>,
    /// Sum across freshly checked projections, implication tables and fallback.
    pub states: usize,
    pub failures: Vec<Failure>,
    /// Only full-product evidence can establish a concrete violation.
    pub fallback: Option<Report>,
    /// Failing projected prefixes, lifted and replayed with nonparticipants idle.
    pub lifted: Vec<Trace>,
    safe: bool,
}

impl Assessment {
    pub fn safe(&self) -> bool {
        self.safe
    }

    pub fn counterexample(&self, rule: &str) -> Option<&Trace> {
        self.lifted
            .iter()
            .chain(self.fallback.iter().flat_map(|r| &r.prefixes))
            .find(|path| {
                path.last()
                    .is_some_and(|s| s.violations.iter().any(|(_, name)| name == rule))
            })
    }
}

/// One preceding generation, successful obligations only. Compare structural
/// inputs, including limits, rather than trusting caller-supplied version IDs.
#[derive(Default)]
pub struct Cache {
    entries: BTreeMap<Obligation, (Product, Limits)>,
}

fn owner(key: &str) -> &str {
    key.split_once('.').unwrap().0
}

fn reads(pattern: &Pattern) -> impl Iterator<Item = &str> {
    pattern.iter().map(|(name, _)| owner(name))
}

// Close under guard reads and entire atomic groups. Removed actions stutter
// on the projection. Every retained transition can run with outsiders idle.
fn projection(full: &Product, name: &str, rules: Vec<Rule>, enabled: bool) -> Product {
    let mut keep = BTreeSet::from([name]);
    for r in &rules {
        keep.extend(reads(&r.forbidden));
    }
    loop {
        let before = keep.len();
        for d in &full.domains {
            if keep.contains(d.name.as_str()) {
                for a in &d.actions {
                    keep.extend(reads(&a.guard));
                }
            }
        }
        for group in &full.sync {
            if group.iter().any(|op| keep.contains(owner(op))) {
                keep.extend(group.iter().map(|key| owner(key)));
            }
        }
        if keep.len() == before {
            break;
        }
    }
    let mut domains = vec![];
    for d in &full.domains {
        if keep.contains(d.name.as_str()) {
            let mut d = d.clone();
            for a in &mut d.actions {
                a.required &= enabled && d.name == name;
            }
            domains.push(d);
        }
    }
    Product {
        domains,
        initial: full
            .initial
            .iter()
            .filter(|(key, _)| keep.contains(owner(key)))
            .cloned()
            .collect(),
        sync: full
            .sync
            .iter()
            .filter(|group| keep.contains(owner(&group[0])))
            .cloned()
            .collect(),
        rules,
    }
}

// Include every guarantee whose observations are in the business rule's
// scope. Omitting a premise strengthens the implication we have to prove.
fn interface(full: &Product, target: &Rule) -> Product {
    let keep: BTreeSet<_> = reads(&target.forbidden).collect();
    let mut rules: Vec<_> = full
        .rules
        .iter()
        .filter(|r| {
            matches!(r.kind, Kind::Guarantee(_)) && reads(&r.forbidden).all(|k| keep.contains(k))
        })
        .cloned()
        .collect();
    rules.push(target.clone());
    table(full, rules)
}

// Only columns referenced by a rule can affect its truth. Other owners
// have nonempty state domains and can extend every row of this table.
fn table(full: &Product, rules: Vec<Rule>) -> Product {
    let keep: BTreeSet<_> = rules.iter().flat_map(|r| reads(&r.forbidden)).collect();
    Product {
        domains: full
            .domains
            .iter()
            .filter(|d| keep.contains(d.name.as_str()))
            .map(|d| Domain {
                name: d.name.clone(),
                states: d.states,
                public: d.public.clone(),
                ..Default::default()
            })
            .collect(),
        rules,
        ..Default::default()
    }
}

fn obligations(full: &Product) -> impl Iterator<Item = (Obligation, Product)> + '_ {
    full.domains
        .iter()
        .flat_map(|d| {
            let name = &d.name;
            let assumptions: Vec<_> = full
                .rules
                .iter()
                .filter(|r| matches!(&r.kind, Kind::Assumption(n) if n == name))
                .cloned()
                .collect();
            let mut guarantees: Vec<_> = full
                .rules
                .iter()
                .filter(|r| matches!(&r.kind, Kind::Guarantee(n) if n == name))
                .cloned()
                .collect();
            let mut jobs = vec![];
            if !guarantees.is_empty() {
                guarantees.extend(assumptions.iter().cloned());
                jobs.push((
                    Obligation::Local(name.clone()),
                    projection(full, name, guarantees, false),
                ));
            }
            if !assumptions.is_empty() {
                jobs.push((
                    Obligation::Environment(name.clone()),
                    projection(full, name, assumptions, false),
                ));
            }
            if d.actions.iter().any(|a| a.required) {
                jobs.push((
                    Obligation::Enabled(name.clone()),
                    projection(full, name, vec![], true),
                ));
            }
            jobs
        })
        .chain(
            full.rules
                .iter()
                .filter(|r| r.kind == Kind::Safety)
                .map(|r| (Obligation::Business(r.name.clone()), interface(full, r))),
        )
}

// A conjunction of public equalities factors by owner. Check even owners
// with no obligations so an empty initial set cannot prove anything.
fn initial(p: &Product) -> Option<Vec<usize>> {
    p.domains
        .iter()
        .map(|d| {
            d.initial.iter().copied().find(|&s| {
                p.initial.iter().all(|(key, v)| {
                    let (name, column) = key.split_once('.').unwrap();
                    name != d.name || d.public[column][s] == *v
                })
            })
        })
        .collect()
}

fn lift(full: &Product, initial: &[usize], local: &Product, path: &Trace) -> Result<Trace, String> {
    let indices: Vec<_> = local
        .domains
        .iter()
        .map(|d| full.domains.iter().position(|f| f.name == d.name).unwrap())
        .collect();
    let mut trace = Vec::new();
    for step in path {
        let mut state = initial.to_vec();
        for (&idx, &s) in indices.iter().zip(&step.state) {
            state[idx] = s;
        }
        let global = full.step(state, step.actions.clone());
        if step
            .observations
            .iter()
            .any(|(k, v)| global.observations.get(k) != Some(v))
            || !step
                .violations
                .iter()
                .all(|v| global.violations.contains(v))
        {
            return Err("projection disagrees with full observations or obligations".into());
        }
        trace.push(global);
    }
    full.replay(&trace)?;
    Ok(trace)
}

// Mixed radix enumeration without allocating all state indices up front.
fn valuations(
    domains: &[Domain],
    limit: usize,
    states: &mut usize,
    mut visit: impl FnMut(&[usize]) -> bool,
) -> Option<bool> {
    let mut row = vec![0; domains.len()];
    for _ in 0..limit {
        *states += 1;
        if visit(&row) {
            return Some(true);
        }
        let mut carry = true;
        for (x, d) in row.iter_mut().zip(domains) {
            *x += 1;
            if *x < d.states {
                carry = false;
                break;
            }
            *x = 0;
        }
        if carry {
            return Some(false);
        }
    }
    None
}

fn discharge(
    job: &Obligation,
    p: &Product,
    limits: Limits,
    result: &mut Assessment,
    full: &Product,
    initial: &[usize],
) -> Result<Option<Failure>, String> {
    if let Obligation::Business(name) = job {
        let counter = valuations(&p.domains, limits.tuples, &mut result.states, |row| {
            let s = p.step(row.to_vec(), vec![]);
            s.violations.len() == 1 && s.violations[0].0 == Kind::Safety
        });
        return Ok(match counter {
            Some(false) => None,
            Some(true) => Some(Failure::InsufficientGuarantees(name.clone())),
            None => Some(Failure::Limit(job.clone(), Status::TupleLimit)),
        });
    }
    let report = p.check(limits)?;
    result.states += report.states;
    // A finite failing prefix remains evidence even if later expansion
    // exhausts its budget. A cutoff can never establish a positive proof.
    let mut failed = None;
    let mut witnessed = BTreeSet::new();
    for path in &report.prefixes {
        let step = path.last().unwrap();
        let failure = match job {
            Obligation::Local(name)
                if !step.violations.is_empty()
                    && step
                        .violations
                        .iter()
                        .all(|(k, _)| matches!(k, Kind::Guarantee(_))) =>
            {
                Failure::Local(name.clone())
            }
            Obligation::Environment(name) if !step.violations.is_empty() => {
                Failure::Environment(name.clone())
            }
            _ => continue,
        };
        failed = Some(failure);
        if step
            .violations
            .iter()
            .all(|(_, name)| witnessed.contains(name))
        {
            continue;
        }
        let trace = lift(full, initial, p, path)?;
        // A lifted path can expose a different business violation that
        // recovers before the local failure. Preserve that shorter prefix.
        for (i, step) in trace.iter().enumerate() {
            let mut new = false;
            for (_, name) in &step.violations {
                new |= witnessed.insert(name.clone());
            }
            if new {
                result.lifted.push(trace[..=i].to_vec());
            }
        }
    }
    if failed.is_some() {
        return Ok(failed);
    }
    match report.status {
        Status::Complete => (),
        Status::Blocked(names) => return Ok(Some(Failure::Blocked(names))),
        Status::ContradictoryInitial => return Ok(Some(Failure::EmptyInitial)),
        status => return Ok(Some(Failure::Limit(job.clone(), status))),
    }
    Ok(None)
}

impl Cache {
    pub fn check(&mut self, full: &Product, limits: Limits) -> Result<Assessment, String> {
        full.plan()?;
        let mut result = Assessment {
            checked: vec![],
            reused: vec![],
            states: 0,
            failures: vec![],
            fallback: None,
            lifted: vec![],
            safe: false,
        };
        let mut next = BTreeMap::new();
        if let Some(initial) = initial(full) {
            for (job, model) in obligations(full) {
                if self
                    .entries
                    .get(&job)
                    .is_some_and(|(old, l)| *l == limits && *old == model)
                {
                    result.reused.push(job.clone());
                } else {
                    result.checked.push(job.clone());
                    if let Some(reason) =
                        discharge(&job, &model, limits, &mut result, full, &initial)?
                    {
                        result.failures.push(reason);
                        continue;
                    }
                }
                next.insert(job, (model, limits));
            }
        } else {
            result.failures.push(Failure::EmptyInitial);
        }
        if !result.failures.is_empty() {
            // A failed local proof alone never establishes a system violation.
            let report = full.check(limits)?;
            result.states += report.states;
            for trace in &report.prefixes {
                if !trace.last().unwrap().violations.is_empty() {
                    full.replay(trace)?;
                }
            }
            if result
                .failures
                .iter()
                .any(|f| matches!(f, Failure::Environment(_)))
            {
                let assumptions = table(
                    full,
                    full.rules
                        .iter()
                        .filter(|r| matches!(r.kind, Kind::Assumption(_)))
                        .cloned()
                        .collect(),
                );
                let possible = valuations(
                    &assumptions.domains,
                    limits.tuples,
                    &mut result.states,
                    |row| assumptions.step(row.to_vec(), vec![]).violations.is_empty(),
                );
                match possible {
                    Some(false) => result.failures.push(Failure::ContradictoryAssumptions),
                    None => result.failures.push(Failure::AssumptionConsistencyLimit),
                    Some(true) => (),
                }
            }
            result.fallback = Some(report);
        }
        if !result.lifted.is_empty() && result.fallback.as_ref().is_some_and(Report::safe) {
            return Err("replayed contract violation contradicts full verification".into());
        }
        result.safe = result.fallback.as_ref().is_none_or(Report::safe);
        self.entries = next;
        Ok(result)
    }
}

#[cfg(test)]
mod tests;

#[cfg(test)]
mod independent;
