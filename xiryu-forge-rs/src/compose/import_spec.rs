//! Persistent BoDD Phase A boundary for `xiryu compose` container imports and
//! external partner/environment action classification (Issue #401).
//!
//! Covers approved decisions `[Q1]`–`[Q4]`:
//! - `[Q1]`: Accept scalar fields AND `struct` / `map` / `rel` / `set` / `pool` cell
//!   variables (`is_internal && !is_container_internal`) with dotted/indexed display
//!   names; reject `queue` / `bag` (`is_container_internal`), `raw_trans`, fairness,
//!   and non-safety modes with `UnsupportedFeature` (CLI exit 2).
//! - `[Q2]`: Enforce finite local import budgets (`LocalStates`, `StateActionPairs`,
//!   `BadValuations`, `BranchingPerStep`) returning `BudgetExceeded` (CLI exit 2);
//!   product exploration limits remain `INCOMPLETE` (CLI exit 3).
//! - `[Q3]`: Allow nondeterministic local successors (e.g., `havoc` / disjunctions /
//!   timeouts) up to `max_branching_per_step` (default 256).
//! - `[Q4]`: Validate optional `external = ["owner.action", ...]` manifest entries
//!   and classify solo/sync product steps without changing `xiryu-compose/v1` output
//!   when `external` is omitted.

use std::collections::BTreeSet;
use std::fmt;

pub const DEFAULT_MAX_LOCAL_STATES: usize = 4096;
pub const DEFAULT_MAX_STATE_ACTION_PAIRS: usize = 100_000;
pub const DEFAULT_MAX_BAD_VALUATIONS: usize = 4096;
pub const DEFAULT_MAX_BRANCHING_PER_STEP: usize = 256;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ComposeImportBudget {
    pub max_local_states: usize,
    pub max_state_action_pairs: usize,
    pub max_bad_valuations: usize,
    pub max_branching_per_step: usize,
}

impl Default for ComposeImportBudget {
    fn default() -> Self {
        Self {
            max_local_states: DEFAULT_MAX_LOCAL_STATES,
            max_state_action_pairs: DEFAULT_MAX_STATE_ACTION_PAIRS,
            max_bad_valuations: DEFAULT_MAX_BAD_VALUATIONS,
            max_branching_per_step: DEFAULT_MAX_BRANCHING_PER_STEP,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BudgetKind {
    LocalStates,
    StateActionPairs,
    BadValuations,
    BranchingPerStep,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ComposeImportError {
    UnsupportedFeature(String),
    InvalidColumnName(String),
    InvalidExternalAction(String),
    BudgetExceeded {
        kind: BudgetKind,
        limit: usize,
        observed: usize,
    },
}

impl fmt::Display for ComposeImportError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            ComposeImportError::UnsupportedFeature(msg) => f.write_str(msg),
            ComposeImportError::InvalidColumnName(msg) => f.write_str(msg),
            ComposeImportError::InvalidExternalAction(msg) => f.write_str(msg),
            ComposeImportError::BudgetExceeded {
                kind,
                limit,
                observed,
            } => write!(
                f,
                "compose import budget exceeded ({kind:?}): {observed} > {limit}"
            ),
        }
    }
}

impl std::error::Error for ComposeImportError {}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DeclVarSummary {
    pub display_name: String,
    pub is_internal: bool,
    pub is_container_internal: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ComponentShapeSummary {
    pub is_safety_mode: bool,
    pub has_raw_trans: bool,
    pub has_temporal_or_fairness: bool,
    pub vars: Vec<DeclVarSummary>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExternalActionPlan {
    pub external_ops: BTreeSet<String>,
}

/// Pure, zero-I/O contract for declarative component import validation,
/// finite import budgeting, and external partner/environment action classification.
pub trait ComposeImportPolicy {
    /// Validate a component-local observation column name (`[Q1]`).
    ///
    /// Postconditions:
    /// - Accepts non-empty names including internal `.` and `[...]` (e.g., `units`,
    ///   `cfg.tls`, `revoked[alice]`, `acct[alice].status`, `pods[0].healthy`,
    ///   `perm[alice,doc1]`).
    /// - Rejects empty strings, leading `.`, trailing `.`, consecutive `..`, or any
    ///   ASCII whitespace or control character with [`ComposeImportError::InvalidColumnName`].
    fn validate_column_name(&self, name: &str) -> Result<(), ComposeImportError>;

    /// Validate whether a declarative component can be imported into `compose` (`[Q1]`).
    ///
    /// Postconditions:
    /// - Rejects `!shape.is_safety_mode`, `shape.has_raw_trans`,
    ///   `shape.has_temporal_or_fairness`, or any variable with `is_container_internal == true`
    ///   (`queue` / `bag`) with [`ComposeImportError::UnsupportedFeature`].
    /// - Accepts scalar variables and `struct` / `map` / `rel` / `set` / `pool` cell
    ///   variables (`is_internal == true && !is_container_internal`).
    /// - Validates every variable's `display_name` via [`Self::validate_column_name`].
    fn validate_component_shape(
        &self,
        owner: &str,
        shape: &ComponentShapeSummary,
    ) -> Result<(), ComposeImportError>;

    /// Enforce all four finite import budgets (`[Q2]`, `[Q3]`).
    ///
    /// Checks in deterministic order:
    /// 1. `states > budget.max_local_states` -> `BudgetKind::LocalStates`
    /// 2. `states.saturating_mul(actions) > budget.max_state_action_pairs` -> `BudgetKind::StateActionPairs`
    /// 3. `bad_count > budget.max_bad_valuations` -> `BudgetKind::BadValuations`
    /// 4. `step_branches > budget.max_branching_per_step` -> `BudgetKind::BranchingPerStep`
    fn check_budget(
        &self,
        budget: ComposeImportBudget,
        states: usize,
        actions: usize,
        bad_count: usize,
        step_branches: usize,
    ) -> Result<(), ComposeImportError>;

    /// Validate optional manifest `external = ["owner.action", ...]` entries (`[Q4]`).
    ///
    /// Postconditions:
    /// - Rejects empty or malformed entries (missing `.`, empty owner, or empty action),
    ///   duplicate entries, or entries not present in `declared_ops` with
    ///   [`ComposeImportError::InvalidExternalAction`].
    /// - Returns canonical [`ExternalActionPlan`] containing `requested_external`.
    fn validate_external_actions(
        &self,
        declared_ops: &BTreeSet<String>,
        requested_external: &[String],
    ) -> Result<ExternalActionPlan, ComposeImportError>;

    /// Classify whether a product step contains at least one external action (`[Q4]`).
    fn step_is_external(&self, plan: &ExternalActionPlan, step_actions: &[String]) -> bool;
}

pub mod conformance {
    use std::collections::BTreeSet;

    use super::{
        BudgetKind, ComponentShapeSummary, ComposeImportBudget, ComposeImportError,
        ComposeImportPolicy, DeclVarSummary,
    };

    fn var(display_name: &str, is_internal: bool, is_container_internal: bool) -> DeclVarSummary {
        DeclVarSummary {
            display_name: display_name.to_string(),
            is_internal,
            is_container_internal,
        }
    }

    fn ops(names: &[&str]) -> BTreeSet<String> {
        names.iter().map(|s| (*s).to_string()).collect()
    }

    /// Oracle: `[Q1]` scalar vars and `struct`/`map`/`rel`/`set`/`pool` cells pass shape validation.
    pub fn contract_accepts_scalar_and_map_struct_pool_cells<P: ComposeImportPolicy>(policy: &P) {
        let shape = ComponentShapeSummary {
            is_safety_mode: true,
            has_raw_trans: false,
            has_temporal_or_fairness: false,
            vars: vec![
                var("access", false, false),
                var("cfg.tls", true, false),
                var("revoked[alice]", true, false),
                var("acct[alice].status", true, false),
                var("pods[0].healthy", true, false),
                var("perm[alice,doc1]", true, false),
            ],
        };
        assert_eq!(policy.validate_component_shape("idp", &shape), Ok(()));
    }

    /// Oracle: `[Q1]` `queue`/`bag` internal variables (`is_container_internal == true`) are rejected.
    pub fn contract_rejects_queue_bag_container_internals<P: ComposeImportPolicy>(policy: &P) {
        let shape = ComponentShapeSummary {
            is_safety_mode: true,
            has_raw_trans: false,
            has_temporal_or_fairness: false,
            vars: vec![
                var("ok", false, false),
                var("q__len", true, true),
            ],
        };
        assert!(matches!(
            policy.validate_component_shape("svc", &shape),
            Err(ComposeImportError::UnsupportedFeature(_))
        ));
    }

    /// Oracle: `[Q1]` non-safety mode, `raw_trans`, and temporal/fairness clauses are rejected.
    pub fn contract_rejects_raw_trans_fairness_and_non_safety_mode<P: ComposeImportPolicy>(
        policy: &P,
    ) {
        let base = ComponentShapeSummary {
            is_safety_mode: true,
            has_raw_trans: false,
            has_temporal_or_fairness: false,
            vars: vec![var("ok", false, false)],
        };
        for mut bad in [base.clone(), base.clone(), base] {
            static IDX: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
            match IDX.fetch_add(1, std::sync::atomic::Ordering::Relaxed) % 3 {
                0 => bad.is_safety_mode = false,
                1 => bad.has_raw_trans = true,
                _ => bad.has_temporal_or_fairness = true,
            }
            assert!(matches!(
                policy.validate_component_shape("svc", &bad),
                Err(ComposeImportError::UnsupportedFeature(_))
            ));
        }
    }

    /// Oracle: `[Q1]` valid dotted/indexed column names succeed; malformed ones fail `InvalidColumnName`.
    pub fn contract_validates_dotted_and_indexed_column_names<P: ComposeImportPolicy>(policy: &P) {
        for good in [
            "units",
            "cfg.tls",
            "revoked[alice]",
            "acct[alice].status",
            "pods[0].healthy",
            "perm[alice,doc1]",
        ] {
            assert_eq!(policy.validate_column_name(good), Ok(()), "good={good:?}");
        }
        for bad in ["", ".leading", "trailing.", "a..b", "has space", "bad\tname", "nl\n"] {
            assert!(
                matches!(
                    policy.validate_column_name(bad),
                    Err(ComposeImportError::InvalidColumnName(_))
                ),
                "bad={bad:?}"
            );
        }
    }

    /// Oracle: `[Q2]`/`[Q3]` all four finite import budgets trigger `BudgetExceeded` with exact `BudgetKind`.
    pub fn contract_enforces_all_four_import_budgets<P: ComposeImportPolicy>(policy: &P) {
        let b = ComposeImportBudget {
            max_local_states: 10,
            max_state_action_pairs: 25,
            max_bad_valuations: 5,
            max_branching_per_step: 4,
        };
        assert_eq!(policy.check_budget(b, 5, 5, 5, 4), Ok(()));
        assert_eq!(
            policy.check_budget(b, 11, 1, 0, 1),
            Err(ComposeImportError::BudgetExceeded {
                kind: BudgetKind::LocalStates,
                limit: 10,
                observed: 11,
            })
        );
        assert_eq!(
            policy.check_budget(b, 6, 5, 0, 1),
            Err(ComposeImportError::BudgetExceeded {
                kind: BudgetKind::StateActionPairs,
                limit: 25,
                observed: 30,
            })
        );
        assert_eq!(
            policy.check_budget(b, 2, 2, 6, 1),
            Err(ComposeImportError::BudgetExceeded {
                kind: BudgetKind::BadValuations,
                limit: 5,
                observed: 6,
            })
        );
        assert_eq!(
            policy.check_budget(b, 2, 2, 1, 5),
            Err(ComposeImportError::BudgetExceeded {
                kind: BudgetKind::BranchingPerStep,
                limit: 4,
                observed: 5,
            })
        );
    }

    /// Oracle: `[Q4]` `external` validation accepts valid declared ops and rejects malformed,
    /// duplicate, and unknown entries.
    pub fn contract_validates_external_actions_and_detects_duplicates_unknowns<
        P: ComposeImportPolicy,
    >(
        policy: &P,
    ) {
        let declared = ops(&["idp.revoke", "pay.charge", "app.grant"]);
        let ok = policy
            .validate_external_actions(&declared, &["idp.revoke".into(), "pay.charge".into()])
            .expect("valid external actions");
        assert_eq!(ok.external_ops, ops(&["idp.revoke", "pay.charge"]));

        for bad in [
            vec!["".to_string()],
            vec!["no_dot".to_string()],
            vec![".action".to_string()],
            vec!["owner.".to_string()],
            vec!["idp.unknown".to_string()],
            vec!["idp.revoke".to_string(), "idp.revoke".to_string()],
        ] {
            assert!(
                matches!(
                    policy.validate_external_actions(&declared, &bad),
                    Err(ComposeImportError::InvalidExternalAction(_))
                ),
                "bad={bad:?}"
            );
        }
    }

    /// Oracle: `[Q4]` solo and synchronized steps are classified external iff any member is external.
    pub fn contract_classifies_solo_and_sync_external_steps<P: ComposeImportPolicy>(policy: &P) {
        let declared = ops(&["idp.revoke", "pay.charge", "app.grant"]);
        let plan = policy
            .validate_external_actions(&declared, &["pay.charge".into()])
            .expect("valid plan");
        assert!(!policy.step_is_external(&plan, &[]));
        assert!(!policy.step_is_external(&plan, &["app.grant".into()]));
        assert!(policy.step_is_external(&plan, &["pay.charge".into()]));
        assert!(policy.step_is_external(&plan, &["app.grant".into(), "pay.charge".into()]));
    }
}
