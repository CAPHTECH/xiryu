//! Which extra probes to add to a plan within a budget of steps.
use std::cmp::{Ordering, Reverse};
use std::collections::BTreeSet;

use super::adequacy::Graph;
use super::evidence::Seen;
use super::plan::Case;

pub const AXES: [&str; 6] = ["required", "detections", "disabled", "ordered_pairs", "transitions", "actions"];

/// What a probe adds, per axis. The items of an axis are only compared with each other.
pub type Gains = [BTreeSet<Vec<usize>>; 6];

/// The gains the model predicts from the only start.
pub fn predicted(case: &Case, g: &Graph, seen: &Seen, targets: &BTreeSet<usize>) -> Gains {
    let mut gains = Gains::default();
    let (mut at, mut prior) = (0, None);
    for &a in &case.steps {
        let from = g.states[at].clone();
        match g.next(at, a) {
            [] => {
                if !seen.refused.contains(&(from, a)) {
                    gains[2].insert(vec![at, a]);
                }
                prior = None;
            }
            &[to] => {
                if let Some((s, first)) = prior {
                    let start: &Vec<u32> = &g.states[s];
                    if !seen.pairs.contains(&(start.clone(), first, a)) {
                        gains[3].insert(vec![s, first, a]);
                    }
                }
                if !seen.steps.contains(&(from, a, g.states[to].clone())) {
                    gains[4].insert(vec![at, a, to]);
                }
                if targets.contains(&a) {
                    gains[5].insert(vec![a]);
                }
                prior = Some((at, a));
                at = to;
            }
            _ => break,
        }
    }
    gains
}

/// Compare `a / cost` by `cost`-independent fractions.
fn ratio(a: (usize, usize), b: (usize, usize)) -> Ordering {
    (a.0 * b.1).cmp(&(b.0 * a.1))
}

/// Why a probe was taken, or was not.
pub enum Reason {
    Taken { gain: [usize; 6], left: i64, tied: Vec<usize> },
    Skipped(&'static str),
}

pub struct Choice {
    pub taken: Vec<usize>,
    pub covered: Gains,
    /// Per probe, in the order decided.
    pub reasons: Vec<(usize, Reason)>,
}

/// Take the probe with the best gain per step, axis by axis, until none fits or adds anything.
pub fn choose(cost: &[usize], gains: &[Gains], mut room: i64, slots: usize) -> Choice {
    let mut out = Choice { taken: vec![], covered: Gains::default(), reasons: vec![] };
    let mut open: Vec<usize> = (0..cost.len()).collect();
    let fresh = |covered: &Gains, i: usize| -> [usize; 6] { std::array::from_fn(|k| gains[i][k].difference(&covered[k]).count()) };
    loop {
        let fits = |i: usize| cost[i] as i64 <= room && out.taken.len() < slots;
        let ranked: Vec<(usize, [usize; 6])> = open.iter().filter(|&&i| fits(i)).map(|&i| (i, fresh(&out.covered, i)))
            .filter(|(_, n)| n.iter().any(|n| *n > 0)).collect();
        let score = |a: &(usize, [usize; 6]), b: &(usize, [usize; 6])| {
            (0..6).map(|k| ratio((a.1[k], cost[a.0]), (b.1[k], cost[b.0]))).find(|o| o.is_ne()).unwrap_or(Ordering::Equal)
        };
        // The first of equal ones.
        let best = ranked.iter().rev().max_by(|a, b| score(a, b).then(Reverse(cost[a.0]).cmp(&Reverse(cost[b.0]))));
        let Some(&(i, gain)) = best else { break };
        room -= cost[i] as i64;
        let tied = ranked.iter().filter(|r| score(r, &(i, gain)).is_eq()).map(|r| r.0).collect();
        out.reasons.push((i, Reason::Taken { gain, left: room, tied }));
        out.taken.push(i);
        for (have, new) in out.covered.iter_mut().zip(&gains[i]) {
            have.extend(new.iter().cloned());
        }
        open.retain(|&j| j != i);
    }
    let rest = open.into_iter().map(|i| {
        let none = fresh(&out.covered, i).iter().all(|n| *n == 0);
        (i, Reason::Skipped(if none { "no_gain" } else { "budget" }))
    });
    out.reasons.extend(rest.collect::<Vec<_>>());
    out
}

/// Take probes until every target action is planned: the most missing actions per step first. Returns the probes
/// and the targets left.
pub fn cover(cases: &[Case], targets: &BTreeSet<usize>, mut room: i64, slots: usize) -> (Vec<usize>, BTreeSet<usize>) {
    let mut left = targets.clone();
    let mut taken = vec![];
    while !left.is_empty() && room > 0 && taken.len() < slots {
        let gain = |c: &Case| c.steps.iter().filter(|a| left.contains(a)).collect::<BTreeSet<_>>().len();
        let fits = cases.iter().enumerate().rev().filter(|(_, c)| c.steps.len() as i64 <= room);
        let best = fits.map(|(i, c)| (i, gain(c), c.steps.len())).max_by(|a, b| ratio((a.1, a.2), (b.1, b.2)).then(a.1.cmp(&b.1)));
        let Some((i, 1.., cost)) = best else { break };
        taken.push(i);
        cases[i].steps.iter().for_each(|a| { left.remove(a); });
        room -= cost as i64;
    }
    (taken, left)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn gains(items: &[(usize, &[usize])]) -> Gains {
        let mut g = Gains::default();
        for (axis, xs) in items {
            g[*axis].extend(xs.iter().map(|x| vec![*x]));
        }
        g
    }

    #[test]
    fn earlier_axes_win_and_gains_are_marginal() {
        let g = [gains(&[(4, &[1, 2, 3])]), gains(&[(2, &[9])]), gains(&[(4, &[1, 2])]), gains(&[(4, &[7])])];
        let c = choose(&[3, 5, 1, 9], &g, 10, 9);
        assert_eq!(c.taken, [1, 2, 0]);
        let shown: Vec<String> = c.reasons.iter().map(|(i, r)| match r {
            Reason::Taken { gain, left, tied } => format!("{i} {gain:?} {left} {tied:?}"),
            Reason::Skipped(why) => format!("{i} {why}"),
        }).collect();
        assert_eq!(shown, ["1 [0, 0, 1, 0, 0, 0] 5 [1]", "2 [0, 0, 0, 0, 2, 0] 4 [2]", "0 [0, 0, 0, 0, 1, 0] 1 [0]", "3 budget"]);
        // Equal scores: the shorter one, then the first one.
        let g = [gains(&[(4, &[1, 2])]), gains(&[(4, &[3])]), gains(&[(4, &[4])])];
        assert_eq!(choose(&[2, 1, 1], &g, 9, 1).taken, [1]);
        let c = choose(&[2, 1, 1], &[g[0].clone(), g[0].clone(), g[0].clone()], 9, 9);
        assert!(c.taken == [1] && matches!(c.reasons[1].1, Reason::Skipped("no_gain")));
    }
}
