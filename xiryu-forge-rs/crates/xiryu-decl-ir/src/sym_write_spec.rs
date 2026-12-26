//! Persistent BoDD Phase A boundary for declarative DSFL symbolic writes (Issue #399).
//!
//! Covers approved decisions `[Q1]`–`[Q5]`:
//! - `[Q1]`: `action` effects (`=>` / `do`), structured clauses (`set`/`clear`/`inc`/`dec`/`reset`),
//!   `set` clauses (`insert`/`remove`), and `havoc`. (`raw_trans` and `next.` inside indices are
//!   rejected outside this planner.)
//! - `[Q2]`: Per-cell conditional framing metadata (`SymWriteTarget`) attached to `ActionDef` so
//!   Path A (`xiryu-decl-xry`) and Path B (`xiryu-decl-semantics`) lower frames independently.
//! - `[Q3]`: Aliasing/conflict policy (dedup identical `(axes, cells)` only for `DoOrArrowExpr`;
//!   allow disjoint cell sets; reject concrete/symbolic overlap, distinct symbolic overlap, and
//!   structured/havoc overlap with `DeclErrorKind::Spec`).
//! - `[Q4]`: Index variables are evaluated in pre-state; `inc`/`dec` emit pre-state bounds guards.
//! - `[Q5]`: Action-level frame expansion budget `MAX_SYM_WRITE_FRAME_TERMS` (`DeclErrorKind::Limit`).

use std::collections::HashMap;

use crate::ast::{BoolExpr, DeclError, SymLookup, SymWriteTarget};

/// Structured transition/action clause kinds that accept a symbolic target (`[Q1]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum SymWriteClauseKind {
    Set,
    Clear,
    Inc,
    Dec,
    Reset,
    Insert,
    Remove,
    Havoc,
}

/// Origin of a symbolic write inside a single action (`[Q3]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum SymWriteOrigin {
    /// `set`, `clear`, `inc`, `dec`, `reset`, `insert`, or `remove`.
    StructuredClause,
    /// `next.<sym_target>` inside a `do` clause or `action: g => e` effect.
    DoOrArrowExpr,
    /// `havoc <sym_target>`.
    HavocClause,
}

/// One symbolic write collected while compiling a single action.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SymWriteRecord {
    pub target: SymWriteTarget,
    pub origin: SymWriteOrigin,
}

/// Input to [`SymWritePlanner::validate_and_plan`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SymWriteValidationInput {
    pub action_label: String,
    /// Concrete cell `domain_name`s explicitly modified by the same action.
    pub concrete_modified_cells: Vec<String>,
    /// Symbolic writes collected in declaration/encounter order.
    pub writes: Vec<SymWriteRecord>,
    /// Mapping from cell `domain_name` to lowered `.xry` variable name.
    pub domain_to_xry: HashMap<String, String>,
}

/// Validated, deduplicated symbolic write plan for one action.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SymWritePlan {
    /// Deduplicated symbolic write targets in first-seen order.
    pub sym_writes: Vec<SymWriteTarget>,
    /// Sorted, deduplicated `.xry` variable names covering every cell referenced
    /// by `sym_writes` (added to `ActionDef::modified` so `.xry` omits unconditional
    /// concrete framing for those cells and relies on `sym_writes` conditional framing).
    pub extra_modified_xry: Vec<String>,
}

/// Lowered IR pieces for one structured symbolic write clause.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledSymClause {
    pub guard_parts: Vec<BoolExpr>,
    pub eff_parts: Vec<BoolExpr>,
    pub target: SymWriteTarget,
}

/// Contract for validating, deduplicating, budgeting, and lowering symbolic writes.
///
/// Zero I/O: all inputs are pure AST/metadata values and errors map cleanly to
/// `DeclErrorKind::Spec` or `DeclErrorKind::Limit`.
pub trait SymWritePlanner {
    /// Validate aliasing/conflicts and frame-term budget for all symbolic writes in one action.
    ///
    /// Preconditions:
    /// - Each `SymWriteTarget` has well-formed row-major `cells` matching the product of `axes`.
    ///
    /// Postconditions:
    /// - `[Q3](c)`: Two writes with equal `(axes, cells)` are deduplicated ONLY when BOTH have
    ///   `SymWriteOrigin::DoOrArrowExpr`.
    /// - `[Q3](d)`: Writes whose unique cell sets are completely disjoint are allowed.
    /// - `[Q3](a)`: Any cell appearing in both `concrete_modified_cells` and any symbolic write
    ///   returns `Err(DeclErrorKind::Spec)`.
    /// - `[Q3](b)`: Any two symbolic writes with overlapping cells whose `(axes, cells)` differ
    ///   return `Err(DeclErrorKind::Spec)`.
    /// - `[Q3]`: Any two symbolic writes with overlapping cells where either has
    ///   `StructuredClause` or `HavocClause` return `Err(DeclErrorKind::Spec)`.
    /// - `[Q5]`: Total `frame_term_count()` across deduplicated targets must be
    ///   `<= MAX_SYM_WRITE_FRAME_TERMS`; otherwise returns `Err(DeclErrorKind::Limit)`.
    /// - Every cell in the deduplicated targets must exist in `input.domain_to_xry`; otherwise
    ///   returns `Err(DeclErrorKind::Spec)`.
    /// - `sym_writes` preserves first-seen order; `extra_modified_xry` is sorted and deduplicated.
    fn validate_and_plan(&self, input: &SymWriteValidationInput) -> Result<SymWritePlan, DeclError>;

    /// Compile one structured symbolic clause (`set`, `clear`, `inc`, `dec`, `reset`, `insert`,
    /// `remove`, or `havoc`) into pre-state guard parts, next-state effect parts, and a
    /// [`SymWriteTarget`].
    ///
    /// Postconditions:
    /// - `Set` / `Insert`: `guard_parts = []`, `eff_parts = [BoolExpr::SymBoolRef { lookup: next }]`.
    /// - `Clear` / `Remove`: `guard_parts = []`,
    ///   `eff_parts = [BoolExpr::Not(Box::new(BoolExpr::SymBoolRef { lookup: next }))]`.
    /// - `Inc`: requires `bounds = Some((_lo, hi))` (else `DeclErrorKind::Spec`);
    ///   `guard_parts = [SymLookup(pre) < hi]`, `eff_parts = [SymLookup(next) == SymLookup(pre) + 1]`.
    /// - `Dec`: requires `bounds = Some((lo, _hi))` (else `DeclErrorKind::Spec`);
    ///   `guard_parts = [SymLookup(pre) > lo]`, `eff_parts = [SymLookup(next) == SymLookup(pre) - 1]`.
    /// - `Reset`: requires `bounds = Some((lo, hi))` (else `DeclErrorKind::Spec`);
    ///   `rval = if lo <= 0 && 0 <= hi { 0 } else { lo }`;
    ///   `guard_parts = []`, `eff_parts = [SymLookup(next) == rval]`.
    /// - `Havoc`: `guard_parts = []`, `eff_parts = []`.
    /// - All variants preserve `lookup.display`, `lookup.axes`, and `lookup.cells` in `target`.
    fn compile_structured_clause(
        &self,
        kind: SymWriteClauseKind,
        lookup: SymLookup,
        bounds: Option<(i64, i64)>,
    ) -> Result<CompiledSymClause, DeclError>;
}
