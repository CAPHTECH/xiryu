//! Disposable BoDD Phase B implementation stub for the native Tier 2 `sql_migration`
//! [`VerifiedDomain`] adapter (Issue #425).
//!
//! Phase A Hole stubs ONLY — zero implementation logic.

use crate::sql_migration_domain_spec::SqlMigrationDomainAdapter;
use crate::tv::BSemantics;
use crate::verified_domain_spec::{
    DomainMutant, LoweredDomainBundle, VerifiedDomain, VerifiedDomainError,
};

/// Native Tier 2 `VerifiedDomain` adapter for `.sqlm` SQL migration verification.
///
/// Architectural invariant: Path A (`lower_to_decl`) calls ONLY `crate::sql_migration::translator`
/// and Path B (`build_reference_semantics`) calls ONLY `crate::sql_migration::reference`.
#[derive(Debug, Clone, Copy, Default)]
pub struct SqlMigrationDomain;

impl SqlMigrationDomain {
    pub fn new() -> Self {
        Self
    }
}

impl VerifiedDomain for SqlMigrationDomain {
    fn name(&self) -> &'static str {
        todo!("ASSUMPTION_NEEDED: [Q1] return SQL_MIGRATION_DOMAIN_NAME")
    }

    fn description(&self) -> &'static str {
        todo!("ASSUMPTION_NEEDED: [Q1] return SQL_MIGRATION_DESCRIPTION")
    }

    fn extensions(&self) -> &'static [&'static str] {
        todo!("ASSUMPTION_NEEDED: [Q1] return SQL_MIGRATION_EXTENSIONS")
    }

    fn lower_to_decl(
        &self,
        _source: &str,
        _source_name: &str,
    ) -> Result<LoweredDomainBundle, VerifiedDomainError> {
        todo!(
            "ASSUMPTION_NEEDED: [Q2-BLOCKER] [Q3] [Q4] [Q5] [Q6] lower .sqlm via ONLY sql_migration::translator into LoweredDomainBundle; requires BoolExpr::EnumEq xry_values lookup fix in xiryu-decl-xry/src/lib.rs for prev_rel"
        )
    }

    fn build_reference_semantics(
        &self,
        _source: &str,
        _source_name: &str,
    ) -> Result<BSemantics, VerifiedDomainError> {
        todo!("ASSUMPTION_NEEDED: [Q3] invoke ONLY sql_migration::reference::semantics")
    }

    fn domain_mutants(
        &self,
        _source: &str,
        _source_name: &str,
    ) -> Result<Vec<DomainMutant>, VerifiedDomainError> {
        todo!(
            "ASSUMPTION_NEEDED: [Q7] generate deterministic .sqlm source mutants (not_valid, concurrently, lock_none, allow_rollback, assume)"
        )
    }
}

impl SqlMigrationDomainAdapter for SqlMigrationDomain {}
