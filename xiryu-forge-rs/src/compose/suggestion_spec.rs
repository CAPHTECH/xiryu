//! #508. Find the fewest additional owners that distinguish finite histories.
//!
//! [Q1] The caller supplies the common owner names (available), the selected
//! subset (owners), and its observation (base). The pure compare callback
//! follows observation_spec for the same reports and pair cap. Never repeat
//! or charge the base comparison. Different means AlreadyDifferent. Propagate
//! ProductLimit or PairLimit immediately. Only Equivalent starts a search.
//!
//! [Q2] Try nonempty subsets of available minus owners, by increasing size
//! then lexicographic order of the sorted added names. Compare the union with
//! owners exactly once per candidate. Generate candidates on demand, without
//! materializing the power set or limiting owner count to a machine word.
//!
//! [Q3] Stop at the first Different. Found contains just the added names,
//! the admitting side and the exact shortest witness from that comparison.
//! Propagate the first ProductLimit or PairLimit, since a later result cannot
//! establish minimality. None requires exhaustion, including when the last
//! comparison spends the last slot. CandidateLimit means another comparison
//! is needed but max_candidates calls have been made. This budget is separate
//! from the pair cap. No I/O.
use super::observation_spec::{Frame, OnlyIn};
use std::collections::BTreeSet;

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Suggestion {
    Found(BTreeSet<String>, OnlyIn, Vec<Frame>),
    AlreadyDifferent,
    None,
    ProductLimit,
    PairLimit,
    CandidateLimit,
}
