//! Volatile BoDD Phase B implementation stub for [`crate::audit_spec::AuditEngine`] (Issue #452).
//!
//! Phase A Hole stubs only — zero implementation logic. Replace in Phase B in a fresh context
//! strictly against the frozen contracts in `audit_spec.rs` and `tests/audit_conformance.rs`.

use crate::audit_spec::{
    AuditEngine, AuditError, AuditReport, AuditRequest, AuditStageResult, AuditStageRunner,
    TopHelpGroup,
};

/// Default stateless engine implementing [`AuditEngine`].
#[derive(Debug, Clone, Copy, Default)]
pub struct DefaultAuditEngine;

impl AuditEngine for DefaultAuditEngine {
    fn validate_request(&self, _req: &AuditRequest) -> Result<(), AuditError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }

    fn run_audit(
        &self,
        _req: &AuditRequest,
        _runner: &mut dyn AuditStageRunner,
    ) -> Result<AuditReport, AuditError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }

    fn aggregate_stages(&self, _req: &AuditRequest, _stages: &[AuditStageResult]) -> AuditReport {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }

    fn validate_top_help_groups(&self, _groups: &[TopHelpGroup]) -> Result<(), AuditError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }

    fn format_grouped_top_help(&self, _groups: &[TopHelpGroup]) -> Result<String, AuditError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }
}
