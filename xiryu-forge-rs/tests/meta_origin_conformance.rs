//! Persistent BoDD conformance runner for `meta_origin_spec::MetaOriginPolicy` (Issue #421).

use xiryu_forge_rs::meta_origin_impl::DefaultMetaOriginPolicy;
use xiryu_forge_rs::meta_origin_spec::conformance;

#[test]
fn handwritten_ext_returns_none_and_ignores_unknown_keys() {
    conformance::contract_handwritten_ext_returns_none_and_ignores_unknown_keys(
        &DefaultMetaOriginPolicy,
    );
}

#[test]
fn parses_valid_role_group_origin_and_dedups_src() {
    conformance::contract_parses_valid_role_group_origin_and_dedups_src(&DefaultMetaOriginPolicy);
}

#[test]
fn rejects_invalid_role_values() {
    conformance::contract_rejects_invalid_role_values(&DefaultMetaOriginPolicy);
}

#[test]
fn rejects_invalid_group_identifiers() {
    conformance::contract_rejects_invalid_group_identifiers(&DefaultMetaOriginPolicy);
}

#[test]
fn rejects_invalid_frontend_origin_identifiers() {
    conformance::contract_rejects_invalid_frontend_origin_identifiers(&DefaultMetaOriginPolicy);
}

#[test]
fn rejects_duplicate_reserved_keys_in_block() {
    conformance::contract_rejects_duplicate_reserved_keys_in_block(&DefaultMetaOriginPolicy);
}

#[test]
fn extract_spec_origin_sorts_dedups_origins_and_keeps_synthetic_origin() {
    conformance::contract_extract_spec_origin_sorts_dedups_origins_and_keeps_synthetic_origin(
        &DefaultMetaOriginPolicy,
    );
}

#[test]
fn extract_spec_origin_rejects_invalid_annotation_fail_closed() {
    conformance::contract_extract_spec_origin_rejects_invalid_annotation_fail_closed(
        &DefaultMetaOriginPolicy,
    );
}

#[test]
fn effective_role_defaults_to_user_when_unannotated() {
    conformance::contract_effective_role_defaults_to_user_when_unannotated(
        &DefaultMetaOriginPolicy,
    );
}

#[test]
fn filter_targets_excludes_synthetic_by_default_and_includes_on_opt_in() {
    conformance::contract_filter_targets_excludes_synthetic_by_default_and_includes_on_opt_in(
        &DefaultMetaOriginPolicy,
    );
}

#[test]
fn filter_targets_preserves_order_and_is_noop_for_handwritten() {
    conformance::contract_filter_targets_preserves_order_and_is_noop_for_handwritten(
        &DefaultMetaOriginPolicy,
    );
}

#[test]
fn group_targets_merges_by_group_preserves_order_and_keeps_ungrouped_singletons() {
    conformance::contract_group_targets_merges_by_group_preserves_order_and_keeps_ungrouped_singletons(
        &DefaultMetaOriginPolicy,
    );
}

#[test]
fn group_targets_rollup_outcome_uses_worst_severity_order() {
    conformance::contract_group_targets_rollup_outcome_uses_worst_severity_order(
        &DefaultMetaOriginPolicy,
    );
}

#[test]
fn format_src_locations_dedups_skips_empty_and_returns_none_when_empty() {
    conformance::contract_format_src_locations_dedups_skips_empty_and_returns_none_when_empty(
        &DefaultMetaOriginPolicy,
    );
}

#[test]
fn origin_evidence_is_noop_when_origins_empty() {
    conformance::contract_origin_evidence_is_noop_when_origins_empty(&DefaultMetaOriginPolicy);
}

#[test]
fn origin_assurance_and_unmodeled_state_trusted_boundary_and_normalize_origins() {
    conformance::contract_origin_assurance_and_unmodeled_state_trusted_boundary_and_normalize_origins(
        &DefaultMetaOriginPolicy,
    );
}

#[test]
fn attach_origin_evidence_sets_external_frontend_and_is_idempotent() {
    conformance::contract_attach_origin_evidence_sets_external_frontend_and_is_idempotent(
        &DefaultMetaOriginPolicy,
    );
}

#[test]
fn attach_origin_evidence_creates_assumptions_and_handles_non_object() {
    conformance::contract_attach_origin_evidence_creates_assumptions_and_handles_non_object(
        &DefaultMetaOriginPolicy,
    );
}
