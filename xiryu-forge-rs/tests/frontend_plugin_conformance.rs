//! Persistent BoDD conformance runner for `frontend_plugin_spec` (Issue #426).

use std::path::{Path, PathBuf};

use xiryu_forge_rs::frontend_plugin_impl::DefaultFrontendPluginEngine;
use xiryu_forge_rs::frontend_plugin_spec::conformance;
use xiryu_forge_rs::solver::SolverConfig;

fn solver_cfg() -> SolverConfig {
    let repo = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("workspace parent");
    let exe = std::env::consts::EXE_SUFFIX;
    let kernel_name = format!("xiryu-kernel{exe}");
    let kernel = std::env::var_os("XIRYU_KERNEL")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            let rel = repo
                .join("xiryu-kernel")
                .join("target")
                .join("release")
                .join(&kernel_name);
            if rel.is_file() {
                rel
            } else {
                repo.join("xiryu-kernel")
                    .join("target")
                    .join("debug")
                    .join(&kernel_name)
            }
        });
    let cadical_name = format!("cadical{exe}");
    let cadical = std::env::var_os("XIRYU_CADICAL")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .or_else(|| {
            let path_var = std::env::var_os("PATH")?;
            std::env::split_paths(&path_var)
                .map(|d| d.join(&cadical_name))
                .find(|p| p.is_file())
        })
        .expect("cadical not found in PATH or XIRYU_CADICAL");
    assert!(
        kernel.is_file(),
        "xiryu-kernel not found at {}",
        kernel.display()
    );
    assert!(
        cadical.is_file(),
        "cadical not found at {}",
        cadical.display()
    );
    SolverConfig {
        cadical,
        kernel,
        threads: 4,
        skip_protocol_check: false,
        cancel: None,
        parent_cancel: None,
    }
}

#[test]
fn tier1_valid_emits_warning_and_disclosure() {
    conformance::contract_tier1_valid_emits_warning_and_disclosure(&DefaultFrontendPluginEngine);
}

#[test]
fn rejects_wrong_or_missing_protocol_version() {
    conformance::contract_rejects_wrong_or_missing_protocol_version(&DefaultFrontendPluginEngine);
}

#[test]
fn timeout_fails_closed() {
    conformance::contract_timeout_fails_closed(&DefaultFrontendPluginEngine);
}

#[test]
fn byte_caps_and_truncation_fail_closed() {
    conformance::contract_byte_caps_and_truncation_fail_closed(&DefaultFrontendPluginEngine);
}

#[test]
fn invalid_json_nesting_and_node_caps_fail_closed() {
    conformance::contract_invalid_json_nesting_and_node_caps_fail_closed(
        &DefaultFrontendPluginEngine,
    );
}

#[test]
fn control_chars_sanitized_and_bad_origin_rejected() {
    conformance::contract_control_chars_sanitized_and_bad_origin_rejected(
        &DefaultFrontendPluginEngine,
    );
}

#[test]
fn malformed_bsemantics_fails_closed() {
    conformance::contract_malformed_bsemantics_fails_closed(&DefaultFrontendPluginEngine);
}

#[test]
fn duplicate_bsemantics_identifiers_fail_closed() {
    conformance::contract_duplicate_bsemantics_identifiers_fail_closed(
        &DefaultFrontendPluginEngine,
    );
}

#[test]
fn tier2_rejects_duplicate_reference_identifiers_before_tv() {
    let cfg = solver_cfg();
    conformance::contract_tier2_rejects_duplicate_reference_identifiers_before_tv(
        &DefaultFrontendPluginEngine,
        &cfg,
    );
}

#[test]
fn tier2_allows_shared_interpreter_distinct_commands() {
    let cfg = solver_cfg();
    conformance::contract_tier2_allows_shared_interpreter_distinct_commands(
        &DefaultFrontendPluginEngine,
        &cfg,
    );
}

#[test]
fn tier2_valid_runs_isolated_executables_and_passes_drat_tv() {
    let cfg = solver_cfg();
    conformance::contract_tier2_valid_runs_isolated_executables_and_passes_drat_tv(
        &DefaultFrontendPluginEngine,
        &cfg,
    );
}

#[test]
fn tier2_fault_injected_path_a_returns_domain_mismatch() {
    let cfg = solver_cfg();
    conformance::contract_tier2_fault_injected_path_a_returns_domain_mismatch(
        &DefaultFrontendPluginEngine,
        &cfg,
    );
}

#[test]
fn tier2_rejects_same_executable_and_path_b_failure() {
    let cfg = solver_cfg();
    conformance::contract_tier2_rejects_same_executable_and_path_b_failure(
        &DefaultFrontendPluginEngine,
        &cfg,
    );
}

#[test]
fn tier_conflict_rejected_in_payload_and_evidence() {
    conformance::contract_tier_conflict_rejected_in_payload_and_evidence(
        &DefaultFrontendPluginEngine,
    );
}

#[test]
fn tier2_evidence_reports_distinct_commands_not_separate_executables() {
    conformance::contract_tier2_evidence_reports_distinct_commands_not_separate_executables(
        &DefaultFrontendPluginEngine,
    );
}

#[test]
fn attach_tier1_evidence_merges_existing_origins() {
    conformance::contract_attach_tier1_evidence_merges_existing_origins(
        &DefaultFrontendPluginEngine,
    );
}

#[test]
fn attach_tier1_evidence_idempotent_from_empty() {
    conformance::contract_attach_tier1_evidence_idempotent_from_empty(
        &DefaultFrontendPluginEngine,
    );
}

#[test]
fn zero_limits_and_exit_codes() {
    conformance::contract_zero_limits_and_exit_codes(&DefaultFrontendPluginEngine);
}

#[test]
fn decl_error_kind_limit_and_schema_preserved() {
    let cfg = solver_cfg();
    conformance::contract_decl_error_kind_limit_and_schema_preserved(
        &DefaultFrontendPluginEngine,
        &cfg,
    );
}
