//! Response properties on complete finite products. See examples/patch_analysis/progress.md.
use super::*;
use crate::structure::iterative_tarjan_scc;
use std::collections::VecDeque;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Strength {
    Weak,
    Strong,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Scope {
    /// All partners of the named action must be ready.
    Joint,
    /// Explicit hypothetical assumption, ignoring partner readiness.
    Local,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Fairness {
    pub action: String,
    pub strength: Strength,
    pub scope: Scope,
}

#[derive(Clone, Debug, Default)]
pub struct Response {
    pub trigger: Pattern,
    pub goal: Pattern,
    /// Only a state with no outgoing edge can be a normal terminal.
    pub normal: Pattern,
    pub fairness: Vec<Fairness>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Readiness {
    pub local: bool,
    pub joint: bool,
    /// Missing source edges and unsatisfied guards in the atomic group.
    pub waiting: Vec<String>,
}

#[derive(Debug)]
pub struct Location {
    pub trace: Trace,
    pub normal_terminal: bool,
    pub readiness: BTreeMap<String, Readiness>,
}

#[derive(Debug, PartialEq, Eq)]
pub struct Audit {
    pub condition: Fairness,
    pub enabled_always: bool,
    pub enabled_sometimes: bool,
    pub taken: bool,
    pub fair: bool,
}

#[derive(Debug)]
pub struct Witness {
    /// The last state equals the loop entry for an infinite witness.
    pub trace: Trace,
    pub trigger_at: usize,
    pub loop_start: Option<usize>,
    pub readiness: Vec<BTreeMap<String, Readiness>>,
    pub audit: Vec<Audit>,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Verdict {
    Incomplete,
    NoInitial,
    UnreachableTrigger,
    NoFairExecution,
    NoFairTrigger,
    Violated,
    Satisfied,
}

#[derive(Debug)]
pub struct Progress {
    /// Operation coverage and exploration limits from the underlying product.
    pub status: Status,
    pub verdict: Verdict,
    pub states: usize,
    /// Total distinct trigger states, unknown when exploration was cut short.
    pub triggers: Option<usize>,
    /// Every reachable trigger has at least one path to the goal, ignoring fairness.
    pub goal_reachable: Option<bool>,
    pub stops: Vec<Location>,
    /// First state per fairness action where a ready owner must wait for partners.
    pub gaps: BTreeMap<String, Location>,
    pub witness: Option<Witness>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
struct Edge {
    to: usize,
    group: usize,
}

struct Graph<'a> {
    paths: Vec<&'a Trace>,
    edges: Vec<Vec<Edge>>,
    groups: Vec<Vec<String>>,
    ready: Vec<BTreeMap<String, Readiness>>,
}

fn readiness(step: &Step, plan: &Plan<'_>) -> BTreeMap<String, Readiness> {
    let mut out = BTreeMap::new();
    for (names, group) in plan {
        let mut waiting = vec![];
        let mut local = vec![];
        for (key, &(i, a)) in names.iter().zip(group) {
            let before = waiting.len();
            if !a.edges.iter().any(|&(s, _)| s == step.state[i]) {
                waiting.push(format!("{key}: no edge from state {}", step.state[i]));
            }
            for (column, expected) in &a.guard {
                let value = step.observations[column];
                if value != *expected {
                    waiting.push(format!("{key}: {column} needs {expected:?}, got {value:?}"));
                }
            }
            local.push(before == waiting.len());
        }
        for (key, local) in names.iter().zip(local) {
            out.insert(
                key.clone(),
                Readiness {
                    local,
                    joint: waiting.is_empty(),
                    waiting: waiting.clone(),
                },
            );
        }
    }
    out
}

impl Fairness {
    fn enabled(&self, ready: &BTreeMap<String, Readiness>) -> bool {
        let r = &ready[&self.action];
        match self.scope {
            Scope::Joint => r.joint,
            Scope::Local => r.local,
        }
    }
}

impl<'a> Graph<'a> {
    // A complete #182 report expanded every distinct state or found it terminal.
    // Keep parallel actions even when they have the same source and target.
    fn build(report: &'a Report, plan: &Plan<'_>) -> Self {
        let mut ids = BTreeMap::new();
        let mut paths = vec![];
        let mut ready = vec![];
        let groups: Vec<_> = plan.keys().cloned().collect();
        let mut edges = vec![BTreeSet::new(); report.states];
        for path in &report.prefixes {
            let step = path.last().unwrap();
            let to = *ids.entry(&step.state).or_insert_with(|| {
                paths.push(path);
                ready.push(readiness(step, plan));
                paths.len() - 1
            });
            if path.len() > 1 {
                let from = ids[&path[path.len() - 2].state];
                let group = groups.binary_search(&step.actions).unwrap();
                edges[from].insert(Edge { to, group });
            }
        }
        Self {
            paths,
            ready,
            groups,
            edges: edges
                .into_iter()
                .map(|set| set.into_iter().collect())
                .collect(),
        }
    }

    fn step(&self, id: usize) -> &Step {
        self.paths[id].last().unwrap()
    }

    fn append(&self, path: &mut Trace, e: Edge) {
        let mut step = self.step(e.to).clone();
        step.actions = self.groups[e.group].clone();
        path.push(step);
    }

    fn reachable(&self, from: &BTreeSet<usize>, allowed: &BTreeSet<usize>) -> BTreeSet<usize> {
        self.search(from, allowed, None).0
    }

    fn search(
        &self,
        from: &BTreeSet<usize>,
        allowed: &BTreeSet<usize>,
        target: Option<usize>,
    ) -> (BTreeSet<usize>, BTreeMap<usize, (usize, Edge)>) {
        let mut seen: BTreeSet<_> = from.intersection(allowed).copied().collect();
        let mut queue: VecDeque<_> = seen.iter().copied().collect();
        let mut prev = BTreeMap::new();
        while let Some(i) = queue.pop_front() {
            if Some(i) == target {
                break;
            }
            for &edge in &self.edges[i] {
                if allowed.contains(&edge.to) && seen.insert(edge.to) {
                    prev.insert(edge.to, (i, edge));
                    queue.push_back(edge.to);
                }
            }
        }
        (seen, prev)
    }

    fn route(
        &self,
        from: &BTreeSet<usize>,
        to: usize,
        allowed: &BTreeSet<usize>,
    ) -> (usize, Vec<Edge>) {
        let (seen, prev) = self.search(from, allowed, Some(to));
        assert!(seen.contains(&to));
        let mut at = to;
        let mut path = vec![];
        while let Some(&(i, e)) = prev.get(&at) {
            path.push(e);
            at = i;
        }
        path.reverse();
        (at, path)
    }

    // Enablement always uses the original graph, even for edges leaving the SCC.
    // Strong fairness with no internal taking edge excludes every enabling state
    // from a fair recurrent set. Recompute SCCs after removing those states.
    fn fair_cycle(&self, mut allowed: BTreeSet<usize>, fairness: &[Fairness]) -> Option<Cycle> {
        while !allowed.is_empty() {
            let mut adj = vec![vec![]; self.edges.len()];
            for &i in &allowed {
                adj[i] = self.edges[i]
                    .iter()
                    .filter(|e| allowed.contains(&e.to))
                    .map(|e| e.to)
                    .collect();
            }
            let mut prune = BTreeSet::new();
            'component: for nodes in iterative_tarjan_scc(adj.len(), &adj) {
                if nodes.len() == 1 && !adj[nodes[0]].contains(&nodes[0]) {
                    continue;
                }
                let set: BTreeSet<_> = nodes.iter().copied().collect();
                let inside = |i: usize| {
                    self.edges[i]
                        .iter()
                        .copied()
                        .filter(|e| set.contains(&e.to))
                };
                let mut visit = BTreeSet::new();
                for f in fairness {
                    if let Some(edge) = nodes.iter().find_map(|&i| {
                        inside(i)
                            .find(|e| self.groups[e.group].contains(&f.action))
                            .map(|e| (i, e))
                    }) {
                        visit.insert(edge);
                        continue;
                    }
                    match f.strength {
                        Strength::Weak => {
                            let Some(&disabled) =
                                nodes.iter().find(|&&i| !f.enabled(&self.ready[i]))
                            else {
                                continue 'component;
                            };
                            visit.insert((disabled, inside(disabled).next().unwrap()));
                        }
                        Strength::Strong => {
                            let enabled: Vec<_> = nodes
                                .iter()
                                .copied()
                                .filter(|&i| f.enabled(&self.ready[i]))
                                .collect();
                            if !enabled.is_empty() {
                                prune.extend(enabled);
                                continue 'component;
                            }
                        }
                    }
                }
                if visit.is_empty() {
                    visit.insert((nodes[0], inside(nodes[0]).next().unwrap()));
                }
                return Some(Cycle { nodes: set, visit });
            }
            if prune.is_empty() {
                break;
            }
            allowed.retain(|i| !prune.contains(i));
        }
        None
    }

    fn fair_suffix(&self, reached: &BTreeSet<usize>, fairness: &[Fairness]) -> bool {
        reached.iter().any(|&i| self.edges[i].is_empty())
            || self.fair_cycle(reached.clone(), fairness).is_some()
    }
}

struct Cycle {
    nodes: BTreeSet<usize>,
    visit: BTreeSet<(usize, Edge)>,
}

impl Graph<'_> {
    fn can_reach(&self, goal: &BTreeSet<usize>) -> BTreeSet<usize> {
        let mut pred = vec![vec![]; self.edges.len()];
        for (i, edges) in self.edges.iter().enumerate() {
            for e in edges {
                pred[e.to].push(i);
            }
        }
        let mut result = goal.clone();
        let mut queue: Vec<_> = goal.iter().copied().collect();
        while let Some(i) = queue.pop() {
            for &p in &pred[i] {
                if result.insert(p) {
                    queue.push(p);
                }
            }
        }
        result
    }

    fn witness(
        &self,
        starts: &BTreeSet<usize>,
        allowed: &BTreeSet<usize>,
        req: &Response,
        plan: &Plan<'_>,
    ) -> Option<Witness> {
        let bad = self.reachable(starts, allowed);
        let (end, cycle) = if let Some(&end) = bad.iter().find(|&&i| self.edges[i].is_empty()) {
            (end, None)
        } else {
            let cycle = self.fair_cycle(bad, &req.fairness)?;
            (cycle.visit.first().unwrap().0, Some(cycle))
        };
        let (start, route) = self.route(starts, end, allowed);
        let mut trace = self.paths[start].clone();
        let trigger_at = trace.len() - 1;
        for edge in route {
            self.append(&mut trace, edge);
        }
        let mut loop_start = None;
        let mut audit = vec![];
        if let Some(cycle) = cycle {
            let entry = trace.len() - 1;
            loop_start = Some(entry);
            let mut at = end;
            for (source, edge) in cycle.visit {
                for e in self.route(&BTreeSet::from([at]), source, &cycle.nodes).1 {
                    self.append(&mut trace, e);
                }
                self.append(&mut trace, edge);
                at = edge.to;
            }
            for e in self.route(&BTreeSet::from([at]), end, &cycle.nodes).1 {
                self.append(&mut trace, e);
            }
            assert_eq!(trace[entry].state, trace.last().unwrap().state);
        }
        let readiness: Vec<_> = trace.iter().map(|s| readiness(s, plan)).collect();
        if let Some(entry) = loop_start {
            for f in &req.fairness {
                let loop_states = &readiness[entry..trace.len() - 1];
                let enabled_always = loop_states.iter().all(|r| f.enabled(r));
                let enabled_sometimes = loop_states.iter().any(|r| f.enabled(r));
                let taken = trace[entry + 1..]
                    .iter()
                    .any(|s| s.actions.contains(&f.action));
                let fair = taken
                    || !match f.strength {
                        Strength::Weak => enabled_always,
                        Strength::Strong => enabled_sometimes,
                    };
                audit.push(Audit {
                    condition: f.clone(),
                    enabled_always,
                    enabled_sometimes,
                    taken,
                    fair,
                });
            }
        }
        Some(Witness {
            trace,
            trigger_at,
            loop_start,
            readiness,
            audit,
        })
    }
}

impl Product {
    /// Check G(trigger -> F goal), including the current state. All finite
    /// maximal runs count, including deadlocks. Fairness filters infinite runs only.
    pub fn progress(&self, req: &Response, limits: Limits) -> Result<Progress, String> {
        let plan = self.plan_with(&[
            ("trigger", &req.trigger),
            ("goal", &req.goal),
            ("normal", &req.normal),
        ])?;
        for f in &req.fairness {
            if !plan.keys().any(|g| g.contains(&f.action)) {
                return Err(format!("unknown fairness operation {}", f.action));
            }
        }
        // The product is memoryless. Keep all labeled edges, including those
        // to already discovered states, but expand each source only once.
        let report = self.explore(limits, &plan, Exploration::Graph);
        let mut result = Progress {
            status: report.status.clone(),
            verdict: Verdict::Incomplete,
            states: report.states,
            triggers: None,
            goal_reachable: None,
            stops: vec![],
            gaps: BTreeMap::new(),
            witness: None,
        };
        match report.status {
            Status::DepthLimit | Status::TupleLimit => return Ok(result),
            Status::ContradictoryInitial => {
                result.triggers = Some(0);
                result.verdict = Verdict::NoInitial;
                return Ok(result);
            }
            Status::Complete | Status::Blocked(_) => (),
        }
        let graph = Graph::build(&report, &plan);
        let all: BTreeSet<_> = (0..report.states).collect();
        let mut starts = BTreeSet::new();
        let mut goals = BTreeSet::new();
        for &i in &all {
            let values = &graph.step(i).observations;
            if matches(values, &req.trigger) {
                starts.insert(i);
            }
            if matches(values, &req.goal) {
                goals.insert(i);
            }
            let terminal = graph.edges[i].is_empty();
            let location = || Location {
                trace: graph.paths[i].clone(),
                normal_terminal: terminal && matches(values, &req.normal),
                readiness: graph.ready[i].clone(),
            };
            if terminal {
                result.stops.push(location());
            }
            for f in &req.fairness {
                let ready = &graph.ready[i][&f.action];
                if ready.local && !ready.joint {
                    result.gaps.entry(f.action.clone()).or_insert_with(location);
                }
            }
        }
        result.triggers = Some(starts.len());
        if !starts.is_empty() {
            result.goal_reachable = Some(starts.is_subset(&graph.can_reach(&goals)));
        }
        result.verdict = if !graph.fair_suffix(&all, &req.fairness) {
            Verdict::NoFairExecution
        } else if starts.is_empty() {
            Verdict::UnreachableTrigger
        } else if !graph.fair_suffix(&graph.reachable(&starts, &all), &req.fairness) {
            Verdict::NoFairTrigger
        } else if let Some(w) = graph.witness(
            &starts,
            &all.difference(&goals).copied().collect(),
            req,
            &plan,
        ) {
            self.replay(&w.trace)?;
            if w.audit.iter().any(|a| !a.fair)
                || w.trace[w.trigger_at..]
                    .iter()
                    .any(|s| matches(&s.observations, &req.goal))
            {
                return Err("invalid progress counterexample".into());
            }
            result.witness = Some(w);
            Verdict::Violated
        } else {
            Verdict::Satisfied
        };
        Ok(result)
    }
}

#[cfg(test)]
mod tests;
