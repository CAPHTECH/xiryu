//! #504. In-memory recheck(old, candidate, &mut report) -> Result<bool, String>.
//! Precondition: report is old.graph_report(limits) from this comparison,
//! unmodified. Both versions have identical limits and comparable columns.
//!
//! Q1. Only Complete or Blocked can support reuse. Validate the candidate
//! plan before accepting reuse. Invalid input propagates as an error.
//! Require identical ordered domain names, sizes, initial indices, public
//! tables, product initial filters, sync and operation names per domain.
//! Otherwise decline. Decline or error leaves the old report intact.
//!
//! Q2. Rules, required flags and external classification do not enable
//! steps. For each group with changed guards or local edges, compare the
//! ordered successor tuples at every reachable private state, including
//! terminal states. Use the same successors as exploration on both sides.
//! Check even groups with no old witness. Accept exactly when these agree
//! under Q1. Unchanged starts and step order imply identical BFS prefixes,
//! shortest witnesses, candidate charges and depth, by induction.
//!
//! Q3. On success reuse the graph in place. Preserve states, paths and
//! observations. Re-evaluate candidate violations on ALL steps, including
//! intermediate labels in traces. Recompute blocked names and safety.
//! The resulting report must match a fresh graph_report with the same limits.
//!
//! Q4. For compose OLD MODEL only, keep the original old summary. Reuse
//! avoids the second exploration and edge comparison. On the same graph
//! no old requirement can regress, even if retired. Still compare rule and
//! requirement declarations; preserve guard and external diagnostics. On
//! decline use ordinary exploration and comparison. Preserve all CLI output,
//! errors, ordering and cutoffs. No cross-run storage or new strategy.
