//! Persistent BoDD conformance runner for `xiryu-decl-semantics` Path B symbolic-write framing.

use xiryu_decl_semantics::sym_write_impl::DefaultPathBSymWriteLowerer;
use xiryu_decl_semantics::sym_write_spec::conformance;

#[test]
fn conjunctive_frame_enum_map() {
    conformance::contract_conjunctive_frame_enum_map(&DefaultPathBSymWriteLowerer);
}

#[test]
fn conjunctive_frame_single_cell_noop() {
    conformance::contract_conjunctive_frame_single_cell_noop(&DefaultPathBSymWriteLowerer);
}

#[test]
fn conjunctive_frame_multi_axis_int_enum() {
    conformance::contract_conjunctive_frame_multi_axis_int_enum(&DefaultPathBSymWriteLowerer);
}

#[test]
fn conjunctive_frame_budget_limit() {
    conformance::contract_conjunctive_frame_budget_limit(&DefaultPathBSymWriteLowerer);
}
