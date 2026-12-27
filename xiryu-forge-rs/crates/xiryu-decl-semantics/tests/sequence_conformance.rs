//! Persistent BoDD conformance runner for `xiryu-decl-semantics` Path B named sequence lowering (#422).

use xiryu_decl_semantics::sequence_impl::DefaultPathBSequenceLowerer;
use xiryu_decl_semantics::sequence_spec::conformance;

#[test]
fn pc_var_and_init() {
    conformance::contract_pc_var_and_init(&DefaultPathBSequenceLowerer);
}

#[test]
fn step_transition_truth_table_and_framing() {
    conformance::contract_step_transition_truth_table_and_framing(&DefaultPathBSequenceLowerer);
}

#[test]
fn build_semantics_frames_pc_in_normal_action_and_ltl() {
    conformance::contract_build_semantics_frames_pc_in_normal_action_and_ltl(
        &DefaultPathBSequenceLowerer,
    );
}

#[test]
fn build_semantics_metadata_invariance_and_fail_closed() {
    conformance::contract_build_semantics_metadata_invariance_and_fail_closed(
        &DefaultPathBSequenceLowerer,
    );
}
