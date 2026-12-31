//! Explicit finite products. See examples/patch_analysis/composition.md.
use std::collections::{BTreeMap, BTreeSet};

#[cfg(test)]
mod common_conformance;
mod common_impl;
pub(crate) mod common_spec;
pub(crate) use common_impl::{common_suite, shortest_common};
pub mod contracts;
pub mod import_impl;
pub mod import_spec;
#[cfg(test)]
mod lift_conformance;
mod lift_impl;
pub(crate) mod lift_spec;
pub(crate) use lift_impl::lift_witness;
#[cfg(test)]
mod observation_conformance;
mod observation_impl;
pub(crate) mod observation_spec;
pub(crate) use observation_impl::{compare_attempts, compare_observed};
#[cfg(test)]
mod refusal_conformance;
#[cfg(test)]
mod suggestion_conformance;
mod suggestion_impl;
pub(crate) mod suggestion_spec;
pub(crate) use suggestion_impl::suggest_observations;
pub mod progress;
#[cfg(test)]
mod recheck_conformance;
mod recheck_impl;
mod recheck_spec;
pub(crate) use recheck_impl::recheck;
#[cfg(test)]
mod refinement_conformance;
mod refinement_impl;
pub(crate) mod refinement_spec;
pub(crate) use refinement_impl::{cached_refine, refine};
mod xry;

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Value {
    Bool(bool),
    Int(i64),
}

/// A conjunction of equalities on qualified public names.
pub type Pattern = Vec<(String, Value)>;

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Domain {
    pub name: String,
    /// Private states are numbered 0..states. Each public column has one value per state.
    pub states: usize,
    pub initial: Vec<usize>,
    pub public: BTreeMap<String, Vec<Value>>,
    pub actions: Vec<Action>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Action {
    pub name: String,
    pub edges: Vec<(usize, usize)>,
    pub guard: Pattern,
    /// Must be executable on at least one reachable path.
    pub required: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Kind {
    Assumption(String),
    Guarantee(String),
    Safety,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Rule {
    pub name: String,
    pub kind: Kind,
    pub forbidden: Pattern,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Product {
    pub domains: Vec<Domain>,
    pub initial: Pattern,
    /// Each group replaces its members' solo steps with a single joint step.
    pub sync: Vec<Vec<String>>,
    pub rules: Vec<Rule>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Limits {
    pub depth: usize,
    /// Includes candidate initial tuples rejected by the initial condition.
    pub tuples: usize,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Step {
    pub actions: Vec<String>,
    pub observations: BTreeMap<String, Value>,
    pub violations: Vec<(Kind, String)>,
    // Retain private indices to disambiguate nondeterministic transitions.
    state: Vec<usize>,
}
pub type Trace = Vec<Step>;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Status {
    Complete,
    ContradictoryInitial,
    Blocked(Vec<String>),
    DepthLimit,
    TupleLimit,
}

#[derive(Debug)]
pub struct Report {
    pub status: Status,
    pub states: usize,
    pub prefixes: Vec<Trace>,
    safe: bool,
}

impl Report {
    /// Verdict at the end of exploration, independent of later consumption of traces.
    pub fn safe(&self) -> bool {
        self.safe
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Exploration {
    Histories,
    Graph,
}

type Group<'a> = Vec<(usize, &'a Action)>;
type Plan<'a> = BTreeMap<Vec<String>, Group<'a>>;

fn matches(values: &BTreeMap<String, Value>, pattern: &Pattern) -> bool {
    pattern.iter().all(|(name, v)| values.get(name) == Some(v))
}

fn identifier(name: &str) -> bool {
    !name.is_empty() && !name.contains('.')
}

impl Product {
    fn plan(&self) -> Result<Plan<'_>, String> {
        self.plan_with(&[])
    }

    fn plan_with(&self, patterns: &[(&str, &Pattern)]) -> Result<Plan<'_>, String> {
        if self.domains.is_empty() {
            return Err("no domains".into());
        }
        let mut owners = BTreeSet::new();
        let mut columns = BTreeMap::new();
        let mut actions = BTreeMap::new();
        for (i, d) in self.domains.iter().enumerate() {
            if !identifier(&d.name) || !owners.insert(&d.name) {
                return Err(format!(
                    "domain[{i}]: invalid or duplicate owner {:?}",
                    d.name
                ));
            }
            if d.states == 0 || d.initial.iter().any(|&s| s >= d.states) {
                return Err(format!("{}: invalid state range or initial index", d.name));
            }
            for (name, values) in &d.public {
                let key = format!("{}.{name}", d.name);
                if import_spec::ComposeImportPolicy::validate_column_name(
                    &import_impl::DefaultComposeImportPolicy,
                    name,
                )
                .is_err()
                    || values.len() != d.states
                {
                    return Err(format!("{key}: invalid column name or length"));
                }
                let ty = std::mem::discriminant(&values[0]);
                if let Some(s) = values.iter().position(|v| std::mem::discriminant(v) != ty) {
                    return Err(format!("{key}[{s}]: type mismatch"));
                }
                columns.insert(key, ty);
            }
            for a in &d.actions {
                let key = format!("{}.{}", d.name, a.name);
                if !identifier(&a.name) || actions.insert(key.clone(), (i, a)).is_some() {
                    return Err(format!("{key}: invalid or duplicate operation"));
                }
                if let Some(j) = a
                    .edges
                    .iter()
                    .position(|&(s, t)| s >= d.states || t >= d.states)
                {
                    return Err(format!("{key}.edges[{j}]: state out of range"));
                }
            }
        }
        let validate = |site: &str, pattern: &Pattern| -> Result<(), String> {
            for (j, (key, value)) in pattern.iter().enumerate() {
                let Some(ty) = columns.get(key) else {
                    return Err(format!("{site}[{j}]: unknown or private observation {key}"));
                };
                if *ty != std::mem::discriminant(value) {
                    return Err(format!("{site}[{j}]: type mismatch for {key}"));
                }
            }
            Ok(())
        };
        validate("initial", &self.initial)?;
        for (site, pattern) in patterns {
            validate(site, pattern)?;
        }
        for (key, (_, a)) in &actions {
            validate(key, &a.guard)?;
        }
        let mut names = BTreeSet::new();
        for (i, r) in self.rules.iter().enumerate() {
            if r.name.is_empty() || !names.insert(&r.name) {
                return Err(format!("rule[{i}]: empty or duplicate name {}", r.name));
            }
            if let Kind::Assumption(owner) | Kind::Guarantee(owner) = &r.kind {
                if !owners.contains(owner) {
                    return Err(format!("{}: unknown owner {owner}", r.name));
                }
            }
            validate(&r.name, &r.forbidden)?;
        }
        let mut plan = Plan::new();
        let mut assigned = BTreeSet::new();
        for (i, keys) in self.sync.iter().enumerate() {
            if keys.len() < 2 {
                return Err(format!("sync[{i}]: missing partner for {keys:?}"));
            }
            let mut group = vec![];
            let mut writers = BTreeSet::new();
            for key in keys {
                let &(owner, action) = actions
                    .get(key)
                    .ok_or_else(|| format!("sync[{i}]: missing partner {key}"))?;
                if !writers.insert(owner) {
                    return Err(format!(
                        "sync[{i}]: multiple writes to {} at {key}",
                        self.domains[owner].name
                    ));
                }
                if !assigned.insert(key) {
                    return Err(format!("sync[{i}]: {key} already synchronized"));
                }
                group.push((owner, action));
            }
            plan.insert(keys.clone(), group);
        }
        for (name, a) in actions {
            if !assigned.contains(&name) {
                plan.insert(vec![name], vec![a]);
            }
        }
        Ok(plan)
    }

    fn violations(&self, observations: &BTreeMap<String, Value>) -> Vec<(Kind, String)> {
        self.rules
            .iter()
            .filter(|r| matches(observations, &r.forbidden))
            .map(|r| (r.kind.clone(), r.name.clone()))
            .collect()
    }

    fn step(&self, state: Vec<usize>, actions: Vec<String>) -> Step {
        let mut observations = BTreeMap::new();
        for (d, &s) in self.domains.iter().zip(&state) {
            for (name, values) in &d.public {
                observations.insert(format!("{}.{name}", d.name), values[s]);
            }
        }
        let violations = self.violations(&observations);
        Step {
            actions,
            observations,
            violations,
            state,
        }
    }

    /// Check a recorded prefix independently of search order and exploration limits.
    pub fn replay(&self, trace: &[Step]) -> Result<(), String> {
        let plan = self.plan()?;
        if trace.is_empty() {
            return Err("empty trace".into());
        }
        for (i, step) in trace.iter().enumerate() {
            let s = &step.state;
            if s.len() != self.domains.len()
                || self.domains.iter().zip(s).any(|(d, &x)| x >= d.states)
                || self.step(s.clone(), step.actions.clone()) != *step
            {
                return Err(format!(
                    "step {i}: invalid state, observations or violations"
                ));
            }
            if i == 0 {
                if !step.actions.is_empty()
                    || !matches(&step.observations, &self.initial)
                    || self
                        .domains
                        .iter()
                        .zip(s)
                        .any(|(d, x)| !d.initial.contains(x))
                {
                    return Err("invalid initial state".into());
                }
            } else {
                let prev = &trace[i - 1];
                let group = plan.get(&step.actions).ok_or_else(|| {
                    format!("step {i}: unknown operation group {:?}", step.actions)
                })?;
                let mut next = prev.state.clone();
                for &(j, a) in group {
                    if !matches(&prev.observations, &a.guard)
                        || !a.edges.contains(&(prev.state[j], s[j]))
                    {
                        return Err(format!(
                            "step {i}: invalid {}.{}",
                            self.domains[j].name, a.name
                        ));
                    }
                    next[j] = s[j];
                }
                if next != *s {
                    return Err(format!("step {i}: frame violation"));
                }
            }
        }
        Ok(())
    }

    /// Enumerate all prefixes breadth first. A repeated state keeps its distinct history.
    pub fn check(&self, limits: Limits) -> Result<Report, String> {
        Ok(self.explore(limits, &self.plan()?, Exploration::Histories))
    }

    pub(crate) fn operation_groups(&self) -> Result<Vec<Vec<String>>, String> {
        Ok(self.plan()?.into_keys().collect())
    }

    /// Expand each reachable state once, retaining a shortest path to each edge.
    pub(crate) fn graph_report(&self, limits: Limits) -> Result<Report, String> {
        Ok(self.explore(limits, &self.plan()?, Exploration::Graph))
    }

    fn explore(&self, limits: Limits, plan: &Plan<'_>, mode: Exploration) -> Report {
        let mut required = BTreeSet::new();
        for d in &self.domains {
            for a in &d.actions {
                if a.required {
                    required.insert(format!("{}.{}", d.name, a.name));
                }
            }
        }
        let mut report = Report {
            status: Status::Complete,
            states: 0,
            prefixes: vec![],
            safe: false,
        };
        let mut seen = BTreeSet::new();
        let mut remaining = limits.tuples;
        let initial = self.domains.iter().map(|d| d.initial.clone()).collect();
        for state in tuples(initial) {
            if remaining == 0 {
                report.status = Status::TupleLimit;
                return report;
            }
            remaining -= 1;
            let step = self.step(state, vec![]);
            if matches(&step.observations, &self.initial) {
                seen.insert(step.state.clone());
                report.states = seen.len();
                report.prefixes.push(vec![step]);
            }
        }
        if report.prefixes.is_empty() {
            report.status = Status::ContradictoryInitial;
            return report;
        }
        let mut cursor = 0;
        let mut expanded = BTreeSet::new();
        while cursor < report.prefixes.len() {
            let index = cursor;
            let path = &report.prefixes[index];
            cursor += 1;
            let current = path.last().unwrap();
            let at_bound = path.len() > limits.depth;
            if (at_bound || mode == Exploration::Graph) && expanded.contains(&current.state) {
                continue;
            }
            // Keep the endpoint while appending successors. Only new prefixes
            // need a copy of the history, never a discarded revisit.
            let current = current.clone();
            expanded.insert(current.state.clone());
            for (keys, group) in plan {
                for next in successors(&current, group) {
                    if at_bound {
                        report.status = Status::DepthLimit;
                        break;
                    }
                    if remaining == 0 {
                        report.status = Status::TupleLimit;
                        return report;
                    }
                    remaining -= 1;
                    for name in keys {
                        required.remove(name);
                    }
                    seen.insert(next.clone());
                    report.states = seen.len();
                    let mut extended = report.prefixes[index].clone();
                    extended.push(self.step(next, keys.clone()));
                    report.prefixes.push(extended);
                }
            }
        }
        if report.status == Status::Complete && !required.is_empty() {
            report.status = Status::Blocked(required.into_iter().collect());
        }
        report.safe = report.status == Status::Complete
            && report
                .prefixes
                .iter()
                .all(|path| path.last().unwrap().violations.is_empty());
        report
    }
}

fn successors<'a>(
    current: &'a Step,
    group: &'a Group<'a>,
) -> impl Iterator<Item = Vec<usize>> + 'a {
    let choices: Vec<Vec<_>> = group
        .iter()
        .map(|&(j, a)| {
            if !matches(&current.observations, &a.guard) {
                return vec![];
            }
            a.edges
                .iter()
                .filter_map(|&(from, to)| (from == current.state[j]).then_some(to))
                .collect()
        })
        .collect();
    tuples(choices).map(move |targets| {
        let mut next = current.state.clone();
        for ((j, _), target) in group.iter().zip(targets) {
            next[*j] = target;
        }
        next
    })
}

// Iterate one combination at a time so the budget applies before product allocation.
fn tuples(mut choices: Vec<Vec<usize>>) -> impl Iterator<Item = Vec<usize>> {
    for row in &mut choices {
        row.sort_unstable();
        row.dedup();
    }
    let mut done = choices.iter().any(Vec::is_empty);
    let mut indices = vec![0; choices.len()];
    std::iter::from_fn(move || {
        if done {
            return None;
        }
        let row = choices.iter().zip(&indices).map(|(v, &i)| v[i]).collect();
        done = true;
        for (i, col) in indices.iter_mut().zip(&choices) {
            *i += 1;
            if *i < col.len() {
                done = false;
                break;
            }
            *i = 0;
        }
        Some(row)
    })
}

#[cfg(test)]
mod tests;
