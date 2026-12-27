//! Disposable BoDD Phase B implementation stub for the `xiryu-frontend/v1`
//! JSON-over-stdio external DSFL plugin protocol (Issue #426).
//!
//! Phase A: EMPTY HOLE STUBS ONLY. Replace in a fresh Phase B context against
//! the frozen contract in `frontend_plugin_spec.rs` and
//! `tests/frontend_plugin_conformance.rs`.

use crate::frontend_plugin_spec::{
    FrontendPluginEngine, FrontendPluginError, PluginLimits, PluginRole, PluginRunner,
    PluginRunnerOutput, Tier1PluginConfig, Tier1PluginResponse, Tier1PluginResult,
    Tier2LowerResponse, Tier2PluginConfig, Tier2PluginResult, Tier2SemanticsResponse,
};
use crate::json::Json;
use crate::solver::SolverConfig;
use crate::tv::TvScope;
use crate::verified_domain_spec::Tier2Assurance;

/// Default stateless engine implementing the `xiryu-frontend/v1` protocol contract.
#[derive(Debug, Clone, Copy, Default)]
pub struct DefaultFrontendPluginEngine;

impl FrontendPluginEngine for DefaultFrontendPluginEngine {
    fn unsandboxed_warning(&self, _role: PluginRole, _argv: &[String]) -> String {
        todo!("ASSUMPTION_NEEDED: Phase B implement FrontendPluginEngine::unsandboxed_warning ([Q4])")
    }

    fn build_request_json(&self, _role: PluginRole, _source: &str, _source_name: &str) -> Json {
        todo!("ASSUMPTION_NEEDED: Phase B implement FrontendPluginEngine::build_request_json ([Q5])")
    }

    fn parse_response_json(
        &self,
        _role: PluginRole,
        _stdout: &[u8],
        _limits: &PluginLimits,
    ) -> Result<Json, FrontendPluginError> {
        todo!("ASSUMPTION_NEEDED: Phase B implement FrontendPluginEngine::parse_response_json ([Q1], [Q2])")
    }

    fn decode_tier1_output(
        &self,
        _output: &PluginRunnerOutput,
        _limits: &PluginLimits,
    ) -> Result<Tier1PluginResponse, FrontendPluginError> {
        todo!("ASSUMPTION_NEEDED: Phase B implement FrontendPluginEngine::decode_tier1_output ([Q2], [Q3], [Q6])")
    }

    fn decode_tier2_lower_output(
        &self,
        _output: &PluginRunnerOutput,
        _limits: &PluginLimits,
    ) -> Result<Tier2LowerResponse, FrontendPluginError> {
        todo!("ASSUMPTION_NEEDED: Phase B implement FrontendPluginEngine::decode_tier2_lower_output ([Q2], [Q6])")
    }

    fn decode_tier2_semantics_output(
        &self,
        _output: &PluginRunnerOutput,
        _limits: &PluginLimits,
    ) -> Result<Tier2SemanticsResponse, FrontendPluginError> {
        todo!("ASSUMPTION_NEEDED: Phase B implement FrontendPluginEngine::decode_tier2_semantics_output ([Q2], [Q6])")
    }

    fn compile_tier1<R: PluginRunner>(
        &self,
        _runner: &mut R,
        _config: &Tier1PluginConfig,
        _source: &str,
        _source_name: &str,
    ) -> Result<Tier1PluginResult, FrontendPluginError> {
        todo!("ASSUMPTION_NEEDED: Phase B implement FrontendPluginEngine::compile_tier1 ([Q2]-[Q6], [Q8])")
    }

    fn compile_and_validate_tier2<R: PluginRunner>(
        &self,
        _runner: &mut R,
        _config: &Tier2PluginConfig,
        _source: &str,
        _source_name: &str,
        _scope: TvScope,
        _cfg: &SolverConfig,
    ) -> Result<Tier2PluginResult, FrontendPluginError> {
        todo!("ASSUMPTION_NEEDED: Phase B implement FrontendPluginEngine::compile_and_validate_tier2 ([Q7])")
    }

    fn attach_tier1_evidence(
        &self,
        _ev: &mut Json,
        _origin: &str,
    ) -> Result<(), FrontendPluginError> {
        todo!("ASSUMPTION_NEEDED: Phase B implement FrontendPluginEngine::attach_tier1_evidence ([Q8])")
    }

    fn attach_tier2_evidence(
        &self,
        _ev: &mut Json,
        _domain_name: &str,
        _level: Tier2Assurance,
        _tv_obligations: usize,
    ) -> Result<(), FrontendPluginError> {
        todo!("ASSUMPTION_NEEDED: Phase B implement FrontendPluginEngine::attach_tier2_evidence ([Q8])")
    }
}
