//! Persistent BoDD Phase A boundary for declarative DSFL named `sequence` blocks (Issue #422).
//!
//! Covers approved decisions `[Q1]`–`[Q12]`:
//!
//! - `[Q1]` **Feature gate & limits**:
//!   - `features.sequences` defaults to `false` (opt-in, matching `maps`/`pools`/`queues`/`bags`).
//!   - `limits.max_sequences` defaults to [`DEFAULT_MAX_SEQUENCES`] (`8`).
//!   - `limits.max_sequence_steps` defaults to [`DEFAULT_MAX_SEQUENCE_STEPS`] (`32`).
//!   - Each sequence PC enum has `steps.len() + 1` values (including `done`), which must not exceed
//!     `max_enum_values.min(MAX_DOMAIN_VALUES)` (`1024`); otherwise `DeclErrorKind::Limit`.
//!   - When `features.sequences == false`, any non-empty sequence list returns `DeclErrorKind::Spec`.
//!   - Phase C embeds [`SequenceFeatures`] / [`SequenceLimits`] into `FeaturesConfig` / `LimitsConfig`
//!     in `ast.rs` and parses them in `schema.rs`.
//!
//! - `[Q2]` **Surface syntax & step-name `enum` PC encoding**:
//!   - Syntax: `sequence <name> { step <label>: ... }`.
//!   - PC variable is a step-name `enum`, NOT an integer index `0..M`:
//!     - `domain_name`: `<name>.pc`
//!     - `xry_name`: `seq_<len>_<name>_pc` (length-prefixed for injectivity; avoids collisions with
//!       `var_`/`enm_`/`int_`/`flg_`/`cnt_`/`rec_`/`wf_state` prefixes)
//!     - `values`: `["at_<label1>", "at_<label2>", ..., "at_<labelM>", "done"]`
//!     - `xry_values`: `["ev_at_<label1>", "ev_at_<label2>", ..., "ev_at_<labelM>", "ev_done"]`
//!     - `display_name`: `Some("<name>.pc")`
//!   - Inserting a new step preserves all other PC enum value names (`at_<label>`) and step action
//!     names (`<name>.<label>`).
//!
//! - `[Q3]` **Step action naming & stability**:
//!   - User-visible action label: `"<name>.<label>"`.
//!   - `.xry` action name: `"sq_<len>_<name>__<label>"` (length-prefixed `<name>` ensures injectivity
//!     even when names/labels contain underscores, and stays stable when new steps are inserted).
//!
//! - `[Q4]` **PC `VarDecl` ownership & single source of truth**:
//!   - [`SequenceDef`] is the single source of truth for its PC declaration.
//!   - Base `DeclarativeSpec::decls` passed to the validator or Path A/B lowerers MUST NOT already
//!     contain a `VarDecl` colliding with any sequence PC `domain_name` or `xry_name`
//!     (`DeclErrorKind::Spec`).
//!   - Path A (`xiryu-decl-xry`) and Path B (`xiryu-decl-semantics`) independently materialize the
//!     PC declaration for local expression lowering so base `inits`/`assumes`/`forbids`/LTL/fairness
//!     and normal action guards can read `<name>.pc`.
//!
//! - `[Q5]` **Interleaving & framing semantics**:
//!   - Normal `action`s interleave nondeterministically with sequence steps and leave every sequence
//!     PC unchanged.
//!   - Multiple sequences interleave freely (one action or step fires per transition step).
//!   - Firing step `k` (`L_k`) requires `S.pc == at_{L_k}` and `step.guard` (plus `raw_trans`), sets
//!     `next.S.pc == at_{L_{k+1}}` (or `done` for the last step), enforces `step.effect` and
//!     `step.sym_writes` conditional frames, and frames every unmodified base var and every other
//!     sequence PC (`S' != S`) as `unchanged`.
//!   - Reaching `done` disables further steps of that sequence (no implicit restart or loop).
//!   - `SequenceDef` injects no automatic stutter action of its own; any stutter action already in
//!     `spec.actions` leaves all sequence PCs unchanged.
//!
//! - `[Q6]` **Initial state**:
//!   - Every sequence starts at its first step: `S.pc == at_<label1>`.
//!   - Sequence initial constraints are conjoined with `spec.inits` (conflicting user `init` is not
//!     silently dropped).
//!
//! - `[Q7]` **PC references & write prohibition**:
//!   - Pre-state read-only `<name>.pc` references (guards, cross-sequence guards, `init`, `assume`,
//!     `forbid`, `eventually`, `always_eventually`, `fair`, `weak_fair`, `strong_fair`) are allowed.
//!   - Unknown sequence name or unknown PC enum value (not in `at_<label1>..at_<labelM>` or `done`)
//!     returns `DeclErrorKind::Spec`.
//!   - Any write / `next.` reference to any sequence PC (in `raw_trans`, normal `action`, step
//!     `effect`/`modified`, or properties) returns `DeclErrorKind::Spec`.
//!
//! - `[Q8]` **Fail-closed error taxonomy**:
//!   - `DeclErrorKind::Spec`: `features.sequences == false`, empty sequence, invalid identifier for
//!     sequence name or step label, duplicate sequence name, duplicate step label within a sequence,
//!     nested sequence, dynamic loop (`while`/`for`/`loop`/`repeat`/`goto`), conflicting clauses
//!     (duplicate modified var, concrete+symbolic overlap, or disallowed clause conflict), invalid
//!     `<name>.pc` reference or `next.` write to PC, or collision with existing decl/action names.
//!   - `DeclErrorKind::Limit`: `sequences.len() > limits.max_sequences`,
//!     `seq.steps.len() > limits.max_sequence_steps`, `steps.len() + 1 > max_enum_values`, or
//!     `existing_action_count + total_sequence_steps > limits.max_transitions` (when capped).
//!
//! - `[Q9]` **Verification modes & assurance**:
//!   - Identical PC/step lowering across `bmc`, `induction`, `ltl`, and `ltl_complete`.
//!   - In `ltl` / `ltl_complete`, fairness clauses may reference step actions by their `.xry` name
//!     (`sq_<len>_<name>__<label>`) and properties may reference `<name>.pc`.
//!   - Assurance remains `declarative+tv+explore` (verified by Path A/B 1-step DRAT TV).
//!
//! - `[Q10]` **#421 metadata compatibility (zero branch coupling)**:
//!   - [`SequenceOriginMeta`] provides optional hooks compatible with `#421` annotations
//!     (`#: src:`, `#: x.meta.group:`, `#: x.meta.role: synthetic`, `#: x.frontend.origin:`) without
//!     depending on `#421` branch code.
//!   - Verification semantics and Path A/B equivalence are strictly invariant to metadata.
//!
//! - `[Q11]` **Symbolic write composition**:
//!   - Each [`SequenceStepDef`] carries `sym_writes: Vec<SymWriteTarget>`, reusing `#399`'s AST
//!     node so Path A and Path B each apply their own `sym_write` frame lowerer independently.
//!
//! - `[Q12]` **Phase A/B/C isolation**:
//!   - Phase A keeps `SequenceDef` and companions in `sequence_spec.rs` with zero edits to `ast.rs`,
//!     `parser.rs`, `schema.rs`, `emit_xry`, or `build_semantics`.
//!   - Phase B implements `sequence_impl.rs` across the three crates against frozen specs and tests.
//!   - Phase C integrates `SequenceDef` into `DeclarativeSpec`, wires schema/parser/emitters, and
//!     updates skills/README/goldens.

use std::collections::HashSet;

use crate::ast::{BoolExpr, DeclError, SymWriteTarget, VarDecl, VarKind, VarValues};
use crate::schema::MAX_DOMAIN_VALUES;

/// Default `limits.max_sequences` (`[Q1]`).
pub const DEFAULT_MAX_SEQUENCES: usize = 8;

/// Default `limits.max_sequence_steps` (`[Q1]`).
pub const DEFAULT_MAX_SEQUENCE_STEPS: usize = 32;

/// Reserved terminal PC value representing a completed sequence (`[Q2]`).
pub const SEQUENCE_DONE_VALUE: &str = "done";

/// `.xry` enum prefix matching `parser.rs` (`ev_<value>`).
pub const SEQUENCE_XRY_ENUM_PREFIX: &str = "ev_";

/// PC step-value prefix (`at_<label>`, `[Q2]`).
pub const SEQUENCE_AT_PREFIX: &str = "at_";

/// Optional feature flag configuration for Phase C integration into `FeaturesConfig` (`[Q1]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct SequenceFeatures {
    pub sequences: bool,
}

/// Limit configuration for Phase C integration into `LimitsConfig` (`[Q1]`, `[Q8]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SequenceLimits {
    pub max_sequences: usize,
    pub max_sequence_steps: usize,
    pub max_enum_values: usize,
    /// Optional cap on `existing_action_count + sum(seq.steps.len())`.
    pub max_total_transitions: Option<usize>,
}

impl Default for SequenceLimits {
    fn default() -> Self {
        Self {
            max_sequences: DEFAULT_MAX_SEQUENCES,
            max_sequence_steps: DEFAULT_MAX_SEQUENCE_STEPS,
            max_enum_values: MAX_DOMAIN_VALUES,
            max_total_transitions: None,
        }
    }
}

/// Optional source/origin metadata hooks aligned with Issue #421 conventions (`[Q10]`).
///
/// Purely informational: MUST NOT alter Path A or Path B transition semantics.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct SequenceOriginMeta {
    /// Source file path for `#: src: <file>:<line>` reporting.
    pub source_file: Option<String>,
    /// 1-indexed source line number for `#: src: <file>:<line>` reporting.
    pub source_line: Option<usize>,
    /// Logical group identifier for `#: x.meta.group: <id>` (e.g. `"sequence:<name>"`).
    pub group_id: Option<String>,
    /// Optional role tag hook for `#: x.meta.role: <role>` (e.g. `"synthetic"`).
    pub synthetic_role: Option<String>,
    /// Optional external frontend identifier for `#: x.frontend.origin: <name>`.
    pub frontend_origin: Option<String>,
}

/// Forbidden sequence constructs surfaced by frontends/parsers for fail-closed rejection (`[Q8]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SequenceForbiddenConstruct {
    /// A `sequence` declared inside another `sequence` or `step`.
    NestedSequence { parent: String, detail: String },
    /// Dynamic loop syntax (`while`, `for`, `loop`, `repeat`, `goto`) inside a sequence.
    DynamicLoop {
        sequence: String,
        step: Option<String>,
        keyword: String,
    },
    /// Conflicting clauses inside a single step (e.g. `set x` and `clear x`, duplicate assignment).
    ConflictingClause {
        sequence: String,
        step: String,
        detail: String,
    },
}

/// One validated `step <label>:` inside a [`SequenceDef`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SequenceStepDef {
    pub label: String,
    pub guard: BoolExpr,
    pub effect: BoolExpr,
    /// `.xry` variable names modified by this step (excluding the sequence's own PC).
    pub modified: Vec<String>,
    /// Symbolic writes belonging to this step (`[Q11]`).
    pub sym_writes: Vec<SymWriteTarget>,
    /// Optional origin/group metadata (`[Q10]`).
    pub origin: SequenceOriginMeta,
}

/// Explicit named `sequence <name> { step <label>: ... }` AST node (`[Q2]`, `[Q3]`, `[Q12]`).
///
/// Kept explicit in `xiryu-decl-ir` so Path A (`xiryu-decl-xry`) and Path B
/// (`xiryu-decl-semantics`) lower sequence PCs and step transitions independently.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SequenceDef {
    pub name: String,
    pub steps: Vec<SequenceStepDef>,
    /// Optional origin/group metadata (`[Q10]`).
    pub origin: SequenceOriginMeta,
}

impl SequenceDef {
    /// Domain name of the step-name enum PC variable (`<name>.pc`, `[Q2]`).
    pub fn pc_domain_name(&self) -> String {
        format!("{}.pc", self.name)
    }

    /// Length-prefixed `.xry` variable name for the PC (`seq_<len>_<name>_pc`, `[Q2]`).
    pub fn pc_xry_name(&self) -> String {
        format!("seq_{}_{}_pc", self.name.len(), self.name)
    }

    /// Display name for trace/counterexample output (`<name>.pc`, `[Q2]`, `[Q10]`).
    pub fn pc_display_name(&self) -> String {
        format!("{}.pc", self.name)
    }

    /// Ordered domain enum values: `at_<label1>, ..., at_<labelM>, done` (`[Q2]`).
    pub fn pc_enum_values(&self) -> Vec<String> {
        let mut out = Vec::with_capacity(self.steps.len() + 1);
        for step in &self.steps {
            out.push(format!("{SEQUENCE_AT_PREFIX}{}", step.label));
        }
        out.push(SEQUENCE_DONE_VALUE.to_string());
        out
    }

    /// Ordered `.xry` enum values: `ev_at_<label1>, ..., ev_at_<labelM>, ev_done` (`[Q2]`).
    pub fn pc_xry_values(&self) -> Vec<String> {
        self.pc_enum_values()
            .into_iter()
            .map(|v| format!("{SEQUENCE_XRY_ENUM_PREFIX}{v}"))
            .collect()
    }

    /// Initial PC domain value (`at_<label1>`, `[Q6]`).
    pub fn initial_pc_value(&self) -> Option<String> {
        self.steps
            .first()
            .map(|s| format!("{SEQUENCE_AT_PREFIX}{}", s.label))
    }

    /// Initial PC `.xry` value (`ev_at_<label1>`, `[Q6]`).
    pub fn initial_pc_xry_value(&self) -> Option<String> {
        self.initial_pc_value()
            .map(|v| format!("{SEQUENCE_XRY_ENUM_PREFIX}{v}"))
    }

    /// PC value expected BEFORE step at `idx` executes (`at_<label_idx>`).
    pub fn step_pre_pc_value(&self, idx: usize) -> Option<String> {
        self.steps
            .get(idx)
            .map(|s| format!("{SEQUENCE_AT_PREFIX}{}", s.label))
    }

    /// PC value enforced AFTER step at `idx` executes (`at_<label_{idx+1}>` or `done`).
    pub fn step_post_pc_value(&self, idx: usize) -> Option<String> {
        if idx >= self.steps.len() {
            return None;
        }
        if idx + 1 < self.steps.len() {
            Some(format!("{SEQUENCE_AT_PREFIX}{}", self.steps[idx + 1].label))
        } else {
            Some(SEQUENCE_DONE_VALUE.to_string())
        }
    }

    /// User-visible action label for a step (`<name>.<label>`, `[Q3]`).
    pub fn step_action_label(&self, step_label: &str) -> String {
        format!("{}.{}", self.name, step_label)
    }

    /// Length-prefixed `.xry` action name for a step (`sq_<len>_<name>__<label>`, `[Q3]`).
    pub fn step_action_xry_name(&self, step_label: &str) -> String {
        format!("sq_{}_{}__{}", self.name.len(), self.name, step_label)
    }

    /// Default `#421`-compatible group id (`sequence:<name>`, `[Q10]`).
    pub fn effective_group_id(&self) -> String {
        self.origin
            .group_id
            .clone()
            .unwrap_or_else(|| format!("sequence:{}", self.name))
    }

    /// Materialize the canonical `VarDecl` for this sequence's step-name enum PC (`[Q2]`, `[Q4]`).
    pub fn pc_var_decl(&self) -> VarDecl {
        VarDecl {
            domain_name: self.pc_domain_name(),
            xry_name: self.pc_xry_name(),
            kind: VarKind::Enum,
            values: VarValues::Strings(self.pc_enum_values()),
            xry_values: VarValues::Strings(self.pc_xry_values()),
            is_internal: false,
            is_container_internal: false,
            display_name: Some(self.pc_display_name()),
        }
    }
}

/// Validated metadata describing one sequence PC reference (`<name>.pc`, `[Q7]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SequencePcRef {
    pub sequence_name: String,
    pub value: String,
    pub is_next: bool,
}

/// Where a `<name>.pc` reference appeared (`[Q7]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum SequencePcRefSite {
    Init,
    Assume,
    RawTrans,
    ActionGuard,
    ActionEffect,
    StepGuard,
    StepEffect,
    Property,
}

/// Input to [`SequencePlanner::validate_and_plan`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SequenceValidationInput {
    pub features: SequenceFeatures,
    pub limits: SequenceLimits,
    /// Existing non-sequence `VarDecl::domain_name`s (must not collide with `<name>.pc`).
    pub existing_decl_domains: HashSet<String>,
    /// Existing non-sequence `VarDecl::xry_name`s (must not collide with `seq_<len>_<name>_pc`).
    pub existing_decl_xry_names: HashSet<String>,
    /// Existing non-sequence action `.xry` names (must not collide with `sq_<len>_<name>__<label>`).
    pub existing_action_xry_names: HashSet<String>,
    /// Existing normal action count (used with `limits.max_total_transitions`).
    pub existing_action_count: usize,
    /// Known non-sequence `.xry` variable names referenced inside `step.modified`.
    pub known_var_xry_names: HashSet<String>,
    /// Sequences in declaration order.
    pub sequences: Vec<SequenceDef>,
    /// Forbidden syntax constructs observed during parsing (`[Q8]`).
    pub forbidden_constructs: Vec<SequenceForbiddenConstruct>,
    /// `<name>.pc` references collected from spec formulas/guards/effects (`[Q7]`).
    pub pc_refs: Vec<(SequencePcRefSite, SequencePcRef)>,
    /// Explicit `.pc` references listed in any action's or step's `modified` list (`[Q7]`).
    pub modified_pc_refs: Vec<String>,
}

/// Planned PC declaration metadata emitted by [`SequencePlanner::validate_and_plan`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SequencePcPlan {
    pub sequence_name: String,
    pub pc_var_decl: VarDecl,
    pub initial_value: String,
    pub group_id: String,
}

/// Planned step action metadata emitted by [`SequencePlanner::validate_and_plan`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SequenceStepActionPlan {
    pub sequence_name: String,
    pub step_label: String,
    pub action_xry_name: String,
    pub action_label: String,
    pub pre_pc_value: String,
    pub post_pc_value: String,
    pub group_id: String,
    pub origin: SequenceOriginMeta,
}

/// Output of [`SequencePlanner::validate_and_plan`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SequencePlan {
    /// PC plans in sequence declaration order.
    pub pc_plans: Vec<SequencePcPlan>,
    /// Step action plans in sequence order, then step order.
    pub step_actions: Vec<SequenceStepActionPlan>,
}

/// Pure validation and planning contract for named `sequence` blocks (`[Q1]`–`[Q12]`).
///
/// Zero I/O: all inputs are pure AST/metadata values and errors map strictly to
/// `DeclErrorKind::Spec` or `DeclErrorKind::Limit`.
pub trait SequencePlanner {
    /// Validate feature gate, limits, naming uniqueness, forbidden constructs, step clauses,
    /// and `<name>.pc` references, returning the deterministic [`SequencePlan`].
    ///
    /// Postconditions:
    /// - If `input.sequences.is_empty()` and `input.forbidden_constructs.is_empty()` and
    ///   `input.pc_refs.is_empty()` and `input.modified_pc_refs.is_empty()`, returns an empty
    ///   [`SequencePlan`] regardless of `input.features.sequences`.
    /// - `[Q1]`: If `!input.features.sequences` and any sequence/forbidden construct/pc_ref is
    ///   present, returns `Err(DeclErrorKind::Spec)`.
    /// - `[Q8]`: Any item in `input.forbidden_constructs` returns `Err(DeclErrorKind::Spec)`.
    /// - `[Q8]`: `sequences.len() > limits.max_sequences` returns `Err(DeclErrorKind::Limit)`.
    /// - `[Q8]`: Any sequence with `steps.is_empty()` returns `Err(DeclErrorKind::Spec)`.
    /// - `[Q8]`: Any sequence with `steps.len() > limits.max_sequence_steps` or
    ///   `steps.len() + 1 > limits.max_enum_values.min(MAX_DOMAIN_VALUES)` returns
    ///   `Err(DeclErrorKind::Limit)`.
    /// - `[Q8]`: Checked sum `existing_action_count + sum(steps.len())` exceeding
    ///   `limits.max_total_transitions` (when `Some`) returns `Err(DeclErrorKind::Limit)`.
    /// - `[Q8]`: Invalid identifier (`!is_ident`) for sequence name or step label returns
    ///   `Err(DeclErrorKind::Spec)`.
    /// - `[Q8]`: Duplicate sequence name, or duplicate step label within a sequence, returns
    ///   `Err(DeclErrorKind::Spec)`.
    /// - `[Q4]`/`[Q8]`: Collision between any sequence PC (`domain_name` or `xry_name`) or step
    ///   action (`xry_name`) and existing declarations/actions returns `Err(DeclErrorKind::Spec)`.
    /// - `[Q7]`: Any `modified_pc_refs` entry returns `Err(DeclErrorKind::Spec)`.
    /// - `[Q7]`: Any `pc_refs` entry referencing an unknown sequence, an unknown PC enum value,
    ///   or having `is_next == true` returns `Err(DeclErrorKind::Spec)`.
    /// - `[Q8]`: Within each step, duplicate entries in `modified` or concrete+symbolic write
    ///   overlap (when a `sym_writes` cell matches a `modified` name) or unknown `modified`
    ///   variable (when `known_var_xry_names` does not contain it) returns `Err(DeclErrorKind::Spec)`.
    /// - `[Q2]`/`[Q3]`/`[Q10]`: Preserves declaration order, populates step-name enum PCs,
    ///   `<name>.<label>` labels, length-prefixed `.xry` names, and `#421`-compatible `group_id`.
    fn validate_and_plan(&self, input: &SequenceValidationInput) -> Result<SequencePlan, DeclError>;

    /// Validate all `<name>.pc` references embedded inside a [`BoolExpr`] at `site` against
    /// `sequences` (`[Q7]`).
    ///
    /// A reference is recognized whenever an `EnumEq` / `EnumEqEnum` variable name ends with `".pc"`
    /// matching either a declared sequence or an unknown `<prefix>.pc`.
    ///
    /// Postconditions:
    /// - Unknown `<prefix>.pc` returns `Err(DeclErrorKind::Spec)`.
    /// - Value not in `{at_<label1>, ..., at_<labelM>, done}` returns `Err(DeclErrorKind::Spec)`.
    /// - `is_next == true` on any `.pc` reference returns `Err(DeclErrorKind::Spec)`.
    /// - Valid pre-state references are returned in encounter order.
    fn collect_and_validate_pc_refs(
        &self,
        sequences: &[SequenceDef],
        site: SequencePcRefSite,
        expr: &BoolExpr,
    ) -> Result<Vec<SequencePcRef>, DeclError>;
}
