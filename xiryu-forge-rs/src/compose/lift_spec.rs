//! #512. Lift a finite observation witness on its admitting side.
//!
//! [Q1] lift_witness takes the unmodified complete SAFE graph report of a
//! deterministic product with one reset, nonempty selected owners, witness
//! frames and the intersection of both products' declared operation_groups().
//! Return one shortest sequence of full attempts (fewest groups, including
//! hidden ones) reproducing exactly those frames. Use only common groups,
//! preserving member order and atomicity. Break ties deterministically in
//! report or ordered key order. NoPath means a mismatch or exhausted search.
//!
//! [Q2] Match observation_spec exactly. Reset emits all selected values,
//! no actions and refused=false. Reset alone needs an empty sequence.
//! Silent applied steps may precede or separate visible frames. Each visible
//! attempt emits the selected actions in order, all selected post-state
//! values and the outcome. A common group is refused exactly when it has
//! no edge at the current private tuple. This consumes a visible frame and
//! leaves the tuple unchanged. Applied self-loops are never refusals.
//! Omit silent refusals. Missing or non-common groups cannot be attempted.
//!
//! [Q3] Admit at most max_nodes distinct (private tuple, number of frames
//! consumed) pairs, counting reset and completion. Revisits cost nothing,
//! including on silent cycles. Return Limit if another pair is needed.
//! Do not enumerate histories or mutate the report.

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Lift {
    Path(Vec<Vec<String>>),
    NoPath,
    Limit,
}
