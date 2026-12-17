//! Search a finite set of precedence edges. Never mutate the input.
use super::{model::*, reduction::replay};
use std::collections::{HashSet, VecDeque};

#[derive(Debug, PartialEq)]
enum Outcome {
    Violation(Vec<State>),
    NoCompletion,
    Deadlock(State),
    Unreachable(State),
    NoRollback(State),
    Accepted,
}

// Every forward edge sets exactly one bit. Numeric order is topological.
fn assess(m: &System, faults: &[State], reversible: State) -> Outcome {
    let mut paths = vec![Vec::new(); m.all() + 1];
    let mut rollback = vec![false; paths.len()];
    paths[0] = vec![0];
    rollback[0] = true;
    let mut stuck = None;
    for s in 0..=m.all() {
        if paths[s].is_empty() {
            continue;
        }
        if !m.available(s) {
            return Outcome::Violation(paths[s].clone());
        }
        let mut any = false;
        for i in 0..m.size() {
            if !m.enabled(s, i) {
                continue;
            }
            any = true;
            let t = s | (1 << i);
            if paths[t].is_empty() {
                paths[t] = paths[s].clone();
                paths[t].push(t);
            }
            // Undo only an allowed update, retracing a legal forward transition.
            rollback[t] |= rollback[s] && has(reversible, i);
        }
        if !any && s != m.all() {
            stuck = Some(s)
        }
    }
    if let Some(s) = stuck {
        return Outcome::Deadlock(s);
    }
    if paths[m.all()].is_empty() {
        return Outcome::NoCompletion;
    }
    for &s in faults {
        if paths.get(s).is_none_or(Vec::is_empty) {
            return Outcome::Unreachable(s);
        }
        if !rollback[s] {
            return Outcome::NoRollback(s);
        }
    }
    Outcome::Accepted
}

// Count pairs incomparable even through transitive dependencies.
fn freedom(m: &System) -> usize {
    let mut pred = vec![0; m.size()];
    for &(a, b) in &m.before {
        pred[b] |= 1 << a;
    }
    for i in 0..m.size() {
        for j in 0..m.size() {
            if has(pred[j], i) {
                pred[j] |= pred[i];
            }
        }
    }
    (0..m.size())
        .map(|a| {
            (0..a)
                .filter(|&b| !has(pred[a], b) && !has(pred[b], a))
                .count()
        })
        .sum()
}

#[derive(Debug, PartialEq)]
struct Repair {
    added: Vec<Edge>,
    free: usize,
}
#[derive(Debug)]
struct Search {
    repairs: Vec<Repair>,
    complete: bool,
}

fn search(
    original: &System,
    options: &[Edge],
    faults: &[State],
    reversible: State,
    budget: usize,
    mut validate: impl FnMut(&System, &Outcome) -> Result<(), String>,
) -> Result<Search, String> {
    let mut queue = VecDeque::from([Vec::<Edge>::new()]);
    let mut seen = HashSet::from([Vec::new()]);
    let mut repairs = Vec::new();
    for _ in 0..budget {
        let Some(added) = queue.pop_front() else {
            break;
        };
        let mut candidate = original.clone();
        candidate.before.extend(&added);
        let outcome = assess(&candidate, faults, reversible);
        validate(&candidate, &outcome)?;
        println!(
            "additional (earlier, later) {added:?}, depth {}: {outcome:?}",
            candidate.size()
        );
        match outcome {
            Outcome::Violation(path) => {
                // A repair must disable at least one transition of this very run.
                for &(a, b) in options {
                    if a == b
                        || !path
                            .windows(2)
                            .any(|w| !has(w[0], a) && !has(w[0], b) && has(w[1], b))
                    {
                        continue;
                    }
                    let mut next = added.clone();
                    next.push((a, b));
                    next.sort_unstable();
                    if seen.insert(next.clone()) {
                        queue.push_back(next)
                    }
                }
            }
            Outcome::Accepted => repairs.push(Repair {
                added,
                free: freedom(&candidate),
            }),
            // Extra precedence cannot break a cycle or restore a lost path.
            _ => {}
        }
    }
    repairs.sort_by_key(|r| (r.added.len(), std::cmp::Reverse(r.free)));
    Ok(Search {
        repairs,
        complete: queue.is_empty(),
    })
}

pub fn run(m: &System) -> Result<(), String> {
    println!("Full-model checks: safety, completion path, no pre-completion deadlock, rollback from mask 1");
    let options = [(0, 1), (2, 1), (0, 2), (1, 0)];
    let result = search(m, &options, &[1], m.all(), 64, |candidate, outcome| {
        let spec = candidate.spec(candidate.size());
        if !agrees(candidate, &spec) {
            return Err("translation mismatch".into());
        }
        match (verify(&spec)?, outcome) {
            (Some(trace), Outcome::Violation(_)) if replay(candidate, &trace, candidate.size()) => {
                Ok(())
            }
            (None, Outcome::Violation(_)) | (Some(_), _) => {
                Err("native verification disagrees".into())
            }
            (None, _) => Ok(()),
        }
    })?;
    if !result.complete {
        println!("Search budget exhausted. Ranking applies only to evaluated repairs.");
    } else if result.repairs.is_empty() {
        println!("No repair within the specified precedence options.");
    }
    for (rank, repair) in result.repairs.iter().enumerate() {
        println!(
            "Rank {}: {:?}, {} unordered pairs",
            rank + 1,
            repair.added,
            repair.free
        );
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    fn solve(m: &System, options: &[Edge], budget: usize) -> Search {
        search(m, options, &[1], m.all(), budget, |_, _| Ok(())).unwrap()
    }
    #[test]
    fn alternative_repairs_keep_distinct_degrees_of_freedom() {
        let m = bank();
        let result = solve(&m, &[(0, 1), (2, 1), (0, 2)], 32);
        assert!(result.complete);
        assert_eq!(
            result.repairs,
            vec![
                Repair {
                    added: vec![(0, 1)],
                    free: 5
                },
                Repair {
                    added: vec![(0, 1), (2, 1)],
                    free: 4
                },
                Repair {
                    added: vec![(0, 2), (2, 1)],
                    free: 3
                },
            ]
        );
        assert!(m.before.is_empty());
    }
    #[test]
    fn failed_verification_cannot_publish_a_repair() {
        let result = search(&bank(), &[(0, 1)], &[1], 15, 4, |_, outcome| {
            if *outcome == Outcome::Accepted {
                Err("inconclusive".into())
            } else {
                Ok(())
            }
        });
        assert_eq!(result.unwrap_err(), "inconclusive");
    }

    #[test]
    fn no_change_exhaustion_and_cutoff() {
        let mut m = bank();
        let none = solve(&m, &[(1, 0)], 4);
        assert!(none.complete && none.repairs.is_empty());
        assert!(!solve(&m, &[(0, 1)], 1).complete);
        m.before.push((0, 1));
        assert!(solve(&m, &[], 1).repairs[0].added.is_empty());
        assert_eq!(assess(&m, &[2], 15), Outcome::Unreachable(2));
        assert_eq!(assess(&m, &[1], 14), Outcome::NoRollback(1));
        m.before.push((1, 0));
        assert!(matches!(assess(&m, &[], 15), Outcome::Deadlock(_)));
        m.before.extend([(0, 2), (0, 3)]);
        assert_eq!(assess(&m, &[], 15), Outcome::Deadlock(0));
    }
    #[test]
    fn best_rank_matches_exhaustive_subset_search() {
        let options = [(0, 1), (2, 1), (0, 2), (1, 0)];
        let m = bank();
        // Check each possible candidate pool, including unsatisfiable pools.
        for mask in 0..1 << options.len() {
            let pool: Vec<_> = options
                .iter()
                .enumerate()
                .filter_map(|(i, &e)| has(mask, i).then_some(e))
                .collect();
            let expected = (0..1 << pool.len())
                .filter_map(|subset| {
                    let mut c = m.clone();
                    c.before = pool
                        .iter()
                        .enumerate()
                        .filter_map(|(i, &e)| has(subset, i).then_some(e))
                        .collect();
                    (assess(&c, &[1], m.all()) == Outcome::Accepted)
                        .then(|| (c.before.len(), std::cmp::Reverse(freedom(&c))))
                })
                .min();
            let actual = solve(&m, &pool, 64);
            assert!(actual.complete);
            assert_eq!(
                actual
                    .repairs
                    .first()
                    .map(|r| (r.added.len(), std::cmp::Reverse(r.free))),
                expected
            );
        }
    }

    #[test]
    fn second_counterexample_requires_another_edge() {
        let mut m = bank();
        m.protocols[2] = [1, 2];
        m.protocols[3] = [3, 3]; // The second supplier keeps its own link compatible.
        m.needs.push((0, 2));
        let r = solve(&m, &[(0, 1), (0, 2)], 8);
        assert_eq!(
            r.repairs,
            vec![Repair {
                added: vec![(0, 1), (0, 2)],
                free: 4
            }]
        );
    }
}
