//! Persistent BoDD Phase A boundary for Rust native Tier 2 `VerifiedDomain` plugins,
//! direct 2-path 1-step DRAT translation validation (`DeclarativeSpec` Path A vs.
//! source-syntax `BSemantics` Path B), unified command loading, and Tier 2 evidence/assurance
//! disclosure (Issue #423).
//!
//! Zero external dependencies. Distinct from Tier 1 `external_frontend` (`x.frontend.origin`,
//! Issue #421) and from `prove` (`xiryu-tt`, which is NOT extended for domains).
//!
//! All Phase A design decisions are resolved and frozen below:
//!
//! - **`[Q1]` Canonical domain name format**: lowercase ASCII matching `^[a-z][a-z0-9_]*$`
//!   (aligned with `xiryu_decl_ir::schema::is_domain_name`). Invalid names fail closed at
//!   registration with [`VerifiedDomainError::InvalidDomainName`] (CLI exit 2).
//! - **`[Q2]` Source file extension format & matching**: lowercase ASCII starting with `'.'`
//!   and matching `^[.][a-z0-9][a-z0-9._-]*$` (e.g., `".sqlm"`). Empty extension lists or
//!   malformed extensions fail closed with [`VerifiedDomainError::InvalidDomainName`] (exit 2).
//!   Duplicate canonical names fail closed with [`VerifiedDomainError::DuplicateDomain`] and
//!   duplicate extensions (case-insensitive) fail closed with
//!   [`VerifiedDomainError::DuplicateExtension`] (exit 2).
//!   [`VerifiedDomainRegistry::lookup_by_extension`] matches case-insensitively on filename
//!   suffix, selecting the longest matching extension when nested extensions exist.
//! - **`[Q3]` Path A bundle shape (conflict-free with `DeclarativeSpec` evolution)**:
//!   [`VerifiedDomain::lower_to_decl`] returns [`LoweredDomainBundle`] holding
//!   `decl: DeclarativeSpec`, `annotated_dsl: Option<String>`, `domain_names: DomainNames`,
//!   `meta_groups: Vec<DomainMetaGroup>`, `origin_entries: Vec<DomainOriginEntry>`, and
//!   `source_name: String`. Path A `.xry` emission always goes through
//!   `xiryu_decl_xry::emit_xry(&bundle.decl)` followed by `xry_parser::parse_xry_spec`.
//! - **`[Q4]` Strict Path A / Path B isolation & direct 1-step DRAT TV**:
//!   [`VerifiedDomain::build_reference_semantics`] MUST be implemented independently of
//!   [`VerifiedDomain::lower_to_decl`] (zero shared parser, AST, IR, or helpers).
//!   [`VerifiedDomainEngine::compile_and_validate_domain`] runs Path A -> `emit_xry` ->
//!   `parse_xry_spec` and compares DIRECTLY against source-originating Path B [`BSemantics`]
//!   via `tv::validate_translation_for` + `xiryu-kernel`. Fail-closed rules (never falling
//!   back to a single path):
//!   - Path A returning `Schema`/`Spec`/`Annotation`/`Limit` propagates that error (exit 2).
//!   - `emit_xry` output rejected by `parse_xry_spec` returns
//!     [`VerifiedDomainError::DomainMismatch`] (exit 2).
//!   - Path B rejecting a source that Path A accepted returns
//!     [`VerifiedDomainError::DomainMismatch`] (exit 2).
//!   - `tv_out.status == "FAIL"` returns [`VerifiedDomainError::DomainMismatch`] whose
//!     `Display` starts with `"DOMAIN MISMATCH:"` (exit 2).
//!   - `tv_out.status == "NOT_APPLICABLE"` returns [`VerifiedDomainError::TvNotApplicable`]
//!     (exit 2).
//!   - `tv_out.status == "ERROR"` (or any other non-`"PASS"` status) returns
//!     [`VerifiedDomainError::KernelRejected`] (exit 4) when `tv_out.has_rejected()`, else
//!     [`VerifiedDomainError::Solver`] (exit 2).
//! - **`[Q5]` Exit-code contract**:
//!   [`VerifiedDomainError::KernelRejected`] maps to exit code `4`. All other variants
//!   (`InvalidDomainName`, `DuplicateDomain`, `DuplicateExtension`, `UnknownDomain`,
//!   `UnsupportedCommand`, `TierConflict`, `Schema`, `Spec`, `Annotation`, `Limit`,
//!   `DomainMismatch`, `TvNotApplicable`, `Solver`, `Tool`) map to exit code `2`, matching
//!   the repository exit-code table.
//! - **`[Q6]` Tier 2 `Assurance` levels & exact strings**:
//!   - [`Tier2Assurance::NativeDomainTvExplore`] (`key`: `"native_domain_tv_explore"`,
//!     `tag`: `"native_domain+tv+explore"`):
//!     `"native_domain+tv+explore (native domain frontend lowered directly to DeclarativeSpec/.xry and independent source-syntax BSemantics; 1-step DRAT TV passed and explicit-state explore() agreed)"`
//!   - [`Tier2Assurance::NativeDomainTv`] (`key`: `"native_domain_tv"`,
//!     `tag`: `"native_domain+tv"`):
//!     `"native_domain+tv (native domain frontend lowered directly to DeclarativeSpec/.xry and independent source-syntax BSemantics; 1-step DRAT TV passed; explicit-state explore() skipped or over budget)"`
//!   - [`Tier2Assurance::None`] (`key`: `"none"`, `tag`: `"none"`):
//!     `"none (not a verdict)"`
//! - **`[Q7]` Residual correlated-misreading disclosure (`unmodeled`)**:
//!   Even when 1-step DRAT TV passes, both Path A and Path B read the same domain source
//!   language; a shared misunderstanding of the source specification can make both paths
//!   agree on an unintended model. [`VerifiedDomainEngine::apply_tier2_to_unmodeled`] MUST
//!   append:
//!   `"residual correlated-misreading risk between native domain Path A and Path B for <domain> (DRAT TV checks Path A == Path B on the parsed semantics, not against external runtime/specification intent)"`
//!   separated by `"; "` when `base_unmodeled` is non-empty.
//! - **`[Q8]` Tier 1 vs. Tier 2 separation**:
//!   - [`VerifiedDomainEngine::validate_bundle_tier`] rejects any Tier 2 bundle claiming
//!     Tier 1 `x.frontend.origin` (either via `origin_entries` with
//!     `frontend_origin.is_some()` or an annotation line in `annotated_dsl` declaring
//!     `#: x.frontend.origin:`) with [`VerifiedDomainError::TierConflict`] (exit 2).
//!     [`VerifiedDomainEngine::compile_and_validate_domain`] runs this check before
//!     emitting `.xry` or running TV.
//!   - [`VerifiedDomainEngine::attach_tier2_evidence`] is a no-op on non-object JSON. On an
//!     object JSON, it sets `"surface"` to `"native_verified_domain"`, updates
//!     `"shared_frontend"` (if present) to `{"present": false, "component": null,
//!     "shared_by": [], "checked_by_tv": false, "assumption": null}`, inserts/replaces
//!     `"native_domain"` with `{"present": true, "domain": <domain_name>, "assurance":
//!     <level.tag()>, "direct_tv": true, "translation_validated": true, "tv_obligations":
//!     <tv_obligations>, "shared_frontend": false, "correlated_misreading_disclosed": true,
//!     "assumption": "native_domain_correlated_misreading_risk"}`, and when `"stages"` is
//!     present as a JSON object updates frontend stage provenance so native Tier 2 domains and
//!     external Tier 2 plugins do not contradict `shared_frontend.present == false`:
//!     - `stages.parsing` (if an object): sets `"shared_frontend"` to `false`, replaces
//!       `"subject"` `"declarative_schema_and_dsl_spec"` with
//!       `"independent_domain_source_path_a_and_path_b"`, replaces `"component"`
//!       `"xiryu-decl-ir"` with `<domain_name>`, and in `"assumptions"` (if an array) removes
//!       `"shared_declarative_frontend_unproved"` and
//!       `"shared_declarative_frontend_not_covered_by_tv"`, preserves other entries, and
//!       idempotently appends [`NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION`].
//!     - `stages.dsfl_translation` (if an object): replaces `"subject"`
//!       `"post_ir_lowering_path_a_vs_path_b"` with `"independent_source_path_a_vs_path_b"`,
//!       preserves `"status"`, `"evidence_kind"`, `"tv_status"`, and `"obligations_checked"`
//!       untouched, and in `"assumptions"` (if an array) removes
//!       `"shared_declarative_frontend_not_covered_by_tv"` and
//!       `"shared_declarative_frontend_unproved"`, preserves other entries, and idempotently
//!       appends [`NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION`].
//!     - Any other stage object under `"stages"` (e.g., `stages.solver`,
//!       `stages.explicit_search`) whose `"assumptions"` is an array: removes
//!       `"shared_declarative_frontend_unproved"` and
//!       `"shared_declarative_frontend_not_covered_by_tv"` if present, preserving other
//!       entries and fields.
//!     On top-level `"assumptions"`, it removes `"shared_declarative_frontend_unproved"` and
//!     `"shared_declarative_frontend_not_covered_by_tv"` if present and idempotently appends
//!     [`NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION`] (creating the array if missing; leaving
//!     non-array values untouched). It MUST NOT insert `"external_frontend"` or
//!     `"external_frontend_lowering_unproved"`, and leaves `"kernel_certified"` untouched.
//! - **`[Q9]` Unified loader command matrix & `prove --domain` rejection**:
//!   - Supported Tier 2 commands: `Check` (`TvScope::DeclaredHorizon`), `Meta`, `Refine`,
//!     `Diff`, `Structure`, `Capability`, `Ambiguity`, and `Conformance` (all 7 use
//!     `TvScope::IncludeTransitions`, matching `src/cli/fired_spec.rs`).
//!   - `Prove` is unconditionally rejected by [`VerifiedDomainEngine::load_for_command`]
//!     with [`VerifiedDomainError::UnsupportedCommand`] (exit 2) before looking up the
//!     domain, lowering source, or invoking any solver (`xiryu-tt` is NOT extended for
//!     domains).
//!   - Unknown domain names fail closed with [`VerifiedDomainError::UnknownDomain`] (exit 2).
//!   - A domain returning `false` from [`VerifiedDomain::supports_command`] fails closed
//!     with [`VerifiedDomainError::UnsupportedCommand`] (exit 2).
//! - **`[Q10]` Source-level mutant hook (`meta`)**:
//!   [`VerifiedDomain::domain_mutants`] defaults to `Ok(Vec::new())`. Returned
//!   [`DomainMutant`] values carry `id`, `kind`, `label`, `role: MetaRole`,
//!   `group: Option<String>` (aligned with `#421`'s `x.meta.group`), `src: Vec<String>`,
//!   and `mutated_source: String` so Phase C `meta` re-lowers and re-TV-checks each mutant
//!   through the exact same Path A + Path B + DRAT TV pipeline.
//!
//! ## Phase C Host Wiring Table (Reference for Integration Phase)
//!
//! | Host site | Trigger / Hook | Boundary call | Contract / Ordering |
//! | --- | --- | --- | --- |
//! | `src/cli/mod.rs` (`cmd_prove`) | `xiryu prove --domain <native>` | `load_for_command(Prove, ...)` | Reject cleanly with `UnsupportedCommand` (exit 2) without invoking `xiryu-tt` |
//! | `src/cli/fired_spec.rs` | `check`, `meta`, `refine`, `diff`, `structure`, `capability`, `ambiguity`, `conformance` with `--domain` or registered extension | `lookup_by_name` / `lookup_by_extension`, `load_for_command` | Direct 2-path DRAT TV required before any downstream analysis; no single-path fallback |
//! | `src/decl_meta.rs` | `xiryu meta --domain <native>` | `domain.domain_mutants`, `meta_origin_spec` filter/group | Re-lower each `mutated_source` through `compile_and_validate_domain`; default excludes `MetaRole::Synthetic` |
//! | `src/cli/tools.rs` / `src/decl.rs` | Rendering `[xiryu] Assurance:` and `[xiryu] Scope: ...; unmodeled:` | `assurance_line`, `apply_tier2_to_assurance`, `apply_tier2_to_unmodeled` | Disclose `native_domain+tv(+explore)` and residual correlated-misreading risk |
//! | `src/evidence.rs` | Building `xiryu-evidence/v1` JSON and `is_kernel_certified` | `attach_tier2_evidence`; extend `is_kernel_certified` for `surface == "native_verified_domain"` | Check `dsfl_translation.status == "checked"` for `native_verified_domain`; never mix with Tier 1 `external_frontend` |
//! | Native domain crate/module (e.g. Issue #425 `sql_migration`) | Registry bootstrap | `register(Box::new(...))` | Register each Tier 2 domain once with unique canonical name and extensions |

use std::fmt;

use xiryu_decl_ir::DeclarativeSpec;

use crate::cnf::Spec;
use crate::json::Json;
use crate::meta_origin_spec::MetaRole;
use crate::solver::SolverConfig;
use crate::tv::{BSemantics, TvScope};

/// `xiryu-evidence/v1` `surface` value for Tier 2 native verified domains (`[Q8]`).
pub const NATIVE_DOMAIN_SURFACE: &str = "native_verified_domain";
/// Short `Assurance` label when 1-step DRAT TV and explicit `explore()` both passed (`[Q6]`).
pub const NATIVE_DOMAIN_ASSURANCE_TAG_EXPLORE: &str = "native_domain+tv+explore";
/// Short `Assurance` label when 1-step DRAT TV passed and `explore()` was skipped/budgeted (`[Q6]`).
pub const NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY: &str = "native_domain+tv";
/// Assumption token recorded in `xiryu-evidence/v1` for Tier 2 residual correlated-misreading risk (`[Q7]`, `[Q8]`).
pub const NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION: &str =
    "native_domain_correlated_misreading_risk";

/// Unified CLI commands governed by the Tier 2 loader contract (`[Q9]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum VerifiedDomainCommand {
    Check,
    Meta,
    Refine,
    Diff,
    Structure,
    Capability,
    Ambiguity,
    Conformance,
    /// Explicitly rejected for Tier 2 domains (exit 2); `xiryu-tt` is not extended for domains.
    Prove,
}

impl VerifiedDomainCommand {
    /// Canonical CLI subcommand name.
    pub fn as_str(self) -> &'static str {
        match self {
            VerifiedDomainCommand::Check => "check",
            VerifiedDomainCommand::Meta => "meta",
            VerifiedDomainCommand::Refine => "refine",
            VerifiedDomainCommand::Diff => "diff",
            VerifiedDomainCommand::Structure => "structure",
            VerifiedDomainCommand::Capability => "capability",
            VerifiedDomainCommand::Ambiguity => "ambiguity",
            VerifiedDomainCommand::Conformance => "conformance",
            VerifiedDomainCommand::Prove => "prove",
        }
    }

    /// Whether Tier 2 domains support this command by default (`Prove` is always `false`).
    pub fn is_supported_by_tier2(self) -> bool {
        !matches!(self, VerifiedDomainCommand::Prove)
    }

    /// Default 1-step DRAT TV scope for this command (`None` for unsupported `Prove`).
    pub fn default_tv_scope(self) -> Option<TvScope> {
        match self {
            VerifiedDomainCommand::Check => Some(TvScope::DeclaredHorizon),
            VerifiedDomainCommand::Meta
            | VerifiedDomainCommand::Refine
            | VerifiedDomainCommand::Diff
            | VerifiedDomainCommand::Structure
            | VerifiedDomainCommand::Capability
            | VerifiedDomainCommand::Ambiguity
            | VerifiedDomainCommand::Conformance => Some(TvScope::IncludeTransitions),
            VerifiedDomainCommand::Prove => None,
        }
    }

    /// All commands supported by the Tier 2 contract in deterministic order.
    pub const ALL_SUPPORTED: &'static [VerifiedDomainCommand] = &[
        VerifiedDomainCommand::Check,
        VerifiedDomainCommand::Meta,
        VerifiedDomainCommand::Refine,
        VerifiedDomainCommand::Diff,
        VerifiedDomainCommand::Structure,
        VerifiedDomainCommand::Capability,
        VerifiedDomainCommand::Ambiguity,
        VerifiedDomainCommand::Conformance,
    ];
}

/// Tier 2 assurance levels for native verified domain runs (`[Q6]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Tier2Assurance {
    /// Direct 1-step DRAT TV passed and explicit-state `explore()` agreed.
    NativeDomainTvExplore,
    /// Direct 1-step DRAT TV passed; explicit-state `explore()` skipped or over budget.
    NativeDomainTv,
    /// No verdict established.
    None,
}

impl Tier2Assurance {
    /// Internal machine token mirroring `declarative_tv_explore` / `declarative_tv`.
    pub fn key(self) -> &'static str {
        match self {
            Tier2Assurance::NativeDomainTvExplore => "native_domain_tv_explore",
            Tier2Assurance::NativeDomainTv => "native_domain_tv",
            Tier2Assurance::None => "none",
        }
    }

    /// Public short assurance tag printed in `[xiryu] Assurance:` and `native_domain.assurance`.
    pub fn tag(self) -> &'static str {
        match self {
            Tier2Assurance::NativeDomainTvExplore => NATIVE_DOMAIN_ASSURANCE_TAG_EXPLORE,
            Tier2Assurance::NativeDomainTv => NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY,
            Tier2Assurance::None => "none",
        }
    }
}

/// Fail-closed error variants for Tier 2 registration, lowering, direct TV, and loading (`[Q5]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VerifiedDomainError {
    InvalidDomainName {
        name: String,
        reason: String,
    },
    DuplicateDomain {
        name: String,
    },
    DuplicateExtension {
        ext: String,
        existing_domain: String,
        new_domain: String,
    },
    UnknownDomain {
        name: String,
    },
    UnsupportedCommand {
        domain: String,
        command: VerifiedDomainCommand,
        reason: String,
    },
    TierConflict {
        domain: String,
        source_name: String,
        detail: String,
    },
    Schema {
        domain: String,
        detail: String,
    },
    Spec {
        domain: String,
        detail: String,
    },
    Annotation {
        domain: String,
        detail: String,
    },
    Limit {
        domain: String,
        detail: String,
    },
    DomainMismatch {
        domain: String,
        source_name: String,
        detail: String,
    },
    TvNotApplicable {
        domain: String,
        source_name: String,
        detail: String,
    },
    KernelRejected {
        domain: String,
        source_name: String,
        detail: String,
    },
    Solver {
        domain: String,
        detail: String,
    },
    Tool {
        detail: String,
    },
}

impl VerifiedDomainError {
    /// Repository-standard CLI exit code (`4` for kernel rejection, `2` for all other errors).
    pub fn exit_code(&self) -> u8 {
        match self {
            VerifiedDomainError::KernelRejected { .. } => 4,
            _ => 2,
        }
    }
}

impl fmt::Display for VerifiedDomainError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            VerifiedDomainError::InvalidDomainName { name, reason } => {
                write!(f, "invalid native domain registration {name:?}: {reason}")
            }
            VerifiedDomainError::DuplicateDomain { name } => {
                write!(f, "duplicate native domain registration {name:?}")
            }
            VerifiedDomainError::DuplicateExtension {
                ext,
                existing_domain,
                new_domain,
            } => write!(
                f,
                "duplicate extension {ext:?} registered by {existing_domain:?} and {new_domain:?}"
            ),
            VerifiedDomainError::UnknownDomain { name } => {
                write!(f, "unknown native domain {name:?}")
            }
            VerifiedDomainError::UnsupportedCommand {
                domain,
                command,
                reason,
            } => write!(
                f,
                "command `{}` is not supported for native domain {domain:?}: {reason}",
                command.as_str()
            ),
            VerifiedDomainError::TierConflict {
                domain,
                source_name,
                detail,
            } => write!(
                f,
                "TIER CONFLICT on {source_name} (native domain {domain:?}): {detail}"
            ),
            VerifiedDomainError::Schema { domain, detail } => {
                write!(f, "SCHEMA ERROR (native domain {domain:?}): {detail}")
            }
            VerifiedDomainError::Spec { domain, detail } => {
                write!(f, "SPEC ERROR (native domain {domain:?}): {detail}")
            }
            VerifiedDomainError::Annotation { domain, detail } => {
                write!(f, "ANNOTATION ERROR (native domain {domain:?}): {detail}")
            }
            VerifiedDomainError::Limit { domain, detail } => {
                write!(f, "LIMIT (native domain {domain:?}): {detail}")
            }
            VerifiedDomainError::DomainMismatch {
                domain,
                source_name,
                detail,
            } => write!(
                f,
                "DOMAIN MISMATCH: 1-step translation validation failed on {source_name} (native domain {domain:?}): {detail}"
            ),
            VerifiedDomainError::TvNotApplicable {
                domain,
                source_name,
                detail,
            } => write!(
                f,
                "DOMAIN MISMATCH: TV not applicable on {source_name} (native domain {domain:?}): {detail}"
            ),
            VerifiedDomainError::KernelRejected {
                domain,
                source_name,
                detail,
            } => write!(
                f,
                "REJECTED: kernel rejected DRAT proof during TV on {source_name} (native domain {domain:?}): {detail}"
            ),
            VerifiedDomainError::Solver { domain, detail } => {
                write!(f, "solver error on native domain {domain:?}: {detail}")
            }
            VerifiedDomainError::Tool { detail } => f.write_str(detail),
        }
    }
}

impl std::error::Error for VerifiedDomainError {}

/// Display metadata mapping one emitted `.xry` variable back to native domain terms.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DomainVarName {
    pub xry_name: String,
    pub display_name: String,
    /// `(xry_value, display_label)` pairs for enum variables (empty for bool/int).
    pub value_labels: Vec<(String, String)>,
}

/// Display metadata mapping one emitted `.xry` action back to native domain terms.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DomainActionName {
    pub xry_name: String,
    pub display_name: String,
    pub group: Option<String>,
    pub src: Vec<String>,
}

/// Domain-level display name mapping used by counterexamples, `diff`, `refine`, and `conformance`.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct DomainNames {
    pub vars: Vec<DomainVarName>,
    pub actions: Vec<DomainActionName>,
}

/// Source-construct group metadata compatible with `#421`'s `x.meta.group` / `x.meta.role`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DomainMetaGroup {
    pub group_id: String,
    pub role: MetaRole,
    pub src: Vec<String>,
    pub members: Vec<String>,
}

/// Structured origin entry associated with a lowered target (Tier 2 MUST keep `frontend_origin == None`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DomainOriginEntry {
    pub target_name: String,
    pub role: MetaRole,
    pub group: Option<String>,
    pub frontend_origin: Option<String>,
    pub src: Vec<String>,
}

/// Path A output bundle returned by [`VerifiedDomain::lower_to_decl`] (`[Q3]`).
#[derive(Debug, Clone)]
pub struct LoweredDomainBundle {
    pub decl: DeclarativeSpec,
    pub annotated_dsl: Option<String>,
    pub domain_names: DomainNames,
    pub meta_groups: Vec<DomainMetaGroup>,
    pub origin_entries: Vec<DomainOriginEntry>,
    pub source_name: String,
}

/// Source-level mutant produced by [`VerifiedDomain::domain_mutants`] for `xiryu meta` (`[Q10]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DomainMutant {
    pub id: String,
    pub kind: String,
    pub label: String,
    pub role: MetaRole,
    pub group: Option<String>,
    pub src: Vec<String>,
    pub mutated_source: String,
}

/// Summary descriptor returned by [`VerifiedDomainRegistry::list`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VerifiedDomainInfo {
    pub name: &'static str,
    pub description: &'static str,
    pub extensions: &'static [&'static str],
    pub supported_commands: Vec<VerifiedDomainCommand>,
}

/// Validated Tier 2 model guaranteed to have passed direct Path A vs. Path B 1-step DRAT TV.
#[derive(Clone)]
pub struct ValidatedDomainModel {
    pub domain_name: String,
    pub source_name: String,
    pub scope: TvScope,
    pub bundle: LoweredDomainBundle,
    pub xry_text: String,
    pub spec: Spec,
    pub sem: BSemantics,
    pub tv_status: &'static str,
    pub tv_obligations: usize,
    pub tv_seconds: f64,
}

impl fmt::Debug for ValidatedDomainModel {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let scope_name = match self.scope {
            TvScope::DeclaredHorizon => "DeclaredHorizon",
            TvScope::IncludeTransitions => "IncludeTransitions",
        };
        f.debug_struct("ValidatedDomainModel")
            .field("domain_name", &self.domain_name)
            .field("source_name", &self.source_name)
            .field("scope", &scope_name)
            .field("tv_status", &self.tv_status)
            .field("tv_obligations", &self.tv_obligations)
            .field("tv_seconds", &self.tv_seconds)
            .finish()
    }
}

/// Common trait implemented by Rust native Tier 2 high-assurance domains (Issue #423).
///
/// Architectural invariant: [`Self::lower_to_decl`] (Path A) and
/// [`Self::build_reference_semantics`] (Path B) MUST remain strictly independent (no shared
/// parser, AST, IR, or helper functions).
pub trait VerifiedDomain: Send + Sync {
    /// Canonical domain name (`^[a-z][a-z0-9_]*$`, `[Q1]`).
    fn name(&self) -> &'static str;

    /// Short human-readable description shown in domain listings.
    fn description(&self) -> &'static str;

    /// Lowercase source file extensions including leading `'.'` (e.g., `&[".sqlm"]`, `[Q2]`).
    fn extensions(&self) -> &'static [&'static str];

    /// Whether this domain supports `cmd` (`Prove` is always rejected by the loader, `[Q9]`).
    fn supports_command(&self, cmd: VerifiedDomainCommand) -> bool {
        cmd.is_supported_by_tier2()
    }

    /// Path A: lower raw domain source directly to [`LoweredDomainBundle`] containing a
    /// `DeclarativeSpec` (never `.xry` directly bypassing `xiryu_decl_xry::emit_xry`).
    fn lower_to_decl(
        &self,
        source: &str,
        source_name: &str,
    ) -> Result<LoweredDomainBundle, VerifiedDomainError>;

    /// Path B: independently parse raw domain source directly into [`BSemantics`] with zero
    /// shared parser, AST, IR, or helpers with Path A.
    fn build_reference_semantics(
        &self,
        source: &str,
        source_name: &str,
    ) -> Result<BSemantics, VerifiedDomainError>;

    /// Optional hook: emit source-level mutants for `xiryu meta` (`[Q10]`).
    fn domain_mutants(
        &self,
        _source: &str,
        _source_name: &str,
    ) -> Result<Vec<DomainMutant>, VerifiedDomainError> {
        Ok(Vec::new())
    }
}

/// Registry contract for Tier 2 native verified domains (`[Q1]`, `[Q2]`).
pub trait VerifiedDomainRegistry {
    /// Register a domain after validating name/extension syntax and uniqueness (`[Q1]`, `[Q2]`).
    fn register(&mut self, domain: Box<dyn VerifiedDomain>) -> Result<(), VerifiedDomainError>;

    /// Look up a domain by exact canonical name.
    fn lookup_by_name(&self, name: &str) -> Option<&dyn VerifiedDomain>;

    /// Look up a domain by case-insensitive filename extension suffix, preferring the longest match.
    fn lookup_by_extension(&self, path: &str) -> Option<&dyn VerifiedDomain>;

    /// List registered domains sorted ascending by canonical `name`.
    fn list(&self) -> Vec<VerifiedDomainInfo>;
}

/// Direct 2-path TV validation, unified loader, and Tier 2 evidence/assurance contract (`[Q4]`–`[Q9]`).
pub trait VerifiedDomainEngine {
    /// Fail closed if a Tier 2 bundle claims Tier 1 `x.frontend.origin` (`[Q8]`).
    fn validate_bundle_tier(
        &self,
        domain_name: &str,
        bundle: &LoweredDomainBundle,
    ) -> Result<(), VerifiedDomainError>;

    /// Execute Path A (`lower_to_decl` -> `xiryu_decl_xry::emit_xry` -> `parse_xry_spec`) and
    /// validate directly against Path B (`build_reference_semantics`) using 1-step DRAT TV
    /// (`tv::validate_translation_for` + `xiryu-kernel`) (`[Q4]`, `[Q5]`, `[Q8]`).
    ///
    /// Fails closed on any mismatch, non-PASS TV result, or Tier 1 conflict; never falls back
    /// to a single path.
    fn compile_and_validate_domain(
        &self,
        domain: &dyn VerifiedDomain,
        source: &str,
        source_name: &str,
        scope: TvScope,
        cfg: &SolverConfig,
    ) -> Result<ValidatedDomainModel, VerifiedDomainError>;

    /// Unified loader entry point across `check`, `meta`, `refine`, `diff`, `structure`,
    /// `capability`, `ambiguity`, and `conformance`, rejecting `prove` unconditionally (`[Q9]`).
    fn load_for_command<R: VerifiedDomainRegistry>(
        &self,
        registry: &R,
        cmd: VerifiedDomainCommand,
        domain_name: &str,
        source: &str,
        source_name: &str,
        cfg: &SolverConfig,
    ) -> Result<ValidatedDomainModel, VerifiedDomainError>;

    /// Exact Tier 2 `[xiryu] Assurance:` line for `level` (`[Q6]`).
    fn assurance_line(&self, level: Tier2Assurance) -> &'static str;

    /// Render `[xiryu] Assurance:` including the Tier 2 level and domain name (`[Q6]`).
    fn apply_tier2_to_assurance(
        &self,
        base_assurance: &str,
        domain_name: &str,
        level: Tier2Assurance,
    ) -> String;

    /// Append residual correlated-misreading disclosure between Path A and Path B (`[Q7]`).
    fn apply_tier2_to_unmodeled(&self, base_unmodeled: &str, domain_name: &str) -> String;

    /// Idempotently attach Tier 2 `native_domain` metadata to `xiryu-evidence/v1` JSON,
    /// rewrite `stages.parsing`, `stages.dsfl_translation`, and stale shared-frontend
    /// assumptions to reflect independent Path A / Path B source parsing (without altering
    /// `dsfl_translation` status/metrics), avoid emitting Tier 1 `external_frontend`, and
    /// leave `kernel_certified` untouched (`[Q8]`).
    fn attach_tier2_evidence(
        &self,
        ev: &mut Json,
        domain_name: &str,
        level: Tier2Assurance,
        tv_obligations: usize,
    );
}

pub mod conformance {
    use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
    use xiryu_decl_ir::schema::load_declarative_schema_from_source;

    use crate::cnf::{DeclKind, Mode, Val};
    use crate::json::Json;
    use crate::meta_origin_spec::{MetaRole, EXTERNAL_FRONTEND_ASSUMPTION};
    use crate::solver::SolverConfig;
    use crate::tv::{BExpr, BSemantics, BTransition, BVar, TvScope};

    use super::{
        DomainActionName, DomainMetaGroup, DomainMutant, DomainNames, DomainOriginEntry,
        DomainVarName, LoweredDomainBundle, Tier2Assurance, VerifiedDomain,
        VerifiedDomainCommand, VerifiedDomainEngine, VerifiedDomainError, VerifiedDomainRegistry,
        NATIVE_DOMAIN_ASSURANCE_TAG_EXPLORE, NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY,
        NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION, NATIVE_DOMAIN_SURFACE,
    };

    const FIXTURE_GOOD_SRC: &str = "mode bmc\nsteps 1\ntoggle ok\n";
    const FIXTURE_VIOL_SRC: &str = "mode bmc\nsteps 1\nskip ok\n";

    /// Minimal test-only `VerifiedDomain` fixture built via `state_machine` built-in template
    /// (zero `DeclarativeSpec { ... }` struct literals, zero external crates).
    pub struct FixtureDomain {
        pub fault_inject_path_a_drop_effect: bool,
        pub path_b_fail: bool,
        pub tier1_origin_in_entry: bool,
        pub tier1_origin_in_dsl: bool,
        pub allow_meta: bool,
    }

    impl Default for FixtureDomain {
        fn default() -> Self {
            Self {
                fault_inject_path_a_drop_effect: false,
                path_b_fail: false,
                tier1_origin_in_entry: false,
                tier1_origin_in_dsl: false,
                allow_meta: true,
            }
        }
    }

    fn parse_fixture_source(source: &str) -> Result<(&'static str, usize, bool), String> {
        let mut mode: Option<&'static str> = None;
        let mut steps: Option<usize> = None;
        let mut sets_ok: Option<bool> = None;
        for raw in source.lines() {
            let line = raw.trim();
            if line.is_empty() {
                continue;
            }
            if line == "mode bmc" {
                mode = Some("bmc");
            } else if line == "mode induction" {
                mode = Some("induction");
            } else if let Some(rest) = line.strip_prefix("steps ") {
                steps = Some(rest.trim().parse::<usize>().map_err(|_| "bad steps")?);
            } else if line == "toggle ok" {
                sets_ok = Some(true);
            } else if line == "skip ok" {
                sets_ok = Some(false);
            } else {
                return Err(format!("unexpected fixture line: {line}"));
            }
        }
        Ok((
            mode.ok_or("missing mode")?,
            steps.ok_or("missing steps")?,
            sets_ok.ok_or("missing toggle/skip directive")?,
        ))
    }

    fn build_fixture_decl(
        mode: &str,
        steps: usize,
        sets_ok: bool,
        source_name: &str,
        tier1_origin_in_entry: bool,
        tier1_origin_in_dsl: bool,
    ) -> Result<LoweredDomainBundle, VerifiedDomainError> {
        let schema = load_declarative_schema_from_source("state_machine", None, None)
            .map_err(|e| VerifiedDomainError::Schema {
                domain: "fixture_sm".to_string(),
                detail: e.message,
            })?;
        let effect = if sets_ok { "set ok" } else { "" };
        let header = if tier1_origin_in_dsl {
            "#: x.frontend.origin: sneaky-gen/1.0\n"
        } else {
            ""
        };
        let dsl = format!(
            "{header}mode {mode}\nsteps {steps}\nstates s0, s1\ninitial s0\nflags ok\ntransition go: s0 -> s1 {effect}\ninvariant state != s1 or ok\n"
        );
        let decl = parse_declarative_spec(
            &schema,
            &dsl,
            &ParseOptions {
                source_name: Some(source_name),
                ..Default::default()
            },
        )
        .map_err(|e| VerifiedDomainError::Spec {
            domain: "fixture_sm".to_string(),
            detail: e.message,
        })?;
        Ok(LoweredDomainBundle {
            decl,
            annotated_dsl: Some(dsl),
            domain_names: DomainNames {
                vars: vec![
                    DomainVarName {
                        xry_name: "wf_state".to_string(),
                        display_name: "phase".to_string(),
                        value_labels: vec![
                            ("st_s0".to_string(), "s0".to_string()),
                            ("st_s1".to_string(), "s1".to_string()),
                        ],
                    },
                    DomainVarName {
                        xry_name: "flg_ok".to_string(),
                        display_name: "ok".to_string(),
                        value_labels: Vec::new(),
                    },
                ],
                actions: vec![DomainActionName {
                    xry_name: "act_go".to_string(),
                    display_name: "go".to_string(),
                    group: Some("fixture:go".to_string()),
                    src: vec![format!("{source_name}:3")],
                }],
            },
            meta_groups: vec![DomainMetaGroup {
                group_id: "fixture:go".to_string(),
                role: MetaRole::User,
                src: vec![format!("{source_name}:3")],
                members: vec!["act_go".to_string()],
            }],
            origin_entries: vec![DomainOriginEntry {
                target_name: "act_go".to_string(),
                role: MetaRole::User,
                group: Some("fixture:go".to_string()),
                frontend_origin: if tier1_origin_in_entry {
                    Some("sneaky-gen/1.0".to_string())
                } else {
                    None
                },
                src: vec![format!("{source_name}:3")],
            }],
            source_name: source_name.to_string(),
        })
    }

    fn build_fixture_path_b_semantics(source: &str) -> Result<BSemantics, String> {
        // Independent line scanner (does not call `parse_fixture_source` or Path A).
        let mut mode = None;
        let mut horizon = None;
        let mut sets_ok = None;
        for line in source.split('\n').map(str::trim).filter(|l| !l.is_empty()) {
            if line == "mode bmc" {
                mode = Some(Mode::Bmc);
            } else if line == "mode induction" {
                mode = Some(Mode::Induction);
            } else if let Some(n) = line.strip_prefix("steps ") {
                horizon = Some(n.trim().parse::<usize>().map_err(|_| "invalid horizon")?);
            } else if line == "toggle ok" {
                sets_ok = Some(true);
            } else if line == "skip ok" {
                sets_ok = Some(false);
            } else {
                return Err(format!("unknown token: {line}"));
            }
        }
        let mode = mode.ok_or("missing mode")?;
        let horizon = horizon.ok_or("missing horizon")?;
        let sets_ok = sets_ok.ok_or("missing toggle/skip")?;

        let vars = vec![
            BVar {
                name: "wf_state".to_string(),
                kind: DeclKind::Enum,
                values: vec![Val::Enum("st_s0".to_string()), Val::Enum("st_s1".to_string())],
            },
            BVar {
                name: "flg_ok".to_string(),
                kind: DeclKind::Bool,
                values: vec![Val::Bool(true), Val::Bool(false)],
            },
        ];
        // var 0: wf_state (0=st_s0, 1=st_s1); var 1: flg_ok (0=true, 1=false)
        let init = BExpr::And(vec![BExpr::Cur(0, 0), BExpr::Cur(1, 1)]);
        let assume = BExpr::Const(true);
        // forbid not (state != s1 or ok)  <=>  state == s1 and not ok
        let bad = BExpr::Not(Box::new(BExpr::Or(vec![
            BExpr::Not(Box::new(BExpr::Cur(0, 1))),
            BExpr::Cur(1, 0),
        ])));
        let ok_post = if sets_ok {
            BExpr::Next(1, 0)
        } else {
            // Frame unchanged: next.flg_ok == cur.flg_ok
            BExpr::Or(vec![
                BExpr::And(vec![BExpr::Cur(1, 0), BExpr::Next(1, 0)]),
                BExpr::And(vec![BExpr::Cur(1, 1), BExpr::Next(1, 1)]),
            ])
        };
        let rel = BExpr::And(vec![BExpr::Cur(0, 0), BExpr::Next(0, 1), ok_post]);
        Ok(BSemantics {
            mode,
            horizon,
            vars,
            init,
            assume,
            bad,
            transitions: vec![BTransition {
                name: "act_go".to_string(),
                label: "go".to_string(),
                rel,
            }],
            eventuallies: Vec::new(),
            always_eventuallies: Vec::new(),
            justices: Vec::new(),
            compassions: Vec::new(),
        })
    }

    impl VerifiedDomain for FixtureDomain {
        fn name(&self) -> &'static str {
            "fixture_sm"
        }

        fn description(&self) -> &'static str {
            "Test-only Tier 2 verified domain fixture"
        }

        fn extensions(&self) -> &'static [&'static str] {
            &[".fxm"]
        }

        fn supports_command(&self, cmd: VerifiedDomainCommand) -> bool {
            if !self.allow_meta && cmd == VerifiedDomainCommand::Meta {
                return false;
            }
            cmd.is_supported_by_tier2()
        }

        fn lower_to_decl(
            &self,
            source: &str,
            source_name: &str,
        ) -> Result<LoweredDomainBundle, VerifiedDomainError> {
            let (mode, steps, sets_ok) =
                parse_fixture_source(source).map_err(|detail| VerifiedDomainError::Spec {
                    domain: self.name().to_string(),
                    detail,
                })?;
            let lowered_sets_ok = if self.fault_inject_path_a_drop_effect {
                false
            } else {
                sets_ok
            };
            build_fixture_decl(
                mode,
                steps,
                lowered_sets_ok,
                source_name,
                self.tier1_origin_in_entry,
                self.tier1_origin_in_dsl,
            )
        }

        fn build_reference_semantics(
            &self,
            source: &str,
            source_name: &str,
        ) -> Result<BSemantics, VerifiedDomainError> {
            if self.path_b_fail {
                return Err(VerifiedDomainError::Spec {
                    domain: self.name().to_string(),
                    detail: format!("simulated Path B parse failure on {source_name}"),
                });
            }
            build_fixture_path_b_semantics(source).map_err(|detail| VerifiedDomainError::Spec {
                domain: self.name().to_string(),
                detail,
            })
        }

        fn domain_mutants(
            &self,
            source: &str,
            source_name: &str,
        ) -> Result<Vec<DomainMutant>, VerifiedDomainError> {
            if !source.contains("toggle ok") {
                return Ok(Vec::new());
            }
            Ok(vec![
                DomainMutant {
                    id: "drop_ok_effect".to_string(),
                    kind: "effect_drop".to_string(),
                    label: "drop `set ok` on go".to_string(),
                    role: MetaRole::User,
                    group: Some("fixture:go".to_string()),
                    src: vec![format!("{source_name}:3")],
                    mutated_source: FIXTURE_VIOL_SRC.to_string(),
                },
                DomainMutant {
                    id: "synth_noop".to_string(),
                    kind: "synthetic_probe".to_string(),
                    label: "synthetic scaffolding probe".to_string(),
                    role: MetaRole::Synthetic,
                    group: Some("fixture:synth".to_string()),
                    src: vec![format!("{source_name}:3")],
                    mutated_source: FIXTURE_GOOD_SRC.to_string(),
                },
            ])
        }
    }

    struct BadNameDomain(&'static str, &'static [&'static str]);

    impl VerifiedDomain for BadNameDomain {
        fn name(&self) -> &'static str {
            self.0
        }
        fn description(&self) -> &'static str {
            "Invalid registration fixture"
        }
        fn extensions(&self) -> &'static [&'static str] {
            self.1
        }
        fn lower_to_decl(
            &self,
            _source: &str,
            _source_name: &str,
        ) -> Result<LoweredDomainBundle, VerifiedDomainError> {
            Err(VerifiedDomainError::Tool {
                detail: "unused".to_string(),
            })
        }
        fn build_reference_semantics(
            &self,
            _source: &str,
            _source_name: &str,
        ) -> Result<BSemantics, VerifiedDomainError> {
            Err(VerifiedDomainError::Tool {
                detail: "unused".to_string(),
            })
        }
    }

    /// Oracle: `[Q1]`/`[Q2]` registry validates canonical names and extensions, rejects
    /// duplicates fail-closed, matches extensions case-insensitively preferring longest match,
    /// and lists entries sorted ascending by `name`.
    pub fn contract_registry_validates_names_extensions_and_duplicates<
        R: VerifiedDomainRegistry,
    >(
        reg: &mut R,
    ) {
        for bad_name in ["", "Upper", "1bad", "has-dash", "has space"] {
            let err = reg
                .register(Box::new(BadNameDomain(bad_name, &[".ok"])))
                .expect_err("invalid domain name must fail closed");
            assert!(matches!(err, VerifiedDomainError::InvalidDomainName { .. }));
            assert_eq!(err.exit_code(), 2);
        }
        for bad_exts in [
            &[] as &[&str],
            &["sqlm"],
            &["."],
            &[".Upper"],
            &[".bad ext"],
        ] {
            let err = reg
                .register(Box::new(BadNameDomain("valid_a", bad_exts)))
                .expect_err("invalid extension must fail closed");
            assert!(matches!(err, VerifiedDomainError::InvalidDomainName { .. }));
            assert_eq!(err.exit_code(), 2);
        }

        reg.register(Box::new(BadNameDomain("zeta_dom", &[".zdm"])))
            .expect("register zeta_dom");
        reg.register(Box::new(BadNameDomain("alpha_dom", &[".spec.zdm", ".adm"])))
            .expect("register alpha_dom");

        let dup_name = reg
            .register(Box::new(BadNameDomain("alpha_dom", &[".other"])))
            .expect_err("duplicate domain name must fail closed");
        assert!(matches!(dup_name, VerifiedDomainError::DuplicateDomain { .. }));
        assert_eq!(dup_name.exit_code(), 2);

        let dup_ext = reg
            .register(Box::new(BadNameDomain("beta_dom", &[".ZDM"])))
            .expect_err("duplicate extension (case-insensitive) must fail closed");
        assert!(matches!(
            dup_ext,
            VerifiedDomainError::DuplicateExtension { .. }
        ));
        assert_eq!(dup_ext.exit_code(), 2);

        assert_eq!(reg.lookup_by_name("zeta_dom").map(|d| d.name()), Some("zeta_dom"));
        assert!(reg.lookup_by_name("missing").is_none());
        assert_eq!(
            reg.lookup_by_extension("dir/MODEL.ZDM").map(|d| d.name()),
            Some("zeta_dom")
        );
        // Longest suffix match wins over `.zdm`.
        assert_eq!(
            reg.lookup_by_extension("dir/model.spec.zdm")
                .map(|d| d.name()),
            Some("alpha_dom")
        );
        assert!(reg.lookup_by_extension("dir/model.txt").is_none());

        let names: Vec<&str> = reg.list().iter().map(|i| i.name).collect();
        assert_eq!(names, vec!["alpha_dom", "zeta_dom"]);
    }

    /// Oracle: `[Q4]` direct 2-path 1-step DRAT TV succeeds on matching Path A
    /// (`DeclarativeSpec` -> `emit_xry` -> `parse_xry_spec`) and Path B (`BSemantics`).
    pub fn contract_direct_tv_passes_on_matching_fixture<E: VerifiedDomainEngine>(
        engine: &E,
        cfg: &SolverConfig,
    ) {
        let dom = FixtureDomain::default();
        let validated = engine
            .compile_and_validate_domain(
                &dom,
                FIXTURE_GOOD_SRC,
                "good.fxm",
                TvScope::IncludeTransitions,
                cfg,
            )
            .expect("matching Path A/B must pass direct 1-step DRAT TV");
        assert_eq!(validated.domain_name, "fixture_sm");
        assert_eq!(validated.source_name, "good.fxm");
        assert_eq!(validated.tv_status, "PASS");
        assert!(validated.tv_obligations > 0);
        assert!(validated.xry_text.contains("action act_go:"));
        assert_eq!(validated.bundle.domain_names.vars.len(), 2);
        assert_eq!(validated.bundle.meta_groups.len(), 1);
    }

    /// Oracle: `[Q4]`/`[Q5]` fault-injected Path A miscompilation (dropping `set ok` while
    /// Path B keeps the true source semantics) MUST fail closed with
    /// `VerifiedDomainError::DomainMismatch` ("DOMAIN MISMATCH", exit 2).
    pub fn contract_fault_injected_path_a_mismatch_fails_closed_domain_mismatch<
        E: VerifiedDomainEngine,
    >(
        engine: &E,
        cfg: &SolverConfig,
    ) {
        let dom = FixtureDomain {
            fault_inject_path_a_drop_effect: true,
            ..Default::default()
        };
        let err = engine
            .compile_and_validate_domain(
                &dom,
                FIXTURE_GOOD_SRC,
                "miscompiled.fxm",
                TvScope::IncludeTransitions,
                cfg,
            )
            .expect_err("Path A/B mismatch must fail closed");
        assert!(
            matches!(err, VerifiedDomainError::DomainMismatch { .. }),
            "expected DomainMismatch, got {err:?}"
        );
        assert_eq!(err.exit_code(), 2);
        assert!(
            err.to_string().starts_with("DOMAIN MISMATCH:"),
            "unexpected display: {err}"
        );
    }

    /// Oracle: `[Q4]`/`[Q5]` Path B rejecting a source that Path A accepted MUST fail closed
    /// with `VerifiedDomainError::DomainMismatch` (exit 2), never single-path fallback.
    pub fn contract_path_b_error_after_path_a_success_fails_closed<E: VerifiedDomainEngine>(
        engine: &E,
        cfg: &SolverConfig,
    ) {
        let dom = FixtureDomain {
            path_b_fail: true,
            ..Default::default()
        };
        let err = engine
            .compile_and_validate_domain(
                &dom,
                FIXTURE_GOOD_SRC,
                "path_b_err.fxm",
                TvScope::IncludeTransitions,
                cfg,
            )
            .expect_err("Path B failure must fail closed");
        assert!(matches!(err, VerifiedDomainError::DomainMismatch { .. }));
        assert_eq!(err.exit_code(), 2);
        assert!(err.to_string().starts_with("DOMAIN MISMATCH:"));
    }

    /// Oracle: `[Q9]` `prove --domain` is unconditionally rejected with exit 2 before touching
    /// source or solver; unknown domain and domain-disabled command also fail closed with exit 2.
    pub fn contract_loader_rejects_prove_unknown_and_unsupported_commands<
        R: VerifiedDomainRegistry,
        E: VerifiedDomainEngine,
    >(
        reg: &mut R,
        engine: &E,
        cfg: &SolverConfig,
    ) {
        reg.register(Box::new(FixtureDomain {
            allow_meta: false,
            ..Default::default()
        }))
        .expect("register fixture");

        let prove_err = engine
            .load_for_command(
                reg,
                VerifiedDomainCommand::Prove,
                "fixture_sm",
                "INVALID SOURCE",
                "ignored.fxm",
                cfg,
            )
            .expect_err("prove --domain must be rejected");
        assert!(matches!(
            prove_err,
            VerifiedDomainError::UnsupportedCommand {
                command: VerifiedDomainCommand::Prove,
                ..
            }
        ));
        assert_eq!(prove_err.exit_code(), 2);

        let unknown_err = engine
            .load_for_command(
                reg,
                VerifiedDomainCommand::Check,
                "does_not_exist",
                FIXTURE_GOOD_SRC,
                "good.fxm",
                cfg,
            )
            .expect_err("unknown domain must fail closed");
        assert!(matches!(unknown_err, VerifiedDomainError::UnknownDomain { .. }));
        assert_eq!(unknown_err.exit_code(), 2);

        let meta_err = engine
            .load_for_command(
                reg,
                VerifiedDomainCommand::Meta,
                "fixture_sm",
                FIXTURE_GOOD_SRC,
                "good.fxm",
                cfg,
            )
            .expect_err("domain-disabled command must fail closed");
        assert!(matches!(
            meta_err,
            VerifiedDomainError::UnsupportedCommand {
                command: VerifiedDomainCommand::Meta,
                ..
            }
        ));
        assert_eq!(meta_err.exit_code(), 2);
    }

    /// Oracle: `[Q9]` all 8 supported Tier 2 commands load through the unified loader contract
    /// with the expected `TvScope` (`Check` -> `DeclaredHorizon`, others -> `IncludeTransitions`).
    pub fn contract_loader_supports_all_eight_tier2_commands<
        R: VerifiedDomainRegistry,
        E: VerifiedDomainEngine,
    >(
        reg: &mut R,
        engine: &E,
        cfg: &SolverConfig,
    ) {
        reg.register(Box::new(FixtureDomain::default()))
            .expect("register fixture");
        for &cmd in VerifiedDomainCommand::ALL_SUPPORTED {
            let loaded = engine
                .load_for_command(reg, cmd, "fixture_sm", FIXTURE_GOOD_SRC, "good.fxm", cfg)
                .unwrap_or_else(|e| panic!("command {} failed: {e}", cmd.as_str()));
            assert_eq!(loaded.tv_status, "PASS");
            let expected_scope = cmd.default_tv_scope().expect("supported command has scope");
            assert!(
                loaded.scope == expected_scope,
                "scope mismatch for {}",
                cmd.as_str()
            );
        }
    }

    /// Oracle: `[Q6]`/`[Q7]` Tier 2 `Assurance` and `unmodeled` strings match exact wording and
    /// disclose residual correlated-misreading risk between Path A and Path B.
    pub fn contract_tier2_assurance_and_unmodeled_disclose_correlated_risk<
        E: VerifiedDomainEngine,
    >(
        engine: &E,
    ) {
        let explore_line = engine.assurance_line(Tier2Assurance::NativeDomainTvExplore);
        assert!(explore_line.starts_with(NATIVE_DOMAIN_ASSURANCE_TAG_EXPLORE));
        assert!(explore_line.contains("1-step DRAT TV passed"));
        assert!(explore_line.contains("explore() agreed"));

        let tv_only_line = engine.assurance_line(Tier2Assurance::NativeDomainTv);
        assert!(tv_only_line.starts_with(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY));
        assert!(tv_only_line.contains("skipped or over budget"));

        let none_line = engine.assurance_line(Tier2Assurance::None);
        assert_eq!(none_line, "none (not a verdict)");

        let a_empty = engine.apply_tier2_to_assurance("", "sql_migration", Tier2Assurance::NativeDomainTvExplore);
        assert!(a_empty.contains(NATIVE_DOMAIN_ASSURANCE_TAG_EXPLORE));
        assert!(a_empty.contains("sql_migration"));

        let a_prefixed = engine.apply_tier2_to_assurance("base", "sql_migration", Tier2Assurance::NativeDomainTv);
        assert!(a_prefixed.starts_with("base; "));
        assert!(a_prefixed.contains(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY));

        let unm = engine.apply_tier2_to_unmodeled("external DB runtime", "sql_migration");
        assert!(unm.starts_with("external DB runtime; "));
        assert!(unm.contains("residual correlated-misreading risk"));
        assert!(unm.contains("Path A"));
        assert!(unm.contains("Path B"));
        assert!(unm.contains("sql_migration"));
        assert!(unm.contains("DRAT TV"));
    }

    /// Oracle: `[Q8]` Tier 2 evidence attachment sets `surface = "native_verified_domain"` and
    /// `native_domain`, records `native_domain_correlated_misreading_risk` idempotently, does
    /// NOT emit Tier 1 `external_frontend`, and leaves `kernel_certified` untouched.
    pub fn contract_tier2_evidence_is_distinct_from_tier1_and_idempotent<
        E: VerifiedDomainEngine,
    >(
        engine: &E,
    ) {
        let mut ev = Json::Object(vec![
            ("schema".to_string(), Json::Str("xiryu-evidence/v1".to_string())),
            ("surface".to_string(), Json::Str("declarative_dsfl".to_string())),
            ("kernel_certified".to_string(), Json::Bool(true)),
            (
                "shared_frontend".to_string(),
                Json::Object(vec![
                    ("present".to_string(), Json::Bool(true)),
                    ("component".to_string(), Json::Str("xiryu-decl-ir".to_string())),
                ]),
            ),
            (
                "assumptions".to_string(),
                Json::Array(vec![Json::Str("xiryu_kernel_tcb".to_string())]),
            ),
        ]);

        engine.attach_tier2_evidence(
            &mut ev,
            "sql_migration",
            Tier2Assurance::NativeDomainTvExplore,
            7,
        );
        engine.attach_tier2_evidence(
            &mut ev,
            "sql_migration",
            Tier2Assurance::NativeDomainTvExplore,
            7,
        );

        assert_eq!(ev.get("surface").and_then(Json::as_str), Some(NATIVE_DOMAIN_SURFACE));
        assert_eq!(ev.get("kernel_certified").and_then(Json::as_bool), Some(true));
        assert!(ev.get("external_frontend").is_none());

        let sf = ev.get("shared_frontend").expect("shared_frontend present");
        assert_eq!(sf.get("present").and_then(Json::as_bool), Some(false));

        let nd = ev.get("native_domain").expect("native_domain object");
        assert_eq!(nd.get("present").and_then(Json::as_bool), Some(true));
        assert_eq!(nd.get("domain").and_then(Json::as_str), Some("sql_migration"));
        assert_eq!(
            nd.get("assurance").and_then(Json::as_str),
            Some(NATIVE_DOMAIN_ASSURANCE_TAG_EXPLORE)
        );
        assert_eq!(nd.get("direct_tv").and_then(Json::as_bool), Some(true));
        assert_eq!(nd.get("translation_validated").and_then(Json::as_bool), Some(true));
        assert_eq!(nd.get("tv_obligations").and_then(Json::as_i64), Some(7));
        assert_eq!(nd.get("shared_frontend").and_then(Json::as_bool), Some(false));
        assert_eq!(
            nd.get("correlated_misreading_disclosed").and_then(Json::as_bool),
            Some(true)
        );
        assert_eq!(
            nd.get("assumption").and_then(Json::as_str),
            Some(NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION)
        );

        let assumptions = ev
            .get("assumptions")
            .and_then(Json::as_array)
            .expect("assumptions array");
        let count = assumptions
            .iter()
            .filter(|a| a.as_str() == Some(NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION))
            .count();
        assert_eq!(count, 1, "assumption must be idempotent");
        assert!(!assumptions
            .iter()
            .any(|a| a.as_str() == Some(EXTERNAL_FRONTEND_ASSUMPTION)));

        // Non-object JSON is a strict no-op.
        let mut null_ev = Json::Null;
        engine.attach_tier2_evidence(&mut null_ev, "sql_migration", Tier2Assurance::NativeDomainTv, 1);
        assert!(matches!(null_ev, Json::Null));
    }

    /// Oracle: `[Q8]` (Codex R2 #5) after `attach_tier2_evidence`, `xiryu-evidence/v1` reports
    /// independent Path A / Path B frontend provenance consistently across `shared_frontend`,
    /// `stages.parsing`, `stages.dsfl_translation`, other stage assumption lists, and top-level
    /// `assumptions`, while preserving `dsfl_translation` check status/metrics and
    /// `kernel_certified` and still disclosing residual correlated-misreading risk.
    pub fn contract_tier2_evidence_updates_independent_frontend_stages<E: VerifiedDomainEngine>(
        engine: &E,
    ) {
        let shared_unproved = "shared_declarative_frontend_unproved";
        let shared_not_covered = "shared_declarative_frontend_not_covered_by_tv";

        for domain_name in ["sql_migration", "sample_kv_sm"] {
            let mut ev = Json::Object(vec![
                ("schema".to_string(), Json::Str("xiryu-evidence/v1".to_string())),
                ("surface".to_string(), Json::Str("declarative_dsfl".to_string())),
                ("kernel_certified".to_string(), Json::Bool(true)),
                (
                    "shared_frontend".to_string(),
                    Json::Object(vec![
                        ("present".to_string(), Json::Bool(true)),
                        ("component".to_string(), Json::Str("xiryu-decl-ir".to_string())),
                        (
                            "shared_by".to_string(),
                            Json::Array(vec![
                                Json::Str("path_a_xry".to_string()),
                                Json::Str("path_b_semantics".to_string()),
                            ]),
                        ),
                        ("checked_by_tv".to_string(), Json::Bool(false)),
                        ("assumption".to_string(), Json::Str(shared_unproved.to_string())),
                    ]),
                ),
                (
                    "stages".to_string(),
                    Json::Object(vec![
                        (
                            "parsing".to_string(),
                            Json::Object(vec![
                                (
                                    "subject".to_string(),
                                    Json::Str("declarative_schema_and_dsl_spec".to_string()),
                                ),
                                ("component".to_string(), Json::Str("xiryu-decl-ir".to_string())),
                                ("shared_frontend".to_string(), Json::Bool(true)),
                                ("status".to_string(), Json::Str("executed".to_string())),
                                (
                                    "evidence_kind".to_string(),
                                    Json::Str("runtime_parse_check".to_string()),
                                ),
                                (
                                    "assumptions".to_string(),
                                    Json::Array(vec![
                                        Json::Str(shared_unproved.to_string()),
                                        Json::Str("spec_models_real_system".to_string()),
                                    ]),
                                ),
                            ]),
                        ),
                        (
                            "dsfl_translation".to_string(),
                            Json::Object(vec![
                                (
                                    "subject".to_string(),
                                    Json::Str("post_ir_lowering_path_a_vs_path_b".to_string()),
                                ),
                                ("status".to_string(), Json::Str("checked".to_string())),
                                (
                                    "evidence_kind".to_string(),
                                    Json::Str("drat_1step_tv".to_string()),
                                ),
                                ("tv_status".to_string(), Json::Str("PASS".to_string())),
                                ("obligations_checked".to_string(), Json::Int(21)),
                                (
                                    "assumptions".to_string(),
                                    Json::Array(vec![
                                        Json::Str(shared_not_covered.to_string()),
                                        Json::Str("tv_is_per_instance_1step_only".to_string()),
                                        Json::Str("xiryu_kernel_tcb".to_string()),
                                    ]),
                                ),
                            ]),
                        ),
                        (
                            "solver".to_string(),
                            Json::Object(vec![
                                ("status".to_string(), Json::Str("checked".to_string())),
                                (
                                    "evidence_kind".to_string(),
                                    Json::Str("unsat_drat_kernel_checked".to_string()),
                                ),
                                ("drat_checked_obligations".to_string(), Json::Int(14)),
                                ("rejected_obligations".to_string(), Json::Int(0)),
                                (
                                    "assumptions".to_string(),
                                    Json::Array(vec![
                                        Json::Str(shared_unproved.to_string()),
                                        Json::Str("xiryu_kernel_tcb".to_string()),
                                        Json::Str("cnf_reflects_spec".to_string()),
                                    ]),
                                ),
                            ]),
                        ),
                        (
                            "explicit_search".to_string(),
                            Json::Object(vec![
                                ("status".to_string(), Json::Str("checked".to_string())),
                                (
                                    "assumptions".to_string(),
                                    Json::Array(vec![
                                        Json::Str(shared_unproved.to_string()),
                                        Json::Str("explicit_search_engine_unproved".to_string()),
                                        Json::Str("bounded_depth_only".to_string()),
                                    ]),
                                ),
                            ]),
                        ),
                    ]),
                ),
                (
                    "assumptions".to_string(),
                    Json::Array(vec![
                        Json::Str(shared_unproved.to_string()),
                        Json::Str("spec_models_real_system".to_string()),
                        Json::Str(shared_not_covered.to_string()),
                        Json::Str("tv_is_per_instance_1step_only".to_string()),
                        Json::Str("xiryu_kernel_tcb".to_string()),
                    ]),
                ),
            ]);

            engine.attach_tier2_evidence(
                &mut ev,
                domain_name,
                Tier2Assurance::NativeDomainTvExplore,
                21,
            );
            // Second call verifies idempotency on stages and assumptions.
            engine.attach_tier2_evidence(
                &mut ev,
                domain_name,
                Tier2Assurance::NativeDomainTvExplore,
                21,
            );

            assert_eq!(
                ev.get("surface").and_then(Json::as_str),
                Some(NATIVE_DOMAIN_SURFACE)
            );
            assert_eq!(ev.get("kernel_certified").and_then(Json::as_bool), Some(true));
            assert!(ev.get("external_frontend").is_none());

            let sf = ev.get("shared_frontend").expect("shared_frontend present");
            assert_eq!(sf.get("present").and_then(Json::as_bool), Some(false));
            assert!(matches!(sf.get("component"), Some(Json::Null)));
            assert_eq!(
                sf.get("shared_by").and_then(Json::as_array).map(|a| a.len()),
                Some(0)
            );
            assert_eq!(sf.get("checked_by_tv").and_then(Json::as_bool), Some(false));
            assert!(matches!(sf.get("assumption"), Some(Json::Null)));

            let stages = ev.get("stages").expect("stages object");

            let parsing = stages.get("parsing").expect("stages.parsing object");
            assert_eq!(
                parsing.get("shared_frontend").and_then(Json::as_bool),
                Some(false),
                "{domain_name}: stages.parsing.shared_frontend must be false"
            );
            assert_eq!(
                parsing.get("subject").and_then(Json::as_str),
                Some("independent_domain_source_path_a_and_path_b"),
                "{domain_name}: stages.parsing.subject must reflect independent Path A/B"
            );
            assert_eq!(
                parsing.get("component").and_then(Json::as_str),
                Some(domain_name),
                "{domain_name}: stages.parsing.component must not remain xiryu-decl-ir"
            );
            assert_eq!(
                parsing.get("status").and_then(Json::as_str),
                Some("executed")
            );
            assert_eq!(
                parsing.get("evidence_kind").and_then(Json::as_str),
                Some("runtime_parse_check")
            );
            let p_assump = parsing
                .get("assumptions")
                .and_then(Json::as_array)
                .expect("stages.parsing.assumptions array");
            assert!(
                !p_assump
                    .iter()
                    .any(|a| matches!(a.as_str(), Some(s) if s == shared_unproved || s == shared_not_covered)),
                "{domain_name}: stages.parsing must not claim shared declarative frontend: {p_assump:?}"
            );
            assert!(p_assump
                .iter()
                .any(|a| a.as_str() == Some("spec_models_real_system")));
            assert_eq!(
                p_assump
                    .iter()
                    .filter(|a| a.as_str() == Some(NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION))
                    .count(),
                1,
                "{domain_name}: stages.parsing must disclose correlated risk idempotently"
            );

            let tv = stages
                .get("dsfl_translation")
                .expect("stages.dsfl_translation object");
            assert_eq!(
                tv.get("subject").and_then(Json::as_str),
                Some("independent_source_path_a_vs_path_b"),
                "{domain_name}: stages.dsfl_translation.subject must reflect independent source paths"
            );
            assert_eq!(tv.get("status").and_then(Json::as_str), Some("checked"));
            assert_eq!(
                tv.get("evidence_kind").and_then(Json::as_str),
                Some("drat_1step_tv")
            );
            assert_eq!(tv.get("tv_status").and_then(Json::as_str), Some("PASS"));
            assert_eq!(tv.get("obligations_checked").and_then(Json::as_i64), Some(21));
            let tv_assump = tv
                .get("assumptions")
                .and_then(Json::as_array)
                .expect("stages.dsfl_translation.assumptions array");
            assert!(
                !tv_assump
                    .iter()
                    .any(|a| matches!(a.as_str(), Some(s) if s == shared_unproved || s == shared_not_covered)),
                "{domain_name}: stages.dsfl_translation must not claim shared declarative frontend outside TV: {tv_assump:?}"
            );
            assert!(tv_assump
                .iter()
                .any(|a| a.as_str() == Some("tv_is_per_instance_1step_only")));
            assert!(tv_assump
                .iter()
                .any(|a| a.as_str() == Some("xiryu_kernel_tcb")));
            assert_eq!(
                tv_assump
                    .iter()
                    .filter(|a| a.as_str() == Some(NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION))
                    .count(),
                1,
                "{domain_name}: stages.dsfl_translation must disclose correlated risk idempotently"
            );

            let sol_assump = stages
                .get("solver")
                .and_then(|s| s.get("assumptions"))
                .and_then(Json::as_array)
                .expect("stages.solver.assumptions array");
            assert!(
                !sol_assump
                    .iter()
                    .any(|a| matches!(a.as_str(), Some(s) if s == shared_unproved || s == shared_not_covered)),
                "{domain_name}: stages.solver must not retain shared declarative frontend assumption: {sol_assump:?}"
            );
            assert!(sol_assump
                .iter()
                .any(|a| a.as_str() == Some("xiryu_kernel_tcb")));
            assert!(sol_assump
                .iter()
                .any(|a| a.as_str() == Some("cnf_reflects_spec")));

            let exp_assump = stages
                .get("explicit_search")
                .and_then(|s| s.get("assumptions"))
                .and_then(Json::as_array)
                .expect("stages.explicit_search.assumptions array");
            assert!(
                !exp_assump
                    .iter()
                    .any(|a| matches!(a.as_str(), Some(s) if s == shared_unproved || s == shared_not_covered)),
                "{domain_name}: stages.explicit_search must not retain shared declarative frontend assumption: {exp_assump:?}"
            );
            assert!(exp_assump
                .iter()
                .any(|a| a.as_str() == Some("explicit_search_engine_unproved")));
            assert!(exp_assump
                .iter()
                .any(|a| a.as_str() == Some("bounded_depth_only")));

            let top_assump = ev
                .get("assumptions")
                .and_then(Json::as_array)
                .expect("top-level assumptions array");
            assert!(
                !top_assump
                    .iter()
                    .any(|a| matches!(a.as_str(), Some(s) if s == shared_unproved || s == shared_not_covered || s == EXTERNAL_FRONTEND_ASSUMPTION)),
                "{domain_name}: top-level assumptions must not retain shared/external frontend assumptions: {top_assump:?}"
            );
            assert!(top_assump
                .iter()
                .any(|a| a.as_str() == Some("spec_models_real_system")));
            assert!(top_assump
                .iter()
                .any(|a| a.as_str() == Some("xiryu_kernel_tcb")));
            assert_eq!(
                top_assump
                    .iter()
                    .filter(|a| a.as_str() == Some(NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION))
                    .count(),
                1,
                "{domain_name}: top-level correlated risk assumption must be idempotent"
            );
        }
    }

    /// Oracle: `[Q8]` Tier 2 bundle claiming Tier 1 `x.frontend.origin` (in either
    /// `origin_entries` or `annotated_dsl`) fails closed with `TierConflict` (exit 2).
    pub fn contract_tier2_rejects_tier1_frontend_origin_conflict<E: VerifiedDomainEngine>(
        engine: &E,
        cfg: &SolverConfig,
    ) {
        for (in_entry, in_dsl) in [(true, false), (false, true)] {
            let dom = FixtureDomain {
                tier1_origin_in_entry: in_entry,
                tier1_origin_in_dsl: in_dsl,
                ..Default::default()
            };
            let err = engine
                .compile_and_validate_domain(
                    &dom,
                    FIXTURE_GOOD_SRC,
                    "conflict.fxm",
                    TvScope::IncludeTransitions,
                    cfg,
                )
                .expect_err("Tier 1 origin inside Tier 2 domain must fail closed");
            assert!(
                matches!(err, VerifiedDomainError::TierConflict { .. }),
                "in_entry={in_entry}, in_dsl={in_dsl}: got {err:?}"
            );
            assert_eq!(err.exit_code(), 2);
        }
    }

    /// Oracle: `[Q10]` source-level `domain_mutants` returns mutants carrying `#421`-aligned
    /// `role`/`group`/`src` metadata whose mutated source re-validates through Path A + Path B.
    pub fn contract_domain_mutants_hook_revalidates_mutated_source<E: VerifiedDomainEngine>(
        engine: &E,
        cfg: &SolverConfig,
    ) {
        let dom = FixtureDomain::default();
        let mutants = dom
            .domain_mutants(FIXTURE_GOOD_SRC, "good.fxm")
            .expect("mutants");
        assert_eq!(mutants.len(), 2);
        assert_eq!(mutants[0].role, MetaRole::User);
        assert_eq!(mutants[0].group.as_deref(), Some("fixture:go"));
        assert_eq!(mutants[1].role, MetaRole::Synthetic);
        for m in &mutants {
            let validated = engine
                .compile_and_validate_domain(
                    &dom,
                    &m.mutated_source,
                    &format!("mutant:{}.fxm", m.id),
                    TvScope::IncludeTransitions,
                    cfg,
                )
                .unwrap_or_else(|e| panic!("mutant {} failed TV: {e}", m.id));
            assert_eq!(validated.tv_status, "PASS");
        }
    }
}
