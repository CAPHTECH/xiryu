use super::observation_spec::Observation;
use super::suggestion_spec::Suggestion;
use std::collections::BTreeSet;

pub(crate) fn suggest_observations(
    base: &Observation,
    owners: &BTreeSet<String>,
    available: &BTreeSet<String>,
    max_candidates: usize,
    mut compare: impl FnMut(&BTreeSet<String>) -> Observation,
) -> Suggestion {
    match base {
        Observation::Different(..) => return Suggestion::AlreadyDifferent,
        Observation::ProductLimit => return Suggestion::ProductLimit,
        Observation::PairLimit => return Suggestion::PairLimit,
        Observation::Equivalent => {}
    }

    let extras: Vec<_> = available.difference(owners).collect();
    let mut remaining = max_candidates;
    for size in 1..=extras.len() {
        let mut indices: Vec<_> = (0..size).collect();
        loop {
            if remaining == 0 {
                return Suggestion::CandidateLimit;
            }
            remaining -= 1;
            let mut candidate = owners.clone();
            candidate.extend(indices.iter().map(|&i| extras[i].clone()));
            match compare(&candidate) {
                Observation::Different(side, witness) => {
                    let added = indices.iter().map(|&i| extras[i].clone()).collect();
                    return Suggestion::Found(added, side, witness);
                }
                Observation::ProductLimit => return Suggestion::ProductLimit,
                Observation::PairLimit => return Suggestion::PairLimit,
                Observation::Equivalent => {}
            }

            // Advance the rightmost movable index, then pack the suffix after it.
            let Some(pivot) = (0..size).rfind(|&i| indices[i] < extras.len() - size + i) else {
                break;
            };
            indices[pivot] += 1;
            for i in pivot + 1..size {
                indices[i] = indices[i - 1] + 1;
            }
        }
    }
    Suggestion::None
}
