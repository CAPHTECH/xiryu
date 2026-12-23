//! Two deterministic models side by side: a breadth-first search for a shortest input sequence after which an
//! observer can tell them apart.
use std::collections::{BTreeSet, HashMap, HashSet};

use super::model::{Model, State};
use super::names::Target;
use super::obs::Obs;
use super::ConfErr;
use crate::json::Json;

pub struct Side {
    pub label: String,
    pub m: Model,
    pub obs: Obs,
    start: State,
    steps: HashMap<(usize, State), Option<State>>,
}

impl Side {
    pub fn new(label: &str, m: Model, obs: Obs) -> Result<Side, ConfErr> {
        let start = m.only_start(label)?;
        Ok(Side { label: label.to_owned(), m, obs, start, steps: HashMap::new() })
    }
    /// Spend the same number of checks on every later comparison.
    pub fn renew(&mut self) {
        self.steps.clear();
        self.m.renew();
    }
    #[cfg(test)]
    pub fn cap(mut self, checks: u64) -> Side {
        self.m.limit = checks;
        self.renew();
        self
    }
    /// Whether the action is applied, and the state after it. A refused action changes nothing.
    fn step(&mut self, act: usize, s: &State) -> Result<(bool, State), ConfErr> {
        let key = (act, s.clone());
        let next = match self.steps.get(&key) {
            Some(n) => n.clone(),
            None => {
                let n = self.m.only_step(act, s, &self.label)?;
                self.steps.insert(key, n.clone());
                n
            }
        };
        Ok(next.map_or_else(|| (false, s.clone()), |n| (true, n)))
    }
    fn hides(&self, var: usize) -> bool {
        self.m.hidden.contains(&var)
    }
}

/// An action or a variable both models have, with its index in each.
pub struct Input {
    pub name: String,
    pub role: String,
    pub at: [usize; 2],
}
struct Var {
    name: String,
    hidden: bool,
    at: [usize; 2],
    /// Per value on the left, the same value on the right.
    same: Vec<Option<u32>>,
}

/// What the two models share. Inputs and variables are in the order of their names.
pub struct Pairing {
    pub inputs: Vec<Input>,
    vars: Vec<Var>,
    /// Some hidden variable exists on one side only.
    foreign: bool,
}

/// The variables an observer sees.
#[derive(Clone, Copy)]
enum Shows {
    Mapped,
    /// Mapped variables and one hidden one.
    With(usize),
    All,
}

#[derive(Clone, Copy)]
pub struct Limits {
    pub depth: usize,
    pub states: usize,
}

/// One step of a run of both models. The first stage is the reset.
pub struct Stage {
    pub input: usize,
    pub applied: [bool; 2],
    pub states: [State; 2],
}

pub struct Witness {
    pub kind: &'static str,
    pub stages: Vec<Stage>,
}

impl Witness {
    pub fn inputs(&self) -> Vec<usize> {
        self.stages[1..].iter().map(|s| s.input).collect()
    }
    fn last(&self) -> &Stage {
        &self.stages[self.stages.len() - 1]
    }
}

pub struct Search {
    pub witness: Option<Witness>,
    pub stopped_by: &'static str,
    /// Pairs of states reached.
    pub explored: usize,
    pub deepest: usize,
}

/// An observation or input that would tell the models apart.
pub struct Hint {
    pub inputs: Vec<usize>,
    /// Env actions to drive.
    pub env: Vec<usize>,
    /// Hidden variables to map, with the final values on both sides.
    pub vars: Vec<(String, [Json; 2])>,
}

struct Node {
    parent: usize,
    depth: usize,
    stage: Stage,
}

fn names<'a>(xs: impl Iterator<Item = &'a String>) -> String {
    let all: Vec<&str> = xs.map(String::as_str).collect();
    if all.is_empty() { "-".into() } else { all.join(", ") }
}

impl Pairing {
    pub fn new(l: &Side, r: &Side) -> Result<Pairing, ConfErr> {
        let no = |m: String| Err(ConfErr::Unsupported(m));
        let index = |xs: &[String]| xs.iter().cloned().enumerate().map(|(i, n)| (n, i)).collect::<HashMap<_, _>>();
        let shared = |a: &[String], b: &[String]| {
            let (a, b): (BTreeSet<String>, BTreeSet<String>) = (a.iter().cloned().collect(), b.iter().cloned().collect());
            let only = [names(a.difference(&b)), names(b.difference(&a))];
            (a.intersection(&b).cloned().collect::<Vec<_>>(), only, a != b)
        };
        let (known, only, differ) = shared(&l.m.names.actions, &r.m.names.actions);
        if differ {
            return no(format!("models do not share the same input action set (left-only: {}; right-only: {})", only[0], only[1]));
        }
        let at = [index(&l.m.names.actions), index(&r.m.names.actions)];
        let mut inputs = vec![];
        for name in known {
            let at = [at[0][&name], at[1][&name]];
            let roles = [&l.m.roles[at[0]], &r.m.roles[at[1]]];
            if roles[0] != roles[1] {
                return no(format!(
                    "action `{name}` has mismatched conformance roles ({}={}, {}={})", l.label, roles[0], r.label, roles[1]
                ));
            }
            inputs.push(Input { role: roles[0].clone(), name, at });
        }
        let vars_of = |s: &Side, hidden: bool| -> Vec<String> {
            let all = (0..s.m.names.vars.len()).filter(|&v| s.hides(v) == hidden);
            all.map(|v| s.m.names.vars[v].clone()).collect()
        };
        let (mapped, only, differ) = shared(&vars_of(l, false), &vars_of(r, false));
        if differ {
            return no(format!("obs.toml mapped variables differ between models (left-only: {}; right-only: {})", only[0], only[1]));
        }
        let (hidden, _, foreign) = shared(&vars_of(l, true), &vars_of(r, true));
        let at = [index(&l.m.names.vars), index(&r.m.names.vars)];
        let mut vars = vec![];
        for (name, hidden) in mapped.into_iter().map(|n| (n, false)).chain(hidden.into_iter().map(|n| (n, true))) {
            let at = [at[0][&name], at[1][&name]];
            let (a, b) = (&l.m.names.targets[at[0]], &r.m.names.targets[at[1]]);
            let alike = match (a, b) {
                (Target::Enum { shown: x, .. }, Target::Enum { shown: y, .. }) => x == y,
                _ => a == b,
            };
            if !hidden && !alike {
                return no(format!("observed variable `{name}` has mismatched domain between models ({a} vs {b})"));
            }
            let right: Vec<Json> = (0..b.size() as u32).map(|i| r.m.value(at[1], i)).collect();
            let same = (0..a.size() as u32).map(|i| {
                let v = l.m.value(at[0], i);
                right.iter().position(|w| *w == v).map(|i| i as u32)
            });
            vars.push(Var { hidden, at, same: same.collect(), name });
        }
        Ok(Pairing { inputs, vars, foreign })
    }

    fn differ(&self, shows: Shows, s: &[State; 2]) -> bool {
        let seen = |i: usize, v: &Var| match shows {
            Shows::Mapped => !v.hidden,
            Shows::With(j) => !v.hidden || i == j,
            Shows::All => true,
        };
        (matches!(shows, Shows::All) && self.foreign)
            || self.vars.iter().enumerate().any(|(i, v)| seen(i, v) && v.same[s[0][v.at[0]] as usize] != Some(s[1][v.at[1]]))
    }

    /// Search with the variables of `obs.toml`. `inputs`: indices to drive, ascending.
    pub fn search(&self, sides: &mut [Side; 2], inputs: &[usize], limits: Limits) -> Result<Search, ConfErr> {
        self.run(sides, inputs, limits, Shows::Mapped)
    }

    fn run(&self, sides: &mut [Side; 2], inputs: &[usize], limits: Limits, shows: Shows) -> Result<Search, ConfErr> {
        let start = [sides[0].start.clone(), sides[1].start.clone()];
        let reset = |states| Stage { input: 0, applied: [true; 2], states };
        if self.differ(shows, &start) {
            let witness = Some(Witness { kind: "initial_observation", stages: vec![reset(start)] });
            return Ok(Search { witness, stopped_by: "found", explored: 1, deepest: 0 });
        }
        let mut seen = HashSet::from([start.clone()]);
        let mut queue = vec![Node { parent: 0, depth: 0, stage: reset(start) }];
        let mut found: Option<(usize, &'static str, Stage)> = None;
        let (mut full, mut cut, mut deepest, mut explored) = (false, false, 0, 1);
        let mut i = 0;
        while i < queue.len() {
            let depth = queue[i].depth;
            if depth > deepest {
                // Finish every action of a layer, but never expand a partial next one: a shorter witness could be missed.
                if found.is_some() || full {
                    break;
                }
                deepest = depth;
            }
            if depth >= limits.depth {
                cut = !inputs.is_empty();
                break;
            }
            for &input in inputs {
                let at = self.inputs[input].at;
                let from = &queue[i].stage.states;
                let (a, left) = sides[0].step(at[0], &from[0])?;
                let (b, right) = sides[1].step(at[1], &from[1])?;
                if found.is_some() {
                    // Only nondeterminism still matters, so that the order of actions cannot hide it.
                    continue;
                }
                let stage = Stage { input, applied: [a, b], states: [left, right] };
                let kind = match (a != b, self.differ(shows, &stage.states)) {
                    (true, true) => "outcome_and_state",
                    (true, false) => "outcome",
                    (false, true) => "state_observation",
                    (false, false) => {
                        if !full && !seen.contains(&stage.states) {
                            if seen.len() >= limits.states {
                                full = true;
                            } else {
                                seen.insert(stage.states.clone());
                                queue.push(Node { parent: i, depth: depth + 1, stage });
                            }
                        }
                        continue;
                    }
                };
                explored = seen.len();
                found = Some((i, kind, stage));
            }
            i += 1;
        }
        if let Some((mut i, kind, last)) = found {
            let mut stages = vec![last];
            loop {
                let Node { parent, stage, .. } = &mut queue[i];
                let states = std::mem::take(&mut stage.states);
                stages.push(Stage { input: stage.input, applied: stage.applied, states });
                if i == 0 {
                    break;
                }
                i = *parent;
            }
            stages.reverse();
            let deepest = stages.len() - 1;
            return Ok(Search { witness: Some(Witness { kind, stages }), stopped_by: "found", explored, deepest });
        }
        let stopped_by = if full { "state_budget" } else if cut { "depth_limit" } else { "closure" };
        Ok(Search { witness: None, stopped_by, explored: seen.len(), deepest })
    }

    fn values(&self, sides: &[Side; 2], v: &Var, s: &Stage) -> [Json; 2] {
        [0, 1].map(|k| sides[k].m.value(v.at[k], s.states[k][v.at[k]]))
    }

    /// Search again with hidden variables shown and with undriven env actions: what would tell the models apart?
    pub fn hints(&self, sides: &mut [Side; 2], driven: &[usize], undriven: &[usize], limits: Limits) -> Result<[Vec<Hint>; 2], ConfErr> {
        let hidden: Vec<usize> = (0..self.vars.len()).filter(|&i| self.vars[i].hidden).collect();
        let mut observations = vec![];
        if !hidden.is_empty() && self.run(sides, driven, limits, Shows::All)?.witness.is_some() {
            for &i in &hidden {
                if let Some(w) = self.run(sides, driven, limits, Shows::With(i))?.witness {
                    let var = &self.vars[i];
                    let vars = vec![(var.name.clone(), self.values(sides, var, w.last()))];
                    observations.push(Hint { inputs: w.inputs(), env: vec![], vars });
                }
            }
            observations.sort_by_key(|h: &Hint| h.inputs.len());
        }
        let mut env = vec![];
        if !undriven.is_empty() {
            let mut all = [driven, undriven].concat();
            all.sort_unstable();
            let mut w = self.run(sides, &all, limits, Shows::Mapped)?.witness;
            let exposed = w.is_none() && !hidden.is_empty();
            if exposed {
                w = self.run(sides, &all, limits, Shows::All)?.witness;
            }
            if let Some(w) = w {
                let inputs = w.inputs();
                let used: BTreeSet<usize> = inputs.iter().copied().filter(|a| undriven.contains(a)).collect();
                let shown = hidden.iter().filter(|_| exposed).map(|&i| {
                    (self.vars[i].name.clone(), self.values(sides, &self.vars[i], w.last()))
                });
                let vars = shown.filter(|(_, [a, b])| a != b).collect();
                if !used.is_empty() {
                    env.push(Hint { inputs, env: used.into_iter().collect(), vars });
                }
            }
        }
        Ok([observations, env])
    }
}
