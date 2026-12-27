//! Persistent BoDD Phase A boundary for generated `.dsl` origin/synthetic annotations,
//! `decl_meta` noise filtering/grouping, and Tier 1 evidence separation (Issue #421).
//!
//! Zero I/O: accepts already-parsed [`SpecAnnotations`], pure target metadata records,
//! and JSON/text evidence fields. All Phase A decisions are resolved and frozen below:
//!
//! - **`[Q1]` Valid `x.meta.role` values**: exact lowercase ASCII `"user"` or `"synthetic"`.
//!   Any other value (including uppercase/mixed case like `"Synthetic"`, `"helper"`, or empty)
//!   fails closed with [`MetaOriginError::InvalidRole`] (CLI exit 2). Absent `x.meta.role`
//!   defaults to [`MetaRole::User`].
//! - **`[Q2]` Valid `x.meta.group` format**: non-empty ASCII token matching
//!   `^[A-Za-z0-9][A-Za-z0-9._:/-]*$`. Rejects empty strings, leading punctuation, whitespace,
//!   control characters, and non-ASCII characters with [`MetaOriginError::InvalidGroup`]
//!   (CLI exit 2).
//! - **`[Q3]` Valid `x.frontend.origin` format & multi-origin policy**: non-empty ASCII token
//!   matching `^[A-Za-z0-9][A-Za-z0-9._:/-]*$`. Rejects invalid tokens with
//!   [`MetaOriginError::InvalidFrontendOrigin`] (CLI exit 2). Multiple distinct origins across
//!   different blocks in one spec (e.g., composed or multi-file `include` specs) are accepted
//!   and collected in sorted, deduplicated order. Extension keys outside
//!   `{x.meta.role, x.meta.group, x.frontend.origin}` are ignored so the open `x.<ns>.<key>`
//!   extension convention stays backward compatible.
//! - **`[Q4]` Duplicate keys & `src` normalization**: duplicate occurrences of any of the three
//!   known keys inside a single annotation block fail closed with
//!   [`MetaOriginError::DuplicateKey`] (CLI exit 2). `src` entries are preserved in first-seen
//!   deduplicated order without synthesizing fake paths.
//! - **`[Q5]` Lookup key & zero-impact default**: [`SpecMetaOrigin`] indexes entries by
//!   `(Option<String>, usize)` (matching `SpecAnnotations::by_loc` and resolved source lines).
//!   When a block has none of the three keys, [`MetaOriginPolicy::parse_block_origin`] returns
//!   `Ok(None)`. Handwritten `.dsl` specs without these keys produce empty
//!   [`SpecMetaOrigin`] and experience zero change in mutation lists, grouping, `Assurance`,
//!   `unmodeled`, or `xiryu-evidence/v1` JSON.
//! - **`[Q6]` Filtering semantics (`include_synthetic`)**: when `include_synthetic == false`,
//!   targets with `role == MetaRole::Synthetic` are excluded across all mutation categories
//!   (`Weakening`, `LivenessSupport`, `PropertyStrengthening`) via a stable partition preserving
//!   encounter order in both `active` and `excluded_synthetic`. When `include_synthetic == true`,
//!   all targets stay in `active` and `excluded_synthetic` is empty.
//! - **`[Q7]` Grouping semantics & worst-status rollup**: targets with `group: Some(id)` are
//!   coalesced into one [`MetaTargetGroup`] per `id` (first-seen group order; first-seen member
//!   order; first-seen deduplicated `src`). Targets with `group: None` remain singleton groups
//!   and are never merged together. `rollup_outcome` picks the highest-severity outcome using
//!   `Failed > Vacuous > Inconclusive > ReviewRequired > Waived > Passed` (or `None` if all
//!   members have `outcome == None`).
//! - **`[Q8]` Tier 1 evidence separation**: when `origins` is empty, `apply_origin_to_assurance`,
//!   `apply_origin_to_unmodeled`, and `attach_origin_evidence` are exact no-ops. When non-empty,
//!   origins are sorted and deduplicated (`norm`), `Assurance` and `unmodeled` explicitly state
//!   that lowering from `norm.join(", ")` to `.dsl` is NOT independently translation-validated
//!   (trusted boundary), and `attach_origin_evidence` idempotently sets top-level
//!   `external_frontend` and adds [`EXTERNAL_FRONTEND_ASSUMPTION`] to `assumptions` without
//!   modifying `kernel_certified`.
//! - **`[Q9]` Synthetic filtering never hides origin**: even when every target in a spec is
//!   marked `x.meta.role: synthetic` and filtered out during `decl_meta`, any
//!   `x.frontend.origin` on those blocks MUST remain in [`SpecMetaOrigin::frontend_origins`]
//!   and taint `Assurance`, `unmodeled`, and `external_frontend`.
//!
//! ## Phase C Host Wiring Table (Reference for Integration Phase)
//!
//! | Host site | Trigger / Hook | Policy call | Contract / Ordering |
//! | --- | --- | --- | --- |
//! | `src/annotations.rs` | After `parse_block` / `read_dsl_annotations` | `extract_spec_origin` | Fail closed as `AnnotationError` (exit 2) before verification starts |
//! | `src/decl_meta.rs` | Candidate generation (`generate_decl_*`) | `effective_role`, `filter_targets` | Default `include_synthetic = false`; `--include-synthetic` opts back in; report `excluded_synthetic_count` explicitly when all mutants are excluded |
//! | `src/decl_meta.rs` | Reporting / JSON report assembly | `group_targets`, `format_src_locations` | Preserve 1-to-1 output when no `x.meta.group` / `src` is present |
//! | `src/decl.rs` / `src/cli/` | Rendering `[xiryu] Assurance:` and `[xiryu] Scope: ...; unmodeled:` | `apply_origin_to_assurance`, `apply_origin_to_unmodeled` | Keep base prefix intact; skip when `frontend_origins` is empty |
//! | `src/evidence.rs` | Building `xiryu-evidence/v1` JSON | `attach_origin_evidence` | No-op when `frontend_origins` is empty; never flips `kernel_certified` |

use std::collections::BTreeMap;
use std::fmt;

use crate::annotations::SpecAnnotations;
use crate::json::Json;

/// Extension key identifying whether a declaration is user-authored or generator scaffolding.
pub const EXT_META_ROLE: &str = "x.meta.role";
/// Extension key grouping multiple expanded `.dsl` lines/actions from one source construct.
pub const EXT_META_GROUP: &str = "x.meta.group";
/// Extension key identifying an external single-path generator frontend that emitted the `.dsl`.
pub const EXT_FRONTEND_ORIGIN: &str = "x.frontend.origin";
/// Assumption token recorded in `xiryu-evidence/v1` when `x.frontend.origin` is present.
pub const EXTERNAL_FRONTEND_ASSUMPTION: &str = "external_frontend_lowering_unproved";

/// Role of a declarative `.dsl` target under `#: x.meta.role:` (`[Q1]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default)]
pub enum MetaRole {
    #[default]
    User,
    Synthetic,
}

/// Fail-closed validation error for origin/synthetic extension annotations (CLI exit 2).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MetaOriginError {
    InvalidRole {
        value: String,
        file: Option<String>,
        line: usize,
    },
    InvalidGroup {
        value: String,
        file: Option<String>,
        line: usize,
    },
    InvalidFrontendOrigin {
        value: String,
        file: Option<String>,
        line: usize,
    },
    DuplicateKey {
        key: String,
        file: Option<String>,
        line: usize,
    },
}

impl fmt::Display for MetaOriginError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let write_loc = |f: &mut fmt::Formatter<'_>, file: &Option<String>, line: usize| match file
            .as_deref()
            .filter(|s| !s.is_empty())
        {
            Some(file) => write!(f, "{file}:{line}: "),
            None => write!(f, "line {line}: "),
        };
        match self {
            MetaOriginError::InvalidRole { value, file, line } => {
                write_loc(f, file, *line)?;
                write!(
                    f,
                    "invalid `{EXT_META_ROLE}` value {value:?} (expected `user` or `synthetic`)"
                )
            }
            MetaOriginError::InvalidGroup { value, file, line } => {
                write_loc(f, file, *line)?;
                write!(
                    f,
                    "invalid `{EXT_META_GROUP}` value {value:?} (expected [A-Za-z0-9][A-Za-z0-9._:/-]*)"
                )
            }
            MetaOriginError::InvalidFrontendOrigin { value, file, line } => {
                write_loc(f, file, *line)?;
                write!(
                    f,
                    "invalid `{EXT_FRONTEND_ORIGIN}` value {value:?} (expected [A-Za-z0-9][A-Za-z0-9._:/-]*)"
                )
            }
            MetaOriginError::DuplicateKey { key, file, line } => {
                write_loc(f, file, *line)?;
                write!(f, "duplicate extension key {key:?} in annotation block")
            }
        }
    }
}

impl std::error::Error for MetaOriginError {}

/// Validated origin/synthetic metadata attached to one declaration block.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MetaTargetOrigin {
    pub role: MetaRole,
    pub group: Option<String>,
    pub frontend_origin: Option<String>,
    pub src: Vec<String>,
}

/// Spec-wide validated origin/synthetic index keyed by `(file, 1-based line)` (`[Q5]`, `[Q9]`).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct SpecMetaOrigin {
    pub by_loc: BTreeMap<(Option<String>, usize), MetaTargetOrigin>,
    /// Sorted, deduplicated `x.frontend.origin` values across all blocks (including synthetic).
    pub frontend_origins: Vec<String>,
}

/// Mutation audit category in `decl_meta` (`[Q6]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum MetaTargetCategory {
    Weakening,
    LivenessSupport,
    PropertyStrengthening,
}

/// Normalized severity outcome for group-level rollup (`[Q7]`).
///
/// Severity order (strictly descending):
/// `Failed > Vacuous > Inconclusive > ReviewRequired > Waived > Passed`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum MetaOutcomeKind {
    Failed,
    Vacuous,
    Inconclusive,
    ReviewRequired,
    Waived,
    Passed,
}

/// One mutation target enriched with origin/synthetic metadata for filtering and grouping.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MetaTargetRecord {
    pub id: String,
    pub category: MetaTargetCategory,
    pub kind: String,
    pub label: String,
    pub file: Option<String>,
    pub line: usize,
    pub role: MetaRole,
    pub group: Option<String>,
    pub src: Vec<String>,
    pub outcome: Option<MetaOutcomeKind>,
}

/// Output of [`MetaOriginPolicy::filter_targets`] (`[Q6]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MetaFilterResult {
    pub active: Vec<MetaTargetRecord>,
    pub excluded_synthetic: Vec<MetaTargetRecord>,
    pub excluded_synthetic_count: usize,
}

/// Grouped report entry produced by [`MetaOriginPolicy::group_targets`] (`[Q7]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MetaTargetGroup {
    pub group_id: Option<String>,
    pub src: Vec<String>,
    pub members: Vec<MetaTargetRecord>,
    pub rollup_outcome: Option<MetaOutcomeKind>,
}

/// Pure, zero-I/O contract for generated `.dsl` origin/synthetic annotations,
/// `decl_meta` noise filtering/grouping, and Tier 1 evidence separation.
pub trait MetaOriginPolicy {
    /// Parse and validate origin/synthetic keys from one annotation block (`[Q1]`–`[Q4]`).
    ///
    /// Postconditions:
    /// - Returns `Ok(None)` when `ext` contains none of [`EXT_META_ROLE`], [`EXT_META_GROUP`],
    ///   or [`EXT_FRONTEND_ORIGIN`] (unknown `x.<ns>.<key>` keys are ignored).
    /// - Rejects duplicate occurrences of any of the three known keys with
    ///   [`MetaOriginError::DuplicateKey`].
    /// - Validates `x.meta.role` (`user` | `synthetic`), `x.meta.group`, and `x.frontend.origin`
    ///   (`^[A-Za-z0-9][A-Za-z0-9._:/-]*$`), failing closed on invalid values.
    /// - Absent `x.meta.role` defaults to [`MetaRole::User`].
    /// - Preserves `src` in first-seen deduplicated order.
    fn parse_block_origin(
        &self,
        file: Option<&str>,
        line: usize,
        src: &[String],
        ext: &[(String, String)],
    ) -> Result<Option<MetaTargetOrigin>, MetaOriginError>;

    /// Extract spec-wide validated metadata from [`SpecAnnotations`] (`[Q3]`, `[Q5]`, `[Q9]`).
    ///
    /// Postconditions:
    /// - Iterates `anns.by_loc` in deterministic ascending `(file, line)` order.
    /// - Inserts every `Some(origin)` returned by [`Self::parse_block_origin`] into `by_loc`.
    /// - Collects every `frontend_origin` (including on `MetaRole::Synthetic` blocks) into
    ///   `frontend_origins`, sorted ascending and deduplicated.
    fn extract_spec_origin(
        &self,
        anns: &SpecAnnotations,
    ) -> Result<SpecMetaOrigin, MetaOriginError>;

    /// Resolve the effective [`MetaRole`] at `(file, line)` (`[Q5]`).
    ///
    /// Returns [`MetaRole::Synthetic`] iff `origin.by_loc` contains `(file, line)` with
    /// `role == MetaRole::Synthetic`; otherwise returns [`MetaRole::User`].
    fn effective_role(&self, origin: &SpecMetaOrigin, file: Option<&str>, line: usize) -> MetaRole;

    /// Filter `decl_meta` mutation targets according to `include_synthetic` (`[Q6]`).
    ///
    /// Postconditions:
    /// - Stable partition: preserves original relative order in both `active` and
    ///   `excluded_synthetic`.
    /// - When `include_synthetic == false`, only `MetaRole::User` targets remain in `active`.
    /// - When `include_synthetic == true`, all targets remain in `active` and
    ///   `excluded_synthetic` is empty.
    /// - `excluded_synthetic_count == excluded_synthetic.len()`.
    fn filter_targets(
        &self,
        targets: &[MetaTargetRecord],
        include_synthetic: bool,
    ) -> MetaFilterResult;

    /// Group mutation targets by `group` and compute worst-severity rollup (`[Q7]`).
    ///
    /// Postconditions:
    /// - Targets with `group: Some(id)` are merged into a single [`MetaTargetGroup`] per `id`
    ///   (preserving first-seen group order and first-seen member order).
    /// - Targets with `group: None` produce singleton groups and are never merged together.
    /// - Group `src` collects member `src` entries in first-seen deduplicated order.
    /// - `rollup_outcome` is `None` iff all members have `outcome == None`; otherwise the
    ///   highest-severity outcome (`Failed > Vacuous > Inconclusive > ReviewRequired > Waived > Passed`).
    fn group_targets(&self, targets: &[MetaTargetRecord]) -> Vec<MetaTargetGroup>;

    /// Format deduplicated non-empty `#: src:` locations separated by `", "` (`[Q8]`).
    ///
    /// Returns `None` when `src` contains no non-empty entries.
    fn format_src_locations(&self, src: &[String]) -> Option<String>;

    /// Annotate a `[xiryu] Assurance:` line when `origins` is non-empty (`[Q8]`).
    ///
    /// Postconditions:
    /// - Empty `origins` returns `base_assurance.to_owned()` verbatim.
    /// - Non-empty `origins` are sorted and deduplicated (`norm`) and append:
    ///   `external frontend origin: <norm.join(", ")> (lowering to .dsl is NOT independently translation-validated; trusted boundary)`
    ///   separated by `"; "` when `base_assurance` is non-empty.
    fn apply_origin_to_assurance(&self, base_assurance: &str, origins: &[String]) -> String;

    /// Annotate an `unmodeled:` clause when `origins` is non-empty (`[Q8]`).
    ///
    /// Postconditions:
    /// - Empty `origins` returns `base_unmodeled.to_owned()` verbatim.
    /// - Non-empty `origins` are sorted and deduplicated (`norm`) and append:
    ///   `front-end lowering from <norm.join(", ")> to .dsl is NOT independently translation-validated (trusted boundary)`
    ///   separated by `"; "` when `base_unmodeled` is non-empty.
    fn apply_origin_to_unmodeled(&self, base_unmodeled: &str, origins: &[String]) -> String;

    /// Idempotently attach `external_frontend` metadata to `xiryu-evidence/v1` JSON (`[Q8]`).
    ///
    /// Postconditions:
    /// - Empty `origins` is a strict no-op (`ev` untouched).
    /// - Non-object `ev` is a no-op.
    /// - Non-empty `origins` are sorted and deduplicated (`norm`):
    ///   - Inserts or replaces `"external_frontend"` with:
    ///     `{"present": true, "origins": norm, "translation_validated": false, "assumption": "external_frontend_lowering_unproved"}`.
    ///   - Ensures `"assumptions"` array contains [`EXTERNAL_FRONTEND_ASSUMPTION`] without
    ///     duplicates (preserving existing elements in order).
    ///   - Leaves `"kernel_certified"` untouched.
    fn attach_origin_evidence(&self, ev: &mut Json, origins: &[String]);
}

pub mod conformance {
    use crate::annotations::{SpecAnnotations, TargetAnnotation};
    use crate::json::Json;

    use super::{
        MetaOriginError, MetaOriginPolicy, MetaOutcomeKind, MetaRole, MetaTargetCategory,
        MetaTargetOrigin, MetaTargetRecord, EXTERNAL_FRONTEND_ASSUMPTION, EXT_FRONTEND_ORIGIN,
        EXT_META_GROUP, EXT_META_ROLE,
    };

    fn ann(
        file: Option<&str>,
        line: usize,
        src: Vec<&str>,
        ext: Vec<(&str, &str)>,
    ) -> TargetAnnotation {
        TargetAnnotation {
            target_kind: "action".to_string(),
            target_name: Some("act".to_string()),
            directive: "action".to_string(),
            prop_group: None,
            prop_index: None,
            file: file.map(str::to_owned),
            line,
            doc_label: None,
            id: None,
            values: None,
            refs: Vec::new(),
            src: src.into_iter().map(str::to_owned).collect(),
            ext: ext
                .into_iter()
                .map(|(k, v)| (k.to_owned(), v.to_owned()))
                .collect(),
        }
    }

    fn target(
        id: &str,
        category: MetaTargetCategory,
        role: MetaRole,
        group: Option<&str>,
        src: Vec<&str>,
        outcome: Option<MetaOutcomeKind>,
    ) -> MetaTargetRecord {
        MetaTargetRecord {
            id: id.to_string(),
            category,
            kind: "weaken_guard_drop".to_string(),
            label: format!("label-{id}"),
            file: Some("spec.dsl".to_string()),
            line: 10,
            role,
            group: group.map(str::to_owned),
            src: src.into_iter().map(str::to_owned).collect(),
            outcome,
        }
    }

    fn ext(pairs: &[(&str, &str)]) -> Vec<(String, String)> {
        pairs
            .iter()
            .map(|(k, v)| ((*k).to_string(), (*v).to_string()))
            .collect()
    }

    fn strs(items: &[&str]) -> Vec<String> {
        items.iter().map(|s| (*s).to_string()).collect()
    }

    /// Oracle: `[Q3]`/`[Q5]` handwritten blocks without reserved origin/meta keys return `Ok(None)`,
    /// and unknown `x.<ns>.<key>` keys pass through ignored.
    pub fn contract_handwritten_ext_returns_none_and_ignores_unknown_keys<P: MetaOriginPolicy>(
        policy: &P,
    ) {
        let src = strs(&["src/app.rs:12"]);
        assert_eq!(
            policy.parse_block_origin(Some("a.dsl"), 3, &src, &[]),
            Ok(None)
        );
        assert_eq!(
            policy.parse_block_origin(
                Some("a.dsl"),
                3,
                &src,
                &ext(&[("x.vendor.tag", "beta"), ("x.meta.custom", "kept_ignored")])
            ),
            Ok(None)
        );
    }

    /// Oracle: `[Q1]`–`[Q4]` valid `x.meta.role`, `x.meta.group`, `x.frontend.origin` parse cleanly
    /// and preserve first-seen deduplicated `src`.
    pub fn contract_parses_valid_role_group_origin_and_dedups_src<P: MetaOriginPolicy>(policy: &P) {
        let parsed = policy
            .parse_block_origin(
                Some("gen.dsl"),
                7,
                &strs(&["gen/a.src:10", "gen/b.src:20", "gen/a.src:10"]),
                &ext(&[
                    (EXT_META_ROLE, "synthetic"),
                    (EXT_META_GROUP, "route/pay:1"),
                    (EXT_FRONTEND_ORIGIN, "openapi-gen/3.1"),
                    ("x.other.note", "ignored"),
                ]),
            )
            .expect("valid block origin");
        assert_eq!(
            parsed,
            Some(MetaTargetOrigin {
                role: MetaRole::Synthetic,
                group: Some("route/pay:1".to_string()),
                frontend_origin: Some("openapi-gen/3.1".to_string()),
                src: strs(&["gen/a.src:10", "gen/b.src:20"]),
            })
        );

        let user_explicit = policy
            .parse_block_origin(
                Some("gen.dsl"),
                8,
                &[],
                &ext(&[(EXT_META_ROLE, "user")]),
            )
            .expect("valid explicit user role");
        assert_eq!(
            user_explicit,
            Some(MetaTargetOrigin {
                role: MetaRole::User,
                group: None,
                frontend_origin: None,
                src: Vec::new(),
            })
        );

        let default_role = policy
            .parse_block_origin(
                Some("gen.dsl"),
                9,
                &[],
                &ext(&[(EXT_META_GROUP, "grp_1.a-2")]),
            )
            .expect("group without role defaults to User");
        assert_eq!(
            default_role.as_ref().map(|o| o.role),
            Some(MetaRole::User)
        );
    }

    /// Oracle: `[Q1]` invalid `x.meta.role` values fail closed with `MetaOriginError::InvalidRole`.
    pub fn contract_rejects_invalid_role_values<P: MetaOriginPolicy>(policy: &P) {
        for bad in ["", "Synthetic", "SYNTHETIC", "USER", "helper", "synthetic "] {
            assert_eq!(
                policy.parse_block_origin(
                    Some("s.dsl"),
                    5,
                    &[],
                    &ext(&[(EXT_META_ROLE, bad)])
                ),
                Err(MetaOriginError::InvalidRole {
                    value: bad.to_string(),
                    file: Some("s.dsl".to_string()),
                    line: 5,
                }),
                "bad role={bad:?}"
            );
        }
    }

    /// Oracle: `[Q2]` invalid `x.meta.group` identifiers fail closed with `MetaOriginError::InvalidGroup`.
    pub fn contract_rejects_invalid_group_identifiers<P: MetaOriginPolicy>(policy: &P) {
        for bad in [
            "",
            ".lead",
            "-lead",
            "_lead",
            "/lead",
            ":lead",
            "has space",
            "bad\tchar",
            "bad\nline",
            "non_ascii_龍",
        ] {
            assert_eq!(
                policy.parse_block_origin(None, 11, &[], &ext(&[(EXT_META_GROUP, bad)])),
                Err(MetaOriginError::InvalidGroup {
                    value: bad.to_string(),
                    file: None,
                    line: 11,
                }),
                "bad group={bad:?}"
            );
        }
    }

    /// Oracle: `[Q3]` invalid `x.frontend.origin` identifiers fail closed with
    /// `MetaOriginError::InvalidFrontendOrigin`.
    pub fn contract_rejects_invalid_frontend_origin_identifiers<P: MetaOriginPolicy>(policy: &P) {
        for bad in [
            "",
            ".gen",
            "-gen",
            "_gen",
            "my gen",
            "gen\x07",
            "gen\n",
            "gen_日本語",
        ] {
            assert_eq!(
                policy.parse_block_origin(
                    Some("f.dsl"),
                    4,
                    &[],
                    &ext(&[(EXT_FRONTEND_ORIGIN, bad)])
                ),
                Err(MetaOriginError::InvalidFrontendOrigin {
                    value: bad.to_string(),
                    file: Some("f.dsl".to_string()),
                    line: 4,
                }),
                "bad origin={bad:?}"
            );
        }
    }

    /// Oracle: `[Q4]` duplicate reserved keys inside one block fail closed with
    /// `MetaOriginError::DuplicateKey`.
    pub fn contract_rejects_duplicate_reserved_keys_in_block<P: MetaOriginPolicy>(policy: &P) {
        for key in [EXT_META_ROLE, EXT_META_GROUP, EXT_FRONTEND_ORIGIN] {
            let valid_val = match key {
                EXT_META_ROLE => "synthetic",
                EXT_META_GROUP => "g1",
                _ => "gen1",
            };
            assert_eq!(
                policy.parse_block_origin(
                    Some("dup.dsl"),
                    2,
                    &[],
                    &ext(&[(key, valid_val), (key, valid_val)])
                ),
                Err(MetaOriginError::DuplicateKey {
                    key: key.to_string(),
                    file: Some("dup.dsl".to_string()),
                    line: 2,
                }),
                "dup key={key}"
            );
        }
    }

    /// Oracle: `[Q3]`/`[Q5]`/`[Q9]` `extract_spec_origin` sorts and deduplicates `frontend_origins`
    /// across all blocks, including `MetaRole::Synthetic` blocks, and omits handwritten blocks.
    pub fn contract_extract_spec_origin_sorts_dedups_origins_and_keeps_synthetic_origin<
        P: MetaOriginPolicy,
    >(
        policy: &P,
    ) {
        let mut anns = SpecAnnotations::default();
        anns.by_loc.insert(
            (Some("a.dsl".to_string()), 1),
            ann(
                Some("a.dsl"),
                1,
                vec!["src/raw.rs:1"],
                vec![("x.vendor.id", "v1")],
            ),
        );
        anns.by_loc.insert(
            (Some("a.dsl".to_string()), 10),
            ann(
                Some("a.dsl"),
                10,
                vec!["model.spec:10"],
                vec![
                    (EXT_META_ROLE, "synthetic"),
                    (EXT_FRONTEND_ORIGIN, "zeta-gen"),
                ],
            ),
        );
        anns.by_loc.insert(
            (Some("b.dsl".to_string()), 2),
            ann(
                Some("b.dsl"),
                2,
                vec!["api.yaml:22"],
                vec![(EXT_FRONTEND_ORIGIN, "alpha-gen")],
            ),
        );
        anns.by_loc.insert(
            (Some("b.dsl".to_string()), 8),
            ann(
                Some("b.dsl"),
                8,
                vec![],
                vec![(EXT_FRONTEND_ORIGIN, "zeta-gen")],
            ),
        );

        let extracted = policy
            .extract_spec_origin(&anns)
            .expect("valid spec origin extraction");
        assert_eq!(extracted.by_loc.len(), 3);
        assert!(!extracted.by_loc.contains_key(&(Some("a.dsl".to_string()), 1)));
        assert_eq!(extracted.frontend_origins, strs(&["alpha-gen", "zeta-gen"]));
    }

    /// Oracle: `[Q1]`–`[Q3]` `extract_spec_origin` fails closed on the first invalid block in
    /// deterministic ascending `(file, line)` order.
    pub fn contract_extract_spec_origin_rejects_invalid_annotation_fail_closed<
        P: MetaOriginPolicy,
    >(
        policy: &P,
    ) {
        let mut anns = SpecAnnotations::default();
        anns.by_loc.insert(
            (Some("z.dsl".to_string()), 1),
            ann(
                Some("z.dsl"),
                1,
                vec![],
                vec![(EXT_FRONTEND_ORIGIN, "bad origin")],
            ),
        );
        anns.by_loc.insert(
            (Some("a.dsl".to_string()), 3),
            ann(
                Some("a.dsl"),
                3,
                vec![],
                vec![(EXT_META_ROLE, "bogus")],
            ),
        );
        assert_eq!(
            policy.extract_spec_origin(&anns),
            Err(MetaOriginError::InvalidRole {
                value: "bogus".to_string(),
                file: Some("a.dsl".to_string()),
                line: 3,
            })
        );
    }

    /// Oracle: `[Q5]` `effective_role` returns `Synthetic` only for explicitly annotated synthetic
    /// locations and `User` everywhere else.
    pub fn contract_effective_role_defaults_to_user_when_unannotated<P: MetaOriginPolicy>(
        policy: &P,
    ) {
        let mut anns = SpecAnnotations::default();
        anns.by_loc.insert(
            (Some("gen.dsl".to_string()), 12),
            ann(Some("gen.dsl"), 12, vec![], vec![(EXT_META_ROLE, "synthetic")]),
        );
        anns.by_loc.insert(
            (Some("gen.dsl".to_string()), 15),
            ann(Some("gen.dsl"), 15, vec![], vec![(EXT_META_ROLE, "user")]),
        );
        let origin = policy.extract_spec_origin(&anns).expect("extract");
        assert_eq!(
            policy.effective_role(&origin, Some("gen.dsl"), 12),
            MetaRole::Synthetic
        );
        assert_eq!(
            policy.effective_role(&origin, Some("gen.dsl"), 15),
            MetaRole::User
        );
        assert_eq!(
            policy.effective_role(&origin, Some("gen.dsl"), 99),
            MetaRole::User
        );
        assert_eq!(policy.effective_role(&origin, None, 12), MetaRole::User);
    }

    /// Oracle: `[Q6]` default filtering excludes `Synthetic` across all categories;
    /// `include_synthetic = true` restores all targets in original order.
    pub fn contract_filter_targets_excludes_synthetic_by_default_and_includes_on_opt_in<
        P: MetaOriginPolicy,
    >(
        policy: &P,
    ) {
        let targets = vec![
            target("m1", MetaTargetCategory::Weakening, MetaRole::User, None, vec![], None),
            target(
                "m2",
                MetaTargetCategory::Weakening,
                MetaRole::Synthetic,
                Some("g1"),
                vec!["gen.src:1"],
                None,
            ),
            target(
                "l1",
                MetaTargetCategory::LivenessSupport,
                MetaRole::Synthetic,
                None,
                vec![],
                None,
            ),
            target(
                "p1",
                MetaTargetCategory::PropertyStrengthening,
                MetaRole::Synthetic,
                None,
                vec![],
                None,
            ),
            target(
                "p2",
                MetaTargetCategory::PropertyStrengthening,
                MetaRole::User,
                None,
                vec![],
                None,
            ),
        ];

        let filtered = policy.filter_targets(&targets, false);
        assert_eq!(
            filtered.active.iter().map(|t| t.id.as_str()).collect::<Vec<_>>(),
            vec!["m1", "p2"]
        );
        assert_eq!(
            filtered
                .excluded_synthetic
                .iter()
                .map(|t| t.id.as_str())
                .collect::<Vec<_>>(),
            vec!["m2", "l1", "p1"]
        );
        assert_eq!(filtered.excluded_synthetic_count, 3);

        let included = policy.filter_targets(&targets, true);
        assert_eq!(included.active, targets);
        assert!(included.excluded_synthetic.is_empty());
        assert_eq!(included.excluded_synthetic_count, 0);
    }

    /// Oracle: `[Q5]`/`[Q6]` handwritten target lists without synthetic entries pass through
    /// unchanged.
    pub fn contract_filter_targets_preserves_order_and_is_noop_for_handwritten<
        P: MetaOriginPolicy,
    >(
        policy: &P,
    ) {
        let targets = vec![
            target("a", MetaTargetCategory::Weakening, MetaRole::User, None, vec![], None),
            target("b", MetaTargetCategory::LivenessSupport, MetaRole::User, None, vec![], None),
        ];
        let res = policy.filter_targets(&targets, false);
        assert_eq!(res.active, targets);
        assert!(res.excluded_synthetic.is_empty());
        assert_eq!(res.excluded_synthetic_count, 0);
    }

    /// Oracle: `[Q7]` targets sharing `group: Some(id)` coalesce in first-seen order with
    /// deduplicated `src`, while `group: None` entries remain singleton groups.
    pub fn contract_group_targets_merges_by_group_preserves_order_and_keeps_ungrouped_singletons<
        P: MetaOriginPolicy,
    >(
        policy: &P,
    ) {
        let targets = vec![
            target(
                "m1",
                MetaTargetCategory::Weakening,
                MetaRole::User,
                Some("rule_a"),
                vec!["a.src:10", "shared.src:1"],
                Some(MetaOutcomeKind::Passed),
            ),
            target(
                "u1",
                MetaTargetCategory::Weakening,
                MetaRole::User,
                None,
                vec!["u.src:5"],
                Some(MetaOutcomeKind::Passed),
            ),
            target(
                "m2",
                MetaTargetCategory::Weakening,
                MetaRole::User,
                Some("rule_a"),
                vec!["shared.src:1", "a.src:12"],
                Some(MetaOutcomeKind::ReviewRequired),
            ),
            target(
                "u2",
                MetaTargetCategory::Weakening,
                MetaRole::User,
                None,
                vec![],
                None,
            ),
        ];

        let groups = policy.group_targets(&targets);
        assert_eq!(groups.len(), 3);

        assert_eq!(groups[0].group_id.as_deref(), Some("rule_a"));
        assert_eq!(
            groups[0].members.iter().map(|m| m.id.as_str()).collect::<Vec<_>>(),
            vec!["m1", "m2"]
        );
        assert_eq!(
            groups[0].src,
            strs(&["a.src:10", "shared.src:1", "a.src:12"])
        );
        assert_eq!(groups[0].rollup_outcome, Some(MetaOutcomeKind::ReviewRequired));

        assert_eq!(groups[1].group_id, None);
        assert_eq!(groups[1].members.len(), 1);
        assert_eq!(groups[1].members[0].id, "u1");
        assert_eq!(groups[1].src, strs(&["u.src:5"]));
        assert_eq!(groups[1].rollup_outcome, Some(MetaOutcomeKind::Passed));

        assert_eq!(groups[2].group_id, None);
        assert_eq!(groups[2].members.len(), 1);
        assert_eq!(groups[2].members[0].id, "u2");
        assert!(groups[2].src.is_empty());
        assert_eq!(groups[2].rollup_outcome, None);
    }

    /// Oracle: `[Q7]` severity rollup follows
    /// `Failed > Vacuous > Inconclusive > ReviewRequired > Waived > Passed`.
    pub fn contract_group_targets_rollup_outcome_uses_worst_severity_order<P: MetaOriginPolicy>(
        policy: &P,
    ) {
        let ladder = [
            (MetaOutcomeKind::Passed, MetaOutcomeKind::Waived, MetaOutcomeKind::Waived),
            (
                MetaOutcomeKind::Waived,
                MetaOutcomeKind::ReviewRequired,
                MetaOutcomeKind::ReviewRequired,
            ),
            (
                MetaOutcomeKind::ReviewRequired,
                MetaOutcomeKind::Inconclusive,
                MetaOutcomeKind::Inconclusive,
            ),
            (
                MetaOutcomeKind::Inconclusive,
                MetaOutcomeKind::Vacuous,
                MetaOutcomeKind::Vacuous,
            ),
            (
                MetaOutcomeKind::Vacuous,
                MetaOutcomeKind::Failed,
                MetaOutcomeKind::Failed,
            ),
        ];
        for (lower, higher, expected) in ladder {
            let targets = vec![
                target("lo", MetaTargetCategory::Weakening, MetaRole::User, Some("g"), vec![], Some(lower)),
                target("hi", MetaTargetCategory::Weakening, MetaRole::User, Some("g"), vec![], Some(higher)),
            ];
            let groups = policy.group_targets(&targets);
            assert_eq!(groups.len(), 1);
            assert_eq!(groups[0].rollup_outcome, Some(expected), "{lower:?} vs {higher:?}");
        }
    }

    /// Oracle: `[Q8]` `format_src_locations` deduplicates in first-seen order, skips empties, and
    /// returns `None` when empty.
    pub fn contract_format_src_locations_dedups_skips_empty_and_returns_none_when_empty<
        P: MetaOriginPolicy,
    >(
        policy: &P,
    ) {
        assert_eq!(policy.format_src_locations(&[]), None);
        assert_eq!(policy.format_src_locations(&strs(&["", ""])), None);
        assert_eq!(
            policy.format_src_locations(&strs(&["", "a.rs:1", "b.rs:2", "a.rs:1"])),
            Some("a.rs:1, b.rs:2".to_string())
        );
    }

    /// Oracle: `[Q5]`/`[Q8]` empty `origins` leave `Assurance`, `unmodeled`, and evidence JSON
    /// untouched byte-for-byte.
    pub fn contract_origin_evidence_is_noop_when_origins_empty<P: MetaOriginPolicy>(policy: &P) {
        let base_a = "declarative+tv+explore (1-step DRAT TV passed)";
        let base_u = "shared declarative frontend not covered by TV";
        assert_eq!(policy.apply_origin_to_assurance(base_a, &[]), base_a);
        assert_eq!(policy.apply_origin_to_unmodeled(base_u, &[]), base_u);

        let mut ev = Json::Object(vec![
            ("schema".to_string(), Json::Str("xiryu-evidence/v1".to_string())),
            ("kernel_certified".to_string(), Json::Bool(true)),
            (
                "assumptions".to_string(),
                Json::Array(vec![Json::Str("xiryu_kernel_tcb".to_string())]),
            ),
        ]);
        let before = ev.clone();
        policy.attach_origin_evidence(&mut ev, &[]);
        assert_eq!(ev, before);
    }

    /// Oracle: `[Q8]` non-empty `origins` are sorted/deduplicated and both `Assurance` and
    /// `unmodeled` explicitly state lowering to `.dsl` is NOT independently translation-validated.
    pub fn contract_origin_assurance_and_unmodeled_state_trusted_boundary_and_normalize_origins<
        P: MetaOriginPolicy,
    >(
        policy: &P,
    ) {
        let origins = strs(&["zeta_gen", "alpha_gen", "zeta_gen"]);
        let assurance = policy.apply_origin_to_assurance("declarative+tv", &origins);
        assert_eq!(
            assurance,
            "declarative+tv; external frontend origin: alpha_gen, zeta_gen (lowering to .dsl is NOT independently translation-validated; trusted boundary)"
        );
        assert_eq!(
            policy.apply_origin_to_assurance("", &strs(&["openapi_gen"])),
            "external frontend origin: openapi_gen (lowering to .dsl is NOT independently translation-validated; trusted boundary)"
        );

        let unmodeled = policy.apply_origin_to_unmodeled("shared frontend", &origins);
        assert_eq!(
            unmodeled,
            "shared frontend; front-end lowering from alpha_gen, zeta_gen to .dsl is NOT independently translation-validated (trusted boundary)"
        );
        assert_eq!(
            policy.apply_origin_to_unmodeled("", &strs(&["openapi_gen"])),
            "front-end lowering from openapi_gen to .dsl is NOT independently translation-validated (trusted boundary)"
        );
    }

    /// Oracle: `[Q8]` `attach_origin_evidence` writes normalized `external_frontend`, adds
    /// `external_frontend_lowering_unproved` once, preserves `kernel_certified`, and is idempotent.
    pub fn contract_attach_origin_evidence_sets_external_frontend_and_is_idempotent<
        P: MetaOriginPolicy,
    >(
        policy: &P,
    ) {
        let mut ev = Json::Object(vec![
            ("schema".to_string(), Json::Str("xiryu-evidence/v1".to_string())),
            ("kernel_certified".to_string(), Json::Bool(true)),
            (
                "assumptions".to_string(),
                Json::Array(vec![Json::Str("xiryu_kernel_tcb".to_string())]),
            ),
        ]);
        let origins = strs(&["gen_b", "gen_a", "gen_b"]);
        policy.attach_origin_evidence(&mut ev, &origins);
        let once = ev.clone();

        let ext_obj = ev.get("external_frontend").expect("external_frontend field");
        assert_eq!(ext_obj.get("present"), Some(&Json::Bool(true)));
        assert_eq!(
            ext_obj.get("origins"),
            Some(&Json::Array(vec![
                Json::Str("gen_a".to_string()),
                Json::Str("gen_b".to_string()),
            ]))
        );
        assert_eq!(ext_obj.get("translation_validated"), Some(&Json::Bool(false)));
        assert_eq!(
            ext_obj.get("assumption"),
            Some(&Json::Str(EXTERNAL_FRONTEND_ASSUMPTION.to_string()))
        );
        assert_eq!(ev.get("kernel_certified"), Some(&Json::Bool(true)));
        assert_eq!(
            ev.get("assumptions"),
            Some(&Json::Array(vec![
                Json::Str("xiryu_kernel_tcb".to_string()),
                Json::Str(EXTERNAL_FRONTEND_ASSUMPTION.to_string()),
            ]))
        );

        policy.attach_origin_evidence(&mut ev, &origins);
        assert_eq!(ev, once);
    }

    /// Oracle: `[Q8]` `attach_origin_evidence` creates `assumptions` when absent and leaves
    /// non-object JSON unchanged.
    pub fn contract_attach_origin_evidence_creates_assumptions_and_handles_non_object<
        P: MetaOriginPolicy,
    >(
        policy: &P,
    ) {
        let mut ev = Json::Object(vec![("kernel_certified".to_string(), Json::Bool(false))]);
        policy.attach_origin_evidence(&mut ev, &strs(&["my_gen"]));
        assert_eq!(ev.get("kernel_certified"), Some(&Json::Bool(false)));
        assert_eq!(
            ev.get("assumptions"),
            Some(&Json::Array(vec![Json::Str(
                EXTERNAL_FRONTEND_ASSUMPTION.to_string()
            )]))
        );

        let mut scalar = Json::Null;
        policy.attach_origin_evidence(&mut scalar, &strs(&["my_gen"]));
        assert_eq!(scalar, Json::Null);
    }
}
