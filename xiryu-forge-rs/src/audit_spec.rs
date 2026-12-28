//! Persistent BoDD Phase A boundary for Issue #452 (CLI surface compression):
//!
//! 1. One-shot requirements audit engine (`xiryu check --audit`, schema `xiryu-audit/v1`)
//!    sharing a single parse across `check`, `capability`, `ambiguity`, `structure`, and `meta`.
//! 2. Grouped top-level `xiryu --help` contract preserving the exact `{...}` usage line
//!    required by `tests/test_cli_coverage.py`'s `_choices()` regex and exact 18 subcommands.
//! 3. Documented Python delegation debt boundary (`DELEGATION_DEBT_INVENTORY`) tracking
//!    the `trace refine` (4,282 lines) and `trace attest` (980 lines) migrations completed
//!    in Issue #457 (Steps 1–3; Python files retained as `PY_REF_ONLY` parity references).
//!
//! Zero external crate dependencies (only `std` and `crate::json::Json`).
//! No TCB (`xiryu-kernel/`, `xiryu-proof/`) changes.
//!
//! ## Resolved Phase A Decisions (`[Q1]`..`[Q9]`)
//!
//! - **`[Q1]` Entry shape & `AuditRequest` validation**:
//!   The CLI entry is `xiryu check --audit` (NOT a new top-level subcommand).
//!   `AuditEngine::validate_request` fails closed with [`AuditError::InvalidRequest`] (exit 2)
//!   or [`AuditError::UnsupportedForPythonDsfl`] (exit 2) when:
//!   - `specs.len() != 1` (0 specs or multiple specs), or `specs[0].trim().is_empty()`
//!   - `is_python_dsfl == true` (custom Python DSFLs are not supported by `--audit`)
//!   - `domain.is_some() && frontend_plugin.is_some()`
//!   - `domain` or `frontend_plugin` is `Some(s)` with `s.trim().is_empty()`
//!   - any incompatible single-check mode flag is set: `proof_bundle`, `recheck_bundle`,
//!     `manifest_sha256`, `kernel_override`, or `emit_xry`
//!   - `auto_steps` is `Some(n)` with `n < 0`
//!   - `evidence == true` while both `json == false` and `json_out.is_none()`
//!   Every [`AuditError`] maps to CLI exit code `2`.
//!
//! - **`[Q2]` Canonical stage order (`AuditStageName`)**:
//!   Exact 5-stage order: `check`, `capability`, `ambiguity`, `structure`, `meta`.
//!   [`AuditStageName::ALL`] enumerates them in this fixed order.
//!
//! - **`[Q3]` Single-parse sharing via `AuditStageRunner` Port**:
//!   Side effects (parsing, lowering, TV, solving, stage execution) are isolated behind
//!   [`AuditStageRunner`]. `AuditEngine::run_audit` MUST:
//!   1. Validate `req` first; on `Err`, invoke `parse_once` **0** times and `run_stage` **0** times.
//!   2. Call `runner.parse_once(req)` **exactly once** for a valid request.
//!   3. On `Ok(model)`, pass the exact same `&model` to `check` and (if `check` exits `0`) to
//!      each downstream stage in canonical order without calling `parse_once` again.
//!   4. On `Err(failure)`, record `check` as `executed: true` with `failure.status` and
//!      normalized `failure.exit_code` (if `0`, fail closed to `2`), invoke `run_stage` **0**
//!      times, and emit all 4 downstream stages as `executed: false` with explicit disclosure.
//!
//! - **`[Q4]` Opt-in downstream stages & short-circuit disclosure**:
//!   All 4 downstream stages (`capability`, `ambiguity`, `structure`, `meta`) are explicitly
//!   opt-in via [`AuditRequest`] flags (`run_capability`, `run_ambiguity`, `run_structure`,
//!   `run_meta`, all `false` by `Default`).
//!   - When `check` fails (from `parse_once` error or `run_stage(Check, ...)` returning
//!     non-zero `exit_code`), downstream stages MUST NOT be invoked. Every downstream stage
//!     (whether enabled or disabled) MUST appear in `AuditReport::stages` with:
//!     - `executed: false`
//!     - `status: "SKIPPED"` ([`SKIPPED_STATUS`]; supersedes `"NOT_REQUESTED"` when `check` fails)
//!     - `exit_code: None`
//!     - `assurance: None`
//!     - `detail`: non-empty explanation disclosing the skip due to `check` failing (MUST contain
//!       both `"skipped"` and `"check"` case-insensitively)
//!     - `scope`: non-empty string stating the stage was not executed
//!     - `unmodeled`: non-empty string stating the stage remains unchecked
//!     - `report: None`
//!   - When `check` exits `0`:
//!     - Every **enabled** downstream stage MUST be invoked via `runner.run_stage` even if an
//!       earlier enabled downstream stage fails (e.g., `capability` returning `INCONCLUSIVE` does
//!       not skip enabled `ambiguity`, `structure`, or `meta`).
//!     - Every **disabled** downstream stage MUST NOT be invoked, and MUST appear in
//!       `AuditReport::stages` with:
//!       - `executed: false`
//!       - `status: "NOT_REQUESTED"` ([`NOT_REQUESTED_STATUS`])
//!       - `exit_code: None`
//!       - `assurance: None`
//!       - `detail`: non-empty explanation disclosing it was not requested (MUST contain
//!         `"not requested"` case-insensitively)
//!       - `scope`: non-empty string stating the stage was not executed
//!       - `unmodeled`: non-empty string stating the stage remains unchecked
//!       - `report: None`
//!
//! - **`[Q5]` Max exit-code aggregation, top-level status & `next_action`**:
//!   - Executed stages MUST have `exit_code: Some(code)`. In `aggregate_stages`, if `check` OR
//!     any **enabled** downstream stage (when `check` exited `0`) unexpectedly reports
//!     `executed: false` or `exit_code: None`, fail closed to `exit_code: 2` (`"ERROR"`) and
//!     `next_action: FixModel` so errors are never swallowed.
//!   - Disabled downstream stages reporting `executed: false` with `status: "NOT_REQUESTED"` and
//!     `exit_code: None` (when `check` exited `0`) are valid and do NOT fail closed to `2`.
//!   - `exit_code` is the maximum across all executed stages (never swallows `REJECTED`=4,
//!     `INCONCLUSIVE`/`VACUOUS`=3, or `ERROR`/`SPEC ERROR`=2 beneath `VIOLATION`/`DIVERGENT`=1
//!     or `PASS`=0). If no stage executed, default to `2`.
//!   - Top-level `status` from `exit_code`:
//!     - `0` -> `"PASS"`
//!     - `4` -> `"REJECTED"`
//!     - `3` -> `"VACUOUS"` if every executed exit-3 stage has `status == "VACUOUS"`, else
//!       `"INCONCLUSIVE"`
//!     - `2` -> `"SPEC ERROR"` if every executed exit-2 stage has `status == "SPEC ERROR"`, else
//!       `"ERROR"`
//!     - `1` -> `"DIVERGENT"` if every executed exit-1 stage is `AuditStageName::Ambiguity` with
//!       `status == "DIVERGENT"`, else `"VIOLATION"`
//!     - any other non-zero code -> `"ERROR"` (preserving numeric `exit_code`)
//!   - `next_action` ([`AuditNextAction`]):
//!     - `exit_code == 0` -> [`AuditNextAction::None`] (`"none"`)
//!     - `exit_code == 1` and every executed non-zero stage is `AuditStageName::Ambiguity` with
//!       `status == "DIVERGENT"` -> [`AuditNextAction::AskHuman`] (`"ask_human"`)
//!     - all other non-zero outcomes -> [`AuditNextAction::FixModel`] (`"fix_model"`)
//!
//! - **`[Q6]` `xiryu-audit/v1` JSON schema serialization**:
//!   [`AuditReport::to_json`] emits a deterministic JSON object containing:
//!   `schema` (`"xiryu-audit/v1"`), `spec`, `domain`, `frontend_plugin`, `status`, `exit_code`,
//!   `next_action` (`"fix_model" | "ask_human" | "none"`), `scope`, `unmodeled`, and `stages`
//!   (object keyed in canonical order `check`, `capability`, `ambiguity`, `structure`, `meta`).
//!   Every stage object preserves `executed`, `status`, `exit_code`, `assurance`, `scope`,
//!   `unmodeled`, `detail`, and `report` verbatim. Top-level `scope` and `unmodeled` aggregate
//!   all executed stage disclosures prefixed by `<stage>: ` and explicitly name every
//!   non-executed stage (`SKIPPED` or `NOT_REQUESTED`) so callers never mistake unexecuted stages
//!   for passed.
//!
//! - **`[Q7]` Grouped `xiryu --help` invariants**:
//!   [`TOP_HELP_USAGE`] MUST be line 1 verbatim so `tests/test_cli_coverage.py`'s regex
//!   `\{([a-z,\-]+)\}` extracts the exact 18 subcommands in exact order ([`TOP_SUBCOMMANDS`]).
//!   [`DEFAULT_TOP_HELP_GROUPS`] partitions the 18 subcommands across 3 headings:
//!   - `"Standard workflow"` (7): `guard`, `contract`, `check`, `diff`, `judgment`, `trace`,
//!     `conformance`
//!   - `"Single-model & advanced"` (9): `capability`, `ambiguity`, `meta`, `structure`, `refine`,
//!     `compose`, `distinguish`, `prove`, `domain`
//!   - `"Exploratory & helpers"` (2): `test`, `forge`
//!   Zero missing, zero duplicate, and zero unknown subcommands. No additional `{a,b}` brace list
//!   may appear anywhere in the formatted help output.
//!
//! - **`[Q8]` Python delegation debt boundary (`DELEGATION_DEBT_INVENTORY`)**:
//!   `trace refine` (`trace_refine.py`: 3,228 lines + `trace_concurrent.py`: 1,054 lines = 4,282
//!   lines) and `trace attest` (`source_attest.py`: 980 lines) were deferred in #452 and migrated
//!   to native Rust in #457 (Step 1 serial `trace refine` #460, Step 2 `trace attest` #461,
//!   Step 3 `trace refine --concurrent` + `trace --help`). All three Python files remain in
//!   `xiryu-forge/` as `PY_REF_ONLY` parity references.
//!   `test source`, `test mutate`, `--domain <Python DSFL>`, and reference `guard` remain in
//!   `xiryu-forge/delegate.py` without changing `tests/test_import_closure.py`.
//!
//! - **`[Q9]` Zero external dependencies & no TCB changes**:
//!   No crate added to `xiryu-forge-rs/Cargo.toml`; no edits to `xiryu-kernel/` or `xiryu-proof/`.
//!
//! ## Phase C Host Wiring Table (Reference for Integration Phase)
//!
//! | Host site | Trigger / Hook | Boundary call | Contract / Ordering |
//! | --- | --- | --- | --- |
//! | `src/cli/mod.rs` | `xiryu --help` / `print_top_help` | `format_grouped_top_help(&DEFAULT_TOP_HELP_GROUPS)` | Line 1 is exact `TOP_HELP_USAGE`; preserves `_choices()` regex |
//! | `src/cli/mod.rs` | `cmd_check_with_registry` when `--audit` is set | `validate_request`, `run_audit` | Rejects incompatible flags / Python DSFLs with exit 2; emits `xiryu-audit/v1` JSON or summary text |
//! | `src/cli/help_scan.rs` | `CHECK` usage and option table | Add `--audit` (`Nargs::Zero`) | Keeps `test_skill_contract.py` and `help_detection.json` aligned |
//! | `skills/xiryu/SKILL.md`, `references/requirements-first.md`, `README*.md` | CLI docs & delegation table | Document `check --audit` and `DELEGATION_DEBT_INVENTORY` | Preserve `cli-coverage`, `exit-codes`, `readme-demo` markers |

use std::collections::BTreeSet;
use std::fmt;

use crate::json::Json;

/// Schema identifier for one-shot requirements audit JSON reports (`[Q6]`).
pub const AUDIT_SCHEMA_VERSION: &str = "xiryu-audit/v1";

/// Exact first line of `xiryu --help`, preserving `test_cli_coverage.py`'s `_choices()` match (`[Q7]`).
pub const TOP_HELP_USAGE: &str = "usage: xiryu [-h] [--version] {check,meta,forge,prove,refine,compose,diff,capability,ambiguity,judgment,structure,domain,trace,conformance,distinguish,guard,contract,test} ...";

/// Tagline displayed immediately after the blank line following [`TOP_HELP_USAGE`].
pub const TOP_HELP_TAGLINE: &str =
    "xiryu (犀龍): AI-forged DSFL + Minimal Trusted Proof Kernels (DRAT & Dependent Types)";

/// Exact 18 top-level subcommands in the order declared inside [`TOP_HELP_USAGE`] (`[Q7]`).
pub const TOP_SUBCOMMANDS: [&str; 18] = [
    "check",
    "meta",
    "forge",
    "prove",
    "refine",
    "compose",
    "diff",
    "capability",
    "ambiguity",
    "judgment",
    "structure",
    "domain",
    "trace",
    "conformance",
    "distinguish",
    "guard",
    "contract",
    "test",
];

/// Canonical grouped layout for `xiryu --help` (`7 + 9 + 2 = 18`, `[Q7]`).
pub const DEFAULT_TOP_HELP_GROUPS: [TopHelpGroup; 3] = [
    TopHelpGroup {
        heading: "Standard workflow",
        commands: &[
            TopHelpEntry {
                name: "guard",
                summary: "Zero-model CI guards for SQL migrations, infra configs, and IAM/RBAC/OpenAPI",
            },
            TopHelpEntry {
                name: "contract",
                summary: "PR boundary contract gate over xiryu-contract.toml",
            },
            TopHelpEntry {
                name: "check",
                summary: "Verify a spec (or run one-shot audit with --audit)",
            },
            TopHelpEntry {
                name: "diff",
                summary: "Compare specification changes and behavioral drift",
            },
            TopHelpEntry {
                name: "judgment",
                summary: "Record and verify human decisions over ambiguities",
            },
            TopHelpEntry {
                name: "trace",
                summary: "Check runtime logs or refine implementation traces",
            },
            TopHelpEntry {
                name: "conformance",
                summary: "Replay an implementation against a formal spec",
            },
        ],
    },
    TopHelpGroup {
        heading: "Single-model & advanced",
        commands: &[
            TopHelpEntry {
                name: "capability",
                summary: "Check reachable action sequences and conditional enabledness",
            },
            TopHelpEntry {
                name: "ambiguity",
                summary: "Find observationally divergent requirement-satisfying runs",
            },
            TopHelpEntry {
                name: "meta",
                summary: "Audit property strength and mutation sensitivity",
            },
            TopHelpEntry {
                name: "structure",
                summary: "Audit coverage, determinism, idempotence, commutativity, and SCCs",
            },
            TopHelpEntry {
                name: "refine",
                summary: "Check refinement between abstract and concrete specs",
            },
            TopHelpEntry {
                name: "compose",
                summary: "Compose multiple specs into a combined model",
            },
            TopHelpEntry {
                name: "distinguish",
                summary: "Synthesize inputs distinguishing two candidate models",
            },
            TopHelpEntry {
                name: "prove",
                summary: "Check dependent-type proofs via xiryu-tt",
            },
            TopHelpEntry {
                name: "domain",
                summary: "List, check, verify, initialize, and extract DSFL domains",
            },
        ],
    },
    TopHelpGroup {
        heading: "Exploratory & helpers",
        commands: &[
            TopHelpEntry {
                name: "test",
                summary: "Plan, triage, diagnose, rank, and review tests",
            },
            TopHelpEntry {
                name: "forge",
                summary: "Draft a DSFL spec from natural-language requirements",
            },
        ],
    },
];

/// Status string used for downstream stages not executed due to `check` failure (`[Q4]`).
pub const SKIPPED_STATUS: &str = "SKIPPED";

/// Status string used for downstream stages not opted into when `check` passed (`[Q4]`).
pub const NOT_REQUESTED_STATUS: &str = "NOT_REQUESTED";

/// One entry in the documented Python delegation debt boundary (`[Q8]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DelegationDebtEntry {
    pub command: &'static str,
    pub python_files: &'static str,
    pub approx_lines: Option<usize>,
    pub disposition: &'static str,
    pub migration_phase: &'static str,
}

/// Exact delegation boundary tracked since #452 and updated through #457 (`[Q8]`).
pub const DELEGATION_DEBT_INVENTORY: [DelegationDebtEntry; 6] = [
    DelegationDebtEntry {
        command: "trace refine",
        python_files: "xiryu-forge/trace_refine.py, xiryu-forge/trace_concurrent.py",
        approx_lines: Some(4282),
        disposition: "native (migrated in #457; Python retained as PY_REF_ONLY parity reference)",
        migration_phase: "completed: Step 1 serial (#460), Step 3 --concurrent & trace --help",
    },
    DelegationDebtEntry {
        command: "trace attest",
        python_files: "xiryu-forge/source_attest.py",
        approx_lines: Some(980),
        disposition: "native (migrated in #457; Python retained as PY_REF_ONLY parity reference)",
        migration_phase: "completed: Step 2 (#461)",
    },
    DelegationDebtEntry {
        command: "test source",
        python_files: "xiryu-forge/delegate.py",
        approx_lines: None,
        disposition: "kept delegated",
        migration_phase: "none scheduled",
    },
    DelegationDebtEntry {
        command: "test mutate",
        python_files: "xiryu-forge/delegate.py",
        approx_lines: None,
        disposition: "kept delegated",
        migration_phase: "none scheduled",
    },
    DelegationDebtEntry {
        command: "--domain <Python DSFL>",
        python_files: "xiryu-forge/delegate.py",
        approx_lines: None,
        disposition: "kept delegated by design",
        migration_phase: "permanent plugin boundary",
    },
    DelegationDebtEntry {
        command: "guard (reference)",
        python_files: "xiryu-forge/delegate.py",
        approx_lines: None,
        disposition: "kept for Python parity tests",
        migration_phase: "reference only",
    },
];

/// One command line inside a [`TopHelpGroup`] (`[Q7]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TopHelpEntry {
    pub name: &'static str,
    pub summary: &'static str,
}

/// One labeled section in grouped `xiryu --help` output (`[Q7]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TopHelpGroup {
    pub heading: &'static str,
    pub commands: &'static [TopHelpEntry],
}

/// Canonical stage identifiers for `xiryu check --audit` (`[Q2]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum AuditStageName {
    Check,
    Capability,
    Ambiguity,
    Structure,
    Meta,
}

impl AuditStageName {
    /// Fixed canonical execution and JSON serialization order (`[Q2]`).
    pub const ALL: [AuditStageName; 5] = [
        AuditStageName::Check,
        AuditStageName::Capability,
        AuditStageName::Ambiguity,
        AuditStageName::Structure,
        AuditStageName::Meta,
    ];

    /// Stable lowercase JSON key and display name.
    pub const fn as_str(self) -> &'static str {
        match self {
            AuditStageName::Check => "check",
            AuditStageName::Capability => "capability",
            AuditStageName::Ambiguity => "ambiguity",
            AuditStageName::Structure => "structure",
            AuditStageName::Meta => "meta",
        }
    }
}

impl fmt::Display for AuditStageName {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Recommended next action emitted in `xiryu-audit/v1` (`[Q5]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum AuditNextAction {
    /// Safety/spec/tool/inconclusive/rejected failure requiring model, spec, or environment fix.
    FixModel,
    /// Only `ambiguity` reported `DIVERGENT` (exit 1) with no higher/other failure; human decides.
    AskHuman,
    /// All executed stages passed with exit code `0`.
    None,
}

impl AuditNextAction {
    /// Exact lowercase string value serialized under `"next_action"`.
    pub const fn as_str(self) -> &'static str {
        match self {
            AuditNextAction::FixModel => "fix_model",
            AuditNextAction::AskHuman => "ask_human",
            AuditNextAction::None => "none",
        }
    }
}

impl fmt::Display for AuditNextAction {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Validated input parameters for one-shot `xiryu check --audit` (`[Q1]`).
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct AuditRequest {
    pub specs: Vec<String>,
    pub domain: Option<String>,
    pub frontend_plugin: Option<String>,
    pub is_python_dsfl: bool,
    pub proof_bundle: bool,
    pub recheck_bundle: bool,
    pub manifest_sha256: bool,
    pub kernel_override: bool,
    pub emit_xry: bool,
    pub auto_steps: Option<i64>,
    pub full_trace: bool,
    pub no_cache: bool,
    pub json: bool,
    pub json_out: Option<String>,
    pub evidence: bool,
    /// Opt-in flag to run the `capability` stage after `check` passes (`[Q4]`).
    pub run_capability: bool,
    /// Opt-in flag to run the `ambiguity` stage after `check` passes (`[Q4]`).
    pub run_ambiguity: bool,
    /// Opt-in flag to run the `structure` stage after `check` passes (`[Q4]`).
    pub run_structure: bool,
    /// Opt-in flag to run the `meta` stage after `check` passes (`[Q4]`).
    pub run_meta: bool,
}

impl AuditRequest {
    /// Returns whether `stage` is enabled for execution (always `true` for `Check`).
    pub const fn is_stage_enabled(&self, stage: AuditStageName) -> bool {
        match stage {
            AuditStageName::Check => true,
            AuditStageName::Capability => self.run_capability,
            AuditStageName::Ambiguity => self.run_ambiguity,
            AuditStageName::Structure => self.run_structure,
            AuditStageName::Meta => self.run_meta,
        }
    }
}

/// Opaque handle returned by [`AuditStageRunner::parse_once`] and shared with every stage (`[Q3]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AuditParsedModel {
    pub spec_label: String,
    pub domain: Option<String>,
    pub frontend_plugin: Option<String>,
    pub parse_id: u64,
}

/// Failure payload returned when [`AuditStageRunner::parse_once`] fails (`[Q3]`).
#[derive(Debug, Clone, PartialEq)]
pub struct AuditStageFailure {
    pub status: String,
    pub exit_code: u8,
    pub assurance: Option<String>,
    pub scope: String,
    pub unmodeled: String,
    pub detail: String,
    pub report: Option<Json>,
}

/// Result recorded for each of the 5 stages in [`AuditReport`] (`[Q4]`, `[Q6]`).
#[derive(Debug, Clone, PartialEq)]
pub struct AuditStageResult {
    pub stage: AuditStageName,
    pub executed: bool,
    pub status: String,
    pub exit_code: Option<u8>,
    pub assurance: Option<String>,
    pub scope: String,
    pub unmodeled: String,
    pub detail: String,
    pub report: Option<Json>,
}

impl AuditStageResult {
    /// Canonical JSON object for this stage preserving every disclosure field verbatim (`[Q6]`).
    pub fn to_json(&self) -> Json {
        Json::Object(vec![
            ("executed".to_owned(), Json::Bool(self.executed)),
            ("status".to_owned(), Json::Str(self.status.clone())),
            (
                "exit_code".to_owned(),
                self.exit_code
                    .map_or(Json::Null, |c| Json::Int(i64::from(c))),
            ),
            (
                "assurance".to_owned(),
                self.assurance.as_deref().map_or(Json::Null, |s| Json::Str(s.to_owned())),
            ),
            ("scope".to_owned(), Json::Str(self.scope.clone())),
            ("unmodeled".to_owned(), Json::Str(self.unmodeled.clone())),
            ("detail".to_owned(), Json::Str(self.detail.clone())),
            (
                "report".to_owned(),
                self.report.clone().unwrap_or(Json::Null),
            ),
        ])
    }
}

/// Aggregated `xiryu-audit/v1` report (`[Q5]`, `[Q6]`).
#[derive(Debug, Clone, PartialEq)]
pub struct AuditReport {
    pub schema: String,
    pub spec: String,
    pub domain: Option<String>,
    pub frontend_plugin: Option<String>,
    pub status: String,
    pub exit_code: u8,
    pub next_action: AuditNextAction,
    pub scope: String,
    pub unmodeled: String,
    pub stages: Vec<AuditStageResult>,
}

impl AuditReport {
    /// Deterministic `xiryu-audit/v1` JSON serialization preserving every stage's
    /// `assurance`, `scope`, `unmodeled`, `detail`, and `report` (`[Q6]`).
    pub fn to_json(&self) -> Json {
        let mut stage_entries = Vec::with_capacity(AuditStageName::ALL.len());
        for expected in AuditStageName::ALL {
            if let Some(res) = self.stages.iter().find(|r| r.stage == expected) {
                stage_entries.push((expected.as_str().to_owned(), res.to_json()));
            }
        }
        Json::Object(vec![
            ("schema".to_owned(), Json::Str(self.schema.clone())),
            ("spec".to_owned(), Json::Str(self.spec.clone())),
            (
                "domain".to_owned(),
                self.domain
                    .as_deref()
                    .map_or(Json::Null, |s| Json::Str(s.to_owned())),
            ),
            (
                "frontend_plugin".to_owned(),
                self.frontend_plugin
                    .as_deref()
                    .map_or(Json::Null, |s| Json::Str(s.to_owned())),
            ),
            ("status".to_owned(), Json::Str(self.status.clone())),
            ("exit_code".to_owned(), Json::Int(i64::from(self.exit_code))),
            (
                "next_action".to_owned(),
                Json::Str(self.next_action.as_str().to_owned()),
            ),
            ("scope".to_owned(), Json::Str(self.scope.clone())),
            ("unmodeled".to_owned(), Json::Str(self.unmodeled.clone())),
            ("stages".to_owned(), Json::Object(stage_entries)),
        ])
    }
}

/// Fail-closed validation error returned by [`AuditEngine`] (always CLI exit `2`, `[Q1]`, `[Q7]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AuditError {
    InvalidRequest(String),
    UnsupportedForPythonDsfl(String),
    InvalidHelpGroups(String),
}

impl AuditError {
    /// Exit code for every `AuditError` variant (`2`).
    pub const fn exit_code(&self) -> u8 {
        2
    }
}

impl fmt::Display for AuditError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            AuditError::InvalidRequest(msg)
            | AuditError::UnsupportedForPythonDsfl(msg)
            | AuditError::InvalidHelpGroups(msg) => f.write_str(msg),
        }
    }
}

impl std::error::Error for AuditError {}

/// Side-effect isolation Port for parsing once and running each audit stage (`[Q3]`).
pub trait AuditStageRunner {
    /// Parse, lower, and validate the target spec **once**.
    fn parse_once(&mut self, req: &AuditRequest) -> Result<AuditParsedModel, AuditStageFailure>;

    /// Execute a single audit stage reusing the already-parsed `model`.
    fn run_stage(
        &mut self,
        stage: AuditStageName,
        model: &AuditParsedModel,
        req: &AuditRequest,
    ) -> AuditStageResult;
}

/// Persistent BoDD contract implemented by `audit_impl::DefaultAuditEngine` (Phase B).
pub trait AuditEngine {
    /// Validate `req` before invoking [`AuditStageRunner`] (`[Q1]`).
    fn validate_request(&self, req: &AuditRequest) -> Result<(), AuditError>;

    /// Execute the one-shot audit reusing a single parse and applying short-circuit disclosure
    /// and max exit-code aggregation (`[Q3]`, `[Q4]`, `[Q5]`, `[Q6]`).
    fn run_audit(
        &self,
        req: &AuditRequest,
        runner: &mut dyn AuditStageRunner,
    ) -> Result<AuditReport, AuditError>;

    /// Aggregate an ordered slice of stage results into an [`AuditReport`] (`[Q5]`, `[Q6]`).
    fn aggregate_stages(&self, req: &AuditRequest, stages: &[AuditStageResult]) -> AuditReport;

    /// Validate that `groups` covers [`TOP_SUBCOMMANDS`] with zero missing, duplicate, or unknown
    /// entries and non-empty headings (`[Q7]`).
    fn validate_top_help_groups(&self, groups: &[TopHelpGroup]) -> Result<(), AuditError>;

    /// Render grouped `xiryu --help` text starting with exact [`TOP_HELP_USAGE`] (`[Q7]`).
    fn format_grouped_top_help(&self, groups: &[TopHelpGroup]) -> Result<String, AuditError>;
}

/// Implementation-independent conformance suite for [`AuditEngine`].
/// Every assertion cites its governing `[Q*]` decision or repository invariant as its Oracle.
pub mod conformance {
    use super::*;

    fn valid_request() -> AuditRequest {
        AuditRequest {
            specs: vec!["examples/infra/approval.xry".to_owned()],
            json: true,
            ..Default::default()
        }
    }

    fn all_stages_request() -> AuditRequest {
        AuditRequest {
            run_capability: true,
            run_ambiguity: true,
            run_structure: true,
            run_meta: true,
            ..valid_request()
        }
    }

    fn ok_stage(stage: AuditStageName) -> AuditStageResult {
        AuditStageResult {
            stage,
            executed: true,
            status: if stage == AuditStageName::Check {
                "VERIFIED".to_owned()
            } else {
                "PASS".to_owned()
            },
            exit_code: Some(0),
            assurance: Some(format!("{} assurance", stage.as_str())),
            scope: format!("{} scope", stage.as_str()),
            unmodeled: format!("{} unmodeled", stage.as_str()),
            detail: format!("{} ok", stage.as_str()),
            report: Some(Json::Object(vec![(
                "stage".to_owned(),
                Json::Str(stage.as_str().to_owned()),
            )])),
        }
    }

    fn fail_stage(
        stage: AuditStageName,
        status: &str,
        exit_code: u8,
        detail: &str,
    ) -> AuditStageResult {
        AuditStageResult {
            stage,
            executed: true,
            status: status.to_owned(),
            exit_code: Some(exit_code),
            assurance: Some(format!("{} assurance", stage.as_str())),
            scope: format!("{} scope", stage.as_str()),
            unmodeled: format!("{} unmodeled", stage.as_str()),
            detail: detail.to_owned(),
            report: Some(Json::Object(vec![(
                "status".to_owned(),
                Json::Str(status.to_owned()),
            )])),
        }
    }

    struct FakeRunner {
        parse_result: Result<(), AuditStageFailure>,
        outcomes: Vec<(AuditStageName, AuditStageResult)>,
        parse_calls: usize,
        stage_calls: Vec<(AuditStageName, u64)>,
    }

    impl FakeRunner {
        fn all_ok() -> Self {
            Self {
                parse_result: Ok(()),
                outcomes: AuditStageName::ALL.into_iter().map(|s| (s, ok_stage(s))).collect(),
                parse_calls: 0,
                stage_calls: Vec::new(),
            }
        }

        fn with_stage(mut self, result: AuditStageResult) -> Self {
            if let Some((_, slot)) = self.outcomes.iter_mut().find(|(s, _)| *s == result.stage) {
                *slot = result;
            }
            self
        }

        fn failing_parse(failure: AuditStageFailure) -> Self {
            Self {
                parse_result: Err(failure),
                outcomes: Vec::new(),
                parse_calls: 0,
                stage_calls: Vec::new(),
            }
        }
    }

    impl AuditStageRunner for FakeRunner {
        fn parse_once(&mut self, req: &AuditRequest) -> Result<AuditParsedModel, AuditStageFailure> {
            self.parse_calls += 1;
            match &self.parse_result {
                Ok(()) => Ok(AuditParsedModel {
                    spec_label: req.specs[0].clone(),
                    domain: req.domain.clone(),
                    frontend_plugin: req.frontend_plugin.clone(),
                    parse_id: self.parse_calls as u64,
                }),
                Err(failure) => Err(failure.clone()),
            }
        }

        fn run_stage(
            &mut self,
            stage: AuditStageName,
            model: &AuditParsedModel,
            _req: &AuditRequest,
        ) -> AuditStageResult {
            self.stage_calls.push((stage, model.parse_id));
            self.outcomes
                .iter()
                .find(|(s, _)| *s == stage)
                .map(|(_, r)| r.clone())
                .unwrap_or_else(|| ok_stage(stage))
        }
    }

    fn extract_brace_choices(help_text: &str) -> Option<Vec<String>> {
        // Mirrors `tests/test_cli_coverage.py`'s `_choices()` regex: `\{([a-z,\-]+)\}`.
        let bytes = help_text.as_bytes();
        let mut i = 0;
        while i < bytes.len() {
            if bytes[i] == b'{' {
                let start = i + 1;
                let mut j = start;
                while j < bytes.len()
                    && (bytes[j].is_ascii_lowercase() || bytes[j] == b',' || bytes[j] == b'-')
                {
                    j += 1;
                }
                if j > start && j < bytes.len() && bytes[j] == b'}' {
                    let inner = &help_text[start..j];
                    return Some(inner.split(',').map(str::to_owned).collect());
                }
            }
            i += 1;
        }
        None
    }

    /// Oracle `[Q1]`: valid single-spec request (core, declarative domain, frontend plugin,
    /// non-negative auto_steps, evidence with json/json_out) is accepted.
    pub fn contract_valid_requests_pass_validation(engine: &dyn AuditEngine) {
        assert!(engine.validate_request(&valid_request()).is_ok());

        let mut dom = valid_request();
        dom.domain = Some("approval_flow".to_owned());
        dom.auto_steps = Some(0);
        dom.evidence = true;
        assert!(engine.validate_request(&dom).is_ok());

        let mut plug = valid_request();
        plug.frontend_plugin = Some("plugin.toml".to_owned());
        plug.json = false;
        plug.json_out = Some("audit.json".to_owned());
        plug.evidence = true;
        assert!(engine.validate_request(&plug).is_ok());
    }

    /// Oracle `[Q1]`: invalid option combinations and Python DSFLs are rejected with exit code 2
    /// and never invoke `parse_once`.
    pub fn contract_invalid_requests_rejected_with_exit_2(engine: &dyn AuditEngine) {
        let cases: Vec<(&str, AuditRequest)> = vec![
            (
                "zero specs",
                AuditRequest {
                    specs: vec![],
                    ..valid_request()
                },
            ),
            (
                "multiple specs",
                AuditRequest {
                    specs: vec!["a.xry".to_owned(), "b.xry".to_owned()],
                    ..valid_request()
                },
            ),
            (
                "empty spec path",
                AuditRequest {
                    specs: vec!["   ".to_owned()],
                    ..valid_request()
                },
            ),
            (
                "python dsfl unsupported",
                AuditRequest {
                    is_python_dsfl: true,
                    ..valid_request()
                },
            ),
            (
                "domain and frontend plugin together",
                AuditRequest {
                    domain: Some("approval_flow".to_owned()),
                    frontend_plugin: Some("plugin.toml".to_owned()),
                    ..valid_request()
                },
            ),
            (
                "empty domain",
                AuditRequest {
                    domain: Some("  ".to_owned()),
                    ..valid_request()
                },
            ),
            (
                "empty frontend plugin",
                AuditRequest {
                    frontend_plugin: Some(String::new()),
                    ..valid_request()
                },
            ),
            (
                "proof_bundle",
                AuditRequest {
                    proof_bundle: true,
                    ..valid_request()
                },
            ),
            (
                "recheck_bundle",
                AuditRequest {
                    recheck_bundle: true,
                    ..valid_request()
                },
            ),
            (
                "manifest_sha256",
                AuditRequest {
                    manifest_sha256: true,
                    ..valid_request()
                },
            ),
            (
                "kernel_override",
                AuditRequest {
                    kernel_override: true,
                    ..valid_request()
                },
            ),
            (
                "emit_xry",
                AuditRequest {
                    emit_xry: true,
                    ..valid_request()
                },
            ),
            (
                "negative auto_steps",
                AuditRequest {
                    auto_steps: Some(-1),
                    ..valid_request()
                },
            ),
            (
                "evidence without json output",
                AuditRequest {
                    json: false,
                    json_out: None,
                    evidence: true,
                    ..valid_request()
                },
            ),
        ];

        for (label, req) in cases {
            let mut runner = FakeRunner::all_ok();
            let err = engine
                .run_audit(&req, &mut runner)
                .expect_err(&format!("expected rejection for case: {label}"));
            assert_eq!(err.exit_code(), 2, "case {label} must exit 2");
            assert_eq!(runner.parse_calls, 0, "case {label} must not call parse_once");
            assert!(
                runner.stage_calls.is_empty(),
                "case {label} must not invoke any stage"
            );
            if label == "python dsfl unsupported" {
                assert!(
                    matches!(err, AuditError::UnsupportedForPythonDsfl(_)),
                    "python dsfl must return UnsupportedForPythonDsfl"
                );
            }
        }
    }

    /// Oracle `[Q2]`, `[Q3]`, `[Q5]`: all clean enabled stages call `parse_once` exactly once,
    /// share `parse_id == 1` across all 5 stages in canonical order, and yield `PASS` / exit 0 /
    /// `none`.
    pub fn contract_all_clean_single_parse_and_next_action_none(engine: &dyn AuditEngine) {
        let req = all_stages_request();
        let mut runner = FakeRunner::all_ok();
        let report = engine.run_audit(&req, &mut runner).expect("audit should succeed");

        assert_eq!(runner.parse_calls, 1);
        assert_eq!(
            runner.stage_calls,
            AuditStageName::ALL
                .into_iter()
                .map(|s| (s, 1))
                .collect::<Vec<_>>()
        );
        assert_eq!(report.schema, AUDIT_SCHEMA_VERSION);
        assert_eq!(report.status, "PASS");
        assert_eq!(report.exit_code, 0);
        assert_eq!(report.next_action, AuditNextAction::None);
        assert_eq!(report.stages.len(), 5);
        assert!(report.stages.iter().all(|s| s.executed && s.exit_code == Some(0)));
    }

    /// Oracle `[Q3]`, `[Q4]`, `[Q5]`: failing `check` with enabled downstream stages short-circuits
    /// them, never invokes them, and marks them `executed: false` with `SKIPPED` and explicit
    /// disclosure.
    pub fn contract_failing_check_short_circuits_with_explicit_disclosure(
        engine: &dyn AuditEngine,
    ) {
        let req = all_stages_request();
        for (status, code) in [
            ("VIOLATION", 1u8),
            ("SPEC ERROR", 2u8),
            ("ERROR", 2u8),
            ("INCONCLUSIVE", 3u8),
            ("VACUOUS", 3u8),
            ("REJECTED", 4u8),
        ] {
            let mut runner = FakeRunner::all_ok().with_stage(fail_stage(
                AuditStageName::Check,
                status,
                code,
                "check failed",
            ));
            let report = engine.run_audit(&req, &mut runner).expect("audit should return report");

            assert_eq!(runner.parse_calls, 1, "parse_once must be called once for {status}");
            assert_eq!(
                runner.stage_calls,
                vec![(AuditStageName::Check, 1)],
                "downstream stages must not run when check fails with {status}"
            );
            assert_eq!(report.exit_code, code);
            assert_eq!(report.status, status);
            assert_eq!(report.next_action, AuditNextAction::FixModel);
            assert_eq!(report.stages.len(), 5);

            for stage in &report.stages[1..] {
                assert!(!stage.executed, "{} must be executed=false", stage.stage);
                assert_eq!(stage.status, SKIPPED_STATUS);
                assert_eq!(stage.exit_code, None);
                assert_eq!(stage.assurance, None);
                let detail_lc = stage.detail.to_ascii_lowercase();
                assert!(
                    detail_lc.contains("skipped") && detail_lc.contains("check"),
                    "{} detail must disclose skip due to check: {}",
                    stage.stage,
                    stage.detail
                );
                assert!(!stage.scope.trim().is_empty());
                assert!(!stage.unmodeled.trim().is_empty());
                assert!(stage.report.is_none());
            }
            assert!(
                report.unmodeled.contains("capability") && report.unmodeled.contains("meta"),
                "top-level unmodeled must disclose skipped stages: {}",
                report.unmodeled
            );
        }
    }

    /// Oracle `[Q3]`, `[Q4]`, `[Q5]`: `parse_once` failure records `check` as executed, skips
    /// all downstream stages with disclosure, and normalizes exit `0` fail-closed to `2`.
    pub fn contract_parse_failure_discloses_skipped_and_normalizes_zero_exit(
        engine: &dyn AuditEngine,
    ) {
        let req = valid_request();
        let mut runner = FakeRunner::failing_parse(AuditStageFailure {
            status: "SPEC ERROR".to_owned(),
            exit_code: 2,
            assurance: None,
            scope: "parse".to_owned(),
            unmodeled: "unparsed spec".to_owned(),
            detail: "syntax error at line 3".to_owned(),
            report: None,
        });
        let report = engine.run_audit(&req, &mut runner).expect("audit should return report");
        assert_eq!(runner.parse_calls, 1);
        assert!(runner.stage_calls.is_empty());
        assert_eq!(report.exit_code, 2);
        assert_eq!(report.status, "SPEC ERROR");
        assert_eq!(report.next_action, AuditNextAction::FixModel);
        assert!(report.stages[0].executed);
        assert_eq!(report.stages[0].detail, "syntax error at line 3");
        assert!(report.stages[1..].iter().all(|s| !s.executed && s.status == SKIPPED_STATUS));

        // Pathological exit_code=0 from parse_once failure MUST fail closed to 2.
        let mut bad_runner = FakeRunner::failing_parse(AuditStageFailure {
            status: "ERROR".to_owned(),
            exit_code: 0,
            assurance: None,
            scope: "parse".to_owned(),
            unmodeled: "unparsed spec".to_owned(),
            detail: "bogus zero exit".to_owned(),
            report: None,
        });
        let bad_report = engine
            .run_audit(&req, &mut bad_runner)
            .expect("audit should normalize zero failure exit");
        assert_eq!(bad_report.exit_code, 2);
        assert_eq!(bad_report.next_action, AuditNextAction::FixModel);
    }

    /// Oracle `[Q5]`: max exit-code aggregation never swallows `REJECTED` (4), `INCONCLUSIVE` /
    /// `VACUOUS` (3), or `ERROR` / `SPEC ERROR` (2) beneath lower exit codes.
    pub fn contract_max_exit_code_never_swallows_higher_severity(engine: &dyn AuditEngine) {
        let req = all_stages_request();

        // DIVERGENT (1) + INCONCLUSIVE (3) -> 3, INCONCLUSIVE, fix_model
        let mut r1 = FakeRunner::all_ok()
            .with_stage(fail_stage(
                AuditStageName::Ambiguity,
                "DIVERGENT",
                1,
                "two divergent runs",
            ))
            .with_stage(fail_stage(
                AuditStageName::Capability,
                "INCONCLUSIVE",
                3,
                "solver budget exceeded",
            ));
        let rep1 = engine.run_audit(&req, &mut r1).expect("audit report");
        assert_eq!(rep1.exit_code, 3);
        assert_eq!(rep1.status, "INCONCLUSIVE");
        assert_eq!(rep1.next_action, AuditNextAction::FixModel);
        assert_eq!(r1.stage_calls.len(), 5, "downstream failure must not short-circuit");

        // VIOLATION (1) + ERROR (2) -> 2, ERROR, fix_model
        let mut r2 = FakeRunner::all_ok()
            .with_stage(fail_stage(
                AuditStageName::Meta,
                "VIOLATION",
                1,
                "survived mutant",
            ))
            .with_stage(fail_stage(
                AuditStageName::Structure,
                "ERROR",
                2,
                "internal error",
            ));
        let rep2 = engine.run_audit(&req, &mut r2).expect("audit report");
        assert_eq!(rep2.exit_code, 2);
        assert_eq!(rep2.status, "ERROR");
        assert_eq!(rep2.next_action, AuditNextAction::FixModel);

        // INCONCLUSIVE (3) + REJECTED (4) -> 4, REJECTED, fix_model
        let mut r3 = FakeRunner::all_ok()
            .with_stage(fail_stage(
                AuditStageName::Capability,
                "INCONCLUSIVE",
                3,
                "inconclusive",
            ))
            .with_stage(fail_stage(
                AuditStageName::Structure,
                "REJECTED",
                4,
                "kernel rejected DRAT",
            ));
        let rep3 = engine.run_audit(&req, &mut r3).expect("audit report");
        assert_eq!(rep3.exit_code, 4);
        assert_eq!(rep3.status, "REJECTED");
        assert_eq!(rep3.next_action, AuditNextAction::FixModel);

        // Standalone VACUOUS (3) -> 3, VACUOUS, fix_model
        let mut r4 = FakeRunner::all_ok().with_stage(fail_stage(
            AuditStageName::Structure,
            "VACUOUS",
            3,
            "unsatisfiable init",
        ));
        let rep4 = engine.run_audit(&req, &mut r4).expect("audit report");
        assert_eq!(rep4.exit_code, 3);
        assert_eq!(rep4.status, "VACUOUS");
        assert_eq!(rep4.next_action, AuditNextAction::FixModel);
    }

    /// Oracle `[Q5]`: `VIOLATION` maps to `fix_model`; `ambiguity` `DIVERGENT` without any other
    /// or higher failure maps to `ask_human`; `DIVERGENT` combined with `meta` `VIOLATION` maps
    /// to `fix_model`.
    pub fn contract_next_action_distinguishes_violation_and_divergent(engine: &dyn AuditEngine) {
        let req = all_stages_request();

        // Standalone ambiguity DIVERGENT -> ask_human
        let mut r_div = FakeRunner::all_ok().with_stage(fail_stage(
            AuditStageName::Ambiguity,
            "DIVERGENT",
            1,
            "ambiguous outcome",
        ));
        let rep_div = engine.run_audit(&req, &mut r_div).expect("audit report");
        assert_eq!(rep_div.exit_code, 1);
        assert_eq!(rep_div.status, "DIVERGENT");
        assert_eq!(rep_div.next_action, AuditNextAction::AskHuman);

        // Meta VIOLATION -> fix_model
        let mut r_vio = FakeRunner::all_ok().with_stage(fail_stage(
            AuditStageName::Meta,
            "VIOLATION",
            1,
            "hollow property",
        ));
        let rep_vio = engine.run_audit(&req, &mut r_vio).expect("audit report");
        assert_eq!(rep_vio.exit_code, 1);
        assert_eq!(rep_vio.status, "VIOLATION");
        assert_eq!(rep_vio.next_action, AuditNextAction::FixModel);

        // Ambiguity DIVERGENT + Meta VIOLATION -> fix_model
        let mut r_both = FakeRunner::all_ok()
            .with_stage(fail_stage(
                AuditStageName::Ambiguity,
                "DIVERGENT",
                1,
                "ambiguous outcome",
            ))
            .with_stage(fail_stage(
                AuditStageName::Meta,
                "VIOLATION",
                1,
                "hollow property",
            ));
        let rep_both = engine.run_audit(&req, &mut r_both).expect("audit report");
        assert_eq!(rep_both.exit_code, 1);
        assert_eq!(rep_both.status, "VIOLATION");
        assert_eq!(rep_both.next_action, AuditNextAction::FixModel);
    }

    /// Oracle `[Q5]`: malformed executed stage with `exit_code: None` fails closed to exit `2`.
    pub fn contract_missing_exit_code_fails_closed_to_2(engine: &dyn AuditEngine) {
        let req = all_stages_request();
        let mut malformed = ok_stage(AuditStageName::Meta);
        malformed.exit_code = None;
        let mut runner = FakeRunner::all_ok().with_stage(malformed);
        let report = engine.run_audit(&req, &mut runner).expect("audit report");
        assert_eq!(report.exit_code, 2);
        assert_eq!(report.status, "ERROR");
        assert_eq!(report.next_action, AuditNextAction::FixModel);
    }

    /// Oracle `[Q4]`, `[Q5]`, `[Q6]`: with all downstream opt-in flags `false`, only `check` runs;
    /// exit code is `0` (`next_action: none`); all 4 downstream stages are `NOT_REQUESTED` with
    /// explicit disclosure and listed in top-level `unmodeled`.
    pub fn contract_all_disabled_runs_check_only_with_not_requested(engine: &dyn AuditEngine) {
        let req = valid_request();
        let mut runner = FakeRunner::all_ok();
        let report = engine.run_audit(&req, &mut runner).expect("audit report");

        assert_eq!(runner.parse_calls, 1);
        assert_eq!(runner.stage_calls, vec![(AuditStageName::Check, 1)]);
        assert_eq!(report.exit_code, 0);
        assert_eq!(report.status, "PASS");
        assert_eq!(report.next_action, AuditNextAction::None);
        assert_eq!(report.stages.len(), 5);
        assert!(report.stages[0].executed);

        for stage in &report.stages[1..] {
            assert!(!stage.executed, "{} must be executed=false", stage.stage);
            assert_eq!(stage.status, NOT_REQUESTED_STATUS);
            assert_eq!(stage.exit_code, None);
            assert_eq!(stage.assurance, None);
            let detail_lc = stage.detail.to_ascii_lowercase();
            assert!(
                detail_lc.contains("not requested"),
                "{} detail must disclose not requested: {}",
                stage.stage,
                stage.detail
            );
            assert!(!stage.scope.trim().is_empty());
            assert!(!stage.unmodeled.trim().is_empty());
            assert!(stage.report.is_none());
            assert!(
                report.unmodeled.contains(stage.stage.as_str()),
                "top-level unmodeled must name {}: {}",
                stage.stage,
                report.unmodeled
            );
        }

        let json = report.to_json();
        let cap = json
            .get("stages")
            .and_then(|s| s.get("capability"))
            .expect("capability entry required");
        assert_eq!(cap.get("executed").and_then(Json::as_bool), Some(false));
        assert_eq!(cap.get("status").and_then(Json::as_str), Some(NOT_REQUESTED_STATUS));
        assert_eq!(cap.get("exit_code"), Some(&Json::Null));
    }

    /// Oracle `[Q4]`, `[Q5]`: enabling only `ambiguity` runs `check` + `ambiguity`; standalone
    /// `DIVERGENT` (1) yields `ask_human` while the other 3 stages remain `NOT_REQUESTED` and
    /// disclosed in top-level `unmodeled`.
    pub fn contract_ambiguity_only_divergent_returns_ask_human_and_others_not_requested(
        engine: &dyn AuditEngine,
    ) {
        let req = AuditRequest {
            run_ambiguity: true,
            ..valid_request()
        };
        let mut runner = FakeRunner::all_ok().with_stage(fail_stage(
            AuditStageName::Ambiguity,
            "DIVERGENT",
            1,
            "two divergent runs",
        ));
        let report = engine.run_audit(&req, &mut runner).expect("audit report");

        assert_eq!(runner.parse_calls, 1);
        assert_eq!(
            runner.stage_calls,
            vec![(AuditStageName::Check, 1), (AuditStageName::Ambiguity, 1)]
        );
        assert_eq!(report.exit_code, 1);
        assert_eq!(report.status, "DIVERGENT");
        assert_eq!(report.next_action, AuditNextAction::AskHuman);

        for stage_name in [
            AuditStageName::Capability,
            AuditStageName::Structure,
            AuditStageName::Meta,
        ] {
            let entry = report
                .stages
                .iter()
                .find(|s| s.stage == stage_name)
                .expect("stage entry required");
            assert!(!entry.executed);
            assert_eq!(entry.status, NOT_REQUESTED_STATUS);
            assert_eq!(entry.exit_code, None);
            assert!(
                report.unmodeled.contains(stage_name.as_str()),
                "top-level unmodeled must name {stage_name}: {}",
                report.unmodeled
            );
        }
    }

    /// Oracle `[Q5]`: an enabled downstream stage (or `check`) unexpectedly reporting
    /// `executed: false` fails closed to exit `2` / `ERROR` / `fix_model`.
    pub fn contract_enabled_stage_unexpected_not_executed_fails_closed_to_2(
        engine: &dyn AuditEngine,
    ) {
        let req = AuditRequest {
            run_meta: true,
            ..valid_request()
        };
        let mut unexpected_skip = ok_stage(AuditStageName::Meta);
        unexpected_skip.executed = false;
        unexpected_skip.status = NOT_REQUESTED_STATUS.to_owned();
        unexpected_skip.exit_code = None;
        let mut runner = FakeRunner::all_ok().with_stage(unexpected_skip);
        let report = engine.run_audit(&req, &mut runner).expect("audit report");
        assert_eq!(report.exit_code, 2);
        assert_eq!(report.status, "ERROR");
        assert_eq!(report.next_action, AuditNextAction::FixModel);

        // `check` itself unexpectedly reporting `executed: false` also fails closed to 2.
        let mut bad_check = ok_stage(AuditStageName::Check);
        bad_check.executed = false;
        bad_check.status = SKIPPED_STATUS.to_owned();
        bad_check.exit_code = None;
        let mut runner2 = FakeRunner::all_ok().with_stage(bad_check);
        let report2 = engine.run_audit(&valid_request(), &mut runner2).expect("audit report");
        assert_eq!(report2.exit_code, 2);
        assert_eq!(report2.status, "ERROR");
        assert_eq!(report2.next_action, AuditNextAction::FixModel);
    }

    /// Oracle `[Q4]`: when `check` fails, ALL 4 downstream stages are marked `SKIPPED` (never
    /// `NOT_REQUESTED`), whether disabled or partially enabled.
    pub fn contract_failing_check_marks_all_downstream_skipped_even_when_disabled(
        engine: &dyn AuditEngine,
    ) {
        for req in [
            valid_request(),
            AuditRequest {
                run_ambiguity: true,
                run_meta: true,
                ..valid_request()
            },
        ] {
            let mut runner = FakeRunner::all_ok().with_stage(fail_stage(
                AuditStageName::Check,
                "VIOLATION",
                1,
                "safety violated",
            ));
            let report = engine.run_audit(&req, &mut runner).expect("audit report");
            assert_eq!(runner.stage_calls, vec![(AuditStageName::Check, 1)]);
            assert_eq!(report.exit_code, 1);
            assert_eq!(report.status, "VIOLATION");
            assert_eq!(report.next_action, AuditNextAction::FixModel);
            for stage in &report.stages[1..] {
                assert!(!stage.executed);
                assert_eq!(stage.status, SKIPPED_STATUS);
                assert_eq!(stage.exit_code, None);
                assert!(report.unmodeled.contains(stage.stage.as_str()));
            }
        }
    }

    /// Oracle `[Q6]`: `xiryu-audit/v1` JSON serialization preserves exact schema version,
    /// canonical stage keys, and every stage's `assurance`, `scope`, `unmodeled`, `detail`,
    /// and `report` verbatim.
    pub fn contract_json_schema_preserves_every_stage_disclosure(engine: &dyn AuditEngine) {
        let mut req = all_stages_request();
        req.domain = Some("approval_flow".to_owned());
        let mut runner = FakeRunner::all_ok();
        let report = engine.run_audit(&req, &mut runner).expect("audit report");
        let json = report.to_json();

        assert_eq!(json.get("schema").and_then(Json::as_str), Some(AUDIT_SCHEMA_VERSION));
        assert_eq!(json.get("spec").and_then(Json::as_str), Some(req.specs[0].as_str()));
        assert_eq!(json.get("domain").and_then(Json::as_str), Some("approval_flow"));
        assert_eq!(json.get("frontend_plugin"), Some(&Json::Null));
        assert_eq!(json.get("status").and_then(Json::as_str), Some("PASS"));
        assert_eq!(json.get("exit_code").and_then(Json::as_i64), Some(0));
        assert_eq!(json.get("next_action").and_then(Json::as_str), Some("none"));
        assert!(json.get("scope").and_then(Json::as_str).is_some_and(|s| !s.is_empty()));
        assert!(json.get("unmodeled").and_then(Json::as_str).is_some_and(|s| !s.is_empty()));

        let stages_obj = json.get("stages").expect("stages object required");
        for stage in AuditStageName::ALL {
            let name = stage.as_str();
            let entry = stages_obj
                .get(name)
                .unwrap_or_else(|| panic!("missing stage key {name}"));
            assert_eq!(entry.get("executed").and_then(Json::as_bool), Some(true));
            assert_eq!(entry.get("exit_code").and_then(Json::as_i64), Some(0));
            assert_eq!(
                entry.get("assurance").and_then(Json::as_str),
                Some(format!("{name} assurance").as_str())
            );
            assert_eq!(
                entry.get("scope").and_then(Json::as_str),
                Some(format!("{name} scope").as_str())
            );
            assert_eq!(
                entry.get("unmodeled").and_then(Json::as_str),
                Some(format!("{name} unmodeled").as_str())
            );
            assert_eq!(
                entry.get("detail").and_then(Json::as_str),
                Some(format!("{name} ok").as_str())
            );
            assert!(entry.get("report").is_some_and(|v| !matches!(v, Json::Null)));
        }

        // Round-trip through internal JSON parser to guarantee valid serialized JSON.
        let encoded = json.to_json_string();
        assert!(crate::json::parse_json(&encoded).is_ok());
    }

    /// Oracle `[Q7]`: grouped `xiryu --help` preserves exact line-1 `TOP_HELP_USAGE`, matches the
    /// exact 18 subcommands via `test_cli_coverage.py`'s `_choices()` regex, and contains zero
    /// missing, duplicate, or unknown subcommands.
    pub fn contract_grouped_top_help_preserves_usage_and_18_subcommands(
        engine: &dyn AuditEngine,
    ) {
        assert!(engine.validate_top_help_groups(&DEFAULT_TOP_HELP_GROUPS).is_ok());
        let text = engine
            .format_grouped_top_help(&DEFAULT_TOP_HELP_GROUPS)
            .expect("default groups must format");

        let first_line = text.lines().next().expect("help must be non-empty");
        assert_eq!(first_line, TOP_HELP_USAGE);
        assert!(text.contains(TOP_HELP_TAGLINE));

        let choices = extract_brace_choices(&text).expect("usage line must contain {...} choices");
        let expected: Vec<String> = TOP_SUBCOMMANDS.iter().map(|s| (*s).to_owned()).collect();
        assert_eq!(choices, expected);
        assert_eq!(choices.len(), 18);

        for group in &DEFAULT_TOP_HELP_GROUPS {
            assert!(text.contains(group.heading), "missing heading {}", group.heading);
            for entry in group.commands {
                assert!(text.contains(entry.name), "missing command {}", entry.name);
            }
        }

        // Count unique commands across DEFAULT_TOP_HELP_GROUPS.
        let mut seen = BTreeSet::new();
        for group in &DEFAULT_TOP_HELP_GROUPS {
            for entry in group.commands {
                assert!(seen.insert(entry.name), "duplicate command {}", entry.name);
            }
        }
        assert_eq!(seen.len(), 18);

        // No second `{a,b}` list after line 1.
        let rest = text.split_once('\n').map_or("", |(_, r)| r);
        assert!(
            extract_brace_choices(rest).is_none(),
            "grouped help body must not introduce another {{...}} choice list"
        );
    }

    /// Oracle `[Q7]`: help-group validation rejects missing, duplicate, unknown commands, and
    /// empty group headings with exit code 2.
    pub fn contract_invalid_top_help_groups_rejected(engine: &dyn AuditEngine) {
        // Missing one command (omit forge).
        const MISSING: [TopHelpGroup; 1] = [TopHelpGroup {
            heading: "All",
            commands: &[
                TopHelpEntry { name: "check", summary: "" },
                TopHelpEntry { name: "meta", summary: "" },
            ],
        }];
        let err = engine
            .validate_top_help_groups(&MISSING)
            .expect_err("missing subcommands must fail");
        assert_eq!(err.exit_code(), 2);

        // Duplicate command.
        const DUP_ENTRIES: [TopHelpEntry; 19] = [
            TopHelpEntry { name: "check", summary: "" },
            TopHelpEntry { name: "check", summary: "" },
            TopHelpEntry { name: "meta", summary: "" },
            TopHelpEntry { name: "forge", summary: "" },
            TopHelpEntry { name: "prove", summary: "" },
            TopHelpEntry { name: "refine", summary: "" },
            TopHelpEntry { name: "compose", summary: "" },
            TopHelpEntry { name: "diff", summary: "" },
            TopHelpEntry { name: "capability", summary: "" },
            TopHelpEntry { name: "ambiguity", summary: "" },
            TopHelpEntry { name: "judgment", summary: "" },
            TopHelpEntry { name: "structure", summary: "" },
            TopHelpEntry { name: "domain", summary: "" },
            TopHelpEntry { name: "trace", summary: "" },
            TopHelpEntry { name: "conformance", summary: "" },
            TopHelpEntry { name: "distinguish", summary: "" },
            TopHelpEntry { name: "guard", summary: "" },
            TopHelpEntry { name: "contract", summary: "" },
            TopHelpEntry { name: "test", summary: "" },
        ];
        const DUP: [TopHelpGroup; 1] = [TopHelpGroup {
            heading: "Dup",
            commands: &DUP_ENTRIES,
        }];
        assert_eq!(engine.validate_top_help_groups(&DUP).unwrap_err().exit_code(), 2);

        // Unknown command replacing "test".
        const UNKNOWN_ENTRIES: [TopHelpEntry; 18] = [
            TopHelpEntry { name: "check", summary: "" },
            TopHelpEntry { name: "meta", summary: "" },
            TopHelpEntry { name: "forge", summary: "" },
            TopHelpEntry { name: "prove", summary: "" },
            TopHelpEntry { name: "refine", summary: "" },
            TopHelpEntry { name: "compose", summary: "" },
            TopHelpEntry { name: "diff", summary: "" },
            TopHelpEntry { name: "capability", summary: "" },
            TopHelpEntry { name: "ambiguity", summary: "" },
            TopHelpEntry { name: "judgment", summary: "" },
            TopHelpEntry { name: "structure", summary: "" },
            TopHelpEntry { name: "domain", summary: "" },
            TopHelpEntry { name: "trace", summary: "" },
            TopHelpEntry { name: "conformance", summary: "" },
            TopHelpEntry { name: "distinguish", summary: "" },
            TopHelpEntry { name: "guard", summary: "" },
            TopHelpEntry { name: "contract", summary: "" },
            TopHelpEntry { name: "bogus", summary: "" },
        ];
        const UNKNOWN: [TopHelpGroup; 1] = [TopHelpGroup {
            heading: "Unknown",
            commands: &UNKNOWN_ENTRIES,
        }];
        assert_eq!(
            engine.validate_top_help_groups(&UNKNOWN).unwrap_err().exit_code(),
            2
        );

        // Empty heading.
        const EMPTY_HEADING: [TopHelpGroup; 3] = [
            TopHelpGroup {
                heading: "   ",
                commands: DEFAULT_TOP_HELP_GROUPS[0].commands,
            },
            DEFAULT_TOP_HELP_GROUPS[1],
            DEFAULT_TOP_HELP_GROUPS[2],
        ];
        assert_eq!(
            engine
                .validate_top_help_groups(&EMPTY_HEADING)
                .unwrap_err()
                .exit_code(),
            2
        );
    }

    /// Oracle `[Q8]`: documented delegation debt boundary records `trace refine` (4,282 lines)
    /// and `trace attest` (980 lines) as migrated native in #457 (Python kept as `PY_REF_ONLY`).
    pub fn contract_delegation_debt_inventory_matches_scope() {
        let find = |cmd: &str| {
            DELEGATION_DEBT_INVENTORY
                .iter()
                .find(|e| e.command == cmd)
                .unwrap_or_else(|| panic!("missing delegation debt entry for {cmd}"))
        };
        let refine = find("trace refine");
        assert_eq!(refine.approx_lines, Some(4282));
        assert!(refine.disposition.contains("native"));
        assert!(refine.disposition.contains("PY_REF_ONLY"));

        let attest = find("trace attest");
        assert_eq!(attest.approx_lines, Some(980));
        assert!(attest.disposition.contains("native"));
        assert!(attest.disposition.contains("PY_REF_ONLY"));

        assert!(find("test source").disposition.contains("delegated"));
        assert!(find("test mutate").disposition.contains("delegated"));
        assert!(find("--domain <Python DSFL>").disposition.contains("delegated"));
        assert!(find("guard (reference)").disposition.contains("parity"));
    }
}
