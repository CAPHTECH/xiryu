//! Persistent BoDD Phase A boundary for declarative DSFL multi-step expansion macros
//! (`[steps.<macro>]`) and their `domain check` observability gate contract (Issue #424).
//!
//! Zero external dependencies and zero I/O. Keeps `[steps.*]` validation, capture-avoiding
//! expansion, `#421`-compatible linkage metadata (`x.meta.group` / `x.meta.role`), and
//! `domain check` observability rules isolated behind [`StepMacroPlanner`] before Phase C
//! wires them into `ast.rs`, `schema.rs`, `parser.rs`, `decl.rs`, `decl_meta.rs`, and the
//! `db_migration.toml` / `cluster.toml` templates.
//!
//! All Phase A design decisions are resolved and frozen below:
//!
//! - **`[Q1]` Feature gate & default limits**:
//!   - Defining `[steps.<macro>]` in a `.toml` schema is validated structurally regardless of
//!     `features.sequences` (so base templates can declare reusable step macros, matching
//!     `[effects.*]`).
//!   - Expanding a `[steps.*]` call inside a `sequence <name> { ... }` block requires
//!     `request.sequence_enabled == true`; otherwise [`StepMacroPlanner::expand_call`] returns
//!     `DeclErrorKind::Spec` (CLI exit 2).
//!   - Default limits:
//!     - `max_step_macros`: [`DEFAULT_MAX_STEP_MACROS`] (`32`)
//!     - `max_steps_per_macro`: [`DEFAULT_MAX_STEPS_PER_MACRO`] (`16`)
//!     - `max_step_macro_depth`: [`DEFAULT_MAX_STEP_MACRO_DEPTH`] (`4`)
//!     - `max_expanded_steps_per_sequence`: [`DEFAULT_MAX_SEQUENCE_STEPS`] (`32`, from
//!       `sequence_spec`)
//!
//! - **`[Q2]` Schema definition shape (`[steps.<macro>]`)**:
//!   - Macro name must satisfy `schema::is_ident(name)`, must NOT contain `"__"`, and must NOT
//!     appear in `forbidden_names` (reserved/canonical/surface keywords or colliding
//!     `[properties.*]` / `[exprs.*]` / `[effects.*]` names); else `DeclErrorKind::Schema`.
//!   - Duplicate macro names in `definitions` return `DeclErrorKind::Schema`.
//!   - `params: Vec<PropertyParam>` reuses `ast::PropertyParam`. Each param name must satisfy
//!     `is_ident`, be unique within the macro, and have a type in
//!     [`STEP_MACRO_VALID_PARAM_TYPES`] (matching `[effects.*]` / `[properties.*]`); else
//!     `DeclErrorKind::Schema`.
//!   - `distinct_params: Vec<(String, String)>`: every referenced param name must exist in
//!     `params`; else `DeclErrorKind::Schema`.
//!   - `steps: Vec<StepMacroStepTemplate>` must be non-empty; else `DeclErrorKind::Schema`.
//!     Each entry has:
//!     - `suffix`: must satisfy `is_ident`, must NOT contain `"__"`, and be unique within its
//!       macro (`DeclErrorKind::Schema`).
//!     - `body`: either [`StepMacroStepBody::Leaf`] (non-empty clause template string) or
//!       [`StepMacroStepBody::MacroCall`] (nested call to another `[steps.<target>]`).
//!     - `role`: [`StepMacroRole::User`] (default, `"user"`) or [`StepMacroRole::Synthetic`]
//!       (`"synthetic"`), matching `#421` `meta_origin_spec.rs` `[Q1]`.
//!
//! - **`[Q3]` Placeholders, unused params, and template hygiene**:
//!   - Every `{placeholder}` appearing in a leaf `clauses` template or a nested `MacroCall` arg
//!     must be declared in the enclosing macro's `params`; else `DeclErrorKind::Schema`.
//!   - Malformed placeholders (unclosed `{`, nested `{`, empty `{}`) or unmatched `()` / `[]`
//!     return `DeclErrorKind::Schema`.
//!   - Every declared param in `params` must be referenced by at least one `{placeholder}` in
//!     at least one step template; else `DeclErrorKind::Schema` (prevents forgotten braces).
//!
//! - **`[Q4]` Cycle detection, static arity, and nesting depth**:
//!   - Every `MacroCall.target` must name a declared macro in `definitions`
//!     (`DeclErrorKind::Schema`).
//!   - A nested `MacroCall`'s `args.len()` must match `target.params.len()`
//!     (`DeclErrorKind::Schema`).
//!   - Direct (`a -> a`) or mutual (`a -> b -> a`) recursion returns `DeclErrorKind::Schema`
//!     ("cyclic step macro reference").
//!   - Static nesting depth is `0` for a macro with only `Leaf` steps and
//!     `1 + max(depth(target))` otherwise. Exceeding `limits.max_step_macro_depth` returns
//!     `DeclErrorKind::Limit`.
//!
//! - **`[Q5]` Capture-avoiding expansion, `expr` precedence preservation & step naming**:
//!   - `request.call_label` must satisfy `is_ident` and must NOT contain `"__"`; else
//!     `DeclErrorKind::Spec`.
//!   - Unknown `request.macro_name` or arity mismatch (`args.len() != params.len()`) returns
//!     `DeclErrorKind::Spec`.
//!   - Top-level leaf step label is `<call_label>_<suffix>`. Nested macro calls append the
//!     intermediate suffix (`<prefix>_<suffix>`) so nested leaves become
//!     `<call_label>_<outer_suffix>_<inner_suffix>`.
//!   - Any expanded label colliding with `request.existing_step_labels` or with another
//!     expanded label in the same call returns `DeclErrorKind::Spec`.
//!   - Capture-avoiding order: each leaf `clauses` template is **first** alpha-renamed via
//!     `schema::alpha_rename_template(&clauses, alloc_fresh)` so `forall`/`exists`/`count`
//!     bound variables cannot capture caller identifiers, and **then** `{placeholder}` tokens
//!     are replaced in a single left-to-right pass (never re-scanning substituted values).
//!   - **`expr` precedence preservation**: when expanding any macro (top-level OR nested
//!     `MacroCall`), every `param.kind == "expr"` substituted value MUST be parenthesized as
//!     `({val})` unless it is already enclosed by a single balanced outer `(...)` pair spanning
//!     the full string (determined by a paren-depth scan: e.g. `"a or b"` -> `"(a or b)"`,
//!     `"(a) or (b)"` -> `"((a) or (b))"`, `"(a or b)"` -> `"(a or b)"`,
//!     `"p.active"` -> `"(p.active)"`). Applies to both leaf `clauses` and nested `MacroCall`
//!     `args`.
//!   - Nested `MacroCall.args` are substituted in a single left-to-right pass before recursing
//!     into the target macro (whose own typed argument validation, `distinct_params`, and
//!     `max_step_macro_depth` are also enforced). When targeting a parameter with
//!     `kind == "state_or_flag"`, outer `state_or_flag` placeholders preserve their validated
//!     typed source representation (`[Q5b]`).
//!
//! - **`[Q5b]` Typed argument validation & built-in syntactic hygiene**:
//!   - [`StepMacroPlanner::expand_call_validated`] validates every argument at every level
//!     (top-level AND nested `MacroCall` after outer arg substitution) before substitution
//!     or emission:
//!     1. Trim each arg; reject empty args (`DeclErrorKind::Spec`).
//!     2. Apply built-in fail-closed syntactic hygiene by `param.kind` **before** calling
//!        `validate_arg`:
//!        - `"state" | "record" | "role" | "user" | "map" | "set" | "struct" | "queue" | "bag"`:
//!          must satisfy `schema::is_ident(trimmed)` (rejects whitespace, operators, and clause
//!          injection such as `"a set bad"` with `DeclErrorKind::Spec`).
//!        - `"flag" | "int" | "enum" | "pool"`: must be a valid ident or balanced bracket/dot
//!          slot ref (`ident`, `a.b`, `p[k]`, `p[k].f`) with no whitespace outside `[...]` and
//!          no `"__"` outside `[...]` (rejects `"a set bad"` and unbalanced brackets with
//!          `DeclErrorKind::Spec`).
//!        - `"state_or_flag"`: must be `state:<ident>`, `flag:<ident>`, `<ident>`, or a valid
//!          balanced slot ref with no whitespace outside `[...]` (`DeclErrorKind::Spec`).
//!        - `"expr"`: must be non-empty and contain no ASCII control chars (`\n`, `\r`, `\0`,
//!          etc.; `DeclErrorKind::Spec`).
//!     3. Call `validate_arg(&def.name, param, trimmed)?` and propagate any `Err` immediately
//!        before substitution/emission.
//!     4. For `param.kind == "expr"`, apply outer-paren wrapping (`[Q5]`).
//!     5. Run `distinct_params` (`[Q6]`) on the validated substitution strings (so e.g.
//!        `state:idle` and `idle` both resolving to `(state == idle)` are caught as identical,
//!        and `(a or b)` matches `a or b`).
//!     6. When expanding a nested `MacroCall`, any argument position whose target macro
//!        parameter has `kind == "state_or_flag"` MUST substitute outer `state_or_flag`
//!        placeholders with their validated typed source representation (`trimmed`, e.g.
//!        `"state:ready"`, `"flag:f"`, `"ready"`, or slot ref) rather than the leaf-rendered
//!        predicate (`"(state == ready)"`), so nested `state_or_flag -> state_or_flag`
//!        forwarding (to arbitrary depth) passes syntax & type validation. Leaf `clauses`,
//!        `distinct_params` checks (`[Q6]`), and nested `MacroCall` arguments targeting any
//!        non-`state_or_flag` parameter (such as `expr` or `flag`) continue to substitute the
//!        validator-rendered value (`"(state == ready)"`, `"f"`, or parenthesized `expr`).
//!   - [`StepMacroPlanner::expand_call`] delegates to `expand_call_validated` with a
//!     pass-through `validate_arg` (`|_, _, raw| Ok(raw.to_string())`), so standalone callers
//!     still receive built-in syntactic hygiene and `expr` parenthesization. Host parsers with
//!     a declaration environment MUST call `expand_call_validated` backed by
//!     `expr::validate_macro_args`.
//!
//! - **`[Q5c]` Argument-independent label pre-planning (`seq_stubs`)**:
//!   - [`StepMacroPlanner::plan_call_labels`] returns `(expanded_label, source_macros)` per
//!     leaf step in exact expansion order, matching `expand_call` / `expand_call_validated`.
//!   - Validates `sequence_enabled`, `call_label`, unknown macro, arity, cycle (`Schema`),
//!     depth (`Limit`), label collisions (`Spec`), and `max_expanded_steps_per_sequence`
//!     (`Limit`) **without** validating, checking `distinct_params`, or substituting argument
//!     values (allowing `parser.rs` to build `seq_stubs` before `parse_env` exists).
//!
//! - **`[Q6]` Whitespace-canonicalized `distinct_params` check**:
//!   - Mirrors `expr.rs::validate_macro_args`: for each `(p1, p2)` in `distinct_params`, both
//!     argument strings are tokenized with `schema::tokenize_expr`, balanced outer `(...)`
//!     wrappers enclosing the full token stream are repeatedly stripped, and integer tokens
//!     are normalized via `i64::parse` to decimal strings (falling back to raw token text on
//!     overflow).
//!   - Two arguments are considered identical iff their canonical `Vec<(TokKind, String)>`
//!     streams match (invariant to whitespace, redundant outer parens, and leading zeros on
//!     integers). Equal canonical args return `DeclErrorKind::Spec`.
//!   - Invalid syntax in a `distinct_params` argument (e.g. lexer error from `tokenize_expr`)
//!     returns `DeclErrorKind::Spec`.
//!
//! - **`[Q7]` Linkage metadata (`x.meta.group` / `x.meta.role`) aligned with `#421`**:
//!   - Every expanded leaf step carries:
//!     - `group_id`: `"step_macro:<sequence_name>:<top_call_label>"` (always uses the
//!       top-level call label so nested macro expansions audit together under one macro call
//!       group; matches `#421` `^[A-Za-z0-9][A-Za-z0-9._:/-]*$`).
//!     - `role`: the leaf template's [`StepMacroRole`] (`"user"` or `"synthetic"`, matching
//!       `#421` `meta_origin_spec.rs` `[Q1]`). If an enclosing `MacroCall` specifies
//!       [`StepMacroRole::Synthetic`], it overrides nested leaves to `Synthetic`.
//!     - `origin`: [`SequenceOriginMeta`] populated with `source_file`, `source_line`,
//!       `group_id: Some(group_id)`, `synthetic_role: Some(role.as_str().to_string())`, and
//!       `frontend_origin`.
//!     - `source_macros`: first-seen deduplicated list of macro names exercised to emit that
//!       leaf step (top-level macro first, followed by nested target macros in call order).
//!   - Metadata is purely informational and MUST NOT change expanded `clauses` or solver
//!     semantics.
//!
//! - **`[Q8]` Limit enforcement (`DeclErrorKind::Limit`)**:
//!   - `definitions.len() > limits.max_step_macros` -> `DeclErrorKind::Limit`.
//!   - `def.steps.len() > limits.max_steps_per_macro` -> `DeclErrorKind::Limit`.
//!   - Static or dynamic nesting depth `> limits.max_step_macro_depth` ->
//!     `DeclErrorKind::Limit`.
//!   - Checked sum `existing_step_labels.len() + expanded_steps.len()` overflowing or
//!     exceeding `limits.max_expanded_steps_per_sequence` -> `DeclErrorKind::Limit`.
//!   - **Expansion byte budget** ([`MAX_STEP_MACRO_EXPANDED_BYTES`], `1024 * 1024` = 1 MiB):
//!     every single `substitute_placeholders` output (for both leaf `clauses` and nested
//!     `MacroCall` `args`) AND the cumulative bytes of emitted leaf `clauses` across one
//!     `expand_call` / `expand_call_validated` invocation MUST stay
//!     `<= MAX_STEP_MACRO_EXPANDED_BYTES`. Each literal or substituted slice length MUST be
//!     checked with `checked_add` **before** appending; overflowing or exceeding the budget
//!     MUST return `Err(DeclErrorKind::Limit)` immediately without allocating the oversized
//!     string.
//!
//! - **`[Q9]` Error taxonomy & CLI exit code**:
//!   - Definition validation errors return `DeclErrorKind::Schema` (or `Limit`).
//!   - Call expansion errors return `DeclErrorKind::Spec` (or `Limit`; defensive cycle check
//!     if an unvalidated cyclic slice is passed directly to `expand_call` returns `Schema`).
//!   - All map to CLI exit code `2` (fail closed; no silent drop or fallback).
//!
//! - **`[Q10]` `domain check` observability gate contract**:
//!   - Only `own_step_macros` declared in the current `.toml` schema (deduplicated in
//!     first-seen order) are gated; inherited macros are checked on their parent schema.
//!   - A passing example exercises macro `m` iff `ex.passed == true`,
//!     `ex.expect != "SPEC ERROR"`, and `ex.used_step_macros` contains `m`.
//!   - A probe result observes `m` iff:
//!     - `probe.macro_name == m`,
//!     - `probe.example_name` matches a passing non-`SPEC ERROR` example exercising `m`,
//!     - `probe.original_expect == ex.expect`, and
//!     - `(probe.original_expect == "VERIFIED" && probe.mutated_status == "VIOLATION") ||`
//!       `(probe.original_expect == "VIOLATION" && probe.mutated_status == "VERIFIED")`.
//!   - Both [`StepMacroProbeKind::Drop`] and [`StepMacroProbeKind::Mutate`] are accepted
//!     observability probes; `VACUOUS`, `INCONCLUSIVE`, `SPEC ERROR`, or unchanged statuses
//!     do NOT satisfy the flip requirement.
//!   - Unexercised macros fail with [`StepMacroGateFailureKind::Unexercised`]; exercised
//!     macros without any `VERIFIED <-> VIOLATION` flip fail with
//!     [`StepMacroGateFailureKind::Unobservable`].
//!   - Empty `own_step_macros` returns `passed: true` with zero failures (no-op for existing
//!     templates without `[steps.*]`).
//!
//! - **`[Q11]` Phase C template & `decl_meta` scope**:
//!   - Phase A does NOT edit `ast.rs`, `schema.rs`, `parser.rs`, `decl.rs`, `decl_meta.rs`,
//!     `db_migration.toml`, or `cluster.toml`.
//!   - Phase C wires `decl_meta.rs` sequence-step reachability (deferred from `#422` #44/#45)
//!     together with `[steps.*]` macro group/role linkage, and adds representative `[steps.*]`
//!     macros + `[[examples]]` to `db_migration.toml` and `cluster.toml`.
//!
//! - **`[Q12]` Phase A/B/C isolation**:
//!   - Phase A freezes `step_macro_spec.rs`, `step_macro_impl.rs` (empty `todo!()` stubs),
//!     `tests/step_macro_conformance.rs`, `lib.rs` module exports, and `bodd.toml`.
//!   - Phase B implements `step_macro_impl.rs` in a fresh context against frozen spec/tests.
//!   - Phase C integrates into the host crates and templates per the table below.
//!
//! ## Phase C Host Wiring Table (Reference for Integration Phase)
//!
//! | Host site | Trigger / Hook | Boundary call / Change | Contract / Ordering |
//! | --- | --- | --- | --- |
//! | `crates/xiryu-decl-ir/src/ast.rs` | AST & schema structs | Add `StepMacro` fields (`step_macros`, `own_step_macros`) to `DeclarativeSchema`, `used_step_macros` to `DeclarativeSpec`, and `max_step_macros` / `max_steps_per_macro` / `max_step_macro_depth` to `LimitsConfig` | Default limits from `step_macro_spec`; zero impact on existing schemas without `[steps]` |
//! | `crates/xiryu-decl-ir/src/schema.rs` | `read_raw_toml_merged` & `load_declarative_schema_from_source` | Allow top-level `[steps]` table; merge per-macro on `extends` (never inherit `own_step_macros`); validate via `StepMacroPlanner::validate_definitions` | Fail closed with `DeclErrorKind::Schema` / `Limit` (exit 2) |
//! | `crates/xiryu-decl-ir/src/parser.rs` | Inside `sequence <name> { ... }` block | Expand step macro call via `StepMacroPlanner::expand_call`, lower each [`ExpandedStepEntry`] into `SequenceStepDef` with `origin`, record `used_step_macros` | Preserve alpha-renamed bound vars, check `max_sequence_steps` & `max_transitions`, reject PC writes |
//! | `src/decl.rs` | `domain check` declarative gate | Track `used_step_macros` across passing non-`SPEC ERROR` examples, run `Drop`/`Mutate` probe per `own_step_macros`, evaluate via `StepMacroPlanner::evaluate_observability` | Fail closed if any own macro is unexercised or fails to flip `VERIFIED <-> VIOLATION` |
//! | `src/decl/metadata.rs` | Domain metadata JSON | Export `own_step_macros` (alongside `own_expr_macros` / `own_effect_macros`) | Additive field only |
//! | `src/decl_meta.rs` | Reachability check (~L2310, ~L2347) & mutation target generation | **Deferred from `#422` (#44/#45)**: switch `decl_spec.actions` iteration to `decl_spec.effective_action_entries()` so sequence steps count toward reachability/dead-action audit; map `SequenceOriginMeta` (`group_id` -> `x.meta.group`, `synthetic_role` -> `x.meta.role`) into `MetaTargetRecord` for `meta_origin_spec` filtering/grouping | Default `include_synthetic = false`; audit expanded macro steps under `step_macro:<seq>:<call_label>` |
//! | `xiryu-forge/declarative_templates/db_migration.toml` | Built-in template | Add representative `[steps.*]` macro(s) (e.g. expand -> backfill -> contract) with `VERIFIED` and `VIOLATION` `[[examples]]` | Must pass `xiryu domain check db_migration` including observability flip gate |
//! | `xiryu-forge/declarative_templates/cluster.toml` | Built-in template | Add representative `[steps.*]` macro(s) (e.g. drain -> upgrade -> rejoin) with `VERIFIED` and `VIOLATION` `[[examples]]` | Must pass `xiryu domain check cluster` including observability flip gate |
//! | Docs / skills / README / goldens | Phase C completion | Update `docs/declarative-dsfl.en.md`, `docs/domain-dsl.ja.md`, `skills/xiryu/{SKILL.md,references/domain-dsl.md}`, `README{,.ja}.md`, and `tests/golden/` if output changes | Run smoke suite (`test_skill_contract`, `test_cli_coverage`) and verify documented verdicts/exit codes |

use std::collections::HashSet;

use crate::ast::{DeclError, PropertyParam};
use crate::sequence_spec::{SequenceOriginMeta, DEFAULT_MAX_SEQUENCE_STEPS};

/// Default `limits.max_step_macros` (`[Q1]`).
pub const DEFAULT_MAX_STEP_MACROS: usize = 32;

/// Default `limits.max_steps_per_macro` (`[Q1]`).
pub const DEFAULT_MAX_STEPS_PER_MACRO: usize = 16;

/// Default `limits.max_step_macro_depth` (`[Q1]`, `[Q4]`).
pub const DEFAULT_MAX_STEP_MACRO_DEPTH: usize = 4;

/// Maximum expanded bytes allowed per single `substitute_placeholders` output (leaf `clauses`
/// or nested `MacroCall` arg) and cumulatively across emitted leaf `clauses` in one expansion
/// (`[Q8]`).
pub const MAX_STEP_MACRO_EXPANDED_BYTES: usize = 1024 * 1024;

/// Prefix for `#421`-compatible `x.meta.group` IDs emitted for expanded macro steps (`[Q7]`).
pub const STEP_MACRO_GROUP_PREFIX: &str = "step_macro";

/// Allowed parameter types for `[steps.<macro>].params`, matching `[effects.*]` / `[properties.*]` (`[Q2]`).
pub const STEP_MACRO_VALID_PARAM_TYPES: &[&str] = &[
    "state",
    "flag",
    "int",
    "enum",
    "enum_value",
    "record",
    "role",
    "user",
    "expr",
    "state_or_flag",
    "pool",
    "queue",
    "bag",
    "map",
    "set",
    "struct",
];

/// Role metadata attached to each expanded step, aligned with `#421` `x.meta.role` (`[Q2]`, `[Q7]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default)]
pub enum StepMacroRole {
    #[default]
    User,
    Synthetic,
}

impl StepMacroRole {
    /// Exact lowercase ASCII string matching `meta_origin_spec.rs` `[Q1]`.
    pub fn as_str(self) -> &'static str {
        match self {
            StepMacroRole::User => "user",
            StepMacroRole::Synthetic => "synthetic",
        }
    }
}

/// Body of one template step inside a `[steps.<macro>]` definition (`[Q2]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StepMacroStepBody {
    /// Leaf transition clause template string (e.g. `"when not {done} set {done}"`).
    Leaf { clauses: String },
    /// Nested invocation of another `[steps.<target>]` macro.
    MacroCall { target: String, args: Vec<String> },
}

/// One named step template inside a [`StepMacroDef`] (`[Q2]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StepMacroStepTemplate {
    pub suffix: String,
    pub body: StepMacroStepBody,
    pub role: StepMacroRole,
}

/// Declarative `[steps.<macro>]` definition (`[Q2]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StepMacroDef {
    pub name: String,
    pub params: Vec<PropertyParam>,
    pub distinct_params: Vec<(String, String)>,
    pub steps: Vec<StepMacroStepTemplate>,
}

/// Resource limits governing `[steps.*]` validation and expansion (`[Q1]`, `[Q8]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct StepMacroLimits {
    pub max_step_macros: usize,
    pub max_steps_per_macro: usize,
    pub max_step_macro_depth: usize,
    pub max_expanded_steps_per_sequence: usize,
}

impl Default for StepMacroLimits {
    fn default() -> Self {
        Self {
            max_step_macros: DEFAULT_MAX_STEP_MACROS,
            max_steps_per_macro: DEFAULT_MAX_STEPS_PER_MACRO,
            max_step_macro_depth: DEFAULT_MAX_STEP_MACRO_DEPTH,
            max_expanded_steps_per_sequence: DEFAULT_MAX_SEQUENCE_STEPS,
        }
    }
}

/// Input to [`StepMacroPlanner::validate_definitions`] (`[Q2]`–`[Q4]`, `[Q8]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StepMacroDefValidationInput {
    pub definitions: Vec<StepMacroDef>,
    /// Reserved, canonical, surface keywords, and colliding macro names from other sections.
    pub forbidden_names: HashSet<String>,
    pub limits: StepMacroLimits,
}

/// Call-site input to [`StepMacroPlanner::expand_call`] (`[Q1]`, `[Q5]`–`[Q8]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StepMacroCallRequest {
    pub sequence_name: String,
    pub call_label: String,
    pub macro_name: String,
    pub args: Vec<String>,
    /// Must reflect `features.sequences` at the call site (`[Q1]`).
    pub sequence_enabled: bool,
    /// Existing step labels already declared in the target sequence (collision check, `[Q5]`).
    pub existing_step_labels: HashSet<String>,
    pub source_file: Option<String>,
    pub source_line: Option<usize>,
    pub frontend_origin: Option<String>,
}

/// One expanded leaf step emitted by [`StepMacroPlanner::expand_call`] (`[Q5]`, `[Q7]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExpandedStepEntry {
    /// Expanded step label (`<call_label>_<suffix>` or nested `<call_label>_<outer>_<inner>`).
    pub label: String,
    /// Alpha-renamed, placeholder-substituted clause string ready for `sequence` step parsing.
    pub clauses: String,
    /// `#421`-compatible group ID: `"step_macro:<sequence_name>:<top_call_label>"`.
    pub group_id: String,
    /// `#421`-compatible role (`"user"` or `"synthetic"`).
    pub role: StepMacroRole,
    /// Populated `SequenceOriginMeta` linking this step back to its macro call group.
    pub origin: SequenceOriginMeta,
    /// First-seen deduplicated macro names exercised to produce this leaf step.
    pub source_macros: Vec<String>,
}

/// Output of [`StepMacroPlanner::expand_call`] (`[Q5]`, `[Q7]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StepMacroExpansion {
    /// Expanded leaf steps in deterministic declaration order.
    pub steps: Vec<ExpandedStepEntry>,
    /// First-seen deduplicated macro names invoked during expansion (top-level + nested).
    pub used_macros: Vec<String>,
}

/// Kind of observability probe executed by `domain check` for an own `[steps.*]` macro (`[Q10]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum StepMacroProbeKind {
    Drop,
    Mutate,
}

/// Outcome summary of one `[[examples]]` run passed to the observability gate (`[Q10]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StepMacroExampleSummary {
    pub name: String,
    pub expect: String,
    pub passed: bool,
    pub used_step_macros: Vec<String>,
}

/// Verdict produced when dropping or mutating one `[steps.*]` macro on one example (`[Q10]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StepMacroProbeResult {
    pub example_name: String,
    pub macro_name: String,
    pub probe_kind: StepMacroProbeKind,
    pub original_expect: String,
    pub mutated_status: String,
}

/// Input to [`StepMacroPlanner::evaluate_observability`] (`[Q10]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StepMacroObservabilityInput {
    pub own_step_macros: Vec<String>,
    pub examples: Vec<StepMacroExampleSummary>,
    pub probes: Vec<StepMacroProbeResult>,
}

/// Failure classification returned by the `[steps.*]` observability gate (`[Q10]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum StepMacroGateFailureKind {
    Unexercised,
    Unobservable,
}

/// One failing macro entry in [`StepMacroGateReport`] (`[Q10]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StepMacroGateFailure {
    pub macro_name: String,
    pub kind: StepMacroGateFailureKind,
    pub detail: String,
}

/// Output of [`StepMacroPlanner::evaluate_observability`] (`[Q10]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StepMacroGateReport {
    pub passed: bool,
    pub checked_macros: Vec<String>,
    pub failures: Vec<StepMacroGateFailure>,
}

/// Pure, zero-I/O contract for `[steps.<macro>]` schema validation, capture-avoiding
/// multi-step expansion, `#421`-compatible linkage metadata, and `domain check` observability.
pub trait StepMacroPlanner {
    /// Validate a schema's `[steps.*]` definitions (`[Q1]`–`[Q4]`, `[Q8]`, `[Q9]`).
    ///
    /// Postconditions:
    /// - `definitions.len() > limits.max_step_macros` returns `Err(DeclErrorKind::Limit)`.
    /// - Duplicate macro names, invalid macro/param/suffix names (`!is_ident` or containing
    ///   `"__"`), names in `forbidden_names`, invalid param types, duplicate param names,
    ///   `distinct_params` referencing unknown params, empty `steps`, duplicate `suffix`es,
    ///   or empty leaf `clauses` return `Err(DeclErrorKind::Schema)`.
    /// - Undeclared `{placeholder}`, malformed brace syntax, unmatched `()`/`[]`, or unused
    ///   declared parameters return `Err(DeclErrorKind::Schema)`.
    /// - Nested `MacroCall` with unknown `target`, arity mismatch, or self/mutual cycle
    ///   returns `Err(DeclErrorKind::Schema)`.
    /// - `def.steps.len() > limits.max_steps_per_macro` or static nesting depth
    ///   `> limits.max_step_macro_depth` returns `Err(DeclErrorKind::Limit)`.
    fn validate_definitions(
        &self,
        input: &StepMacroDefValidationInput,
    ) -> Result<(), DeclError>;

    /// Expand one `[steps.*]` call inside `sequence <name> { ... }` into named leaf steps
    /// with caller-supplied typed argument validation (`[Q1]`, `[Q5]`, `[Q5b]`, `[Q6]`–`[Q9]`).
    ///
    /// Host parsers with a declaration environment MUST call this method backed by
    /// `expr::validate_macro_args`.
    ///
    /// Postconditions:
    /// - `!request.sequence_enabled` returns `Err(DeclErrorKind::Spec)`.
    /// - Invalid `request.call_label` (`!is_ident` or containing `"__"`), unknown
    ///   `request.macro_name`, or arity mismatch returns `Err(DeclErrorKind::Spec)`.
    /// - At every level (top-level and nested `MacroCall` after outer arg substitution):
    ///   trims each arg and rejects empty args, applies built-in fail-closed syntactic hygiene
    ///   by `param.kind` (returning `Err(DeclErrorKind::Spec)` on violation), invokes
    ///   `validate_arg(&def.name, param, trimmed)?` and propagates any `Err` immediately before
    ///   substitution/emission, wraps `param.kind == "expr"` values in `(...)` unless already
    ///   enclosed by a single balanced outer `(...)` pair spanning the full string, and runs
    ///   `distinct_params` (`[Q6]`) on the validated substitution strings.
    /// - When expanding a nested `MacroCall`, arguments targeting a parameter with
    ///   `kind == "state_or_flag"` substitute outer `state_or_flag` placeholders with their
    ///   validated typed source representation (`trimmed`), while leaf `clauses`,
    ///   `distinct_params`, and nested arguments targeting non-`state_or_flag` parameters
    ///   (such as `expr` or `flag`) continue to substitute the validator-rendered value (`[Q5b]`).
    /// - Expanded step label colliding with `request.existing_step_labels` or another expanded
    ///   label in the same call returns `Err(DeclErrorKind::Spec)`.
    /// - Unvalidated cycle in `definitions` returns `Err(DeclErrorKind::Schema)`.
    /// - Nesting depth `> limits.max_step_macro_depth`, or checked sum
    ///   `existing_step_labels.len() + expanded_steps.len() > limits.max_expanded_steps_per_sequence`,
    ///   returns `Err(DeclErrorKind::Limit)`.
    /// - Every single `substitute_placeholders` output (for both leaf `clauses` and nested
    ///   `MacroCall` `args`) AND the cumulative bytes of emitted leaf `clauses` in one
    ///   expansion MUST stay `<= MAX_STEP_MACRO_EXPANDED_BYTES`, checked **before** appending
    ///   each literal/substituted slice via `checked_add`; overflowing or exceeding it returns
    ///   `Err(DeclErrorKind::Limit)` immediately without allocating the oversized string (`[Q8]`).
    /// - Each leaf `clauses` template is alpha-renamed with `alloc_fresh` **before**
    ///   single-pass `{placeholder}` substitution so bound vars cannot capture caller names.
    /// - Every emitted [`ExpandedStepEntry`] sets `group_id` to
    ///   `"step_macro:<sequence_name>:<top_call_label>"` and populates `origin` (`[Q7]`).
    fn expand_call_validated(
        &self,
        definitions: &[StepMacroDef],
        request: &StepMacroCallRequest,
        limits: &StepMacroLimits,
        alloc_fresh: &mut dyn FnMut() -> String,
        validate_arg: &mut dyn FnMut(&str, &PropertyParam, &str) -> Result<String, DeclError>,
    ) -> Result<StepMacroExpansion, DeclError>;

    /// Expand one `[steps.*]` call inside `sequence <name> { ... }` into named leaf steps
    /// (`[Q1]`, `[Q5]`, `[Q5b]`, `[Q6]`–`[Q9]`).
    ///
    /// Delegates to [`StepMacroPlanner::expand_call_validated`] with a pass-through
    /// `validate_arg` (`|_, _, raw| Ok(raw.to_string())`), so standalone callers still receive
    /// built-in syntactic hygiene (`[Q5b]`) and `expr` outer-paren wrapping (`[Q5]`). Host
    /// parsers with a declaration environment MUST call `expand_call_validated` backed by
    /// `expr::validate_macro_args`.
    fn expand_call(
        &self,
        definitions: &[StepMacroDef],
        request: &StepMacroCallRequest,
        limits: &StepMacroLimits,
        alloc_fresh: &mut dyn FnMut() -> String,
    ) -> Result<StepMacroExpansion, DeclError>;

    /// Pre-plan `(expanded_label, source_macros)` per leaf step in exact expansion order
    /// without validating, checking `distinct_params`, or substituting argument values (`[Q5c]`).
    ///
    /// Allows `parser.rs` to build `seq_stubs` before `parse_env` exists while still enforcing
    /// `sequence_enabled`, `call_label`, unknown macro, arity (`Spec`), cycle (`Schema`), depth
    /// (`Limit`), label collisions (`Spec`), and `max_expanded_steps_per_sequence` (`Limit`).
    fn plan_call_labels(
        &self,
        definitions: &[StepMacroDef],
        request: &StepMacroCallRequest,
        limits: &StepMacroLimits,
    ) -> Result<Vec<(String, Vec<String>)>, DeclError>;

    /// Evaluate the `domain check` observability gate over `own_step_macros` (`[Q10]`).
    ///
    /// Postconditions:
    /// - Deduplicates `own_step_macros` preserving first-seen order into `checked_macros`.
    /// - Empty `own_step_macros` returns `passed: true`, empty `checked_macros`, empty
    ///   `failures`.
    /// - Each macro must be exercised by at least one passing example with
    ///   `expect != "SPEC ERROR"` (else [`StepMacroGateFailureKind::Unexercised`]) AND have
    ///   at least one matching [`StepMacroProbeResult`] flipping `VERIFIED <-> VIOLATION`
    ///   (else [`StepMacroGateFailureKind::Unobservable`]).
    /// - `passed == failures.is_empty()`.
    fn evaluate_observability(
        &self,
        input: &StepMacroObservabilityInput,
    ) -> StepMacroGateReport;
}
