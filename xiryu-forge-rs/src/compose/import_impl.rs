//! Volatile BoDD Phase B implementation hole for [`ComposeImportPolicy`].

use std::collections::BTreeSet;

use super::import_spec::{
    ComponentShapeSummary, ComposeImportBudget, ComposeImportError, ComposeImportPolicy,
    ExternalActionPlan,
};

pub struct DefaultComposeImportPolicy;

impl ComposeImportPolicy for DefaultComposeImportPolicy {
    fn validate_column_name(&self, name: &str) -> Result<(), ComposeImportError> {
        if name.is_empty()
            || name.starts_with('.')
            || name.ends_with('.')
            || name.contains("..")
            || name
                .chars()
                .any(|c| c.is_ascii_whitespace() || c.is_ascii_control())
        {
            return Err(ComposeImportError::InvalidColumnName(format!(
                "invalid column name {name:?}"
            )));
        }
        Ok(())
    }

    fn validate_component_shape(
        &self,
        owner: &str,
        shape: &ComponentShapeSummary,
    ) -> Result<(), ComposeImportError> {
        if !shape.is_safety_mode {
            return Err(ComposeImportError::UnsupportedFeature(format!(
                "{owner}: compose requires a safety mode (bmc or induction)"
            )));
        }
        if shape.has_raw_trans {
            return Err(ComposeImportError::UnsupportedFeature(format!(
                "{owner}: compose does not support raw_trans"
            )));
        }
        if shape.has_temporal_or_fairness {
            return Err(ComposeImportError::UnsupportedFeature(format!(
                "{owner}: compose does not support temporal or fairness clauses"
            )));
        }
        for var in &shape.vars {
            if var.is_container_internal {
                return Err(ComposeImportError::UnsupportedFeature(format!(
                    "{owner}: compose does not support container internal variable {}",
                    var.display_name
                )));
            }
            self.validate_column_name(&var.display_name)?;
        }
        Ok(())
    }

    fn check_budget(
        &self,
        budget: ComposeImportBudget,
        states: usize,
        actions: usize,
        bad_count: usize,
        step_branches: usize,
    ) -> Result<(), ComposeImportError> {
        if states > budget.max_local_states {
            return Err(ComposeImportError::BudgetExceeded {
                kind: super::import_spec::BudgetKind::LocalStates,
                limit: budget.max_local_states,
                observed: states,
            });
        }
        let pairs = states.saturating_mul(actions);
        if pairs > budget.max_state_action_pairs {
            return Err(ComposeImportError::BudgetExceeded {
                kind: super::import_spec::BudgetKind::StateActionPairs,
                limit: budget.max_state_action_pairs,
                observed: pairs,
            });
        }
        if bad_count > budget.max_bad_valuations {
            return Err(ComposeImportError::BudgetExceeded {
                kind: super::import_spec::BudgetKind::BadValuations,
                limit: budget.max_bad_valuations,
                observed: bad_count,
            });
        }
        if step_branches > budget.max_branching_per_step {
            return Err(ComposeImportError::BudgetExceeded {
                kind: super::import_spec::BudgetKind::BranchingPerStep,
                limit: budget.max_branching_per_step,
                observed: step_branches,
            });
        }
        Ok(())
    }

    fn validate_external_actions(
        &self,
        declared_ops: &BTreeSet<String>,
        requested_external: &[String],
    ) -> Result<ExternalActionPlan, ComposeImportError> {
        let mut external_ops = BTreeSet::new();
        for entry in requested_external {
            let Some((owner, action)) = entry.split_once('.') else {
                return Err(ComposeImportError::InvalidExternalAction(format!(
                    "malformed external action {entry:?}: expected \"owner.action\""
                )));
            };
            if owner.is_empty() || action.is_empty() || action.contains('.') {
                return Err(ComposeImportError::InvalidExternalAction(format!(
                    "malformed external action {entry:?}: expected \"owner.action\""
                )));
            }
            if !declared_ops.contains(entry) {
                return Err(ComposeImportError::InvalidExternalAction(format!(
                    "unknown external action {entry:?}"
                )));
            }
            if !external_ops.insert(entry.clone()) {
                return Err(ComposeImportError::InvalidExternalAction(format!(
                    "duplicate external action {entry:?}"
                )));
            }
        }
        Ok(ExternalActionPlan { external_ops })
    }

    fn step_is_external(&self, plan: &ExternalActionPlan, step_actions: &[String]) -> bool {
        step_actions
            .iter()
            .any(|action| plan.external_ops.contains(action))
    }
}
