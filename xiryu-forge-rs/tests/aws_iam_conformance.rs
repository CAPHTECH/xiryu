//! Persistent BoDD conformance runner for `DefaultAwsIamExtractor` (Issue #404).

use xiryu_forge_rs::config_extract::aws_iam_impl::DefaultAwsIamExtractor;
use xiryu_forge_rs::config_extract::aws_iam_spec::conformance;

#[test]
fn exhaustive_iam_precedence_truth_table() {
    conformance::contract_exhaustive_iam_precedence_truth_table(&DefaultAwsIamExtractor);
}

#[test]
fn safe_least_privilege_iam_and_renders_dsl() {
    conformance::contract_safe_least_privilege_iam_and_renders_dsl(&DefaultAwsIamExtractor);
}

#[test]
fn detects_multi_hop_assume_role_escalation_chain() {
    conformance::contract_detects_multi_hop_assume_role_escalation_chain(&DefaultAwsIamExtractor);
}

#[test]
fn explicit_deny_scp_and_permission_boundary_block_escalation() {
    conformance::contract_explicit_deny_scp_and_permission_boundary_block_escalation(
        &DefaultAwsIamExtractor,
    );
}

#[test]
fn detects_passrole_plus_compute_and_unbounded_passrole() {
    conformance::contract_detects_passrole_plus_compute_and_unbounded_passrole(
        &DefaultAwsIamExtractor,
    );
}

#[test]
fn detects_policy_mutation_escalation_and_public_trust() {
    conformance::contract_detects_policy_mutation_escalation_and_public_trust(
        &DefaultAwsIamExtractor,
    );
}

#[test]
fn extracts_terraform_plan_json_iam_escalation_and_empty_plan() {
    conformance::contract_extracts_terraform_plan_json_iam_escalation_and_empty_plan(
        &DefaultAwsIamExtractor,
    );
}

#[test]
fn rejects_condition_and_policy_variable_fail_closed() {
    conformance::contract_rejects_condition_and_policy_variable_fail_closed(
        &DefaultAwsIamExtractor,
    );
}

#[test]
fn rejects_not_action_unknown_effect_unresolved_ref_and_collision() {
    conformance::contract_rejects_not_action_unknown_effect_unresolved_ref_and_collision(
        &DefaultAwsIamExtractor,
    );
}

#[test]
fn trust_policy_must_allow_caller_for_assume_role() {
    conformance::contract_trust_policy_must_allow_caller_for_assume_role(&DefaultAwsIamExtractor);
}
