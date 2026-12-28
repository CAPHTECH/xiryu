//! Persistent BoDD conformance runner for `audit_spec::AuditEngine` (Issue #452).
//!
//! Each test delegates to an explicit contract function in `audit_spec::conformance` whose
//! assertions trace back to resolved Phase A decisions `[Q1]`..`[Q8]`.

use xiryu_forge_rs::audit_impl::DefaultAuditEngine;
use xiryu_forge_rs::audit_spec::conformance;

#[test]
fn valid_requests_pass_validation() {
    conformance::contract_valid_requests_pass_validation(&DefaultAuditEngine);
}

#[test]
fn invalid_requests_rejected_with_exit_2() {
    conformance::contract_invalid_requests_rejected_with_exit_2(&DefaultAuditEngine);
}

#[test]
fn all_clean_single_parse_and_next_action_none() {
    conformance::contract_all_clean_single_parse_and_next_action_none(&DefaultAuditEngine);
}

#[test]
fn failing_check_short_circuits_with_explicit_disclosure() {
    conformance::contract_failing_check_short_circuits_with_explicit_disclosure(
        &DefaultAuditEngine,
    );
}

#[test]
fn parse_failure_discloses_skipped_and_normalizes_zero_exit() {
    conformance::contract_parse_failure_discloses_skipped_and_normalizes_zero_exit(
        &DefaultAuditEngine,
    );
}

#[test]
fn max_exit_code_never_swallows_higher_severity() {
    conformance::contract_max_exit_code_never_swallows_higher_severity(&DefaultAuditEngine);
}

#[test]
fn next_action_distinguishes_violation_and_divergent() {
    conformance::contract_next_action_distinguishes_violation_and_divergent(&DefaultAuditEngine);
}

#[test]
fn missing_exit_code_fails_closed_to_2() {
    conformance::contract_missing_exit_code_fails_closed_to_2(&DefaultAuditEngine);
}

#[test]
fn all_disabled_runs_check_only_with_not_requested() {
    conformance::contract_all_disabled_runs_check_only_with_not_requested(&DefaultAuditEngine);
}

#[test]
fn ambiguity_only_divergent_returns_ask_human_and_others_not_requested() {
    conformance::contract_ambiguity_only_divergent_returns_ask_human_and_others_not_requested(
        &DefaultAuditEngine,
    );
}

#[test]
fn enabled_stage_unexpected_not_executed_fails_closed_to_2() {
    conformance::contract_enabled_stage_unexpected_not_executed_fails_closed_to_2(
        &DefaultAuditEngine,
    );
}

#[test]
fn failing_check_marks_all_downstream_skipped_even_when_disabled() {
    conformance::contract_failing_check_marks_all_downstream_skipped_even_when_disabled(
        &DefaultAuditEngine,
    );
}

#[test]
fn json_schema_preserves_every_stage_disclosure() {
    conformance::contract_json_schema_preserves_every_stage_disclosure(&DefaultAuditEngine);
}

#[test]
fn grouped_top_help_preserves_usage_and_18_subcommands() {
    conformance::contract_grouped_top_help_preserves_usage_and_18_subcommands(
        &DefaultAuditEngine,
    );
}

#[test]
fn invalid_top_help_groups_rejected() {
    conformance::contract_invalid_top_help_groups_rejected(&DefaultAuditEngine);
}

#[test]
fn delegation_debt_inventory_matches_scope() {
    conformance::contract_delegation_debt_inventory_matches_scope();
}
