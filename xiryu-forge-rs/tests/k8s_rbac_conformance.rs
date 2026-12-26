//! Persistent BoDD conformance runner for `DefaultK8sRbacExtractor` (Issue #404).

use xiryu_forge_rs::config_extract::k8s_rbac_impl::DefaultK8sRbacExtractor;
use xiryu_forge_rs::config_extract::k8s_rbac_spec::conformance;

#[test]
fn safe_least_privilege_rbac_passes_and_renders_dsl() {
    conformance::contract_safe_least_privilege_rbac_passes_and_renders_dsl(
        &DefaultK8sRbacExtractor,
    );
}

#[test]
fn detects_direct_cluster_admin_and_wildcard_privilege() {
    conformance::contract_detects_direct_cluster_admin_and_wildcard_privilege(
        &DefaultK8sRbacExtractor,
    );
}

#[test]
fn detects_two_hop_impersonate_escalation_chain() {
    conformance::contract_detects_two_hop_impersonate_escalation_chain(&DefaultK8sRbacExtractor);
}

#[test]
fn detects_three_hop_pod_create_and_bind_escalation_chain() {
    conformance::contract_detects_three_hop_pod_create_and_bind_escalation_chain(
        &DefaultK8sRbacExtractor,
    );
}

#[test]
fn detects_secret_read_and_sa_token_escalation() {
    conformance::contract_detects_secret_read_and_sa_token_escalation(&DefaultK8sRbacExtractor);
}

#[test]
fn namespace_isolation_prevents_cross_namespace_pod_escalation() {
    conformance::contract_namespace_isolation_prevents_cross_namespace_pod_escalation(
        &DefaultK8sRbacExtractor,
    );
}

#[test]
fn rejects_aggregation_rule_fail_closed() {
    conformance::contract_rejects_aggregation_rule_fail_closed(&DefaultK8sRbacExtractor);
}

#[test]
fn rejects_unmodeled_kind_by_default_and_skips_with_disclosure_when_opted_in() {
    conformance::contract_rejects_unmodeled_kind_by_default_and_skips_with_disclosure_when_opted_in(
        &DefaultK8sRbacExtractor,
    );
}

#[test]
fn rejects_malformed_schema_and_ident_collision() {
    conformance::contract_rejects_malformed_schema_and_ident_collision(&DefaultK8sRbacExtractor);
}

#[test]
fn matches_independent_bfs_reference_oracle() {
    conformance::contract_matches_independent_bfs_reference_oracle(&DefaultK8sRbacExtractor);
}
