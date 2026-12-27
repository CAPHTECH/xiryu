//! Disposable BoDD Phase B implementation stub for [`StepMacroPlanner`] (Issue #424).
//!
//! Phase A Hole stubs ONLY — zero implementation logic.

use crate::ast::DeclError;
use crate::step_macro_spec::{
    StepMacroCallRequest, StepMacroDef, StepMacroDefValidationInput, StepMacroExpansion,
    StepMacroGateReport, StepMacroLimits, StepMacroObservabilityInput, StepMacroPlanner,
};

pub struct DefaultStepMacroPlanner;

impl StepMacroPlanner for DefaultStepMacroPlanner {
    fn validate_definitions(
        &self,
        _input: &StepMacroDefValidationInput,
    ) -> Result<(), DeclError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of StepMacroPlanner::validate_definitions (#424)")
    }

    fn expand_call(
        &self,
        _definitions: &[StepMacroDef],
        _request: &StepMacroCallRequest,
        _limits: &StepMacroLimits,
        _alloc_fresh: &mut dyn FnMut() -> String,
    ) -> Result<StepMacroExpansion, DeclError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of StepMacroPlanner::expand_call (#424)")
    }

    fn evaluate_observability(
        &self,
        _input: &StepMacroObservabilityInput,
    ) -> StepMacroGateReport {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of StepMacroPlanner::evaluate_observability (#424)")
    }
}
