//! Which request to send next. The driver alone owns the process, the observations and the verdicts.
use std::collections::HashMap;

use super::drive::{Episode, LogItem};
use super::model::{Model, Pair, State};
use super::random::Random;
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
        // Revisit the mutated action once per new state, including the first one where its guard fails;
        // then the action that just stopped being enabled.
        let action = if let Some(a) = self.focus.filter(unseen) {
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
        *counts.entry(action).or_default() += 1;
        *self.total.entry(action).or_default() += 1;
        self.requests += 1;
        Some(action)
    }
    pub fn summary(&self) -> Json {
        let pairs: usize = self.visits.values().map(HashMap::len).sum();
        let n = |v: usize| Json::Int(v as i64);
        Json::Object(vec![
            ("source_states".into(), n(self.visits.len())),
            ("state_action_pairs".into(), n(pairs)),
            ("guided_requests".into(), n(self.requests)),
        ])
    }
}

/// One seeded campaign.
pub struct Search {
    drivable: Vec<usize>,
    pub guidance: Option<Guidance>,
}

impl Search {
    pub fn new(drivable: &[usize], strategy: Strategy) -> Self {
        let focus = match strategy {
            Strategy::Mutation(a) => Some(a),
            _ => None,
        };
        let guidance = (strategy != Strategy::Random).then(|| Guidance {
            actions: drivable.to_vec(),
            focus,
            visits: HashMap::new(),
            total: HashMap::new(),
            requests: 0,
        });
        Search { drivable: drivable.to_vec(), guidance }
    }
    pub fn next(&mut self, m: &Model, ep: &mut Episode, rng: &mut Random, applied: impl Fn(usize) -> bool) -> Option<usize> {
        match &mut self.guidance {
            // With several explanations of the state, keep the belief-aware generator.
            Some(g) if ep.belief.states.len() == 1 => g.choose(m, ep, rng),
            _ => random_action(rng, m, &self.drivable, ep, applied),
        }
    }
}
