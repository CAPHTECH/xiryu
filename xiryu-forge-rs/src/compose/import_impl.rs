//! Volatile BoDD Phase B implementation hole for [`ComposeImportPolicy`].

use std::collections::BTreeSet;

use super::import_spec::{
    ComponentShapeSummary, ComposeImportBudget, ComposeImportError, ComposeImportPolicy,
    ExternalActionPlan,
};

pub struct DefaultComposeImportPolicy;

impl ComposeImportPolicy for DefaultComposeImportPolicy {
    fn validate_column_name(&self, _name: &str) -> Result<(), ComposeImportError> {
        todo!("BoDD Phase B: implement ComposeImportPolicy::validate_column_name")
    }

    fn validate_component_shape(
        &self,
        _owner: &str,
        _shape: &ComponentShapeSummary,
    ) -> Result<(), ComposeImportError> {
        todo!("BoDD Phase B: implement ComposeImportPolicy::validate_component_shape")
    }

    fn check_budget(
        &self,
        _budget: ComposeImportBudget,
        _states: usize,
        _actions: usize,
        _bad_count: usize,
        _step_branches: usize,
    ) -> Result<(), ComposeImportError> {
        todo!("BoDD Phase B: implement ComposeImportPolicy::check_budget")
    }

    fn validate_external_actions(
        &self,
        _declared_ops: &BTreeSet<String>,
        _requested_external: &[String],
    ) -> Result<ExternalActionPlan, ComposeImportError> {
        todo!("BoDD Phase B: implement ComposeImportPolicy::validate_external_actions")
    }

    fn step_is_external(&self, _plan: &ExternalActionPlan, _step_actions: &[String]) -> bool {
        todo!("BoDD Phase B: implement ComposeImportPolicy::step_is_external")
    }
}
