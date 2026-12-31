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
//! alone retries a full TupleLimit via refine with the same limits. Only
//! Some replaces the report, using the explicit refinement output. None
//! keeps the original full report, including partial violations. Propagate
//! errors. Never retry DepthLimit or --incremental. No cache access.
use super::Trace;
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
