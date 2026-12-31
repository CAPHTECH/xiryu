//! #506. Compare the sets of all finite observed histories, including prefixes.
//!
//! Q1. Inputs are unmodified graph reports, from comparable products. Select
//! one or more owners present on both sides. First emit their joint initial
//! public state with no actions. For every group retain only their actions,
//! preserving order. Emit them together with ALL selected columns after
//! the step, even on a self-loop. Groups without selected members are silent:
//! only writers in the group can change state. Never include rule labels.
//!
//! Q2. Complete and Blocked both enumerate the whole graph. Other statuses
//! cannot establish a comparison. Use the private state identities on each
//! side. Follow all hidden paths including cycles, and retain ALL possible
//! states after the same observation history. Equal projected edge sets
//! alone do not imply equal histories. By default omit refusals. No infinite
//! behavior, fairness, time, performance or implementation claims.
//!
//! Q3. Check reachable pairs of hidden-closed state sets breadth first,
//! including the pairs after each shared initial observation. Repeated
//! pairs cost nothing. At most max_pairs distinct pairs may be admitted.
//! If more are needed, return PairLimit, never equality. Different returns
//! one shortest distinguishing history (fewest visible groups), including
//! the initial frame, and the only side admitting it. Ties deterministic.
//! Equivalent requires exhaustion or the existing identical graph proof.
//!
//! Q4. CLI compose --observe OWNER (repeatable, sorted unique owners)
//! requires OLD MODEL, retains column compatibility and full comparison,
//! uses --max-tuples as a separate pair cap, and never writes a cache.
//! Unknown owners are errors. Without --observe preserve all output.
//! With it, xiryu-compose-observation/v1 retains old, model, delta and
//! full_result. observation has owners, result (EQUIVALENT, DIFFERENT,
//! INCOMPLETE), reason (ProductLimit or PairLimit on cutoff), only_in
//! (old or model) and witness (array of actions/state frames). Inapplicable
//! fields are null. Overall result/exit: cutoff INCOMPLETE/3, DIFFERENT
//! CHANGED/1, otherwise the original full verdict and code. Error exits 2.
//!
//! #510 Q5. compare_attempts takes the same inputs plus each product's
//! complete operation_groups() in old, model order. At each private state,
//! each declared group is a possible attempt. Keep every applied edge.
//! Exactly when that group has NO successor there, the attempt is refused
//! and preserves the private tuple. An undeclared group has no attempt.
//! A synchronized group is atomic. Project its members only for display
//! and comparison. A wholly hidden refusal has no effect. Initial frames
//! and applied steps (even self-loops) have refused=false.
//!
//! Q6. Use the same finite-prefix semantics and shortest-witness rules.
//! A visible refusal counts as one step. Retain exactly the compatible
//! private states, then allow hidden moves again, including after refusals.
//! Never mutate reports or count refusals toward required actions. Keep
//! the product and pair cutoffs. Do not enumerate unbounded histories.
//!
//! Q7. --refusals requires --observe and two models. Keep Q4 verdicts and
//! the M17 suggestion contract, comparing attempts for every candidate.
//! Use xiryu-compose-refusals/v1 with outcome initial, applied or refused
//! on each witness frame (including suggestions). No output changes without
//! --refusals. Equivalent is model-level equality of possible histories.
use super::*;

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub(crate) struct Frame {
    pub actions: Vec<String>,
    pub state: BTreeMap<String, Value>,
    pub refused: bool,
}

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum OnlyIn {
    Old,
    Model,
}

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Observation {
    Equivalent,
    Different(OnlyIn, Vec<Frame>),
    ProductLimit,
    PairLimit,
}
