//! Persistent BoDD conformance runner for `verified_domain_spec` (Issue #423).

use std::path::{Path, PathBuf};

use xiryu_forge_rs::solver::SolverConfig;
use xiryu_forge_rs::verified_domain_impl::{
    DefaultVerifiedDomainEngine, DefaultVerifiedDomainRegistry,
};
use xiryu_forge_rs::verified_domain_spec::conformance;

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
fn registry_validates_names_extensions_and_duplicates() {
    let mut reg = DefaultVerifiedDomainRegistry::default();
    conformance::contract_registry_validates_names_extensions_and_duplicates(&mut reg);
}

#[test]
fn direct_tv_passes_on_matching_fixture() {
    let cfg = solver_cfg();
    conformance::contract_direct_tv_passes_on_matching_fixture(&DefaultVerifiedDomainEngine, &cfg);
}

#[test]
fn fault_injected_path_a_mismatch_fails_closed_domain_mismatch() {
    let cfg = solver_cfg();
    conformance::contract_fault_injected_path_a_mismatch_fails_closed_domain_mismatch(
        &DefaultVerifiedDomainEngine,
        &cfg,
    );
}

#[test]
fn path_b_error_after_path_a_success_fails_closed() {
    let cfg = solver_cfg();
    conformance::contract_path_b_error_after_path_a_success_fails_closed(
        &DefaultVerifiedDomainEngine,
        &cfg,
    );
}

#[test]
fn loader_rejects_prove_unknown_and_unsupported_commands() {
    let cfg = solver_cfg();
    let mut reg = DefaultVerifiedDomainRegistry::default();
    conformance::contract_loader_rejects_prove_unknown_and_unsupported_commands(
        &mut reg,
        &DefaultVerifiedDomainEngine,
        &cfg,
    );
}

#[test]
fn loader_supports_all_eight_tier2_commands() {
    let cfg = solver_cfg();
    let mut reg = DefaultVerifiedDomainRegistry::default();
    conformance::contract_loader_supports_all_eight_tier2_commands(
        &mut reg,
        &DefaultVerifiedDomainEngine,
        &cfg,
    );
}

#[test]
fn tier2_assurance_and_unmodeled_disclose_correlated_risk() {
    conformance::contract_tier2_assurance_and_unmodeled_disclose_correlated_risk(
        &DefaultVerifiedDomainEngine,
    );
}

#[test]
fn tier2_evidence_is_distinct_from_tier1_and_idempotent() {
    conformance::contract_tier2_evidence_is_distinct_from_tier1_and_idempotent(
        &DefaultVerifiedDomainEngine,
    );
}

#[test]
fn tier2_evidence_updates_independent_frontend_stages() {
    conformance::contract_tier2_evidence_updates_independent_frontend_stages(
        &DefaultVerifiedDomainEngine,
    );
}

#[test]
fn tier2_rejects_tier1_frontend_origin_conflict() {
    let cfg = solver_cfg();
    conformance::contract_tier2_rejects_tier1_frontend_origin_conflict(
        &DefaultVerifiedDomainEngine,
        &cfg,
    );
}

#[test]
fn domain_mutants_hook_revalidates_mutated_source() {
    let cfg = solver_cfg();
    conformance::contract_domain_mutants_hook_revalidates_mutated_source(
        &DefaultVerifiedDomainEngine,
        &cfg,
    );
}
