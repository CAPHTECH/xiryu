//! Disposable BoDD Phase B implementation stub for `contract_grounding_spec` (Issue #453).
//!
//! Phase A Architect baseline: contains empty `todo!()` Hole stubs only.

use std::path::Path;

use crate::contract_grounding_spec::{
    ConformanceGateConfig, ConformanceRunner, ConformanceSurface, ContractGroundingEngine,
    ExtractedSourceConfig, GroundingCheckResult, GroundingError, GroundingInputs, GroundingState,
    MetaGateConfig, MetaRunner, MetaSurface, SourceExtractorPort,
};

/// Default stateless implementation of [`ContractGroundingEngine`].
#[derive(Debug, Clone, Copy, Default)]
pub struct DefaultContractGroundingEngine;

impl ContractGroundingEngine for DefaultContractGroundingEngine {
    fn validate_meta_config(
        &self,
        _cfg: &MetaGateConfig,
        _surface: MetaSurface,
    ) -> Result<(), GroundingError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }

    fn validate_conformance_config(
        &self,
        _cfg: &ConformanceGateConfig,
        _surface: ConformanceSurface,
    ) -> Result<(), GroundingError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }

    fn validate_extracted_source_config(
        &self,
        _cfg: &ExtractedSourceConfig,
    ) -> Result<(), GroundingError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }

    fn unsandboxed_conformance_warning(&self, _contract: &str, _argv: &[String]) -> String {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }

    fn normalize_line_endings(&self, _text: &str) -> String {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }

    fn run_meta_gate(
        &self,
        _contract: &str,
        _cfg: &MetaGateConfig,
        _surface: MetaSurface,
        _runner: &dyn MetaRunner,
    ) -> Result<GroundingCheckResult, GroundingError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }

    fn run_conformance_gate(
        &self,
        _contract: &str,
        _cfg: &ConformanceGateConfig,
        _surface: ConformanceSurface,
        _allow_exec: bool,
        _runner: &dyn ConformanceRunner,
    ) -> Result<GroundingCheckResult, GroundingError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }

    fn run_extracted_source_gate(
        &self,
        _contract_spec: &Path,
        _cfg: &ExtractedSourceConfig,
        _port: &dyn SourceExtractorPort,
    ) -> Result<GroundingCheckResult, GroundingError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }

    fn derive_grounding_state(&self, _inputs: GroundingInputs) -> GroundingState {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }
}
