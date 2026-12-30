//! #489, #490. Contract for reduce(&Product, Limits) -> Result<Option<Reduction>, String>.
//!
//! [Q1] Validate the entire Product (plan) before projecting. Only products with
//! required operations and no rules qualify. The conjunction of initial equalities
//! must admit a state in every domain, even those with no required operations.
//! [Q2] Use the Enabled obligations of this product, one per required owner.
//! Each projection closes transitively over guard readers' providers and atomic
//! partners. If any projection contains the whole product, use full search.
//! A projected step can run with outsiders idle. Conversely deleting outsider
//! steps preserves the projected path. This proves existential action reachability.
//! [Q3] Some requires a complete safe graph_report under the supplied limits for
//! every projection. None means retry the ordinary graph search, including on
//! blockage or cutoff. Errors propagate. Never infer a negative verdict here.
//! [Q4] Only auto mode on a single model without --graph or external labels
//! may use projections. --incremental opts into auto with the separate witness
//! checks in incremental_spec. Full search keeps its existing output.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Strategy {
    Local,
    /// At least one Enabled contract needed multiple domains.
    Contracts,
}

#[derive(Debug, PartialEq, Eq)]
pub(crate) struct Reduction {
    pub strategy: Strategy,
    /// Sum of reachable states in the checked projections. Overlap counts again.
    pub checked_states: usize,
    pub required_actions: usize,
}
