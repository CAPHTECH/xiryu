//! #492. Disposable witnesses for the same Enabled obligations as strategy_spec.
//!
//! [Q1] Revalidate the whole model and all initial sets on every invocation.
//! Eligibility, fallback and errors match reduce. Only a reduced success returns
//! a replacement cache. Non-incremental calls must not access it.
//! [Q2] A hit needs the cache format, engine version, both limits and the entire
//! projected Product to match, including the transitive guard/sync closure.
//! Use a per-owner fingerprint. A miss runs the usual complete graph search.
//! [Q3] Never trust a verdict or counter on disk. Require a path from an allowed
//! start through a firing of every required operation of this owner. Reconstruct
//! observations from checked private indices and replay on the current projection.
//! A missing, malformed, out-of-depth or invalid witness is a miss. A match
//! establishes existential reachability only, not graph coverage.
//! [Q4] The private JSON cache has schema and entries keyed by owner. Each entry
//! has a key and paths, each a sequence of [action names, private state indices].
//! Report owners in projection order. checked_states counts fresh searches only.
//! [Q5] CLI --incremental implies auto, conflicts with explicit full. Use
//! .xiryu-cache/<manifest basename>.cache.json beside the model. Read failures are
//! misses. Write only after success. Warn on write failure without changing the
//! verdict. Existing graph, comparison, rules, external and fallback output stays v1.
use super::strategy_spec::Reduction;
use crate::json::Json;

#[derive(Debug)]
pub(crate) struct Incremental {
    pub reduction: Reduction,
    pub checked: Vec<String>,
    pub reused: Vec<String>,
    pub cache: Json,
}
