//! What a successful serial run covered of the states the model can reach. No proof or mutation verdicts.
use std::collections::HashMap;

use super::evidence::{at, canonical, Outcomes, Seen};
use super::model::{Model, State};
use super::report::{int, maybe, obj, strings, text};
use super::ConfErr;
use crate::json::Json;

const MAX_ASSIGNMENTS: usize = 1024;
const MAX_ACTIONS: usize = 16;
/// Per metric; the counts are complete.
const MAX_EXAMPLES: usize = 16;
const METRICS: [&str; 3] = ["states", "transitions", "ordered_pairs"];

/// The reachable states, breadth first.
pub struct Graph {
    pub states: Vec<State>,
    /// Per state, a shortest action sequence to it.
    pub paths: Vec<Vec<usize>>,
    /// Per state, the actions that can fire with the states they lead to.
    pub edges: Vec<Vec<(usize, Vec<usize>)>>,
    pub at: HashMap<State, usize>,
}

impl Graph {
    /// Err: why there is no complete graph. A partial one would give wrong denominators.
    pub fn explore(m: &mut Model) -> Result<Graph, &'static str> {
        if m.roles.iter().any(|r| r != "input") {
            return Err("environment_actions");
        }
        if m.len() > MAX_ACTIONS {
            return Err("action_limit");
        }
        let mut states = m.all_states(MAX_ASSIGNMENTS).ok_or("assignment_limit")?;
        states.retain(|s| m.init_holds(s));
        if states.is_empty() {
            return Err("no_initial_state");
        }
        m.renew();
        let mut g = Graph {
            at: states.iter().cloned().zip(0..).collect(),
            paths: vec![vec![]; states.len()],
            states,
            edges: vec![],
        };
        while let Some(s) = g.states.get(g.edges.len()).cloned() {
            let from = g.edges.len();
            let mut out = vec![];
            for a in 0..m.len() {
                let next = m.successors(a, &s).map_err(|_| "successor_limit")?;
                let mut to: Vec<usize> = next.into_iter().map(|n| {
                    *g.at.entry(n).or_insert_with_key(|n| {
                        g.states.push(n.clone());
                        g.paths.push([&g.paths[from][..], &[a]].concat());
                        g.states.len() - 1
                    })
                }).collect();
                to.sort_by_cached_key(|&i| canonical(&m.state_json(&g.states[i], false)));
                if !to.is_empty() {
                    out.push((a, to));
                }
            }
            g.edges.push(out);
        }
        Ok(g)
    }
    pub fn starts(&self) -> usize {
        self.paths.iter().filter(|p| p.is_empty()).count()
    }
    pub fn next(&self, state: usize, action: usize) -> &[usize] {
        self.edges[state].iter().find(|e| e.0 == action).map_or(&[], |e| &e.1)
    }
}

/// One thing a run could cover.
struct Goal {
    metric: usize,
    start: usize,
    actions: Vec<usize>,
    end: Option<usize>,
}

impl Graph {
    fn goals(&self, m: &Model) -> Vec<Goal> {
        let mut out = vec![];
        for (start, edges) in self.edges.iter().enumerate() {
            out.push(Goal { metric: 0, start, actions: vec![], end: None });
            for (first, to) in edges {
                out.extend(to.iter().map(|&end| Goal { metric: 1, start, actions: vec![*first], end: Some(end) }));
                // The order metric does not tell the states after the first action apart.
                let mut second: Vec<usize> = to.iter().flat_map(|&t| self.edges[t].iter().map(|e| e.0)).collect();
                second.sort_by_key(|&a| &m.names.actions[a]);
                second.dedup();
                out.extend(second.into_iter().map(|b| Goal { metric: 2, start, actions: vec![*first, b], end: None }));
            }
        }
        out
    }
}

/// The report `xiryu-adequacy/v1` on a run whose evidence was checked against its plan.
pub fn analyze(m: &mut Model, report: &Json, outcomes: &Outcomes) -> Result<Json, ConfErr> {
    let (settings, plan) = (at(report, &["settings"])?, at(report, &["plan"])?);
    let names = m.names.actions.clone();
    let roles = Json::Object(names.iter().zip(&m.roles).map(|(a, r)| (a.clone(), text(r.clone()))).collect());
    let serial = matches!(settings.get("parallel_rate"), Some(Json::Int(0))) || settings.get("parallel_rate") == Some(&Json::Float(0.0));
    if settings.get("check_init") != Some(&Json::Bool(true)) || !serial || report.get("violation").is_some_and(|v| *v != Json::Null)
        || report.get("roles").map(canonical) != Some(canonical(&roles))
    {
        return ConfErr::fail("analysis needs a serial conformance run with initial checks and matching roles");
    }
    if report.get("pbt").is_some() || report.get("spec_domain") != Some(at(plan, &["document", "domain"])?) {
        return ConfErr::fail("replay a fixed plan with the same domain for analysis");
    }
    let mut seen = Seen::read(m, report)?;
    let graph = Graph::explore(m);
    let shown = |m: &Model, acts: &[usize]| strings(acts.iter().map(|&a| m.names.actions[a].clone()));
    let counts = [seen.states.len(), seen.steps.len(), seen.pairs.len()];
    let mut totals = [None; 3];
    let mut gaps: Vec<(Vec<(&str, Json)>, Option<Vec<usize>>)> = vec![];
    for (a, name) in names.iter().enumerate() {
        let tried = outcomes.iter().find(|o| o.0 == a);
        if m.roles[a] != "input" || tried.is_some_and(|o| o.1[1] > 0) {
            continue;
        }
        let pointer = name.replace('~', "~0").replace('/', "~1");
        let mut gap = vec![
            ("target", obj(vec![("kind", text("action")), ("name", text(name.clone()))])),
            ("fact", text(if tried.is_some() { "rejected_only" } else { "not_attempted" })),
            ("evidence", strings([format!("run.json#/coverage/actions/{pointer}")])),
        ];
        let mut hint = None;
        if let Ok(g) = &graph {
            match (0..g.states.len()).find(|&s| !g.next(s, a).is_empty()) {
                Some(s) => hint = Some([&g.paths[s][..], &[a]].concat()),
                None => gap.push(("reachability", text("unreachable_in_model"))),
            }
        }
        gaps.push((gap, hint));
    }
    if let Ok(g) = &graph {
        if !seen.starts.iter().all(|s| g.at.get(s).is_some_and(|&i| g.paths[i].is_empty())) {
            return ConfErr::fail("reset outside the model initial states");
        }
        totals = [Some(0); 3];
        let mut missing = [0; 3];
        for goal in g.goals(m) {
            *totals[goal.metric].get_or_insert(0) += 1;
            let s = &g.states[goal.start];
            let confirmed = match (goal.metric, &goal.actions[..]) {
                (1, &[a]) => goal.end.is_some_and(|e| seen.steps.remove(&(s.clone(), a, g.states[e].clone()))),
                (2, &[a, b]) => seen.pairs.remove(&(s.clone(), a, b)),
                _ => seen.states.remove(s),
            };
            if confirmed {
                continue;
            }
            missing[goal.metric] += 1;
            if missing[goal.metric] <= MAX_EXAMPLES {
                let state = |i: usize| m.state_json(&g.states[i], false);
                let mut target = vec![
                    ("kind", text(METRICS[goal.metric])), ("start", state(goal.start)), ("actions", shown(m, &goal.actions)),
                ];
                target.extend(goal.end.map(|e| ("end", state(e))));
                gaps.push((vec![("target", obj(target)), ("fact", text("not_confirmed"))], Some([&g.paths[goal.start][..], &goal.actions].concat())));
            }
        }
        if !(seen.states.is_empty() && seen.steps.is_empty() && seen.pairs.is_empty()) {
            return ConfErr::fail("confirmed observations outside the reachable graph");
        }
    }
    let gaps = gaps.into_iter().enumerate().map(|(i, (mut gap, hint))| {
        gap.push(("id", text(format!("G{}", i + 1))));
        if let Some(path) = hint {
            gap.extend([("path_hint", shown(m, &path)), ("estimated_steps", int(path.len()))]);
        }
        obj(gap)
    });
    let gaps = Json::Array(gaps.collect());
    let mut refused: Vec<(String, String, Json)> = seen.refused.iter().map(|(s, a)| {
        let state = m.state_json(s, false);
        (canonical(&state), names[*a].clone(), state)
    }).collect();
    refused.sort_by(|a, b| (&a.0, &a.1).cmp(&(&b.0, &b.1)));
    let metric = |f: &dyn Fn(usize) -> Json| Json::Object((0..3).map(|i| (METRICS[i].to_owned(), f(i))).collect());
    let rate = |i: usize| match totals[i] {
        Some(n) if n > 0 => Json::Float(counts[i] as f64 / n as f64),
        _ => Json::Null,
    };
    let same = |k: &str| report.get(k).cloned().unwrap_or(Json::Null);
    let of_plan = |k: &str| plan.get(k).cloned().unwrap_or(Json::Null);
    let (mode, steps) = m.horizon;
    Ok(obj(vec![
        ("schema", text("xiryu-adequacy/v1")),
        ("scope", obj(vec![
            ("domain", at(plan, &["document", "domain"])?.clone()),
            ("execution", text("serial")),
            ("exploration", text(if graph.is_ok() { "complete" } else { "incomplete" })),
            ("reason", maybe(graph.as_ref().err(), |r| text(*r))),
            ("formal_verification", text("not_evaluated")),
            ("mutation_detection", text("not_evaluated")),
        ])),
        ("model_settings", obj(vec![
            ("mode", text(mode)), ("steps", int(steps)), ("assumptions", int(m.assumptions())), ("properties", of_plan("properties")),
        ])),
        ("evidence", obj(vec![
            ("source", text("run.json")),
            ("status", same("status")),
            ("settings", settings.clone()),
            ("inputs", at(plan, &["document", "inputs"])?.clone()),
            ("plan_sha256", of_plan("sha256")),
            ("version", of_plan("version")),
            ("assurance", same("assurance")),
            ("runtime_identity", text("unverified")),
        ])),
        ("metrics", metric(&|i| Json::Array(vec![int(counts[i]), maybe(totals[i], int)]))),
        ("rates", metric(&rate)),
        ("ambiguous_observations", int(seen.ambiguous)),
        ("outcomes", Json::Object(outcomes.iter().map(|(a, [no, yes])| {
            (names[*a].clone(), obj(vec![("rejected", int(*no)), ("applied", int(*yes))]))
        }).collect())),
        ("rejected_pairs", Json::Array(refused.into_iter().map(|(_, a, s)| obj(vec![("state", s), ("action", text(a))])).collect())),
        ("example_limit_per_metric", int(MAX_EXAMPLES)),
        ("gaps", gaps),
    ]))
}

/// The analysis for a reader.
pub fn review(analysis: &Json) -> Result<String, ConfErr> {
    let mut lines = vec![
        "# Serial plan analysis".to_owned(),
        "CONFORMS applies only to the supplied run. No formal or mutation verdict.".into(),
    ];
    if let Some(reason) = at(analysis, &["scope", "reason"])?.as_str() {
        lines.push(format!("Denominators unavailable: {reason}"));
    }
    if let Json::Object(metrics) = at(analysis, &["metrics"])? {
        for (name, pair) in metrics {
            let shown = |i: usize| pair.as_array().and_then(|p| p[i].as_i64()).map_or("?".into(), |n| n.to_string());
            lines.push(format!("- {name}: {}/{}", shown(0), shown(1)));
        }
    }
    lines.push("Model paths are hints only. See analysis.json for examples and run.json for observations.".into());
    Ok(lines.join("\n") + "\n")
}
