//! Disposable BoDD Phase B implementation stub for Tier 2 `VerifiedDomain` registry,
//! direct 2-path 1-step DRAT TV loader, and Tier 2 evidence/assurance helpers (Issue #423).
//!
//! Phase A: EMPTY HOLE STUBS ONLY. Replace in a fresh Phase B context against the frozen
//! contract in `verified_domain_spec.rs` and `tests/verified_domain_conformance.rs`.

use crate::json::Json;
use crate::solver::SolverConfig;
use crate::tv::TvScope;
use crate::verified_domain_spec::{
    LoweredDomainBundle, Tier2Assurance, ValidatedDomainModel, VerifiedDomain,
    VerifiedDomainCommand, VerifiedDomainEngine, VerifiedDomainError, VerifiedDomainInfo,
    VerifiedDomainRegistry,
};

/// Default registry of native Tier 2 verified domains.
#[derive(Default)]
pub struct DefaultVerifiedDomainRegistry;

/// Default stateless engine implementing direct 2-path DRAT TV and Tier 2 evidence disclosure.
#[derive(Debug, Clone, Copy, Default)]
pub struct DefaultVerifiedDomainEngine;

impl VerifiedDomainRegistry for DefaultVerifiedDomainRegistry {
    fn register(&mut self, _domain: Box<dyn VerifiedDomain>) -> Result<(), VerifiedDomainError> {
        todo!("ASSUMPTION_NEEDED: Phase B implement VerifiedDomainRegistry::register ([Q1], [Q2])")
    }

    fn lookup_by_name(&self, _name: &str) -> Option<&dyn VerifiedDomain> {
        todo!("ASSUMPTION_NEEDED: Phase B implement VerifiedDomainRegistry::lookup_by_name")
    }

    fn lookup_by_extension(&self, _path: &str) -> Option<&dyn VerifiedDomain> {
        todo!("ASSUMPTION_NEEDED: Phase B implement VerifiedDomainRegistry::lookup_by_extension ([Q2])")
    }

    fn list(&self) -> Vec<VerifiedDomainInfo> {
        todo!("ASSUMPTION_NEEDED: Phase B implement VerifiedDomainRegistry::list")
    }
}

impl VerifiedDomainEngine for DefaultVerifiedDomainEngine {
    fn validate_bundle_tier(
        &self,
        _domain_name: &str,
        _bundle: &LoweredDomainBundle,
    ) -> Result<(), VerifiedDomainError> {
        todo!("ASSUMPTION_NEEDED: Phase B implement VerifiedDomainEngine::validate_bundle_tier ([Q8])")
    }

    fn compile_and_validate_domain(
        &self,
        _domain: &dyn VerifiedDomain,
        _source: &str,
        _source_name: &str,
        _scope: TvScope,
        _cfg: &SolverConfig,
    ) -> Result<ValidatedDomainModel, VerifiedDomainError> {
        todo!("ASSUMPTION_NEEDED: Phase B implement VerifiedDomainEngine::compile_and_validate_domain ([Q3]-[Q5], [Q8])")
    }

    fn load_for_command<R: VerifiedDomainRegistry>(
        &self,
        _registry: &R,
        _cmd: VerifiedDomainCommand,
        _domain_name: &str,
        _source: &str,
        _source_name: &str,
        _cfg: &SolverConfig,
    ) -> Result<ValidatedDomainModel, VerifiedDomainError> {
        todo!("ASSUMPTION_NEEDED: Phase B implement VerifiedDomainEngine::load_for_command ([Q9])")
    }

    fn assurance_line(&self, _level: Tier2Assurance) -> &'static str {
        todo!("ASSUMPTION_NEEDED: Phase B implement VerifiedDomainEngine::assurance_line ([Q6])")
    }

    fn apply_tier2_to_assurance(
        &self,
        _base_assurance: &str,
        _domain_name: &str,
        _level: Tier2Assurance,
    ) -> String {
        todo!("ASSUMPTION_NEEDED: Phase B implement VerifiedDomainEngine::apply_tier2_to_assurance ([Q6])")
    }

    fn apply_tier2_to_unmodeled(&self, _base_unmodeled: &str, _domain_name: &str) -> String {
        todo!("ASSUMPTION_NEEDED: Phase B implement VerifiedDomainEngine::apply_tier2_to_unmodeled ([Q7])")
    }

    fn attach_tier2_evidence(
        &self,
        _ev: &mut Json,
        _domain_name: &str,
        _level: Tier2Assurance,
        _tv_obligations: usize,
    ) {
        todo!("ASSUMPTION_NEEDED: Phase B implement VerifiedDomainEngine::attach_tier2_evidence ([Q8])")
    }
}
