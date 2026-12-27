//! Persistent BoDD conformance runner for `sql_migration_domain_spec` (Issue #425).

use std::path::{Path, PathBuf};

use xiryu_forge_rs::solver::SolverConfig;
use xiryu_forge_rs::sql_migration_domain_impl::SqlMigrationDomain;
use xiryu_forge_rs::sql_migration_domain_spec::conformance;
use xiryu_forge_rs::verified_domain_impl::{
    DefaultVerifiedDomainEngine, DefaultVerifiedDomainRegistry,
};

fn repo_root() -> &'static Path {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("workspace parent")
}

fn solver_cfg() -> SolverConfig {
    let repo = repo_root();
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
fn metadata_and_registration() {
    let mut reg = DefaultVerifiedDomainRegistry::default();
    conformance::contract_metadata_and_registration(SqlMigrationDomain::new(), &mut reg);
}

#[test]
fn direct_tv_passes_on_non_rollback_specs() {
    let cfg = solver_cfg();
    conformance::contract_direct_tv_passes_on_non_rollback_specs(
        &SqlMigrationDomain::new(),
        &DefaultVerifiedDomainEngine,
        &cfg,
        repo_root(),
    );
}

#[test]
fn direct_tv_passes_on_rollback_specs() {
    let cfg = solver_cfg();
    conformance::contract_direct_tv_passes_on_rollback_specs(
        &SqlMigrationDomain::new(),
        &DefaultVerifiedDomainEngine,
        &cfg,
        repo_root(),
    );
}

#[test]
fn fault_injected_path_a_mismatch_fails_closed() {
    let cfg = solver_cfg();
    conformance::contract_fault_injected_path_a_mismatch_fails_closed(
        &SqlMigrationDomain::new(),
        &DefaultVerifiedDomainEngine,
        &cfg,
        repo_root(),
    );
}

#[test]
fn cross_dialect_errors_and_path_b_rejection_fail_closed() {
    let cfg = solver_cfg();
    conformance::contract_cross_dialect_errors_and_path_b_rejection_fail_closed(
        &SqlMigrationDomain::new(),
        &DefaultVerifiedDomainEngine,
        &cfg,
    );
}

#[test]
fn display_names_are_order_independent_and_role_classified() {
    conformance::contract_display_names_are_order_independent_and_role_classified(
        &SqlMigrationDomain::new(),
    );
}

#[test]
fn domain_mutants_cover_flags_rollback_and_assume() {
    let cfg = solver_cfg();
    conformance::contract_domain_mutants_cover_flags_rollback_and_assume(
        &SqlMigrationDomain::new(),
        &DefaultVerifiedDomainEngine,
        &cfg,
        repo_root(),
    );
}

#[test]
fn prove_rejected_exit_2() {
    let cfg = solver_cfg();
    let mut reg = DefaultVerifiedDomainRegistry::default();
    conformance::contract_prove_rejected_exit_2(
        SqlMigrationDomain::new(),
        &mut reg,
        &DefaultVerifiedDomainEngine,
        &cfg,
    );
}
