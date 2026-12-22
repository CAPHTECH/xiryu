//! Which request to send next. The driver alone owns the process, the observations and the verdicts.
use std::collections::{HashMap, HashSet};

use super::drive::{Episode, LogItem};
use super::model::{Model, Pair, State};
use super::random::Random;
use super::report::{int, obj, strings, text};
use super::ConfErr;
use crate::json::Json;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Strategy {
    Random,
    Coverage,
    /// Prefer the action a mutant changes.
    Mutation(usize),
}

/// A random request: usually enabled in some explanation, actions never applied first, sometimes a negative probe.
/// None in an abstract deadlock, after one probe of it.
pub fn random_action(rng: &mut Random, m: &Model, drivable: &[usize], ep: &mut Episode, applied: impl Fn(usize) -> bool) -> Option<usize> {
    let (enabled, disabled): (Vec<usize>, Vec<usize>) = drivable.iter().partition(|&&a| ep.belief.states.iter().any(|s| m.guard(a, s)));
    if enabled.is_empty() && std::mem::replace(&mut ep.deadlock_probed, true) {
        return None;
    }
    if !enabled.is_empty() && (disabled.is_empty() || rng.unit() < 0.8) {
        let fresh: Vec<usize> = enabled.iter().copied().filter(|&a| !applied(a)).collect();
        let prefer = !fresh.is_empty() && rng.unit() < 0.5;
        return Some(rng.choice(if prefer { &fresh } else { &enabled }));
    }
    (!disabled.is_empty()).then(|| rng.choice(&disabled))
}

/// A pair to fire at once: both actions enabled in every explanation, pairs never fired first. `rate`: how often to try.
pub fn random_pair(rng: &mut Random, m: &Model, ep: &Episode, pairs: &mut [Pair], rate: f64) -> Option<[usize; 2]> {
    if pairs.is_empty() || rate <= 0.0 || rng.unit() >= rate {
        return None;
    }
    let ready = |p: &Pair| ep.belief.states.iter().all(|s| p.actions.iter().all(|&a| m.guard(a, s)));
    let ok: Vec<usize> = (0..pairs.len()).filter(|&i| ready(&pairs[i])).collect();
    let fresh: Vec<usize> = ok.iter().copied().filter(|&i| pairs[i].fired == 0).collect();
    if ok.is_empty() {
        return None;
    }
    let pair = &mut pairs[rng.choice(if fresh.is_empty() { &ok } else { &fresh })];
    pair.fired += 1;
    Some(pair.actions)
}

/// Requests chosen by what was tried in each fully observed state.
pub struct Guidance {
    actions: Vec<usize>,
    focus: Option<usize>,
    /// Per state, how often each action was requested; states in the order they were met.
    visits: HashMap<State, HashMap<usize, usize>>,
    total: HashMap<usize, usize>,
    requests: usize,
    gaps: Option<Gaps>,
}

/// Actions, and pairs of successive actions, that unit tests left untried. Names as shown.
#[derive(Clone, Debug)]
pub struct Unit {
    /// The digests of the inputs the gaps were found with.
    pub inputs: Json,
    pub arm: String,
    pub actions: Vec<String>,
    pub pairs: Vec<[String; 2]>,
}

struct Gaps {
    unit: Unit,
    targets: HashSet<usize>,
    follow: HashMap<usize, HashSet<usize>>,
    pairs: HashSet<(State, usize, usize)>,
    /// Per state in the order met, the targets that can fire there and were not requested.
    left: Vec<(State, HashSet<usize>)>,
    at: HashMap<State, usize>,
    direct: usize,
}

impl Gaps {
    fn new(m: &Model, drivable: &[usize], unit: &Unit) -> Result<Gaps, ConfErr> {
        let find = |name: &String| {
            let action = m.names.actions.iter().position(|a| a == name).filter(|a| drivable.contains(a));
            action.ok_or_else(|| ConfErr::msg("unit review contains an undrivable action"))
        };
        let targets = unit.actions.iter().map(find).collect::<Result<_, _>>()?;
        let mut follow: HashMap<usize, HashSet<usize>> = HashMap::new();
        for [a, b] in &unit.pairs {
            follow.entry(find(a)?).or_default().insert(find(b)?);
        }
        Ok(Gaps { unit: unit.clone(), targets, follow, pairs: HashSet::new(), left: vec![], at: HashMap::new(), direct: 0 })
    }
    /// A missing successor of the action just applied, or a missing action. Half of the time neither, so that
    /// ordinary coverage and negative probes keep a chance.
    fn choose(&mut self, s: &State, enabled: &[usize], last: Option<usize>, counts: &HashMap<usize, usize>, total: &HashMap<usize, usize>, rng: &mut Random)
        -> Option<usize> {
        if !self.at.contains_key(s) {
            self.at.insert(s.clone(), self.left.len());
            self.left.push((s.clone(), enabled.iter().copied().filter(|a| self.targets.contains(a)).collect()));
        }
        if rng.unit() >= 0.5 {
            return None;
        }
        if let Some((p, next)) = last.and_then(|p| Some((p, self.follow.get(&p)?))) {
            // Also one that was tried here after another predecessor.
            let fresh = |a: &usize| next.contains(a) && !self.pairs.contains(&(s.clone(), p, *a));
            let choices: Vec<usize> = enabled.iter().copied().filter(fresh).collect();
            if !choices.is_empty() {
                let action = least_tried(&choices, counts, rng);
                self.pairs.insert((s.clone(), p, action));
                return Some(action);
            }
        }
        let pick = |wanted: &dyn Fn(&usize) -> bool| -> Vec<usize> {
            enabled.iter().copied().filter(|a| !counts.contains_key(a) && wanted(a)).collect()
        };
        let mut choices = pick(&|a| self.targets.contains(a));
        if choices.is_empty() {
            choices = pick(&|a| self.follow.contains_key(a));
        }
        (!choices.is_empty()).then(|| {
            self.direct += 1;
            least_tried(&choices, total, rng)
        })
    }
    fn tried(&mut self, s: &State, action: usize) {
        if let Some(&i) = self.at.get(s) {
            self.left[i].1.remove(&action);
        }
    }
    fn summary(&self, m: &Model) -> Json {
        let names = |xs: &HashSet<usize>| {
            let mut names: Vec<&str> = xs.iter().map(|&a| m.names.actions[a].as_str()).collect();
            names.sort_unstable();
            strings(names)
        };
        let some = self.left.iter().filter(|(_, left)| !left.is_empty()).take(3);
        let examples = some.map(|(s, left)| obj(vec![("state", m.state_json(s, false)), ("actions", names(left))]));
        obj(vec![
            ("untried_state_actions", int(self.left.iter().map(|(_, left)| left.len()).sum())),
            ("examples", Json::Array(examples.collect())),
            ("arm", text(self.unit.arm.clone())),
            ("actions", strings(self.unit.actions.iter().cloned())),
            ("pairs", Json::Array(self.unit.pairs.iter().map(|p| strings(p.iter().cloned())).collect())),
            ("action_requests", int(self.direct)),
            ("pair_requests", int(self.pairs.len())),
        ])
    }
}

fn least_tried(pool: &[usize], counts: &HashMap<usize, usize>, rng: &mut Random) -> usize {
    let count = |a: &usize| counts.get(a).copied().unwrap_or(0);
    let fewest = pool.iter().map(count).min();
    let pool: Vec<usize> = pool.iter().copied().filter(|a| Some(count(a)) == fewest).collect();
    rng.choice(&pool)
}

impl Guidance {
    fn choose(&mut self, m: &Model, ep: &mut Episode, rng: &mut Random) -> Option<usize> {
        let state = &ep.belief.states[0];
        let counts = self.visits.entry(state.clone()).or_default();
        let (enabled, disabled): (Vec<usize>, Vec<usize>) = self.actions.iter().partition(|&&a| m.guard(a, state));
        if enabled.is_empty() && std::mem::replace(&mut ep.deadlock_probed, true) {
            return None;
        }
        let unseen = |a: &usize| !counts.contains_key(a);
        let last = ep.log.last().filter(|l| l.applied()).and_then(LogItem::action);
        let gap = self.gaps.as_mut().and_then(|g| g.choose(state, &enabled, last, counts, &self.total, rng));
        // Revisit the mutated action once per new state, including the first one where its guard fails;
        // then the action that just stopped being enabled.
        let action = if let Some(a) = gap {
            a
        } else if let Some(a) = self.focus.filter(unseen) {
            a
        } else if let Some(a) = last.filter(|a| disabled.contains(a) && unseen(a)) {
            a
        } else {
            let negative: Vec<usize> = disabled.iter().copied().filter(unseen).collect();
            if enabled.is_empty() || (!negative.is_empty() && rng.unit() < 0.2) {
                least_tried(if negative.is_empty() { &disabled } else { &negative }, counts, rng)
            } else {
                let new: Vec<usize> = enabled.iter().copied().filter(|a| !self.total.contains_key(a)).collect();
                least_tried(if new.is_empty() { &enabled } else { &new }, counts, rng)
            }
        };
        if let Some(g) = &mut self.gaps {
            g.tried(state, action);
        }
        *counts.entry(action).or_default() += 1;
        *self.total.entry(action).or_default() += 1;
        self.requests += 1;
        Some(action)
    }
    pub fn summary(&self, m: &Model) -> Json {
        let pairs: usize = self.visits.values().map(HashMap::len).sum();
        let mut f = vec![
            ("source_states", int(self.visits.len())),
            ("state_action_pairs", int(pairs)),
            ("guided_requests", int(self.requests)),
        ];
        f.extend(self.gaps.as_ref().map(|g| ("unit", g.summary(m))));
        obj(f)
    }
}

/// One seeded campaign.
pub struct Search {
    drivable: Vec<usize>,
    pub guidance: Option<Guidance>,
}

impl Search {
    pub fn new(m: &Model, drivable: &[usize], strategy: Strategy, unit: Option<&Unit>) -> Result<Self, ConfErr> {
        let focus = match strategy {
            Strategy::Mutation(a) => Some(a),
            _ => None,
        };
        let gaps = unit.map(|u| Gaps::new(m, drivable, u)).transpose()?;
        let guidance = (strategy != Strategy::Random).then(|| Guidance {
            actions: drivable.to_vec(),
            focus,
            visits: HashMap::new(),
            total: HashMap::new(),
            requests: 0,
            gaps,
        });
        Ok(Search { drivable: drivable.to_vec(), guidance })
    }
    pub fn next(&mut self, m: &Model, ep: &mut Episode, rng: &mut Random, applied: impl Fn(usize) -> bool) -> Option<usize> {
        match &mut self.guidance {
            // With several explanations of the state, keep the belief-aware generator.
            Some(g) if ep.belief.states.len() == 1 => g.choose(m, ep, rng),
            _ => random_action(rng, m, &self.drivable, ep, applied),
        }
    }
}
