//! #500. Recheck a single current product by its dependency projections.
//!
//! [Q1] Validate the entire product (plan) before reading hints. Only
//! models with rules and a feasible start in every domain qualify. Scope
//! each rule to its observed owners (plus its named owner for assumptions
//! and guarantees), and required actions to their owner. Close transitively
//! over every guard and atomic group, exactly as in contracts::projection.
//! Keep every initial filter in scope. No rule restricts transitions.
//! Group identical owner sets, checking exactly the assigned rules and
//! required flags together. Every current obligation must be covered.
//! An empty forbidden pattern or any whole-product scope returns None.
//!
//! [Q2] Use only the current model. A cache hit requires the same cache
//! schema, engine version, limits and projected Product, including private
//! transitions. Revalidate a complete safe graph certificate (Q3) even
//! when the input key matches. Missing, invalid and stale entries are
//! misses. Search misses with graph_report and the original limits. If any
//! scope cannot establish safety and required reachability, return None
//! for ordinary full search. Propagate errors. Only all-success replaces
//! the snapshot. Deleted obligations are not checked against old models.
//!
//! [Q3] Private xiryu-compose-impact-cache/v1 entries map a projection
//! fingerprint to an array of [distance, [private indices...]] rows.
//! Require unique in-range tuples at exact shortest distances, all and
//! only admissible starts at distance zero, a predecessor one level closer
//! for every other tuple, closure under ALL current enabled steps with
//! target distance <= source distance + 1, no forbidden states and all
//! required actions witnessed. Use the same successor enumeration and
//! charge every initial candidate and enabled edge, including revisits.
//! As in graph_report, no enabled step may leave a state at the depth bound.
//!
//! [Q4] Explicit --strategy impact. No --incremental. Comparison, graph,
//! external actions and no rules go directly to full. Read failures miss,
//! write failures warn. Only successful reduction can update the separate
//! .xiryu-cache/<manifest basename>.impact.json. Report SAFE (0) under
//! xiryu-compose-impact/v1, with per-scope owner, rule and required action
//! names, and state counts. checked_states sums fresh states, validated_states
//! sums revalidated states. Count overlap per scope. Full fallback keeps
//! the existing xiryu-compose/v1 report including concrete witnesses.
//!
//! [Q5] #502. Only after the eligible auto retry in refinement_spec Q6
//! returns None, try impact with the same limits and no cache input.
//! Report only reduced SAFE as in Q4, with empty reused, zero validated
//! states, and no cache I/O. None keeps the first report. Errors propagate.
use crate::json::Json;

#[derive(Debug, PartialEq, Eq)]
pub(crate) struct Scope {
    pub owners: Vec<String>,
    pub rules: Vec<String>,
    pub required: Vec<String>,
    pub states: usize,
}

#[derive(Debug)]
pub(crate) struct Impact {
    /// Fresh graph searches, ordered lexicographically by owners.
    pub checked: Vec<Scope>,
    /// Revalidated graph certificates, in the same order.
    pub reused: Vec<Scope>,
    pub cache: Json,
}
