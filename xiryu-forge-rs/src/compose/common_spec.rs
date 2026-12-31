//! #514. Find a shortest shared input witnessing a one-sided observation.
//!
//! [Q1] shortest_common takes two complete SAFE graph reports for comparable,
//! deterministic products with unique resets, a nonempty set of shared
//! owners, and each product's own full operation_groups(). Leave them intact.
//!
//! [Q2] Found(side, frames, groups) means the given side realizes exactly
//! these observation_spec frames by driving groups from reset. Only whole
//! groups declared by BOTH sides can be driven. Include hidden applied
//! groups in the input. Skip disabled groups unless refusals are requested,
//! in which case visible refusals preserve state. Omit hidden refusals.
//! No execution on the other side may emit these frames, even via its
//! private groups, alternate hidden paths or different sync partners.
//! Follow the full opposite projection, including closure after each frame.
//! Different responses to the same input alone do not establish this.
//!
//! Minimize the number of driven groups across both directions, counting
//! every hidden group, visible refusal and atomic sync once. A reset
//! difference takes zero requests. Resolve ties deterministically.
//! NoDifference requires exhaustive exclusion of shared witnesses only.
//!
//! [Q3] Bound distinct (source private tuple, opposite closed set) pairs
//! by max_nodes independently in each direction. Count the matched reset.
//! Revisits and unmatched terminals cost nothing. Compare resets before
//! charging. If more pairs are needed, return Limit without claiming
//! absence or minimality. Do not enumerate unbounded histories.
use super::observation_spec::{Frame, OnlyIn};

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Common {
    Found(OnlyIn, Vec<Frame>, Vec<Vec<String>>),
    NoDifference,
    Limit,
}

/// #516 [Q1] common_suite uses the same inputs, projections, request
/// costs and per-direction node accounting as shortest_common. Explore
/// both directions to exhaustion, continuing past other witnesses but
/// never extending a prefix already unmatched on the opposite side.
/// The case and depth caps are inclusive and apply to the merged probes.
#[derive(Clone, Copy, Debug)]
pub(crate) struct SuiteLimits {
    pub max_nodes: usize,
    pub max_cases: usize,
    pub max_depth: usize,
}

/// [Q2] For each first unmatched visible transition, key by admitting
/// side, selected values before the step, whole final operation group,
/// refusal flag and selected values after it. Ignore older history and
/// private state in this key. Keep the first shortest concrete input per
/// key in breadth-first order (old first, ordered groups). Keep the full
/// projected history from reset for each retained difference. Merge
/// identical concrete inputs, preserving discovery order. Differing
/// initial frames give one empty input and both reset histories.
#[derive(Debug, PartialEq, Eq)]
pub(crate) struct Probe {
    pub actions: Vec<Vec<String>>,
    pub differences: Vec<(OnlyIn, Vec<Frame>)>,
}

/// [Q3] Complete contains all chosen probes, empty when no shared input
/// distinguishes. Limit means a matched node would exceed max_nodes.
/// PlanLimit means too many merged cases or a chosen input too long.
/// Neither cutoff may return partial coverage.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Coverage {
    Complete(Vec<Probe>),
    Limit,
    PlanLimit,
}
