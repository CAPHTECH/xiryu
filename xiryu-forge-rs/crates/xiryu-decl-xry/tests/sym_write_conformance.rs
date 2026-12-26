//! Persistent BoDD conformance runner for `xiryu-decl-xry` Path A symbolic-write framing.

use xiryu_decl_xry::sym_write_impl::DefaultPathASymWriteLowerer;
use xiryu_decl_xry::sym_write_spec::conformance;

#[test]
fn disjunctive_frame_enum_map() {
    conformance::contract_disjunctive_frame_enum_map(&DefaultPathASymWriteLowerer);
}

#[test]
fn disjunctive_frame_single_cell_noop() {
    conformance::contract_disjunctive_frame_single_cell_noop(&DefaultPathASymWriteLowerer);
}

#[test]
fn disjunctive_frame_multi_axis_int_enum() {
    conformance::contract_disjunctive_frame_multi_axis_int_enum(&DefaultPathASymWriteLowerer);
}

#[test]
fn disjunctive_frame_diagonal_repeated_axis() {
    conformance::contract_disjunctive_frame_diagonal_repeated_axis(&DefaultPathASymWriteLowerer);
}
