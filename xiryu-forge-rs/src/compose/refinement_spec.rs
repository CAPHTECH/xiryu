//! #494. Counterexample-guided abstraction for one finite safety product.
//!
//! [Q1] Validate the original plan first. For each owner, initially group its
//! private states by the truth of each local equality used in forbidden patterns.
//! Preserve the images of all admissible starts and every labelled transition.
//! Keep sync groups, required flags and rule names. Guards may overapproximate
//! (a test can hold if some member satisfies it). Forbidden tests must be exact.
//! [Q2] A complete abstract graph without a violation proves concrete safety
//! only after a concrete path has been established for each required action.
//! For each violated rule, concretize a shortest abstract witness. Follow all
//! compatible choices from all matching starts, including stutters, guards on
//! the prestate and all sync partners. Check the block at every step. Only
//! return concrete traces replayed on the original Product for that rule.
//! [Q3] If a candidate cannot run, split the responsible source block by
//! the failing test or edge availability to the target block, retaining both
//! nonempty parts. Restart the search. Every split must strictly increase the
//! number of blocks, leaving the other owners intact. Do not drop a rule or
//! required action merely because one path to it was spurious.
//! [Q4] Each graph search obeys the supplied limits. No rules, blocked,
//! incomplete or contradictory initial search returns None for ordinary full
//! exploration with the original limits. Invalid products return errors.
//! [Q5] CLI --strategy refine opts in. Comparison, --graph and external
//! labels use full search. No cache access. Conflicts with --incremental.
//! [Q6] #496. For one model with rules, no graph or external labels, auto
//! alone retries a full TupleLimit via refine with the same limits. Some
//! takes precedence, using the explicit refinement output. On None try
//! impact without a cache (#502, impact_spec Q5). If both fail to finish,
//! keep the original full report, including partial violations. Propagate
//! errors. Never retry DepthLimit or --incremental. No cache access.
//!
//! #498. cached_refine(model, limits, old) is pure. Only the host reads or
//! replaces .xiryu-cache/<manifest basename>.partitions.json.
//! [Q7] Rebuild the model's plan, starts and forbidden partition every run.
//! A private xiryu-compose-partitions/v1 cache contains only schema and
//! entries keyed by owner. Each entry contains a key (fingerprint of engine
//! version and the whole local Domain) and blocks (one dense nonnegative
//! integer per private state). Store only owners refined beyond Q1. Missing,
//! malformed, stale or non-refining entries are misses for that owner.
//! A hit must strictly refine Q1: no block can merge different current
//! forbidden truths. Never assume a prior guard, reachability or verdict.
//! [Q8] Recompute Q1-Q4 on the current model using accepted blocks as the
//! starting partition. If this attempt returns None, retry without hints
//! before full fallback. Pass the original limits to each search. Propagate
//! errors. Report only the completed attempt, including its reused owners
//! in model order and its fresh rounds, splits and replayed violations.
//! [Q9] CLI --strategy refine-cached follows the eligibility of explicit
//! refine, conflicts with --incremental, and alone can access this cache.
//! Only a completed SAFE or VIOLATION may replace it. Read failures miss,
//! write failures warn without changing the verdict. The replacement contains
//! only the completed attempt's extra splits, even when that set is empty.
//! On completion emit
//! xiryu-compose-refinement-cached/v1 (refinement fields plus reused).
//! Full fallback leaves the cache alone and retains xiryu-compose/v1.
use super::Trace;
use crate::json::Json;
use std::collections::BTreeMap;

#[derive(Debug)]
pub(crate) struct Split {
    pub owner: String,
    /// First infeasible action, numbered from one.
    pub step: usize,
    /// "rule:<name>" or "require:<qualified action>".
    pub target: String,
    /// Complete abstract candidate, one group per step, excluding initial.
    pub actions: Vec<Vec<String>>,
}

#[derive(Debug)]
pub(crate) struct Refinement {
    /// Reachable abstract tuples per round, including the final round.
    pub round_states: Vec<usize>,
    pub splits: Vec<Split>,
    /// One replayed concrete trace for each violated rule. Empty means SAFE.
    pub violations: BTreeMap<String, Trace>,
}

#[derive(Debug)]
pub(crate) struct CachedRefinement {
    pub report: Refinement,
    pub reused: Vec<String>,
    pub cache: Json,
}
