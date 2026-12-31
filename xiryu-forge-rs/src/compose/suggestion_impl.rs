use super::observation_spec::Observation;
use super::suggestion_spec::Suggestion;
use std::collections::BTreeSet;

pub(crate) fn suggest_observations(
    _base: &Observation,
    _owners: &BTreeSet<String>,
    _available: &BTreeSet<String>,
    _max_candidates: usize,
    _compare: impl FnMut(&BTreeSet<String>) -> Observation,
) -> Suggestion {
    todo!("ASSUMPTION_NEEDED: [Q1]-[Q3] implement the bounded observation search")
}
