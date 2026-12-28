//! Persistent BoDD Phase A boundary for Issue #453 (`contract check` Grounding gate:
//! `[contract.meta]`, `[contract.conformance]`, `[contract.extracted_source]`, and `grounding`).
//!
//! Zero external dependencies; zero direct filesystem, process, clock, or env I/O.
//! All side effects sit behind [`MetaRunner`], [`ConformanceRunner`], and [`SourceExtractorPort`].
//!
//! All Phase A design decisions are resolved and frozen below:
//!
//! - **`[Q1]` `[contract.meta]` schema & `allow_survived` matching**:
//!   [`MetaGateConfig`] holds `strict`, `include_synthetic`, `allow_survived`, and `depth`.
//!   There is **no** `max_states` field because `xiryu meta` has no `--max-states` CLI flag
//!   (unknown keys fail closed with exit 2).
//!   Neither `decl_meta` nor `xry_meta` emits a mutant `id` field in JSON; `allow_survived`
//!   matches exact mutant `label` strings from `weakening_mutants[].label`.
//!   Empty, whitespace-only, or non-printable `allow_survived` entries and negative `depth`
//!   values fail closed with [`GroundingError::InvalidConfig`] (exit 2).
//!   Surface compatibility follows `src/cli/mod.rs` exactly:
//!   - [`MetaSurface::CoreXry`]: rejects `strict` and `include_synthetic` (exit 2).
//!   - [`MetaSurface::Declarative`] and [`MetaSurface::Tier1FrontendPlugin`]: allow `strict`,
//!     `include_synthetic`, and `depth`.
//!   - [`MetaSurface::Tier2NativeDomain`]: rejects `depth` and `strict` (exit 2); allows
//!     `include_synthetic`.
//!   - [`MetaSurface::Tier2FrontendPlugin`]: rejects `strict` and `include_synthetic` (exit 2).
//!   Required per-surface on-disk `json_report` contract (`MetaRunOutcome::report_state`, **H2**):
//!   Canonical producers (`xry_meta.rs:1257-1283`, `decl_meta.rs:4127-4142`,
//!   `verified_domain_registry.rs:1350-1371`) emit `ok` / `exit_code` in the **outer** response
//!   envelope (and CLI exit code), NOT inside the on-disk `--json-out` file. Host decoders
//!   therefore validate the actual `json_report` body and return [`MetaReportState`]:
//!   - `CoreXry` / `Tier2FrontendPlugin`: JSON object with string `base_status` and required
//!     arrays `weakening_mutants`, `property_strengthening`, `liveness_support` (each entry
//!     having string `label` and recognized string `status` in
//!     `{"KILLED","CAUGHT","SURVIVED","UNDECIDED","VACUOUS","INCONCLUSIVE"}`).
//!   - `Declarative` / `Tier1FrontendPlugin`: JSON object with string `domain`, string
//!     `base_status`, and required arrays `weakening_mutants`, `property_strengthening`,
//!     `liveness_support` (each entry having string `label` and recognized string `status`).
//!   - `Tier2NativeDomain`: JSON object with `schema == "xiryu-meta/v1"`,
//!     `surface == "native_verified_domain"`, string `domain`, string `base_status`, and
//!     required array `mutants` (each entry having string `label` and recognized string `outcome`
//!     in `{"KILLED","CAUGHT","SURVIVED","REVIEW_REQUIRED","REJECTED","ERROR","SPEC_ERROR","VACUOUS","INCONCLUSIVE"}`).
//!   Exit code preservation & fail-closed rules (**H1**, **H2**, **M1**, **M2**):
//!   - [`MetaReportState::Malformed(reason)`] ALWAYS returns `GroundingCheckResult { kind: "meta",
//!     status: "ERROR", exit_code: 2, .. }` (including `reason` in `detail`) across ALL exit
//!     codes `0/1/2/3/4` — a malformed JSON file or structurally invalid report always beats
//!     `REJECTED` (`4`) and `INCONCLUSIVE` (`3`), keeping `model_mutation_audited = false`.
//!   - [`MetaReportState::Absent`] is valid ONLY on early exits `{2, 3, 4}` (`4 -> REJECTED`,
//!     `3 -> INCONCLUSIVE`, `2 -> ERROR`). On exits `0` or `1`, `Absent` fails closed to
//!     `status: "ERROR", exit_code: 2` (`model_mutation_audited = false`).
//!   - `exit_code` outside `{0, 1, 2, 3, 4}` always returns `ERROR` (exit `2`).
//!   - With `MetaReportState::Valid` or `Absent`: `exit_code == 4` preserves typed kernel
//!     rejection (`status: "REJECTED", exit_code: 4`); `exit_code == 3` preserves `INCONCLUSIVE`
//!     (exit `3`); `exit_code == 2` preserves `ERROR` (exit `2`).
//!     [`GroundingError::KernelRejected`] also preserves `exit_code() == 4`.
//!   - For `exit_code` in `{0, 1}` with [`MetaReportState::Valid`]:
//!     - `base_failed`, `no_checks_executed`, non-empty `non_waivable_failures` (e.g.
//!       `UNDECIDED` Core Xry / Tier 2 plugin mutants or `REVIEW_REQUIRED` / `REJECTED` /
//!       `ERROR` / `SPEC_ERROR` native-domain mutants), any unallowed `SURVIVED` mutant, or
//!       (when `strict`) any strict failure flag (incl. `strict && !unused_allow_survived.is_empty()`)
//!       ALWAYS return `FAIL` (exit `1`), even if `exit_code == 0` (e.g. empty report with
//!       `no_checks_executed == true`). `allow_survived` can **never** mask `non_waivable_failures`.
//!     - If `exit_code == 1` and NO failure or waived survivor explains it (i.e. `!base_failed
//!       && !no_checks_executed && non_waivable_failures.is_empty() && survived_labels.is_empty()
//!       && !(strict && (reach_warnings > 0 || reachability_over_budget || vacuous > 0
//!       || inconclusive > 0 || prop_failures > 0 || liveness_failures > 0
//!       || !unused_allow_survived.is_empty()))`), fail closed with `status: "ERROR", exit_code: 2`.
//!       Note: `survived_labels.is_empty()` (not `unallowed_survived.is_empty()`) is intentional
//!       so that an `exit_code == 1` caused solely by survivors matched in `allow_survived`
//!       remains explained and evaluates to `PASS` (exit `0`).
//!     - Unused `allow_survived` labels (labels in `cfg.allow_survived` matching no entry in
//!       `outcome.survived_labels`, deduplicated preserving order) are recorded in
//!       `GroundingCheckResult::unused_allow_survived` and disclosed in `detail` (and
//!       `report["unused_allow_survived"]`). When `strict == false`, unused labels alone do
//!       not fail a clean run (a typo never masks a real `SURVIVED` mutant, which still fails
//!       exit `1`); when `strict == true`, any unused label fails closed with `FAIL` (exit `1`).
//!     - When all `SURVIVED` labels are listed in `allow_survived` and no other failure
//!       occurred, evaluation returns `PASS` (exit `0`).
//!
//! - **`[Q2]` `[contract.conformance]` schema, security & execution gate**:
//!   [`ConformanceGateConfig`] holds `cmd: Vec<String>` (argv-only, no shell interpolation),
//!   required `obs: PathBuf`, optional `plan: Option<PathBuf>`, `require_action_coverage: bool`,
//!   and `timeout_ms: u64` in `1..=3_600_000` (default [`DEFAULT_CONFORMANCE_TIMEOUT_MS`]).
//!   Empty `cmd`, blank `cmd[0]`, NUL bytes in any argv element, empty `obs`, or out-of-range
//!   `timeout_ms` fail closed with [`GroundingError::InvalidConfig`] (exit 2).
//!   `plan` requires a declarative domain (`ConformanceSurface::Declarative` or
//!   `ConformanceSurface::Tier2NativeDomain`); otherwise fails closed with
//!   [`GroundingError::UnsupportedFlag`] (exit 2).
//!   Execution requires explicit opt-in `allow_exec == true`; when `false`, evaluation fails
//!   closed with [`GroundingError::ExecNotAllowed`] (exit 2) without calling
//!   [`ConformanceRunner::run`].
//!   [`ContractGroundingEngine::run_conformance_gate`] is the **single owner** of generating
//!   the unsandboxed warning (**L3**): it calls `unsandboxed_conformance_warning` **exactly
//!   once**, passes that exact single line into [`ConformanceRunner::run_conformance`] (for
//!   the host adapter to emit to stderr immediately before spawn without re-formatting), and
//!   returns the same single line in `res.warnings`.
//!   Exit codes from [`ConformanceRunner`] pass through unchanged (`0` PASS, `1` FAIL,
//!   `3` INCONCLUSIVE, `5` INVALID_TRACE, other ERROR).
//!
//! - **`[Q3]` `[contract.extracted_source]` schema & normalization**:
//!   [`ExtractedSourceExtractor`] enumerates explicit deterministic extractors only;
//!   `"auto"` and unknown names are rejected with [`GroundingError::InvalidExtractor`] (exit 2).
//!   Config extractors (`aws_iam`, `compose`, `k8s`, `k8s_rbac`, `openapi`, `terraform`) require
//!   **exactly 1** input file and reject SQL-only options (`releases`, `horizon`,
//!   `allow_rollback`) with exit 2.
//!   SQL extractors (`postgres`, `mysql`) require **1 or more** input files and reject
//!   config-only options (`max_replicas`, `emit_pools`, `ignore_kind`) with exit 2.
//!   `ignore_kind` is `Option<Vec<String>>` (**M4**): `Some(_)` (including `Some(vec![])`) is
//!   accepted **only** on `k8s` and rejected with [`GroundingError::UnsupportedFlag`] (exit 2)
//!   on SQL extractors and non-`k8s` config extractors (`terraform`, `compose`, `k8s_rbac`,
//!   `aws_iam`, `openapi`).
//!   `horizon` (if `Some`) must be in `1..=crate::sql_extract::MAX_HORIZON` (exit 2 otherwise).
//!   `max_replicas` (if `Some`) must be `>= 1` (exit 2 otherwise).
//!   `target` defaults to `contract.spec` when `None`.
//!   Line-ending normalization converts `\r\n` to `\n` **only**: comments, pragmas
//!   (`-- xiryu:`, `#: x.frontend.origin:`), statement ordering, whitespace, and trailing
//!   newlines are preserved verbatim so tampered facts or pragmas fail with exit 1.
//!   Missing source/target files or extraction errors fail closed with exit 2.
//!
//! - **`[Q4]` Honest [`GroundingState`] derivation**:
//!   - `model_mutation_audited`: `true` iff `[contract.meta]` executed and exited `0`.
//!   - `runtime_grounding`: counts `conformance` and `trace_check` **only** when exited `0`
//!     (`"both"`, `"conformance"`, `"trace_check"`, or `"none"`). Failed (`1`), error (`2`),
//!     inconclusive (`3`), rejected (`4`), invalid (`5`), or skipped (`None`) checks never
//!     count as grounded.
//!   - `extraction_verified`: `None` when `[contract.extracted_source]` was not run,
//!     `Some(true)` iff exited `0`, `Some(false)` when exited non-zero.
//!   When `runtime_grounding == RuntimeGrounding::None`, [`GroundingState::markdown_note`]
//!   returns `Some(MODEL_ONLY_WARNING)`.
//!
//! - **`[Q5]` Phase C Host Wiring Reference**:
//!   | Host site | Hook | Contract call |
//!   | --- | --- | --- |
//!   | `src/cli/contract/manifest.rs` | Parse `[[contract]]` sections + `input_files()` | `validate_meta_config`, `validate_conformance_config`, `validate_extracted_source_config` |
//!   | `src/cli/contract/mod.rs` | Execute checks, `--allow-exec`, JSON/Markdown output | `run_meta_gate`, `run_conformance_gate`, `run_extracted_source_gate`, `derive_grounding_state` |
//!   | `src/cli/contract/sarif.rs` | `rule_meta()` arms | `"meta"`, `"conformance"`, `"extracted_source"` |
//!   | `src/cli/contract/help.txt` + `src/cli/help_scan.rs` | CLI flag table | `--allow-exec` |
//!   | `contract/action.yml` + `action/contract-action.sh` | Opt-in input (default `"false"`) | `allow-exec` |

use std::fmt;
use std::path::{Path, PathBuf};

use crate::json::Json;
use crate::sql_extract::MAX_HORIZON;

/// Minimum allowed `[contract.conformance] timeout_ms` (1 ms).
pub const MIN_CONFORMANCE_TIMEOUT_MS: u64 = 1;
/// Maximum allowed `[contract.conformance] timeout_ms` (3,600,000 ms = 1 hour).
pub const MAX_CONFORMANCE_TIMEOUT_MS: u64 = 3_600_000;
/// Default `[contract.conformance] timeout_ms` (30 seconds).
pub const DEFAULT_CONFORMANCE_TIMEOUT_MS: u64 = 30_000;
/// Maximum characters retained in sanitized warning/diagnostic strings.
pub const MAX_WARNING_CHARS: usize = 512;
/// Exact prefix required on the unsandboxed conformance stderr warning line (`[Q2]`).
pub const UNSANDBOXED_CONFORMANCE_WARNING_PREFIX: &str =
    "[xiryu] WARNING: unsandboxed conformance command execution";
/// Exact honesty marker emitted for contracts with `runtime_grounding == "none"` (`[Q4]`).
pub const MODEL_ONLY_WARNING: &str =
    "model-only; unmodeled: whether the implementation can take this run";

/// Fail-closed validation or port error for contract grounding checks.
/// Most variants map to CLI exit `2`; [`Self::KernelRejected`] preserves exit `4`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum GroundingError {
    InvalidConfig { section: &'static str, detail: String },
    UnsupportedFlag { section: &'static str, flag: &'static str, surface: String },
    ExecNotAllowed { contract: String },
    InvalidExtractor { raw: String },
    MissingSource { path: PathBuf },
    MissingTarget { path: PathBuf },
    ExtractionFailed { extractor: &'static str, detail: String },
    KernelRejected { section: &'static str, detail: String },
    RunnerFailed { section: &'static str, detail: String },
}

impl GroundingError {
    /// Fail-closed CLI exit code (`4` for [`Self::KernelRejected`], `2` for all other variants).
    pub fn exit_code(&self) -> u8 {
        match self {
            Self::KernelRejected { .. } => 4,
            _ => 2,
        }
    }
}

impl fmt::Display for GroundingError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidConfig { section, detail } => {
                write!(f, "[contract.{section}] invalid configuration: {detail}")
            }
            Self::UnsupportedFlag { section, flag, surface } => {
                write!(f, "[contract.{section}] option '{flag}' is not supported on {surface}")
            }
            Self::ExecNotAllowed { contract } => write!(
                f,
                "contract '{contract}' declares [contract.conformance]; pass --allow-exec to execute external conformance commands"
            ),
            Self::InvalidExtractor { raw } => write!(
                f,
                "[contract.extracted_source] unsupported extractor '{raw}' (explicit extractor required; 'auto' is rejected)"
            ),
            Self::MissingSource { path } => {
                write!(f, "[contract.extracted_source] source file not found: {}", path.display())
            }
            Self::MissingTarget { path } => {
                write!(f, "[contract.extracted_source] target file not found: {}", path.display())
            }
            Self::ExtractionFailed { extractor, detail } => {
                write!(f, "[contract.extracted_source] {extractor} extraction failed: {detail}")
            }
            Self::KernelRejected { section, detail } => {
                write!(f, "[contract.{section}] kernel rejected proof: {detail}")
            }
            Self::RunnerFailed { section, detail } => {
                write!(f, "[contract.{section}] runner error: {detail}")
            }
        }
    }
}

impl std::error::Error for GroundingError {}

/// Execution outcome produced by a grounding gate check.
#[derive(Debug, Clone, PartialEq)]
pub struct GroundingCheckResult {
    /// Check kind (`"meta"`, `"conformance"`, or `"extracted_source"`).
    pub kind: &'static str,
    /// Human-readable status label (`"PASS"`, `"FAIL"`, `"INCONCLUSIVE"`, `"REJECTED"`, `"INVALID_TRACE"`, `"ERROR"`).
    pub status: &'static str,
    /// CLI exit code (`0` pass, `1` fail, `2` error, `3` inconclusive, `4` rejected, `5` invalid trace).
    pub exit_code: u8,
    /// Single-line detail summary.
    pub detail: String,
    /// Explicit warning lines (e.g. unsandboxed conformance warning) to forward to stderr.
    pub warnings: Vec<String>,
    /// Unused `allow_survived` labels (deduplicated, preserving config order) for `[contract.meta]` (**M2**).
    pub unused_allow_survived: Vec<String>,
    /// Optional structured JSON payload for the contract report.
    pub report: Option<Json>,
}

/// Target surface governing which `[contract.meta]` flags are accepted (`[Q1]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MetaSurface {
    CoreXry,
    Declarative,
    Tier1FrontendPlugin,
    Tier2NativeDomain,
    Tier2FrontendPlugin,
}

impl MetaSurface {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::CoreXry => "core .xry",
            Self::Declarative => "declarative domain",
            Self::Tier1FrontendPlugin => "Tier 1 frontend_plugin",
            Self::Tier2NativeDomain => "Tier 2 native domain",
            Self::Tier2FrontendPlugin => "Tier 2 frontend_plugin",
        }
    }
}

/// Parsed configuration for `[contract.meta]` (`[Q1]`).
/// Intentionally omits `max_states` because `xiryu meta` has no `--max-states` flag.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct MetaGateConfig {
    pub strict: bool,
    pub include_synthetic: bool,
    /// Permitted surviving mutant **labels** matched against `weakening_mutants[].label`.
    pub allow_survived: Vec<String>,
    pub depth: Option<i64>,
}

/// Validation state of the on-disk meta JSON report (`[Q1/H2]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MetaReportState {
    /// On-disk JSON report existed and satisfied the surface's required fields & statuses.
    Valid,
    /// No report file was produced (valid ONLY on early exits `2`/`3`/`4`; ERROR on `0`/`1`).
    Absent,
    /// Report file was unreadable, invalid JSON, or structurally invalid (ALWAYS ERROR exit `2`).
    Malformed(String),
}

/// Structured result returned by [`MetaRunner`].
#[derive(Debug, Clone, PartialEq)]
pub struct MetaRunOutcome {
    /// Raw exit code reported by `xiryu meta` (expected in `{0, 1, 2, 3, 4}`; anything else -> ERROR exit 2).
    pub exit_code: u8,
    /// 3-state validation outcome of the surface-specific on-disk `json_report` (**H2**).
    pub report_state: MetaReportState,
    /// True when the base spec failed verification (`!= VERIFIED`).
    pub base_failed: bool,
    /// True when zero active checks executed (including after synthetic filtering).
    pub no_checks_executed: bool,
    /// Labels of weakening mutants whose status is `"SURVIVED"`.
    pub survived_labels: Vec<String>,
    /// Non-waivable mutant failures (e.g. `UNDECIDED`, `REVIEW_REQUIRED`, `REJECTED`, `ERROR`, `SPEC_ERROR`) (**H1**).
    /// `allow_survived` can NEVER mask these; any entry forces `FAIL` (exit 1) regardless of `strict`.
    pub non_waivable_failures: Vec<String>,
    /// Number of reachability warnings emitted.
    pub reach_warnings: usize,
    /// Whether reachability analysis exceeded its budget.
    pub reachability_over_budget: bool,
    /// Number of vacuous mutants/checks.
    pub vacuous: usize,
    /// Number of inconclusive mutants/checks.
    pub inconclusive: usize,
    /// Number of property-strengthening failures.
    pub prop_failures: usize,
    /// Number of liveness-support failures.
    pub liveness_failures: usize,
    /// Optional raw JSON report from `decl_meta` / `xry_meta`.
    pub raw_report: Option<Json>,
}

impl MetaRunOutcome {
    /// Convenience constructor for a clean passing meta run with no survivors or warnings.
    pub fn clean_pass() -> Self {
        Self {
            exit_code: 0,
            report_state: MetaReportState::Valid,
            base_failed: false,
            no_checks_executed: false,
            survived_labels: Vec::new(),
            non_waivable_failures: Vec::new(),
            reach_warnings: 0,
            reachability_over_budget: false,
            vacuous: 0,
            inconclusive: 0,
            prop_failures: 0,
            liveness_failures: 0,
            raw_report: None,
        }
    }
}

/// Target surface governing `[contract.conformance]` flag rules (`[Q2]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ConformanceSurface {
    CoreXry,
    Declarative,
    Tier2NativeDomain,
    FrontendPlugin,
}

impl ConformanceSurface {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::CoreXry => "core .xry",
            Self::Declarative => "declarative domain",
            Self::Tier2NativeDomain => "Tier 2 native domain",
            Self::FrontendPlugin => "frontend_plugin",
        }
    }

    pub fn has_domain(self) -> bool {
        matches!(self, Self::Declarative | Self::Tier2NativeDomain)
    }
}

/// Parsed configuration for `[contract.conformance]` (`[Q2]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConformanceGateConfig {
    /// Explicit argv list (no shell interpolation). Must be non-empty with non-blank `cmd[0]`.
    pub cmd: Vec<String>,
    /// Required `xiryu-obs/v1` observation projection file.
    pub obs: PathBuf,
    /// Optional conformance plan file (requires a declarative domain).
    pub plan: Option<PathBuf>,
    /// Maps to `--require-action-coverage`.
    pub require_action_coverage: bool,
    /// Per-call timeout in milliseconds (`1..=3_600_000`).
    pub timeout_ms: u64,
}

/// Structured result returned by [`ConformanceRunner`].
#[derive(Debug, Clone, PartialEq)]
pub struct ConformanceRunOutcome {
    /// Exit code produced by conformance driver (`0` pass, `1` fail, `3` inconclusive, `5` invalid trace, etc.).
    pub exit_code: u8,
    /// Human-readable one-line summary.
    pub summary: String,
    /// Optional JSON report emitted by the conformance driver.
    pub raw_report: Option<Json>,
}

/// Explicit deterministic extractors accepted by `[contract.extracted_source]` (`[Q3]`).
/// `"auto"` is intentionally excluded for determinism.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ExtractedSourceExtractor {
    AwsIam,
    Compose,
    K8s,
    K8sRbac,
    OpenApi,
    Terraform,
    Postgres,
    MySql,
}

impl ExtractedSourceExtractor {
    /// Parse an explicit extractor name; rejects `"auto"` and unknown values.
    pub fn parse(raw: &str) -> Result<Self, GroundingError> {
        match raw {
            "aws_iam" => Ok(Self::AwsIam),
            "compose" => Ok(Self::Compose),
            "k8s" => Ok(Self::K8s),
            "k8s_rbac" => Ok(Self::K8sRbac),
            "openapi" => Ok(Self::OpenApi),
            "terraform" => Ok(Self::Terraform),
            "postgres" => Ok(Self::Postgres),
            "mysql" => Ok(Self::MySql),
            _ => Err(GroundingError::InvalidExtractor {
                raw: raw.to_owned(),
            }),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::AwsIam => "aws_iam",
            Self::Compose => "compose",
            Self::K8s => "k8s",
            Self::K8sRbac => "k8s_rbac",
            Self::OpenApi => "openapi",
            Self::Terraform => "terraform",
            Self::Postgres => "postgres",
            Self::MySql => "mysql",
        }
    }

    pub fn is_sql(self) -> bool {
        matches!(self, Self::Postgres | Self::MySql)
    }

    pub fn is_config(self) -> bool {
        !self.is_sql()
    }
}

/// Parsed configuration for `[contract.extracted_source]` (`[Q3]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExtractedSourceConfig {
    pub extractor: ExtractedSourceExtractor,
    /// Source input files (exactly 1 for config extractors; 1+ for SQL extractors).
    pub inputs: Vec<PathBuf>,
    /// Committed extracted `.dsl`/`.sqlm` file to compare against (defaults to `contract.spec`).
    pub target: Option<PathBuf>,
    /// Optional releases manifest (SQL extractors only).
    pub releases: Option<PathBuf>,
    /// Optional SQL horizon (`1..=MAX_HORIZON`, SQL extractors only).
    pub horizon: Option<i64>,
    /// Optional rollback flag (SQL extractors only).
    pub allow_rollback: Option<bool>,
    /// Optional max replicas (`>= 1`, config extractors only).
    pub max_replicas: Option<i64>,
    /// Optional pool emission flag (config extractors only).
    pub emit_pools: Option<bool>,
    /// Optional ignored Kubernetes kinds (`k8s` extractor only; `Some([])` is rejected elsewhere) (**M4**).
    pub ignore_kind: Option<Vec<String>>,
}

/// Artifacts returned by [`SourceExtractorPort`] for pure comparison.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExtractedArtifacts {
    /// Text freshly re-extracted by the deterministic extractor.
    pub extracted_text: String,
    /// Committed text read from `target` (or `contract.spec`).
    pub committed_text: String,
    /// Display path of the comparison target.
    pub target_label: String,
}

/// Runtime grounding status derived strictly from passing checks (`[Q4]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RuntimeGrounding {
    None,
    Conformance,
    TraceCheck,
    Both,
}

impl RuntimeGrounding {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::None => "none",
            Self::Conformance => "conformance",
            Self::TraceCheck => "trace_check",
            Self::Both => "both",
        }
    }
}

/// Honest per-contract grounding summary attached to report/evidence JSON (`[Q4]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct GroundingState {
    pub model_mutation_audited: bool,
    pub runtime_grounding: RuntimeGrounding,
    pub extraction_verified: Option<bool>,
}

impl GroundingState {
    pub fn is_model_only(&self) -> bool {
        self.runtime_grounding == RuntimeGrounding::None
    }

    pub fn to_json(&self) -> Json {
        Json::Object(vec![
            ("model_mutation_audited".to_owned(), Json::Bool(self.model_mutation_audited)),
            ("runtime_grounding".to_owned(), Json::Str(self.runtime_grounding.as_str().to_owned())),
            (
                "extraction_verified".to_owned(),
                self.extraction_verified.map_or(Json::Null, Json::Bool),
            ),
        ])
    }

    pub fn markdown_note(&self) -> Option<&'static str> {
        if self.is_model_only() {
            Some(MODEL_ONLY_WARNING)
        } else {
            None
        }
    }
}

/// Exit codes of executed checks used to derive [`GroundingState`] (`[Q4]`).
/// `None` means the check was not declared or was skipped.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct GroundingInputs {
    pub meta_exit: Option<u8>,
    pub conformance_exit: Option<u8>,
    pub trace_check_exit: Option<u8>,
    pub extracted_source_exit: Option<u8>,
}

/// Port isolating `xiryu meta` execution behind a testable interface.
pub trait MetaRunner {
    fn run_meta(
        &self,
        contract: &str,
        cfg: &MetaGateConfig,
        surface: MetaSurface,
    ) -> Result<MetaRunOutcome, GroundingError>;
}

/// Port isolating external conformance driver execution (argv-only, no shell).
/// Receives the pre-formatted single-line `warning_line` generated once by
/// `ContractGroundingEngine::run_conformance_gate` (**L3**) and MUST emit it to stderr once
/// immediately before spawning the driver process.
pub trait ConformanceRunner {
    fn run_conformance(
        &self,
        contract: &str,
        cfg: &ConformanceGateConfig,
        surface: ConformanceSurface,
        warning_line: &str,
    ) -> Result<ConformanceRunOutcome, GroundingError>;
}

/// Port isolating filesystem reads and deterministic source extraction.
pub trait SourceExtractorPort {
    fn extract_and_read_target(
        &self,
        cfg: &ExtractedSourceConfig,
        effective_target: &Path,
    ) -> Result<ExtractedArtifacts, GroundingError>;
}

/// Persistent contract trait implemented by the disposable Phase B module.
pub trait ContractGroundingEngine {
    /// Validate `[contract.meta]` configuration against `surface` (`[Q1]`).
    fn validate_meta_config(
        &self,
        cfg: &MetaGateConfig,
        surface: MetaSurface,
    ) -> Result<(), GroundingError>;

    /// Validate `[contract.conformance]` configuration against `surface` (`[Q2]`).
    /// Does **not** check `allow_exec`; see [`Self::run_conformance_gate`].
    fn validate_conformance_config(
        &self,
        cfg: &ConformanceGateConfig,
        surface: ConformanceSurface,
    ) -> Result<(), GroundingError>;

    /// Validate `[contract.extracted_source]` configuration (`[Q3]`).
    fn validate_extracted_source_config(
        &self,
        cfg: &ExtractedSourceConfig,
    ) -> Result<(), GroundingError>;

    /// Format the single-line unsandboxed conformance warning (`[Q2]`).
    fn unsandboxed_conformance_warning(&self, contract: &str, argv: &[String]) -> String;

    /// Convert `\r\n` to `\n` ONLY — never strip comments, pragmas, or reorder (`[Q3]`).
    fn normalize_line_endings(&self, text: &str) -> String;

    /// Validate, run `[contract.meta]` via `runner`, and evaluate `allow_survived` by label (`[Q1]`).
    fn run_meta_gate(
        &self,
        contract: &str,
        cfg: &MetaGateConfig,
        surface: MetaSurface,
        runner: &dyn MetaRunner,
    ) -> Result<GroundingCheckResult, GroundingError>;

    /// Enforce `allow_exec`, validate config, emit unsandboxed warning, and run via `runner` (`[Q2]`).
    fn run_conformance_gate(
        &self,
        contract: &str,
        cfg: &ConformanceGateConfig,
        surface: ConformanceSurface,
        allow_exec: bool,
        runner: &dyn ConformanceRunner,
    ) -> Result<GroundingCheckResult, GroundingError>;

    /// Validate config, extract via `port`, normalize line endings only, and diff (`[Q3]`).
    fn run_extracted_source_gate(
        &self,
        contract_spec: &Path,
        cfg: &ExtractedSourceConfig,
        port: &dyn SourceExtractorPort,
    ) -> Result<GroundingCheckResult, GroundingError>;

    /// Derive honest [`GroundingState`] where failed/skipped checks never count as grounded (`[Q4]`).
    fn derive_grounding_state(&self, inputs: GroundingInputs) -> GroundingState;
}

/// Helper exposing [`MAX_HORIZON`] for conformance oracle checks without re-hardcoding.
pub const MAX_SQL_EXTRACTOR_HORIZON: i64 = MAX_HORIZON;
