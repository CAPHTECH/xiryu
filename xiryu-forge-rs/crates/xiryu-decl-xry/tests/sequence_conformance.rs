//! Persistent BoDD conformance runner for `xiryu-decl-xry` Path A named sequence lowering (#422).

use xiryu_decl_xry::sequence_impl::DefaultPathASequenceLowerer;
use xiryu_decl_xry::sequence_spec::conformance;

#[test]
fn pc_decl_and_init() {
    conformance::contract_pc_decl_and_init(&DefaultPathASequenceLowerer);
}

#[test]
fn sequence_actions_pc_transitions() {
    conformance::contract_sequence_actions_pc_transitions(&DefaultPathASequenceLowerer);
}

#[test]
fn emit_xry_with_sequences_no_trans_false_and_pc_ref() {
    conformance::contract_emit_xry_with_sequences_no_trans_false_and_pc_ref(
        &DefaultPathASequenceLowerer,
    );
}

#[test]
fn emit_xry_metadata_invariance_and_interleaving() {
    conformance::contract_emit_xry_metadata_invariance_and_interleaving(
        &DefaultPathASequenceLowerer,
    );
}

#[test]
fn emit_xry_fail_closed() {
    conformance::contract_emit_xry_fail_closed(&DefaultPathASequenceLowerer);
}
