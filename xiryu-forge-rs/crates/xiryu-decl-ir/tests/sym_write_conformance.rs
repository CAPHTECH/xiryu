//! Persistent BoDD conformance runner for `xiryu-decl-ir` symbolic write planner.

use xiryu_decl_ir::sym_write_conformance as conformance;
use xiryu_decl_ir::sym_write_impl::DefaultSymWritePlanner;

#[test]
fn plan_single_scalar_map() {
    conformance::contract_plan_single_scalar_map(&DefaultSymWritePlanner);
}

#[test]
fn plan_dedups_same_target_in_expr() {
    conformance::contract_plan_dedups_same_target_in_expr(&DefaultSymWritePlanner);
}

#[test]
fn plan_allows_disjoint_slices() {
    conformance::contract_plan_allows_disjoint_slices(&DefaultSymWritePlanner);
}

#[test]
fn plan_rejects_concrete_overlap() {
    conformance::contract_plan_rejects_concrete_overlap(&DefaultSymWritePlanner);
}

#[test]
fn plan_rejects_distinct_sym_overlap() {
    conformance::contract_plan_rejects_distinct_sym_overlap(&DefaultSymWritePlanner);
}

#[test]
fn plan_rejects_structured_and_havoc_overlap() {
    conformance::contract_plan_rejects_structured_and_havoc_overlap(&DefaultSymWritePlanner);
}

#[test]
fn plan_enforces_frame_term_budget() {
    conformance::contract_plan_enforces_frame_term_budget(&DefaultSymWritePlanner);
}

#[test]
fn compile_set_clear_insert_remove() {
    conformance::contract_compile_set_clear_insert_remove(&DefaultSymWritePlanner);
}

#[test]
fn compile_inc_dec_reset_with_bounds() {
    conformance::contract_compile_inc_dec_reset_with_bounds(&DefaultSymWritePlanner);
}

#[test]
fn compile_havoc_produces_empty_guard_and_effect() {
    conformance::contract_compile_havoc_produces_empty_guard_and_effect(&DefaultSymWritePlanner);
}
