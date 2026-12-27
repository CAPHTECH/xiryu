//! Persistent BoDD conformance runner for `xiryu-decl-ir` named sequence planner (Issue #422).

use xiryu_decl_ir::sequence_conformance as conformance;
use xiryu_decl_ir::sequence_impl::DefaultSequencePlanner;

#[test]
fn plan_single_sequence_enum_pc() {
    conformance::contract_plan_single_sequence_enum_pc(&DefaultSequencePlanner);
}

#[test]
fn plan_insert_step_preserves_names() {
    conformance::contract_plan_insert_step_preserves_names(&DefaultSequencePlanner);
}

#[test]
fn plan_length_prefixed_names_no_collision() {
    conformance::contract_plan_length_prefixed_names_no_collision(&DefaultSequencePlanner);
}

#[test]
fn plan_feature_gate_fail_closed() {
    conformance::contract_plan_feature_gate_fail_closed(&DefaultSequencePlanner);
}

#[test]
fn plan_rejects_structural_spec_errors() {
    conformance::contract_plan_rejects_structural_spec_errors(&DefaultSequencePlanner);
}

#[test]
fn plan_rejects_forbidden_constructs() {
    conformance::contract_plan_rejects_forbidden_constructs(&DefaultSequencePlanner);
}

#[test]
fn plan_enforces_limits() {
    conformance::contract_plan_enforces_limits(&DefaultSequencePlanner);
}

#[test]
fn plan_rejects_collisions_and_invalid_pc_refs() {
    conformance::contract_plan_rejects_collisions_and_invalid_pc_refs(&DefaultSequencePlanner);
}

#[test]
fn plan_rejects_step_modified_conflicts() {
    conformance::contract_plan_rejects_step_modified_conflicts(&DefaultSequencePlanner);
}

#[test]
fn collect_and_validate_pc_refs() {
    conformance::contract_collect_and_validate_pc_refs(&DefaultSequencePlanner);
}
