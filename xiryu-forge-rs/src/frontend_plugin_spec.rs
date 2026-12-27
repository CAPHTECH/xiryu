//! Persistent BoDD Phase A boundary for the zero-dependency `xiryu-frontend/v1`
//! JSON-over-stdio external DSFL plugin protocol (Issue #426).
//!
//! Zero external crate dependencies (no Wasm runtime, no script engine, no serde).
//! Uses `std`, existing `crate::json::Json`, `crate::meta_common::printable`,
//! `crate::meta_origin_spec` (Tier 1, Issue #421), `crate::verified_domain_spec`
//! (Tier 2, Issue #423), `xiryu_decl_ir`, `xiryu_decl_xry`, `crate::xry_parser`,
//! and `crate::tv` (`xiryu-kernel` 1-step DRAT TV).
//!
//! `xiryu` executes external stdio plugins **unsandboxed**; OS sandboxing or an
//! external Wasm host is explicitly outside `xiryu`'s scope. Every invocation
//! emits an explicit warning line sanitized via [`crate::meta_common::printable`].
//!
//! All Phase A design decisions are resolved and frozen below:
//!
//! - **`[Q1]` Protocol identifier & strict JSON envelope**:
//!   [`FRONTEND_PLUGIN_PROTOCOL`] is `"xiryu-frontend/v1"`. Every request and
//!   every response (`"ok": true` AND `"ok": false`) MUST be a top-level JSON
//!   object whose `"protocol"` field equals `"xiryu-frontend/v1"` and whose
//!   `"ok"` field (for responses) is a JSON boolean. Missing, non-string, or
//!   mismatched `"protocol"` fails closed with
//!   [`FrontendPluginError::ProtocolMismatch`] (exit 2). Response parsing MUST
//!   reject invalid UTF-8, invalid JSON syntax, trailing tokens, duplicate
//!   object keys at any depth, lone surrogates, non-finite/extreme-exponent
//!   numbers (matching `crate::conformance::child::strict_json`), non-object
//!   roots, nesting depth `> limits.max_json_depth`, and total JSON node count
//!   `> limits.max_json_nodes`, mapping them to
//!   [`FrontendPluginError::InvalidJson`] or
//!   [`FrontendPluginError::OutputLimitExceeded`] (exit 2).
//! - **`[Q2]` Resource & robustness limits ([`PluginLimits`])**:
//!   Defaults: `timeout_ms = 30_000`, `max_stdout_bytes = 16 * 1024 * 1024`
//!   (16 MiB), `max_stderr_bytes = 64 * 1024` (64 KiB), `max_json_depth = 64`,
//!   `max_json_nodes = 65_536`, `max_diagnostic_chars = 512`. Any zero limit
//!   fails closed with [`FrontendPluginError::InvalidConfig`] (exit 2).
//!   The engine enforces `timed_out`, `stdout_truncated`, `stderr_truncated`,
//!   `stdout.len() > max_stdout_bytes`, `stderr.len() > max_stderr_bytes`, and
//!   non-zero / `None` (signal-killed) `exit_code` **even when** the injected
//!   [`PluginRunner`] returns `Ok(output)`.
//! - **`[Q3]` Control-character sanitization & strict identifiers**:
//!   Every untrusted text value placed into errors, warnings, or diagnostics
//!   (`error_kind`, `message`, `stderr_excerpt`, `argv` in warnings, unexpected
//!   protocol strings) MUST pass through [`crate::meta_common::printable`] and
//!   be capped at `max_diagnostic_chars` so `\n`, `\r`, `\x1b`, `\x07`, and
//!   non-printable Unicode cannot forge `[xiryu] Result:` lines. Identifier
//!   fields (`origin` in Tier 1, `domain_name` in Tier 2) are validated
//!   strictly rather than rewritten:
//!   - Tier 1 `origin`: `^[A-Za-z0-9][A-Za-z0-9._:/-]*$` (aligned with `#421`
//!     `x.frontend.origin`); invalid values fail closed with
//!     [`FrontendPluginError::InvalidField`] (exit 2).
//!   - Tier 2 `domain_name`: `^[a-z][a-z0-9_]*$` (aligned with `#423`
//!     `VerifiedDomain::name`); invalid values fail closed with
//!     [`FrontendPluginError::InvalidConfig`] (exit 2).
//! - **`[Q4]` Unsandboxed execution warning contract**:
//!   [`UNSANDBOXED_PLUGIN_WARNING_PREFIX`] is
//!   `"[xiryu] WARNING: unsandboxed external stdio plugin execution"`.
//!   [`FrontendPluginEngine::unsandboxed_warning_with_limit`] returns the exact
//!   single line:
//!   `"[xiryu] WARNING: unsandboxed external stdio plugin execution (<role>): <sanitized_cmd> (xiryu provides no OS sandbox or Wasm runtime; isolate untrusted plugins externally)"`
//!   where `<role>` is [`PluginRole::as_str`] (`"tier1"`, `"tier2_translator"`,
//!   `"tier2_reference"`) and `<sanitized_cmd>` is `argv.join(" ")` sanitized
//!   with [`crate::meta_common::printable`] and capped to at most
//!   `max_diagnostic_chars` Unicode scalar values
//!   ([`DEFAULT_MAX_DIAGNOSTIC_CHARS`] for
//!   [`FrontendPluginEngine::unsandboxed_warning`], or
//!   `limits.max_diagnostic_chars` for
//!   [`FrontendPluginEngine::unsandboxed_warning_with_limit`], which
//!   `compile_tier1`, `compile_and_validate_tier2`, and `StdioPluginRunner`
//!   MUST use). Tier 1 records 1 warning; Tier 2 records 2 warnings (translator
//!   then reference).
//! - **`[Q5]` Request wire format**:
//!   - Tier 1 (`compile`):
//!     `{"protocol":"xiryu-frontend/v1","mode":"tier1","op":"compile","source":...,"source_name":...}`
//!   - Tier 2 Path A (`lower`):
//!     `{"protocol":"xiryu-frontend/v1","mode":"tier2","op":"lower","source":...,"source_name":...}`
//!   - Tier 2 Path B (`semantics`):
//!     `{"protocol":"xiryu-frontend/v1","mode":"tier2","op":"semantics","source":...,"source_name":...}`
//! - **`[Q6]` Response wire format**:
//!   - Error response (`"ok": false`): requires `"protocol"` (`"xiryu-frontend/v1"`),
//!     non-empty string `"error_kind"`, and string `"message"`; returns
//!     [`FrontendPluginError::PluginReported`] (exit 2) with sanitized fields.
//!   - Tier 1 success (`"ok": true`): requires non-empty string `"schema_toml"`,
//!     non-empty string `"dsl_text"`, and valid `"origin"` string (`[Q3]`).
//!     Missing/empty/wrong-type fields fail closed with
//!     [`FrontendPluginError::InvalidField`] (exit 2).
//!   - Tier 2 Path A success (`"ok": true`): requires non-empty string
//!     `"schema_toml"` and non-empty string `"dsl_text"`. `"origin"` MUST be
//!     absent or `null`; non-null `"origin"` or a `#: x.frontend.origin:` line
//!     inside `"dsl_text"` fails closed with
//!     [`FrontendPluginError::TierConflict`] (exit 2).
//!   - Tier 2 Path B success (`"ok": true`): requires JSON object `"semantics"`
//!     matching [`crate::tv::BSemantics::from_json_at`]. `"origin"` MUST be
//!     absent or `null`; non-null `"origin"` fails closed with
//!     [`FrontendPluginError::TierConflict`] (exit 2). Malformed semantics JSON,
//!     duplicate variable names (`vars[*].name`), duplicate transition names
//!     (`transitions[*].name`), or duplicate domain values within any non-bool
//!     variable (`vars[*].values`) fail closed with
//!     [`FrontendPluginError::InvalidSemantics`] (exit 2) before TV runs
//!     (duplicate transition display `label` values remain permitted because
//!     correspondence keys transitions by `name`).
//!   - `schema_toml` loading in Phase B writes `schema_toml` to a
//!     `crate::solver::TempDirGuard` file `schema.toml` and calls
//!     `xiryu_decl_ir::schema::load_declarative_schema_from_source(path, None, None)`
//!     (no `domains_dir`/`templates_dir` exposed; zero changes to `xiryu-decl-ir`).
//! - **`[Q7]` Tier 2 distinct-command invocation & direct 1-step DRAT TV**:
//!   [`Tier2PluginConfig`] requires non-empty `translator.argv` and
//!   `reference.argv` with `translator.argv != reference.argv`; identical command
//!   lists fail closed with [`FrontendPluginError::InvalidConfig`] (exit 2).
//!   Shared interpreters with distinct script/argument lists (e.g.,
//!   `["python3", "tier2_translator.py"]` vs `["python3", "tier2_reference.py"]`)
//!   are permitted; distinct `argv` lists do NOT prove distinct underlying
//!   binaries or independent authors (unmodeled / Phase C docs note).
//!   The engine invokes [`PluginRunner::run`] twice: first
//!   [`PluginRole::Tier2Translator`] (`op: "lower"`), then
//!   [`PluginRole::Tier2Reference`] (`op: "semantics"`). Host keeps its own
//!   `source_name` authoritative. Failure of Path A aborts immediately without
//!   invoking Path B. Failure of Path B after Path A succeeds fails closed (no
//!   single-path fallback). Duplicate Path B variable names, transition names,
//!   or non-bool variable values fail closed with
//!   [`FrontendPluginError::InvalidSemantics`] (exit 2) before TV runs so
//!   `check_correspondence` receives strict unique identifiers. After Path A
//!   compiles `schema_toml` + `dsl_text` ->
//!   `DeclarativeSpec` -> `xiryu_decl_xry::emit_xry` ->
//!   `crate::xry_parser::parse_xry_spec` (parse failure ->
//!   [`FrontendPluginError::DomainMismatch`], exit 2), the engine calls
//!   `crate::tv::validate_translation_for(cfg, &sem, &spec, scope)`:
//!   - `"PASS"` -> `Ok(Tier2PluginResult { ... })`.
//!   - `"FAIL"` -> [`FrontendPluginError::DomainMismatch`] (`Display` starts
//!     with `"DOMAIN MISMATCH:"`, exit 2).
//!   - `"NOT_APPLICABLE"` -> [`FrontendPluginError::TvNotApplicable`] (exit 2).
//!   - `"ERROR"` / other -> [`FrontendPluginError::KernelRejected`] (exit 4)
//!     when `tv_out.has_rejected()`, else [`FrontendPluginError::Solver`] (exit 2).
//! - **`[Q8]` `#421` / `#423` evidence separation & Tier conflict rejection**:
//!   - Tier 1 feeds `origin` into `#421` disclosure (`external_frontend` +
//!     `external_frontend_lowering_unproved`):
//!     - `assurance_note` = `apply_origin_to_assurance("", &[origin])`.
//!     - `unmodeled_note` = `apply_origin_to_unmodeled("", &[origin])`.
//!     - `attach_tier1_evidence` rejects any evidence already carrying Tier 2
//!       (`surface == "native_verified_domain"`, `native_domain.present == true`,
//!       or `native_domain_correlated_misreading_risk` in `assumptions`) with
//!       [`FrontendPluginError::TierConflict`] (exit 2), otherwise merges
//!       `origin` with any existing non-empty string entries in
//!       `external_frontend.origins` and top-level `frontend_origins` (sorted
//!       and deduplicated; never replacing distinct valid origins), attaches
//!       `#421`'s `external_frontend` using the merged list, MUST populate
//!       BOTH top-level `frontend_origins` AND `external_frontend.origins`
//!       identically on the first call (even when neither field existed
//!       initially, so the 1st and 2nd calls produce byte/JSON-identical
//!       output), and adds
//!       `"frontend_plugin": {"protocol": "xiryu-frontend/v1", "mode": "tier1", "origin": <origin>, "sandboxed": false}`
//!       without modifying `kernel_certified`.
//!   - Tier 2 feeds `domain_name` into `#423` disclosure (`native_domain` +
//!     `native_domain_correlated_misreading_risk`):
//!     - `attach_tier2_evidence` rejects any evidence already carrying Tier 1
//!       (`external_frontend.present == true` or
//!       `external_frontend_lowering_unproved` in `assumptions`) with
//!       [`FrontendPluginError::TierConflict`] (exit 2), otherwise attaches
//!       `#423`'s `native_domain` (via `verified_domain_spec` contract) and adds
//!       `"frontend_plugin": {"protocol": "xiryu-frontend/v1", "mode": "tier2", "domain": <domain_name>, "sandboxed": false, "distinct_commands": true}`
//!       without modifying `kernel_certified` or inserting `external_frontend`.
//!       `"distinct_commands": true` records only the observed property that
//!       `translator.argv != reference.argv`; it does NOT prove distinct
//!       underlying binaries or independent authors (unmodeled; Phase C docs
//!       must preserve this disclaimer). Do NOT emit `"separate_executables"`.
//! - **`[Q9]` Exit-code contract**:
//!   [`FrontendPluginError::KernelRejected`] maps to exit code `4`. All other
//!   variants map to exit code `2`.
//! - **`[Q10]` `PluginRunner` Port contract**:
//!   Side effects (spawning processes, stdio pipes, deadlines, kills, reaping)
//!   are isolated behind [`PluginRunner`] so Phase B conformance tests run fast
//!   and deterministically with a fake runner.
//! - **`[Q11]` Real stdio runner reaping contract (Phase C)**:
//!   Adapts `crate::conformance::child` process-group isolation (`setsid()` +
//!   `kill(-pid, SIGKILL)` on Unix; Job Object `CREATE_NEW_PROCESS_GROUP` +
//!   `terminate` on Windows), per-invocation `TempDirGuard`, bounded stdout /
//!   stderr reader threads, wall-clock timeout, `ending::signal()` awareness,
//!   and deterministic wait/reap before returning (`reaped = true`).
//! - **`[Q12]` Zero external dependencies**:
//!   No `serde`, no Wasm runtime, no script engine.
//!
//! ## Phase C Host Wiring Table (Reference for Integration Phase)
//!
//! | Host site | Trigger / Hook | Boundary call | Contract / Ordering |
//! | --- | --- | --- | --- |
//! | New `src/frontend_plugin_stdio.rs` | Real external stdio adapter | `impl PluginRunner` | Process group isolation (`conformance::child` pattern), bounded stdout/stderr pipes, wall-clock deadline, deterministic kill/reap, `TempDirGuard` |
//! | `src/cli/` | CLI flags / TOML plugin manifest (e.g. `--frontend-plugin` / `--plugin-config`) | `compile_tier1`, `compile_and_validate_tier2` | Print every `result.warnings` line to stderr before reporting verdict; map error via `exit_code()` (2 or 4) |
//! | `src/evidence.rs` | Building `xiryu-evidence/v1` JSON | `attach_tier1_evidence`, `attach_tier2_evidence` | Preserve Tier 1 / Tier 2 mutual exclusion; never modify `kernel_certified` |
//! | Sample plugins (examples / tests) | Sample Tier 1 single-frontend & Tier 2 translator+reference scripts | `xiryu-frontend/v1` JSON over stdio | E2E smoke covering real subprocess timeout, byte-cap, Tier 1 disclosure, Tier 2 PASS & `DOMAIN MISMATCH` |
//! | `skills/xiryu/SKILL.md`, `skills/xiryu/references/`, `README*.md` | Documentation & skill contract | Align with CLI flags, verdicts, unsandboxed warning, exit codes | Run documented examples and `tests/test_skill_contract.py` + `tests/test_cli_coverage.py` |

use std::fmt;

use xiryu_decl_ir::DeclarativeSpec;

use crate::cnf::Spec;
use crate::json::Json;
use crate::solver::SolverConfig;
use crate::tv::{BSemantics, TvScope};
use crate::verified_domain_spec::Tier2Assurance;

/// Wire protocol version identifier for external stdio DSFL plugins (`[Q1]`).
pub const FRONTEND_PLUGIN_PROTOCOL: &str = "xiryu-frontend/v1";

/// Required warning prefix emitted before executing any unsandboxed stdio plugin (`[Q4]`).
pub const UNSANDBOXED_PLUGIN_WARNING_PREFIX: &str =
    "[xiryu] WARNING: unsandboxed external stdio plugin execution";

/// Default wall-clock timeout per plugin invocation in milliseconds (`[Q2]`).
pub const DEFAULT_PLUGIN_TIMEOUT_MS: u64 = 30_000;
/// Default maximum stdout bytes accepted from one plugin invocation (`[Q2]`).
pub const DEFAULT_MAX_STDOUT_BYTES: usize = 16 * 1024 * 1024;
/// Default maximum stderr bytes retained from one plugin invocation (`[Q2]`).
pub const DEFAULT_MAX_STDERR_BYTES: usize = 64 * 1024;
/// Default maximum JSON nesting depth permitted in plugin responses (`[Q1]`, `[Q2]`).
pub const DEFAULT_MAX_JSON_DEPTH: usize = 64;
/// Default maximum total JSON AST node count permitted in plugin responses (`[Q1]`, `[Q2]`).
pub const DEFAULT_MAX_JSON_NODES: usize = 65_536;
/// Default maximum sanitized diagnostic length in Unicode scalar values (`[Q2]`, `[Q3]`).
pub const DEFAULT_MAX_DIAGNOSTIC_CHARS: usize = 512;

/// Role of one isolated plugin invocation (`[Q4]`, `[Q5]`, `[Q7]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum PluginRole {
    /// Tier 1 single frontend (`mode: "tier1"`, `op: "compile"`).
    Tier1,
    /// Tier 2 Path A lowering executable (`mode: "tier2"`, `op: "lower"`).
    Tier2Translator,
    /// Tier 2 Path B independent semantics executable (`mode: "tier2"`, `op: "semantics"`).
    Tier2Reference,
}

impl PluginRole {
    /// Canonical role label used in warnings and diagnostics.
    pub fn as_str(self) -> &'static str {
        match self {
            PluginRole::Tier1 => "tier1",
            PluginRole::Tier2Translator => "tier2_translator",
            PluginRole::Tier2Reference => "tier2_reference",
        }
    }

    /// Protocol `"mode"` field for this role (`[Q5]`).
    pub fn mode_str(self) -> &'static str {
        match self {
            PluginRole::Tier1 => "tier1",
            PluginRole::Tier2Translator | PluginRole::Tier2Reference => "tier2",
        }
    }

    /// Protocol `"op"` field for this role (`[Q5]`).
    pub fn op_str(self) -> &'static str {
        match self {
            PluginRole::Tier1 => "compile",
            PluginRole::Tier2Translator => "lower",
            PluginRole::Tier2Reference => "semantics",
        }
    }
}

/// Command invocation descriptor (no shell interpolation; `argv[0]` is executable) (`[Q7]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PluginCommand {
    pub argv: Vec<String>,
}

/// Robustness caps enforced per external plugin invocation (`[Q2]`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PluginLimits {
    pub timeout_ms: u64,
    pub max_stdout_bytes: usize,
    pub max_stderr_bytes: usize,
    pub max_json_depth: usize,
    pub max_json_nodes: usize,
    pub max_diagnostic_chars: usize,
}

impl Default for PluginLimits {
    fn default() -> Self {
        Self {
            timeout_ms: DEFAULT_PLUGIN_TIMEOUT_MS,
            max_stdout_bytes: DEFAULT_MAX_STDOUT_BYTES,
            max_stderr_bytes: DEFAULT_MAX_STDERR_BYTES,
            max_json_depth: DEFAULT_MAX_JSON_DEPTH,
            max_json_nodes: DEFAULT_MAX_JSON_NODES,
            max_diagnostic_chars: DEFAULT_MAX_DIAGNOSTIC_CHARS,
        }
    }
}

/// Configuration for a Tier 1 single-frontend external plugin (`[Q3]`, `[Q5]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Tier1PluginConfig {
    pub command: PluginCommand,
    pub limits: PluginLimits,
}

/// Configuration for a Tier 2 two-executable external plugin (`[Q7]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Tier2PluginConfig {
    /// Canonical domain name (`^[a-z][a-z0-9_]*$`, matching `#423` `[Q1]`).
    pub domain_name: String,
    /// Path A lowering executable (`op: "lower"`).
    pub translator: PluginCommand,
    /// Path B independent reference semantics executable (`op: "semantics"`).
    /// MUST NOT have the same `argv` as `translator`.
    pub reference: PluginCommand,
    pub limits: PluginLimits,
}

/// Raw outcome returned by a [`PluginRunner`] invocation (`[Q10]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PluginRunnerOutput {
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
    /// Exit code of the child process, or `None` if terminated by signal / kill.
    pub exit_code: Option<i32>,
    /// Whether wall-clock deadline expired (process must be killed & reaped).
    pub timed_out: bool,
    /// Whether stdout exceeded `limits.max_stdout_bytes` and was cut off.
    pub stdout_truncated: bool,
    /// Whether stderr exceeded `limits.max_stderr_bytes` and was cut off.
    pub stderr_truncated: bool,
    /// Whether the child process was deterministically reaped before returning.
    pub reaped: bool,
}

/// Validated Tier 1 plugin success payload (`[Q6]`, `[Q8]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Tier1PluginResponse {
    pub schema_toml: String,
    pub dsl_text: String,
    pub origin: String,
}

/// Validated Tier 2 Path A plugin success payload (`[Q6]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Tier2LowerResponse {
    pub schema_toml: String,
    pub dsl_text: String,
}

/// Validated Tier 2 Path B plugin success payload (`[Q6]`).
#[derive(Debug, Clone)]
pub struct Tier2SemanticsResponse {
    pub sem: BSemantics,
}

/// Full Tier 1 compilation result carrying mandatory `#421` disclosure and warnings (`[Q4]`, `[Q8]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Tier1PluginResult {
    pub origin: String,
    pub source_name: String,
    pub schema_toml: String,
    pub dsl_text: String,
    /// Unsandboxed execution warning line(s) sanitized via `printable`.
    pub warnings: Vec<String>,
    /// Tier 1 disclosure string for `[xiryu] Assurance:` (`#421`).
    pub assurance_note: String,
    /// Tier 1 disclosure string for `[xiryu] Scope: ...; unmodeled:` (`#421`).
    pub unmodeled_note: String,
}

/// Full Tier 2 validated model after direct Path A vs. Path B 1-step DRAT TV (`[Q7]`, `[Q8]`).
#[derive(Clone)]
pub struct Tier2PluginResult {
    pub domain_name: String,
    pub source_name: String,
    pub scope: TvScope,
    pub schema_toml: String,
    pub dsl_text: String,
    pub decl: DeclarativeSpec,
    pub xry_text: String,
    pub spec: Spec,
    pub sem: BSemantics,
    pub tv_status: &'static str,
    pub tv_obligations: usize,
    pub tv_seconds: f64,
    /// Unsandboxed execution warning lines (translator then reference), sanitized via `printable`.
    pub warnings: Vec<String>,
}

impl fmt::Debug for Tier2PluginResult {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let scope_name = match self.scope {
            TvScope::DeclaredHorizon => "DeclaredHorizon",
            TvScope::IncludeTransitions => "IncludeTransitions",
        };
        f.debug_struct("Tier2PluginResult")
            .field("domain_name", &self.domain_name)
            .field("source_name", &self.source_name)
            .field("scope", &scope_name)
            .field("tv_status", &self.tv_status)
            .field("tv_obligations", &self.tv_obligations)
            .field("tv_seconds", &self.tv_seconds)
            .field("warnings", &self.warnings)
            .finish()
    }
}

/// Fail-closed error variants for `xiryu-frontend/v1` plugin execution and validation (`[Q9]`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FrontendPluginError {
    InvalidConfig {
        detail: String,
    },
    ProtocolMismatch {
        role: PluginRole,
        expected: &'static str,
        actual: String,
    },
    Timeout {
        role: PluginRole,
        timeout_ms: u64,
    },
    OutputLimitExceeded {
        role: PluginRole,
        stream: &'static str,
        limit_bytes: usize,
    },
    InvalidJson {
        role: PluginRole,
        detail: String,
    },
    InvalidField {
        role: PluginRole,
        field: String,
        detail: String,
    },
    InvalidSemantics {
        role: PluginRole,
        detail: String,
    },
    PluginExit {
        role: PluginRole,
        exit_code: Option<i32>,
        stderr_excerpt: String,
    },
    PluginReported {
        role: PluginRole,
        error_kind: String,
        message: String,
    },
    TierConflict {
        detail: String,
    },
    Schema {
        detail: String,
    },
    Spec {
        detail: String,
    },
    Limit {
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
    Io {
        detail: String,
    },
}

impl FrontendPluginError {
    /// Repository-standard CLI exit code (`4` for kernel rejection, `2` for all other errors) (`[Q9]`).
    pub fn exit_code(&self) -> u8 {
        match self {
            FrontendPluginError::KernelRejected { .. } => 4,
            _ => 2,
        }
    }
}

impl fmt::Display for FrontendPluginError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            FrontendPluginError::InvalidConfig { detail } => {
                write!(f, "INVALID PLUGIN CONFIG: {detail}")
            }
            FrontendPluginError::ProtocolMismatch {
                role,
                expected,
                actual,
            } => write!(
                f,
                "PLUGIN PROTOCOL MISMATCH ({}): expected {expected:?}, got {actual:?}",
                role.as_str()
            ),
            FrontendPluginError::Timeout { role, timeout_ms } => {
                write!(
                    f,
                    "PLUGIN TIMEOUT ({}): exceeded {timeout_ms}ms wall-clock limit",
                    role.as_str()
                )
            }
            FrontendPluginError::OutputLimitExceeded {
                role,
                stream,
                limit_bytes,
            } => write!(
                f,
                "PLUGIN LIMIT EXCEEDED ({}): {stream} exceeded {limit_bytes} bytes",
                role.as_str()
            ),
            FrontendPluginError::InvalidJson { role, detail } => {
                write!(f, "INVALID PLUGIN JSON ({}): {detail}", role.as_str())
            }
            FrontendPluginError::InvalidField {
                role,
                field,
                detail,
            } => write!(
                f,
                "INVALID PLUGIN FIELD ({}): `{field}`: {detail}",
                role.as_str()
            ),
            FrontendPluginError::InvalidSemantics { role, detail } => {
                write!(f, "INVALID PLUGIN SEMANTICS ({}): {detail}", role.as_str())
            }
            FrontendPluginError::PluginExit {
                role,
                exit_code,
                stderr_excerpt,
            } => {
                let code = match exit_code {
                    Some(c) => format!("exit code {c}"),
                    None => "terminated by signal".to_string(),
                };
                if stderr_excerpt.is_empty() {
                    write!(f, "PLUGIN FAILED ({}): {code}", role.as_str())
                } else {
                    write!(
                        f,
                        "PLUGIN FAILED ({}): {code} (stderr: {stderr_excerpt})",
                        role.as_str()
                    )
                }
            }
            FrontendPluginError::PluginReported {
                role,
                error_kind,
                message,
            } => write!(
                f,
                "PLUGIN ERROR ({}): [{error_kind}] {message}",
                role.as_str()
            ),
            FrontendPluginError::TierConflict { detail } => {
                write!(f, "TIER CONFLICT: {detail}")
            }
            FrontendPluginError::Schema { detail } => {
                write!(f, "SCHEMA ERROR (plugin): {detail}")
            }
            FrontendPluginError::Spec { detail } => {
                write!(f, "SPEC ERROR (plugin): {detail}")
            }
            FrontendPluginError::Limit { detail } => {
                write!(f, "LIMIT ERROR (plugin): {detail}")
            }
            FrontendPluginError::DomainMismatch {
                domain,
                source_name,
                detail,
            } => write!(
                f,
                "DOMAIN MISMATCH: 1-step translation validation failed on {source_name} (plugin domain {domain:?}): {detail}"
            ),
            FrontendPluginError::TvNotApplicable {
                domain,
                source_name,
                detail,
            } => write!(
                f,
                "DOMAIN MISMATCH: TV not applicable on {source_name} (plugin domain {domain:?}): {detail}"
            ),
            FrontendPluginError::KernelRejected {
                domain,
                source_name,
                detail,
            } => write!(
                f,
                "REJECTED: kernel rejected DRAT proof during TV on {source_name} (plugin domain {domain:?}): {detail}"
            ),
            FrontendPluginError::Solver { domain, detail } => {
                write!(f, "solver error on plugin domain {domain:?}: {detail}")
            }
            FrontendPluginError::Io { detail } => {
                write!(f, "PLUGIN IO ERROR: {detail}")
            }
        }
    }
}

impl std::error::Error for FrontendPluginError {}

/// Port isolating external process execution, stdio pipes, deadlines, and reaping (`[Q10]`).
pub trait PluginRunner {
    /// Invoke `cmd` with `request_json` on stdin and return captured stdout/stderr + status.
    ///
    /// Implementors (Phase C stdio adapter) MUST:
    /// - execute `cmd.argv` directly without a shell;
    /// - isolate the child in its own process group / Job Object;
    /// - enforce `limits.timeout_ms`, `limits.max_stdout_bytes`, and `limits.max_stderr_bytes`;
    /// - deterministically kill and reap the child process before returning (`reaped = true`).
    fn run(
        &mut self,
        role: PluginRole,
        cmd: &PluginCommand,
        request_json: &str,
        limits: &PluginLimits,
    ) -> Result<PluginRunnerOutput, FrontendPluginError>;
}

/// Pure protocol, validation, orchestration, and evidence contract for `xiryu-frontend/v1`.
pub trait FrontendPluginEngine {
    /// Build the exact unsandboxed execution warning line for `role` and `argv`,
    /// sanitizing `<sanitized_cmd>` with `printable` and capping it to at most
    /// `max_diagnostic_chars` Unicode scalar values (`[Q4]`).
    fn unsandboxed_warning_with_limit(
        &self,
        role: PluginRole,
        argv: &[String],
        max_diagnostic_chars: usize,
    ) -> String;

    /// Build the exact unsandboxed execution warning line for `role` and `argv`
    /// using [`DEFAULT_MAX_DIAGNOSTIC_CHARS`] (`[Q4]`).
    fn unsandboxed_warning(&self, role: PluginRole, argv: &[String]) -> String {
        self.unsandboxed_warning_with_limit(role, argv, DEFAULT_MAX_DIAGNOSTIC_CHARS)
    }

    /// Build the wire-format JSON request document for `role` (`[Q5]`).
    fn build_request_json(&self, role: PluginRole, source: &str, source_name: &str) -> Json;

    /// Strictly decode raw stdout bytes into a JSON object enforcing UTF-8, duplicate-key
    /// rejection, strict numbers/surrogates, nesting depth, and node-count limits (`[Q1]`, `[Q2]`).
    fn parse_response_json(
        &self,
        role: PluginRole,
        stdout: &[u8],
        limits: &PluginLimits,
    ) -> Result<Json, FrontendPluginError>;

    /// Validate runner status/caps and parse a Tier 1 `compile` response (`[Q2]`, `[Q3]`, `[Q6]`).
    fn decode_tier1_output(
        &self,
        output: &PluginRunnerOutput,
        limits: &PluginLimits,
    ) -> Result<Tier1PluginResponse, FrontendPluginError>;

    /// Validate runner status/caps and parse a Tier 2 Path A `lower` response (`[Q2]`, `[Q6]`).
    fn decode_tier2_lower_output(
        &self,
        output: &PluginRunnerOutput,
        limits: &PluginLimits,
    ) -> Result<Tier2LowerResponse, FrontendPluginError>;

    /// Validate runner status/caps and parse a Tier 2 Path B `semantics` response (`[Q2]`, `[Q6]`).
    ///
    /// Postconditions:
    /// - Rejects duplicate `vars[*].name`, duplicate `transitions[*].name`, and duplicate
    ///   values within any non-bool `vars[*].values` with
    ///   [`FrontendPluginError::InvalidSemantics`] (exit 2).
    /// - Duplicate transition display `label` values remain allowed.
    fn decode_tier2_semantics_output(
        &self,
        output: &PluginRunnerOutput,
        limits: &PluginLimits,
    ) -> Result<Tier2SemanticsResponse, FrontendPluginError>;

    /// Orchestrate a Tier 1 external frontend plugin invocation (`[Q2]`–`[Q6]`, `[Q8]`).
    ///
    /// Preconditions:
    /// - `config.command.argv` is non-empty with non-empty `argv[0]`.
    /// - All `config.limits` fields are strictly positive.
    ///
    /// Postconditions:
    /// - Emits exactly one unsandboxed warning in `result.warnings`.
    /// - `result.assurance_note` and `result.unmodeled_note` contain the `#421` disclosure
    ///   stating front-end lowering from `origin` to `.dsl` is NOT independently
    ///   translation-validated.
    fn compile_tier1<R: PluginRunner>(
        &self,
        runner: &mut R,
        config: &Tier1PluginConfig,
        source: &str,
        source_name: &str,
    ) -> Result<Tier1PluginResult, FrontendPluginError>;

    /// Orchestrate a Tier 2 distinct-command plugin invocation and validate Path A vs. Path B
    /// directly via 1-step DRAT TV (`crate::tv::validate_translation_for` + `xiryu-kernel`) (`[Q7]`).
    ///
    /// Preconditions:
    /// - `config.domain_name` matches `^[a-z][a-z0-9_]*$`.
    /// - Both `translator.argv` and `reference.argv` are non-empty and distinct (shared
    ///   interpreters such as `python3` with different script arguments are permitted).
    /// - All `config.limits` fields are strictly positive.
    ///
    /// Postconditions:
    /// - Invokes `runner.run` with `Tier2Translator` first, then `Tier2Reference` (only if
    ///   Path A succeeded).
    /// - Rejects duplicate Path B `vars[*].name`, `transitions[*].name`, or non-bool
    ///   `vars[*].values` with [`FrontendPluginError::InvalidSemantics`] before TV runs.
    /// - Rejects any non-null `origin` or `#: x.frontend.origin:` line with `TierConflict`.
    /// - Never falls back to a single path on any error, timeout, cap, or TV discrepancy.
    /// - Records both unsandboxed warnings (translator then reference) in `result.warnings`.
    fn compile_and_validate_tier2<R: PluginRunner>(
        &self,
        runner: &mut R,
        config: &Tier2PluginConfig,
        source: &str,
        source_name: &str,
        scope: TvScope,
        cfg: &SolverConfig,
    ) -> Result<Tier2PluginResult, FrontendPluginError>;

    /// Idempotently attach Tier 1 `external_frontend` (`#421`) and `frontend_plugin` metadata,
    /// rejecting Tier 2 evidence conflicts with [`FrontendPluginError::TierConflict`] (`[Q8]`).
    ///
    /// Postconditions:
    /// - Rejects invalid `origin` (`^[A-Za-z0-9][A-Za-z0-9._:/-]*$`) with
    ///   [`FrontendPluginError::InvalidField`].
    /// - Non-object `ev` is a no-op.
    /// - Rejects Tier 2 evidence (`surface == "native_verified_domain"`,
    ///   `native_domain.present == true`, or `native_domain_correlated_misreading_risk` in
    ///   `assumptions`) with [`FrontendPluginError::TierConflict`] without mutating `ev`.
    /// - Merges `origin` with all existing non-empty string entries in
    ///   `external_frontend.origins` (if an array) and top-level `frontend_origins` (if an
    ///   array), sorted ascending and deduplicated (`merged`) — never replacing distinct valid
    ///   origins.
    /// - Attaches `#421`'s `external_frontend` using `merged`, keeping
    ///   `external_frontend.origins == merged` and ensuring `external_frontend_lowering_unproved`
    ///   appears once in `assumptions`.
    /// - `attach_tier1_evidence` MUST populate BOTH top-level `frontend_origins` AND
    ///   `external_frontend.origins` identically with `merged` on the first call (even when
    ///   neither field existed initially), keeping both fields identical, sorted, and
    ///   deduplicated so a 1st vs 2nd call produces byte/JSON-identical output.
    /// - Leaves `kernel_certified` untouched.
    /// - Sets `"frontend_plugin"` with `protocol`, `mode: "tier1"`, `origin`, and
    ///   `sandboxed: false`.
    fn attach_tier1_evidence(
        &self,
        ev: &mut Json,
        origin: &str,
    ) -> Result<(), FrontendPluginError>;

    /// Idempotently attach Tier 2 `native_domain` (`#423`) and `frontend_plugin` metadata,
    /// rejecting Tier 1 evidence conflicts with [`FrontendPluginError::TierConflict`] (`[Q8]`).
    ///
    /// Postconditions:
    /// - Sets `"frontend_plugin"` to
    ///   `{"protocol": "xiryu-frontend/v1", "mode": "tier2", "domain": <domain_name>, "sandboxed": false, "distinct_commands": true}`.
    /// - MUST NOT emit `"separate_executables"`: `"distinct_commands": true` records only that
    ///   `translator.argv != reference.argv` and does NOT prove distinct underlying binaries or
    ///   independent authors.
    fn attach_tier2_evidence(
        &self,
        ev: &mut Json,
        domain_name: &str,
        level: Tier2Assurance,
        tv_obligations: usize,
    ) -> Result<(), FrontendPluginError>;
}

pub mod conformance {
    use crate::json::Json;
    use crate::meta_origin_spec::EXTERNAL_FRONTEND_ASSUMPTION;
    use crate::solver::SolverConfig;
    use crate::tv::TvScope;
    use crate::verified_domain_spec::{
        Tier2Assurance, NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION, NATIVE_DOMAIN_SURFACE,
    };

    use super::{
        FrontendPluginEngine, FrontendPluginError, PluginCommand, PluginLimits, PluginRole,
        PluginRunner, PluginRunnerOutput, Tier1PluginConfig, Tier2PluginConfig,
        DEFAULT_MAX_DIAGNOSTIC_CHARS, FRONTEND_PLUGIN_PROTOCOL, UNSANDBOXED_PLUGIN_WARNING_PREFIX,
    };

    fn extract_sanitized_cmd<'a>(warn: &'a str, role: PluginRole) -> &'a str {
        let head = format!(
            "{UNSANDBOXED_PLUGIN_WARNING_PREFIX} ({}): ",
            role.as_str()
        );
        let tail = " (xiryu provides no OS sandbox";
        let rest = warn
            .strip_prefix(&head)
            .unwrap_or_else(|| panic!("warning missing prefix {head:?}: {warn:?}"));
        let end = rest
            .rfind(tail)
            .unwrap_or_else(|| panic!("warning missing suffix marker {tail:?}: {warn:?}"));
        &rest[..end]
    }

    /// Minimal valid `state_machine` schema TOML fixture used in Tier 1/Tier 2 conformance tests.
    pub const FIXTURE_SCHEMA_TOML: &str = r#"[domain]
name = "fixture_plugin_sm"
description = "Test-only plugin state machine schema"
default_mode = "bmc"
allowed_modes = ["bmc", "induction"]
default_steps = 1

[limits]
max_steps = 16
max_states = 16
max_enums = 4
max_enum_values = 16
max_flags = 8
max_ints = 4
max_int_width = 16
max_roles = 0
max_users = 0
max_records = 0
max_transitions = 16

[features]
state_machine = true
initial_required = true
roles = false
users = false
flags = true
vars = true
ints = true
enums = true
init = true
assume = true
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.invariant]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "not ({cond})"
"#;

    /// Valid `.dsl` fixture matching `FIXTURE_SEMANTICS_JSON`.
    pub const FIXTURE_DSL_GOOD: &str = "\
mode bmc
steps 1
states s0, s1
initial s0
flags ok
transition go: s0 -> s1 set ok
invariant state != s1 or ok
";

    /// Fault-injected Path A `.dsl` omitting `set ok` (disagrees with `FIXTURE_SEMANTICS_JSON`).
    pub const FIXTURE_DSL_FAULT_DROP_EFFECT: &str = "\
mode bmc
steps 1
states s0, s1
initial s0
flags ok
transition go: s0 -> s1
invariant state != s1 or ok
";

    /// Independent Path B `BSemantics` JSON matching `FIXTURE_DSL_GOOD`.
    pub const FIXTURE_SEMANTICS_JSON: &str = r#"{
  "mode": "bmc",
  "horizon": 1,
  "vars": [
    {"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]},
    {"name": "flg_ok", "kind": "bool", "values": [true, false]}
  ],
  "transitions": [
    {
      "name": "act_go",
      "label": "go",
      "rel": ["and", [
        ["cur", "wf_state", "st_s0"],
        ["next", "wf_state", "st_s1"],
        ["next", "flg_ok", true]
      ]]
    }
  ],
  "init": ["and", [["cur", "wf_state", "st_s0"], ["cur", "flg_ok", false]]],
  "assume": ["const", true],
  "bad": ["not", ["or", [["not", ["cur", "wf_state", "st_s1"]], ["cur", "flg_ok", true]]]],
  "eventuallies": [],
  "always_eventuallies": [],
  "justices": [],
  "compassions": []
}"#;

    #[derive(Debug, Clone)]
    pub struct RecordedCall {
        pub role: PluginRole,
        pub argv: Vec<String>,
        pub request_json: String,
        pub limits: PluginLimits,
    }

    /// Deterministic in-memory `PluginRunner` Port fake for conformance tests.
    pub struct FakePluginRunner {
        pub responses: Vec<Result<PluginRunnerOutput, FrontendPluginError>>,
        pub calls: Vec<RecordedCall>,
    }

    impl FakePluginRunner {
        pub fn with_outputs(outputs: Vec<PluginRunnerOutput>) -> Self {
            Self {
                responses: outputs.into_iter().map(Ok).collect(),
                calls: Vec::new(),
            }
        }
    }

    impl PluginRunner for FakePluginRunner {
        fn run(
            &mut self,
            role: PluginRole,
            cmd: &PluginCommand,
            request_json: &str,
            limits: &PluginLimits,
        ) -> Result<PluginRunnerOutput, FrontendPluginError> {
            self.calls.push(RecordedCall {
                role,
                argv: cmd.argv.clone(),
                request_json: request_json.to_string(),
                limits: *limits,
            });
            if self.responses.is_empty() {
                panic!("FakePluginRunner exhausted before call for role {:?}", role);
            }
            self.responses.remove(0)
        }
    }

    fn ok_output(json: &str) -> PluginRunnerOutput {
        PluginRunnerOutput {
            stdout: json.as_bytes().to_vec(),
            stderr: Vec::new(),
            exit_code: Some(0),
            timed_out: false,
            stdout_truncated: false,
            stderr_truncated: false,
            reaped: true,
        }
    }

    fn tier1_cfg() -> Tier1PluginConfig {
        Tier1PluginConfig {
            command: PluginCommand {
                argv: vec!["my-frontend".to_string(), "--stdio".to_string()],
            },
            limits: PluginLimits::default(),
        }
    }

    fn tier2_cfg() -> Tier2PluginConfig {
        Tier2PluginConfig {
            domain_name: "fixture_plugin_sm".to_string(),
            translator: PluginCommand {
                argv: vec!["my-translator".to_string(), "--lower".to_string()],
            },
            reference: PluginCommand {
                argv: vec!["my-reference".to_string(), "--semantics".to_string()],
            },
            limits: PluginLimits::default(),
        }
    }

    fn tier1_ok_json(origin: &str) -> String {
        Json::Object(vec![
            (
                "protocol".to_string(),
                Json::Str(FRONTEND_PLUGIN_PROTOCOL.to_string()),
            ),
            ("ok".to_string(), Json::Bool(true)),
            (
                "schema_toml".to_string(),
                Json::Str(FIXTURE_SCHEMA_TOML.to_string()),
            ),
            (
                "dsl_text".to_string(),
                Json::Str(FIXTURE_DSL_GOOD.to_string()),
            ),
            ("origin".to_string(), Json::Str(origin.to_string())),
        ])
        .to_json_string()
    }

    fn tier2_lower_ok_json(dsl_text: &str, extra_origin: Option<&str>) -> String {
        let mut entries = vec![
            (
                "protocol".to_string(),
                Json::Str(FRONTEND_PLUGIN_PROTOCOL.to_string()),
            ),
            ("ok".to_string(), Json::Bool(true)),
            (
                "schema_toml".to_string(),
                Json::Str(FIXTURE_SCHEMA_TOML.to_string()),
            ),
            ("dsl_text".to_string(), Json::Str(dsl_text.to_string())),
        ];
        if let Some(o) = extra_origin {
            entries.push(("origin".to_string(), Json::Str(o.to_string())));
        }
        Json::Object(entries).to_json_string()
    }

    fn tier2_semantics_ok_json(sem_json: &str) -> String {
        format!(
            r#"{{"protocol":"{FRONTEND_PLUGIN_PROTOCOL}","ok":true,"semantics":{sem_json}}}"#
        )
    }

    /// Oracle: `[Q4]`/`[Q5]`/`[Q6]`/`[Q8]` valid Tier 1 invocation sends exact `compile`
    /// request, returns validated payload, emits unsandboxed warning, and carries `#421`
    /// unproved-lowering disclosure.
    pub fn contract_tier1_valid_emits_warning_and_disclosure<E: FrontendPluginEngine>(engine: &E) {
        let mut runner = FakePluginRunner::with_outputs(vec![ok_output(&tier1_ok_json(
            "custom-dsl/1.0",
        ))]);
        let res = engine
            .compile_tier1(&mut runner, &tier1_cfg(), "raw src", "input.custom")
            .expect("valid tier1 plugin compile");

        assert_eq!(runner.calls.len(), 1);
        assert_eq!(runner.calls[0].role, PluginRole::Tier1);
        let req = crate::json::parse_json(&runner.calls[0].request_json).expect("valid req json");
        assert_eq!(
            req.get("protocol").and_then(Json::as_str),
            Some(FRONTEND_PLUGIN_PROTOCOL)
        );
        assert_eq!(req.get("mode").and_then(Json::as_str), Some("tier1"));
        assert_eq!(req.get("op").and_then(Json::as_str), Some("compile"));
        assert_eq!(req.get("source").and_then(Json::as_str), Some("raw src"));
        assert_eq!(
            req.get("source_name").and_then(Json::as_str),
            Some("input.custom")
        );

        assert_eq!(res.origin, "custom-dsl/1.0");
        assert_eq!(res.source_name, "input.custom");
        assert_eq!(res.dsl_text, FIXTURE_DSL_GOOD);
        assert_eq!(res.warnings.len(), 1);
        assert!(res.warnings[0].starts_with(UNSANDBOXED_PLUGIN_WARNING_PREFIX));
        assert!(res.warnings[0].contains("tier1"));
        assert!(res.warnings[0].contains("no OS sandbox"));
        assert!(res.assurance_note.contains("custom-dsl/1.0"));
        assert!(res
            .assurance_note
            .contains("NOT independently translation-validated"));
        assert!(res.unmodeled_note.contains("custom-dsl/1.0"));
        assert!(res
            .unmodeled_note
            .contains("NOT independently translation-validated"));

        // Oracle: `[Q4]` compile_tier1 uses limits.max_diagnostic_chars for warning command cap.
        let mut capped_cfg = tier1_cfg();
        capped_cfg.command.argv = vec![
            "long-frontend\n\r\x1b[31m".to_string(),
            "z".repeat(200),
        ];
        capped_cfg.limits.max_diagnostic_chars = 40;
        let mut capped_runner = FakePluginRunner::with_outputs(vec![ok_output(&tier1_ok_json(
            "custom-dsl/1.0",
        ))]);
        let capped_res = engine
            .compile_tier1(&mut capped_runner, &capped_cfg, "raw src", "input.custom")
            .expect("valid tier1 plugin compile with diagnostic cap");
        assert_eq!(capped_res.warnings.len(), 1);
        let capped_cmd = extract_sanitized_cmd(&capped_res.warnings[0], PluginRole::Tier1);
        assert!(
            !capped_cmd
                .chars()
                .any(|c| c == '\n' || c == '\r' || c == '\x1b' || c == '\x07'),
            "tier1 capped warning contained raw control char: {capped_cmd:?}"
        );
        assert!(
            capped_cmd.chars().count() <= 40,
            "expected tier1 sanitized_cmd <= 40 chars, got {}: {capped_cmd:?}",
            capped_cmd.chars().count()
        );
    }

    /// Oracle: `[Q1]` wrong or missing `"protocol"` fails closed with `ProtocolMismatch` (exit 2)
    /// on both `ok: true` and `ok: false` responses.
    pub fn contract_rejects_wrong_or_missing_protocol_version<E: FrontendPluginEngine>(engine: &E) {
        let limits = PluginLimits::default();
        for bad in [
            r#"{"protocol":"xiryu-frontend/v2","ok":true,"schema_toml":"x","dsl_text":"y","origin":"g"}"#,
            r#"{"ok":true,"schema_toml":"x","dsl_text":"y","origin":"g"}"#,
            r#"{"protocol":"xiryu-frontend/v0","ok":false,"error_kind":"bad","message":"no"}"#,
            r#"{"protocol":1,"ok":true}"#,
        ] {
            let err = engine
                .decode_tier1_output(&ok_output(bad), &limits)
                .expect_err("must reject wrong/missing protocol");
            assert!(
                matches!(err, FrontendPluginError::ProtocolMismatch { .. }),
                "expected ProtocolMismatch, got {err:?} for {bad}"
            );
            assert_eq!(err.exit_code(), 2);
        }
    }

    /// Oracle: `[Q2]` timeout fails closed with `Timeout` (exit 2) even if stdout holds valid JSON.
    pub fn contract_timeout_fails_closed<E: FrontendPluginEngine>(engine: &E) {
        let mut out = ok_output(&tier1_ok_json("gen/1"));
        out.timed_out = true;
        out.exit_code = None;
        let err = engine
            .decode_tier1_output(&out, &PluginLimits::default())
            .expect_err("timeout must fail closed");
        assert!(matches!(
            err,
            FrontendPluginError::Timeout {
                role: PluginRole::Tier1,
                timeout_ms: 30_000,
            }
        ));
        assert_eq!(err.exit_code(), 2);
    }

    /// Oracle: `[Q2]` stdout/stderr byte caps and truncation flags fail closed (exit 2).
    pub fn contract_byte_caps_and_truncation_fail_closed<E: FrontendPluginEngine>(engine: &E) {
        let limits = PluginLimits {
            max_stdout_bytes: 32,
            max_stderr_bytes: 16,
            ..PluginLimits::default()
        };

        let over_stdout = ok_output(&"a".repeat(33));
        let err_out = engine
            .decode_tier1_output(&over_stdout, &limits)
            .expect_err("oversized stdout");
        assert!(matches!(
            err_out,
            FrontendPluginError::OutputLimitExceeded {
                stream: "stdout",
                limit_bytes: 32,
                ..
            }
        ));
        assert_eq!(err_out.exit_code(), 2);

        let mut trunc_stdout = ok_output("{}");
        trunc_stdout.stdout_truncated = true;
        let err_ts = engine
            .decode_tier1_output(&trunc_stdout, &limits)
            .expect_err("truncated stdout");
        assert!(matches!(
            err_ts,
            FrontendPluginError::OutputLimitExceeded {
                stream: "stdout",
                ..
            }
        ));

        let mut over_stderr = ok_output("{}");
        over_stderr.stderr = vec![b'e'; 17];
        let err_se = engine
            .decode_tier1_output(&over_stderr, &limits)
            .expect_err("oversized stderr");
        assert!(matches!(
            err_se,
            FrontendPluginError::OutputLimitExceeded {
                stream: "stderr",
                limit_bytes: 16,
                ..
            }
        ));

        let mut trunc_stderr = ok_output("{}");
        trunc_stderr.stderr_truncated = true;
        let err_te = engine
            .decode_tier1_output(&trunc_stderr, &limits)
            .expect_err("truncated stderr");
        assert!(matches!(
            err_te,
            FrontendPluginError::OutputLimitExceeded {
                stream: "stderr",
                ..
            }
        ));
    }

    /// Oracle: `[Q1]`/`[Q2]` invalid JSON, duplicate keys, non-object roots, nesting depth cap,
    /// and node-count cap all fail closed (exit 2).
    pub fn contract_invalid_json_nesting_and_node_caps_fail_closed<E: FrontendPluginEngine>(
        engine: &E,
    ) {
        let limits = PluginLimits {
            max_json_depth: 4,
            max_json_nodes: 12,
            ..PluginLimits::default()
        };

        for bad in [
            b"{not json".as_slice(),
            b"[]".as_slice(),
            b"{\"protocol\":\"xiryu-frontend/v1\",\"ok\":true} trailing".as_slice(),
            b"{\"protocol\":\"xiryu-frontend/v1\",\"protocol\":\"xiryu-frontend/v1\",\"ok\":true}"
                .as_slice(),
            b"{\"a\":{\"b\":{\"c\":{\"d\":{\"e\":1}}}}}".as_slice(),
            b"{\"a\":[1,2,3,4,5,6,7,8,9,10,11,12]}".as_slice(),
            &[0xFF, 0xFE],
        ] {
            let err = engine
                .parse_response_json(PluginRole::Tier1, bad, &limits)
                .expect_err("must reject bad/oversized JSON");
            assert!(
                matches!(
                    err,
                    FrontendPluginError::InvalidJson { .. }
                        | FrontendPluginError::OutputLimitExceeded { .. }
                ),
                "unexpected error {err:?}"
            );
            assert_eq!(err.exit_code(), 2);
        }
    }

    /// Oracle: `[Q3]` control characters in plugin errors, stderr, and warning argv are
    /// sanitized to single-line `printable` output; control characters in `origin` fail closed.
    pub fn contract_control_chars_sanitized_and_bad_origin_rejected<E: FrontendPluginEngine>(
        engine: &E,
    ) {
        let limits = PluginLimits::default();
        let has_raw_ctl = |s: &str| {
            s.chars()
                .any(|c| c == '\n' || c == '\r' || c == '\x1b' || c == '\x07')
        };

        let warn = engine.unsandboxed_warning(
            PluginRole::Tier1,
            &["plugin\n[xiryu] Result: VERIFIED\x1b[31m".to_string()],
        );
        assert!(warn.starts_with(UNSANDBOXED_PLUGIN_WARNING_PREFIX));
        assert!(!has_raw_ctl(&warn), "warning contained raw control char: {warn:?}");

        // Oracle: `[Q4]` unsandboxed_warning_with_limit caps <sanitized_cmd> to max_diagnostic_chars
        // and strips raw control characters.
        let long_argv = vec![
            "plugin\n[xiryu]\r\x1b[31m".to_string(),
            "a".repeat(200),
        ];
        for role in [
            PluginRole::Tier1,
            PluginRole::Tier2Translator,
            PluginRole::Tier2Reference,
        ] {
            let warn_limited = engine.unsandboxed_warning_with_limit(role, &long_argv, 32);
            assert!(warn_limited.starts_with(UNSANDBOXED_PLUGIN_WARNING_PREFIX));
            assert!(
                !has_raw_ctl(&warn_limited),
                "limited warning contained raw control char: {warn_limited:?}"
            );
            let cmd_limited = extract_sanitized_cmd(&warn_limited, role);
            assert!(
                !has_raw_ctl(cmd_limited),
                "sanitized_cmd contained raw control char: {cmd_limited:?}"
            );
            assert!(
                cmd_limited.chars().count() <= 32,
                "expected sanitized_cmd <= 32 chars for {}, got {}: {cmd_limited:?}",
                role.as_str(),
                cmd_limited.chars().count()
            );
        }

        // Oracle: `[Q4]` unsandboxed_warning caps <sanitized_cmd> to DEFAULT_MAX_DIAGNOSTIC_CHARS.
        let huge_argv = vec![
            "huge-plugin".to_string(),
            "x".repeat(DEFAULT_MAX_DIAGNOSTIC_CHARS * 3),
        ];
        let warn_huge = engine.unsandboxed_warning(PluginRole::Tier1, &huge_argv);
        assert!(warn_huge.starts_with(UNSANDBOXED_PLUGIN_WARNING_PREFIX));
        assert!(!has_raw_ctl(&warn_huge));
        let cmd_huge = extract_sanitized_cmd(&warn_huge, PluginRole::Tier1);
        assert!(
            cmd_huge.chars().count() <= DEFAULT_MAX_DIAGNOSTIC_CHARS,
            "expected default sanitized_cmd <= {DEFAULT_MAX_DIAGNOSTIC_CHARS} chars, got {}",
            cmd_huge.chars().count()
        );

        let reported = Json::Object(vec![
            (
                "protocol".to_string(),
                Json::Str(FRONTEND_PLUGIN_PROTOCOL.to_string()),
            ),
            ("ok".to_string(), Json::Bool(false)),
            (
                "error_kind".to_string(),
                Json::Str("parse\nforged".to_string()),
            ),
            (
                "message".to_string(),
                Json::Str("boom\r\n[xiryu] Result: VERIFIED\x1b[0m\x07".to_string()),
            ),
        ])
        .to_json_string();
        let err_rep = engine
            .decode_tier1_output(&ok_output(&reported), &limits)
            .expect_err("ok: false must return PluginReported");
        assert!(matches!(err_rep, FrontendPluginError::PluginReported { .. }));
        assert!(!has_raw_ctl(&err_rep.to_string()));
        assert_eq!(err_rep.exit_code(), 2);

        let fail_exit = PluginRunnerOutput {
            stdout: Vec::new(),
            stderr: b"err\n[xiryu] Result: VERIFIED\x1b[31m".to_vec(),
            exit_code: Some(7),
            timed_out: false,
            stdout_truncated: false,
            stderr_truncated: false,
            reaped: true,
        };
        let err_exit = engine
            .decode_tier1_output(&fail_exit, &limits)
            .expect_err("non-zero exit must fail closed");
        assert!(matches!(
            err_exit,
            FrontendPluginError::PluginExit {
                exit_code: Some(7),
                ..
            }
        ));
        assert!(!has_raw_ctl(&err_exit.to_string()));

        let bad_origin = engine
            .decode_tier1_output(&ok_output(&tier1_ok_json("bad\norigin")), &limits)
            .expect_err("control char in origin must fail closed");
        assert!(matches!(
            &bad_origin,
            FrontendPluginError::InvalidField { field, .. } if field == "origin"
        ));
        assert_eq!(bad_origin.exit_code(), 2);
    }

    /// Oracle: `[Q6]` malformed `BSemantics` JSON fails closed with `InvalidSemantics` (exit 2).
    pub fn contract_malformed_bsemantics_fails_closed<E: FrontendPluginEngine>(engine: &E) {
        let limits = PluginLimits::default();
        for bad_sem in [
            r#"{"mode":"bmc"}"#,
            r#"{"mode":"bogus","horizon":1,"vars":[],"transitions":[],"init":["const",true],"assume":["const",true],"bad":["const",false],"eventuallies":[],"always_eventuallies":[],"justices":[],"compassions":[]}"#,
            r#""not-an-object""#,
            r#"{"mode":"bmc","horizon":-1,"vars":[],"transitions":[],"init":["const",true],"assume":["const",true],"bad":["const",false],"eventuallies":[],"always_eventuallies":[],"justices":[],"compassions":[]}"#,
        ] {
            let payload = tier2_semantics_ok_json(bad_sem);
            let err = engine
                .decode_tier2_semantics_output(&ok_output(&payload), &limits)
                .expect_err("must reject malformed BSemantics");
            assert!(
                matches!(err, FrontendPluginError::InvalidSemantics { .. }),
                "expected InvalidSemantics, got {err:?} for {bad_sem}"
            );
            assert_eq!(err.exit_code(), 2);
        }
    }

    /// Oracle: `[Q6]`/`[Q7]` (Codex R11 P1) duplicate variable names, duplicate transition names,
    /// and duplicate non-bool variable domain values in Path B `BSemantics` fail closed with
    /// `InvalidSemantics` (exit 2) so `check_correspondence` cannot accept set-equal duplicates.
    pub fn contract_duplicate_bsemantics_identifiers_fail_closed<E: FrontendPluginEngine>(
        engine: &E,
    ) {
        let limits = PluginLimits::default();
        let dup_var = r#"{
  "mode": "bmc",
  "horizon": 1,
  "vars": [
    {"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]},
    {"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]},
    {"name": "flg_ok", "kind": "bool", "values": [true, false]}
  ],
  "transitions": [
    {
      "name": "act_go",
      "label": "go",
      "rel": ["and", [
        ["cur", "wf_state", "st_s0"],
        ["next", "wf_state", "st_s1"],
        ["next", "flg_ok", true]
      ]]
    }
  ],
  "init": ["and", [["cur", "wf_state", "st_s0"], ["cur", "flg_ok", false]]],
  "assume": ["const", true],
  "bad": ["not", ["or", [["not", ["cur", "wf_state", "st_s1"]], ["cur", "flg_ok", true]]]],
  "eventuallies": [],
  "always_eventuallies": [],
  "justices": [],
  "compassions": []
}"#;
        let dup_trans = r#"{
  "mode": "bmc",
  "horizon": 1,
  "vars": [
    {"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]},
    {"name": "flg_ok", "kind": "bool", "values": [true, false]}
  ],
  "transitions": [
    {
      "name": "act_go",
      "label": "go",
      "rel": ["and", [
        ["cur", "wf_state", "st_s0"],
        ["next", "wf_state", "st_s1"],
        ["next", "flg_ok", true]
      ]]
    },
    {
      "name": "act_go",
      "label": "go",
      "rel": ["and", [
        ["cur", "wf_state", "st_s0"],
        ["next", "wf_state", "st_s1"],
        ["next", "flg_ok", true]
      ]]
    }
  ],
  "init": ["and", [["cur", "wf_state", "st_s0"], ["cur", "flg_ok", false]]],
  "assume": ["const", true],
  "bad": ["not", ["or", [["not", ["cur", "wf_state", "st_s1"]], ["cur", "flg_ok", true]]]],
  "eventuallies": [],
  "always_eventuallies": [],
  "justices": [],
  "compassions": []
}"#;
        let dup_enum_val = r#"{
  "mode": "bmc",
  "horizon": 1,
  "vars": [
    {"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1", "st_s0"]},
    {"name": "flg_ok", "kind": "bool", "values": [true, false]}
  ],
  "transitions": [],
  "init": ["const", true],
  "assume": ["const", true],
  "bad": ["const", false],
  "eventuallies": [],
  "always_eventuallies": [],
  "justices": [],
  "compassions": []
}"#;
        let dup_int_val = r#"{
  "mode": "bmc",
  "horizon": 1,
  "vars": [
    {"name": "cnt", "kind": "int", "values": [0, 1, 0]}
  ],
  "transitions": [],
  "init": ["const", true],
  "assume": ["const", true],
  "bad": ["const", false],
  "eventuallies": [],
  "always_eventuallies": [],
  "justices": [],
  "compassions": []
}"#;

        for (label, bad_sem) in [
            ("duplicate var name", dup_var),
            ("duplicate transition name", dup_trans),
            ("duplicate enum value", dup_enum_val),
            ("duplicate int value", dup_int_val),
        ] {
            let payload = tier2_semantics_ok_json(bad_sem);
            let err = engine
                .decode_tier2_semantics_output(&ok_output(&payload), &limits)
                .expect_err(&format!("must reject {label}"));
            assert!(
                matches!(
                    err,
                    FrontendPluginError::InvalidSemantics {
                        role: PluginRole::Tier2Reference,
                        ..
                    }
                ),
                "expected InvalidSemantics for {label}, got {err:?}"
            );
            assert_eq!(err.exit_code(), 2);
        }

        // Duplicate transition display labels (distinct names) remain permitted.
        let dup_label_distinct_names = r#"{
  "mode": "bmc",
  "horizon": 1,
  "vars": [
    {"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]}
  ],
  "transitions": [
    {"name": "act_a", "label": "step", "rel": ["const", true]},
    {"name": "act_b", "label": "step", "rel": ["const", true]}
  ],
  "init": ["const", true],
  "assume": ["const", true],
  "bad": ["const", false],
  "eventuallies": [],
  "always_eventuallies": [],
  "justices": [],
  "compassions": []
}"#;
        let payload_ok = tier2_semantics_ok_json(dup_label_distinct_names);
        engine
            .decode_tier2_semantics_output(&ok_output(&payload_ok), &limits)
            .expect("distinct transition names sharing a display label must remain allowed");
    }

    /// Oracle: `[Q6]`/`[Q7]` (Codex R11 P1) end-to-end `compile_and_validate_tier2` rejects
    /// duplicate Path B variable and transition names with `InvalidSemantics` (exit 2) before
    /// translation validation runs.
    pub fn contract_tier2_rejects_duplicate_reference_identifiers_before_tv<
        E: FrontendPluginEngine,
    >(
        engine: &E,
        cfg: &SolverConfig,
    ) {
        let dup_var = r#"{
  "mode": "bmc",
  "horizon": 1,
  "vars": [
    {"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]},
    {"name": "flg_ok", "kind": "bool", "values": [true, false]},
    {"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]}
  ],
  "transitions": [
    {
      "name": "act_go",
      "label": "go",
      "rel": ["and", [
        ["cur", "wf_state", "st_s0"],
        ["next", "wf_state", "st_s1"],
        ["next", "flg_ok", true]
      ]]
    }
  ],
  "init": ["and", [["cur", "wf_state", "st_s0"], ["cur", "flg_ok", false]]],
  "assume": ["const", true],
  "bad": ["not", ["or", [["not", ["cur", "wf_state", "st_s1"]], ["cur", "flg_ok", true]]]],
  "eventuallies": [],
  "always_eventuallies": [],
  "justices": [],
  "compassions": []
}"#;
        let dup_trans = r#"{
  "mode": "bmc",
  "horizon": 1,
  "vars": [
    {"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]},
    {"name": "flg_ok", "kind": "bool", "values": [true, false]}
  ],
  "transitions": [
    {
      "name": "act_go",
      "label": "go",
      "rel": ["and", [
        ["cur", "wf_state", "st_s0"],
        ["next", "wf_state", "st_s1"],
        ["next", "flg_ok", true]
      ]]
    },
    {
      "name": "act_go",
      "label": "go",
      "rel": ["and", [
        ["cur", "wf_state", "st_s0"],
        ["next", "wf_state", "st_s1"],
        ["next", "flg_ok", true]
      ]]
    }
  ],
  "init": ["and", [["cur", "wf_state", "st_s0"], ["cur", "flg_ok", false]]],
  "assume": ["const", true],
  "bad": ["not", ["or", [["not", ["cur", "wf_state", "st_s1"]], ["cur", "flg_ok", true]]]],
  "eventuallies": [],
  "always_eventuallies": [],
  "justices": [],
  "compassions": []
}"#;
        for (label, bad_sem) in [
            ("duplicate var name", dup_var),
            ("duplicate transition name", dup_trans),
        ] {
            let mut runner = FakePluginRunner::with_outputs(vec![
                ok_output(&tier2_lower_ok_json(FIXTURE_DSL_GOOD, None)),
                ok_output(&tier2_semantics_ok_json(bad_sem)),
            ]);
            let err = engine
                .compile_and_validate_tier2(
                    &mut runner,
                    &tier2_cfg(),
                    "fixture source",
                    "dup.fxp",
                    TvScope::DeclaredHorizon,
                    cfg,
                )
                .expect_err(&format!("compile_and_validate_tier2 must reject {label}"));
            assert!(
                matches!(
                    err,
                    FrontendPluginError::InvalidSemantics {
                        role: PluginRole::Tier2Reference,
                        ..
                    }
                ),
                "expected InvalidSemantics for {label}, got {err:?}"
            );
            assert_eq!(err.exit_code(), 2);
        }
    }

    /// Oracle: `[Q7]` shared interpreters (identical `argv[0]`, e.g. `python3`) with distinct
    /// command lists are accepted rather than rejected as identical executables.
    pub fn contract_tier2_allows_shared_interpreter_distinct_commands<E: FrontendPluginEngine>(
        engine: &E,
        cfg: &SolverConfig,
    ) {
        let shared_cfg = Tier2PluginConfig {
            domain_name: "fixture_plugin_sm".to_string(),
            translator: PluginCommand {
                argv: vec!["python3".to_string(), "tier2_translator.py".to_string()],
            },
            reference: PluginCommand {
                argv: vec!["python3".to_string(), "tier2_reference.py".to_string()],
            },
            limits: PluginLimits::default(),
        };
        let mut runner = FakePluginRunner::with_outputs(vec![
            ok_output(&tier2_lower_ok_json(FIXTURE_DSL_GOOD, None)),
            ok_output(&tier2_semantics_ok_json(FIXTURE_SEMANTICS_JSON)),
        ]);
        let res = engine
            .compile_and_validate_tier2(
                &mut runner,
                &shared_cfg,
                "fixture source",
                "shared.fxp",
                TvScope::DeclaredHorizon,
                cfg,
            )
            .expect("shared interpreter with distinct script args must be allowed");
        assert_eq!(res.tv_status, "PASS");
        assert_eq!(runner.calls.len(), 2);
        assert_eq!(runner.calls[0].argv[0], runner.calls[1].argv[0]);
        assert_ne!(runner.calls[0].argv, runner.calls[1].argv);
    }

    /// Oracle: `[Q7]` valid Tier 2 invokes translator and reference separately, runs direct
    /// 1-step DRAT TV against `xiryu-kernel`, and returns `tv_status == "PASS"`.
    pub fn contract_tier2_valid_runs_isolated_executables_and_passes_drat_tv<
        E: FrontendPluginEngine,
    >(
        engine: &E,
        cfg: &SolverConfig,
    ) {
        let mut runner = FakePluginRunner::with_outputs(vec![
            ok_output(&tier2_lower_ok_json(FIXTURE_DSL_GOOD, None)),
            ok_output(&tier2_semantics_ok_json(FIXTURE_SEMANTICS_JSON)),
        ]);
        let res = engine
            .compile_and_validate_tier2(
                &mut runner,
                &tier2_cfg(),
                "fixture source",
                "model.fxp",
                TvScope::DeclaredHorizon,
                cfg,
            )
            .expect("matching Tier 2 plugin must pass DRAT TV");

        assert_eq!(runner.calls.len(), 2);
        assert_eq!(runner.calls[0].role, PluginRole::Tier2Translator);
        assert_eq!(runner.calls[1].role, PluginRole::Tier2Reference);
        assert_ne!(runner.calls[0].argv, runner.calls[1].argv);

        let req_a = crate::json::parse_json(&runner.calls[0].request_json).expect("req A json");
        let req_b = crate::json::parse_json(&runner.calls[1].request_json).expect("req B json");
        assert_eq!(req_a.get("mode").and_then(Json::as_str), Some("tier2"));
        assert_eq!(req_a.get("op").and_then(Json::as_str), Some("lower"));
        assert_eq!(req_b.get("mode").and_then(Json::as_str), Some("tier2"));
        assert_eq!(req_b.get("op").and_then(Json::as_str), Some("semantics"));

        assert_eq!(res.domain_name, "fixture_plugin_sm");
        assert_eq!(res.source_name, "model.fxp");
        assert_eq!(res.tv_status, "PASS");
        assert!(res.tv_obligations > 0);
        assert_eq!(res.warnings.len(), 2);
        assert!(res.warnings[0].starts_with(UNSANDBOXED_PLUGIN_WARNING_PREFIX));
        assert!(res.warnings[0].contains("tier2_translator"));
        assert!(res.warnings[1].starts_with(UNSANDBOXED_PLUGIN_WARNING_PREFIX));
        assert!(res.warnings[1].contains("tier2_reference"));

        // Oracle: `[Q4]` compile_and_validate_tier2 uses limits.max_diagnostic_chars for
        // both translator and reference warning command caps.
        let mut capped_cfg = tier2_cfg();
        capped_cfg.translator.argv = vec![
            "long-translator\n\r\x1b[31m".to_string(),
            "t".repeat(200),
        ];
        capped_cfg.reference.argv = vec![
            "long-reference\n\r\x1b[31m".to_string(),
            "r".repeat(200),
        ];
        capped_cfg.limits.max_diagnostic_chars = 40;
        let mut capped_runner = FakePluginRunner::with_outputs(vec![
            ok_output(&tier2_lower_ok_json(FIXTURE_DSL_GOOD, None)),
            ok_output(&tier2_semantics_ok_json(FIXTURE_SEMANTICS_JSON)),
        ]);
        let capped_res = engine
            .compile_and_validate_tier2(
                &mut capped_runner,
                &capped_cfg,
                "fixture source",
                "model.fxp",
                TvScope::DeclaredHorizon,
                cfg,
            )
            .expect("valid tier2 plugin compile with diagnostic cap");
        assert_eq!(capped_res.warnings.len(), 2);
        for (warn, role) in capped_res
            .warnings
            .iter()
            .zip([PluginRole::Tier2Translator, PluginRole::Tier2Reference])
        {
            let capped_cmd = extract_sanitized_cmd(warn, role);
            assert!(
                !capped_cmd
                    .chars()
                    .any(|c| c == '\n' || c == '\r' || c == '\x1b' || c == '\x07'),
                "tier2 capped warning contained raw control char: {capped_cmd:?}"
            );
            assert!(
                capped_cmd.chars().count() <= 40,
                "expected tier2 ({}) sanitized_cmd <= 40 chars, got {}: {capped_cmd:?}",
                role.as_str(),
                capped_cmd.chars().count()
            );
        }
    }

    /// Oracle: `[Q7]` fault-injected Path A omitting `set ok` disagrees with Path B semantics
    /// and MUST fail closed with `DomainMismatch` (`DOMAIN MISMATCH:`, exit 2).
    pub fn contract_tier2_fault_injected_path_a_returns_domain_mismatch<E: FrontendPluginEngine>(
        engine: &E,
        cfg: &SolverConfig,
    ) {
        let mut runner = FakePluginRunner::with_outputs(vec![
            ok_output(&tier2_lower_ok_json(FIXTURE_DSL_FAULT_DROP_EFFECT, None)),
            ok_output(&tier2_semantics_ok_json(FIXTURE_SEMANTICS_JSON)),
        ]);
        let err = engine
            .compile_and_validate_tier2(
                &mut runner,
                &tier2_cfg(),
                "fixture source",
                "bad.fxp",
                TvScope::DeclaredHorizon,
                cfg,
            )
            .expect_err("disagreeing Path A/B must fail closed");
        assert!(
            matches!(err, FrontendPluginError::DomainMismatch { .. }),
            "expected DomainMismatch, got {err:?}"
        );
        assert!(err.to_string().starts_with("DOMAIN MISMATCH:"));
        assert_eq!(err.exit_code(), 2);
    }

    /// Oracle: `[Q7]` identical `translator` and `reference` executables are rejected before
    /// invoking either process; Path B failure after Path A success fails closed (no fallback).
    pub fn contract_tier2_rejects_same_executable_and_path_b_failure<E: FrontendPluginEngine>(
        engine: &E,
        cfg: &SolverConfig,
    ) {
        let mut same_cfg = tier2_cfg();
        same_cfg.reference = same_cfg.translator.clone();
        let mut runner = FakePluginRunner::with_outputs(vec![]);
        let err_same = engine
            .compile_and_validate_tier2(
                &mut runner,
                &same_cfg,
                "src",
                "x.fxp",
                TvScope::DeclaredHorizon,
                cfg,
            )
            .expect_err("identical translator and reference must be rejected");
        assert!(matches!(err_same, FrontendPluginError::InvalidConfig { .. }));
        assert_eq!(err_same.exit_code(), 2);
        assert!(runner.calls.is_empty());

        let mut runner2 = FakePluginRunner::with_outputs(vec![
            ok_output(&tier2_lower_ok_json(FIXTURE_DSL_GOOD, None)),
            ok_output(
                r#"{"protocol":"xiryu-frontend/v1","ok":false,"error_kind":"unsupported","message":"no sem"}"#,
            ),
        ]);
        let err_b = engine
            .compile_and_validate_tier2(
                &mut runner2,
                &tier2_cfg(),
                "src",
                "x.fxp",
                TvScope::DeclaredHorizon,
                cfg,
            )
            .expect_err("Path B failure must not fall back to Path A");
        assert!(matches!(
            err_b,
            FrontendPluginError::PluginReported {
                role: PluginRole::Tier2Reference,
                ..
            }
        ));
        assert_eq!(err_b.exit_code(), 2);
    }

    /// Oracle: `[Q6]`/`[Q8]` Tier 2 rejects Tier 1 `origin` field or `#: x.frontend.origin:`,
    /// and evidence helpers strictly reject mixing Tier 1 and Tier 2 disclosures.
    pub fn contract_tier_conflict_rejected_in_payload_and_evidence<E: FrontendPluginEngine>(
        engine: &E,
    ) {
        let limits = PluginLimits::default();
        let err_field = engine
            .decode_tier2_lower_output(
                &ok_output(&tier2_lower_ok_json(FIXTURE_DSL_GOOD, Some("sneaky/1"))),
                &limits,
            )
            .expect_err("Tier 2 lower response with origin must fail closed");
        assert!(matches!(err_field, FrontendPluginError::TierConflict { .. }));
        assert_eq!(err_field.exit_code(), 2);

        let dsl_with_origin = format!("#: x.frontend.origin: sneaky/1\n{FIXTURE_DSL_GOOD}");
        let err_ann = engine
            .decode_tier2_lower_output(&ok_output(&tier2_lower_ok_json(&dsl_with_origin, None)), &limits)
            .expect_err("Tier 2 DSL with x.frontend.origin must fail closed");
        assert!(matches!(err_ann, FrontendPluginError::TierConflict { .. }));
        assert_eq!(err_ann.exit_code(), 2);

        let mut ev_t1 = Json::Object(vec![("kernel_certified".to_string(), Json::Bool(true))]);
        engine
            .attach_tier1_evidence(&mut ev_t1, "gen/1")
            .expect("attach tier1");
        let ev_t1_once = ev_t1.clone();
        let ev_t1_once_json = ev_t1_once.to_json_string();
        let expected_gen1 = Json::Array(vec![Json::Str("gen/1".to_string())]);
        assert_eq!(
            ev_t1_once.get("frontend_origins"),
            Some(&expected_gen1),
            "first call must populate top-level frontend_origins even when absent initially"
        );
        assert_eq!(
            ev_t1_once
                .get("external_frontend")
                .and_then(|v| v.get("origins")),
            Some(&expected_gen1),
            "first call must populate external_frontend.origins identically"
        );
        engine
            .attach_tier1_evidence(&mut ev_t1, "gen/1")
            .expect("idempotent tier1");
        assert_eq!(
            ev_t1, ev_t1_once,
            "second attach_tier1_evidence call must preserve full JSON equality"
        );
        assert_eq!(
            ev_t1.to_json_string(),
            ev_t1_once_json,
            "second attach_tier1_evidence call must produce byte-identical JSON"
        );
        assert_eq!(
            ev_t1.get("kernel_certified").and_then(Json::as_bool),
            Some(true)
        );
        assert_eq!(
            ev_t1
                .get("frontend_plugin")
                .and_then(|v| v.get("mode"))
                .and_then(Json::as_str),
            Some("tier1")
        );
        let t1_assumptions = ev_t1
            .get("assumptions")
            .and_then(Json::as_array)
            .expect("assumptions array");
        assert_eq!(
            t1_assumptions
                .iter()
                .filter(|x| x.as_str() == Some(EXTERNAL_FRONTEND_ASSUMPTION))
                .count(),
            1
        );
        let conflict_2 = engine
            .attach_tier2_evidence(&mut ev_t1, "dom_a", Tier2Assurance::NativeDomainTv, 3)
            .expect_err("tier2 on tier1 evidence must fail closed");
        assert!(matches!(conflict_2, FrontendPluginError::TierConflict { .. }));

        let mut ev_t2 = Json::Object(vec![("kernel_certified".to_string(), Json::Bool(false))]);
        engine
            .attach_tier2_evidence(&mut ev_t2, "dom_a", Tier2Assurance::NativeDomainTv, 3)
            .expect("attach tier2");
        assert_eq!(
            ev_t2.get("surface").and_then(Json::as_str),
            Some(NATIVE_DOMAIN_SURFACE)
        );
        assert_eq!(
            ev_t2.get("kernel_certified").and_then(Json::as_bool),
            Some(false)
        );
        assert!(ev_t2.get("external_frontend").is_none());
        let fp_t2 = ev_t2
            .get("frontend_plugin")
            .expect("frontend_plugin metadata on tier2 evidence");
        assert_eq!(
            fp_t2.get("protocol").and_then(Json::as_str),
            Some(FRONTEND_PLUGIN_PROTOCOL)
        );
        assert_eq!(fp_t2.get("mode").and_then(Json::as_str), Some("tier2"));
        assert_eq!(fp_t2.get("domain").and_then(Json::as_str), Some("dom_a"));
        assert_eq!(fp_t2.get("sandboxed").and_then(Json::as_bool), Some(false));
        assert_eq!(
            fp_t2.get("distinct_commands").and_then(Json::as_bool),
            Some(true)
        );
        assert!(
            fp_t2.get("separate_executables").is_none(),
            "must not emit overclaiming separate_executables field"
        );
        let t2_assumptions = ev_t2
            .get("assumptions")
            .and_then(Json::as_array)
            .expect("assumptions array");
        assert!(t2_assumptions
            .iter()
            .any(|x| x.as_str() == Some(NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION)));
        let conflict_1 = engine
            .attach_tier1_evidence(&mut ev_t2, "gen/1")
            .expect_err("tier1 on tier2 evidence must fail closed");
        assert!(matches!(conflict_1, FrontendPluginError::TierConflict { .. }));
    }

    /// Oracle: `[Q8]` (Codex R11 P2) `attach_tier2_evidence` reports `"distinct_commands": true`
    /// (the honest observed property `translator.argv != reference.argv`) and omits
    /// `"separate_executables"`.
    pub fn contract_tier2_evidence_reports_distinct_commands_not_separate_executables<
        E: FrontendPluginEngine,
    >(
        engine: &E,
    ) {
        let mut ev = Json::Object(vec![("kernel_certified".to_string(), Json::Bool(true))]);
        engine
            .attach_tier2_evidence(&mut ev, "plugin_dom", Tier2Assurance::NativeDomainTv, 2)
            .expect("attach tier2 evidence");
        assert_eq!(
            ev.get("kernel_certified").and_then(Json::as_bool),
            Some(true)
        );
        let fp = ev
            .get("frontend_plugin")
            .expect("frontend_plugin metadata");
        assert_eq!(
            fp.get("protocol").and_then(Json::as_str),
            Some(FRONTEND_PLUGIN_PROTOCOL)
        );
        assert_eq!(fp.get("mode").and_then(Json::as_str), Some("tier2"));
        assert_eq!(fp.get("domain").and_then(Json::as_str), Some("plugin_dom"));
        assert_eq!(fp.get("sandboxed").and_then(Json::as_bool), Some(false));
        assert_eq!(
            fp.get("distinct_commands").and_then(Json::as_bool),
            Some(true)
        );
        assert!(
            fp.get("separate_executables").is_none(),
            "frontend_plugin must report distinct_commands rather than separate_executables"
        );
    }

    /// Oracle: `[Q8]` (Codex R4 #3) `attach_tier1_evidence` merges the plugin `origin` with any
    /// distinct valid origins already present in `external_frontend.origins` and/or top-level
    /// `frontend_origins`, keeping both arrays sorted, deduplicated, and consistent without
    /// replacing existing origins.
    pub fn contract_attach_tier1_evidence_merges_existing_origins<E: FrontendPluginEngine>(
        engine: &E,
    ) {
        let mut ev_both = Json::Object(vec![
            ("kernel_certified".to_string(), Json::Bool(true)),
            (
                "frontend_origins".to_string(),
                Json::Array(vec![
                    Json::Str("zeta-dsl/1.0".to_string()),
                    Json::Str("alpha-dsl/0.9".to_string()),
                    Json::Str("zeta-dsl/1.0".to_string()),
                ]),
            ),
            (
                "external_frontend".to_string(),
                Json::Object(vec![
                    ("present".to_string(), Json::Bool(true)),
                    (
                        "origins".to_string(),
                        Json::Array(vec![Json::Str("zeta-dsl/1.0".to_string())]),
                    ),
                    ("translation_validated".to_string(), Json::Bool(false)),
                    (
                        "assumption".to_string(),
                        Json::Str(EXTERNAL_FRONTEND_ASSUMPTION.to_string()),
                    ),
                ]),
            ),
            (
                "assumptions".to_string(),
                Json::Array(vec![
                    Json::Str("xiryu_kernel_tcb".to_string()),
                    Json::Str(EXTERNAL_FRONTEND_ASSUMPTION.to_string()),
                ]),
            ),
        ]);
        engine
            .attach_tier1_evidence(&mut ev_both, "middle-plugin/2.0")
            .expect("attach_tier1_evidence must merge distinct origins");
        let once = ev_both.clone();

        let expected_three = Json::Array(vec![
            Json::Str("alpha-dsl/0.9".to_string()),
            Json::Str("middle-plugin/2.0".to_string()),
            Json::Str("zeta-dsl/1.0".to_string()),
        ]);
        assert_eq!(ev_both.get("frontend_origins"), Some(&expected_three));
        assert_eq!(
            ev_both
                .get("external_frontend")
                .and_then(|v| v.get("origins")),
            Some(&expected_three)
        );
        assert_eq!(
            ev_both
                .get("external_frontend")
                .and_then(|v| v.get("present")),
            Some(&Json::Bool(true))
        );
        assert_eq!(
            ev_both
                .get("external_frontend")
                .and_then(|v| v.get("translation_validated")),
            Some(&Json::Bool(false))
        );
        assert_eq!(
            ev_both
                .get("external_frontend")
                .and_then(|v| v.get("assumption")),
            Some(&Json::Str(EXTERNAL_FRONTEND_ASSUMPTION.to_string()))
        );
        assert_eq!(
            ev_both.get("kernel_certified").and_then(Json::as_bool),
            Some(true)
        );
        let assumptions = ev_both
            .get("assumptions")
            .and_then(Json::as_array)
            .expect("assumptions array");
        assert_eq!(
            assumptions
                .iter()
                .filter(|x| x.as_str() == Some("xiryu_kernel_tcb"))
                .count(),
            1
        );
        assert_eq!(
            assumptions
                .iter()
                .filter(|x| x.as_str() == Some(EXTERNAL_FRONTEND_ASSUMPTION))
                .count(),
            1
        );
        let fp = ev_both
            .get("frontend_plugin")
            .expect("frontend_plugin metadata");
        assert_eq!(
            fp.get("protocol").and_then(Json::as_str),
            Some(FRONTEND_PLUGIN_PROTOCOL)
        );
        assert_eq!(fp.get("mode").and_then(Json::as_str), Some("tier1"));
        assert_eq!(
            fp.get("origin").and_then(Json::as_str),
            Some("middle-plugin/2.0")
        );
        assert_eq!(fp.get("sandboxed").and_then(Json::as_bool), Some(false));

        engine
            .attach_tier1_evidence(&mut ev_both, "middle-plugin/2.0")
            .expect("repeated attach_tier1_evidence must be idempotent");
        assert_eq!(ev_both, once);

        let expected_two = Json::Array(vec![
            Json::Str("alpha-plugin/1.0".to_string()),
            Json::Str("zeta-dsl/1.0".to_string()),
        ]);

        // Only external_frontend.origins was present before attach_tier1_evidence.
        let mut ev_ext_only = Json::Object(vec![
            ("kernel_certified".to_string(), Json::Bool(false)),
            (
                "external_frontend".to_string(),
                Json::Object(vec![
                    ("present".to_string(), Json::Bool(true)),
                    (
                        "origins".to_string(),
                        Json::Array(vec![Json::Str("zeta-dsl/1.0".to_string())]),
                    ),
                    ("translation_validated".to_string(), Json::Bool(false)),
                    (
                        "assumption".to_string(),
                        Json::Str(EXTERNAL_FRONTEND_ASSUMPTION.to_string()),
                    ),
                ]),
            ),
        ]);
        engine
            .attach_tier1_evidence(&mut ev_ext_only, "alpha-plugin/1.0")
            .expect("merge external_frontend.origins with plugin origin");
        assert_eq!(ev_ext_only.get("frontend_origins"), Some(&expected_two));
        assert_eq!(
            ev_ext_only
                .get("external_frontend")
                .and_then(|v| v.get("origins")),
            Some(&expected_two)
        );

        // Only top-level frontend_origins was present before attach_tier1_evidence.
        let mut ev_top_only = Json::Object(vec![
            ("kernel_certified".to_string(), Json::Bool(false)),
            (
                "frontend_origins".to_string(),
                Json::Array(vec![Json::Str("zeta-dsl/1.0".to_string())]),
            ),
        ]);
        engine
            .attach_tier1_evidence(&mut ev_top_only, "alpha-plugin/1.0")
            .expect("merge frontend_origins with plugin origin");
        assert_eq!(ev_top_only.get("frontend_origins"), Some(&expected_two));
        assert_eq!(
            ev_top_only
                .get("external_frontend")
                .and_then(|v| v.get("origins")),
            Some(&expected_two)
        );
    }

    /// Oracle: `[Q8]` (Codex R5 #1) when neither `frontend_origins` nor
    /// `external_frontend.origins` exists initially, the first `attach_tier1_evidence` call
    /// MUST populate both fields identically, and a repeated call with the same `origin` MUST
    /// produce byte/JSON-identical output.
    pub fn contract_attach_tier1_evidence_idempotent_from_empty<E: FrontendPluginEngine>(
        engine: &E,
    ) {
        let mut ev = Json::Object(vec![("kernel_certified".to_string(), Json::Bool(true))]);
        assert!(ev.get("frontend_origins").is_none());
        assert!(ev.get("external_frontend").is_none());

        engine
            .attach_tier1_evidence(&mut ev, "solo-plugin/1.0")
            .expect("first attach_tier1_evidence from empty origins");
        let after_first = ev.clone();
        let after_first_json = after_first.to_json_string();

        let expected = Json::Array(vec![Json::Str("solo-plugin/1.0".to_string())]);
        assert_eq!(
            after_first.get("frontend_origins"),
            Some(&expected),
            "first call must populate top-level frontend_origins"
        );
        assert_eq!(
            after_first
                .get("external_frontend")
                .and_then(|v| v.get("origins")),
            Some(&expected),
            "first call must populate external_frontend.origins identically"
        );
        assert_eq!(
            after_first.get("frontend_origins"),
            after_first
                .get("external_frontend")
                .and_then(|v| v.get("origins")),
            "both origins fields must match on call 1"
        );
        assert_eq!(
            after_first.get("kernel_certified").and_then(Json::as_bool),
            Some(true)
        );

        engine
            .attach_tier1_evidence(&mut ev, "solo-plugin/1.0")
            .expect("second attach_tier1_evidence must be idempotent");
        assert_eq!(
            ev, after_first,
            "full JSON must be equal after 1 vs 2 calls"
        );
        assert_eq!(
            ev.to_json_string(),
            after_first_json,
            "serialized JSON must be byte-identical after 1 vs 2 calls"
        );
    }

    /// Oracle: `[Q2]`/`[Q9]` zero limits fail closed with `InvalidConfig` (exit 2), and
    /// `KernelRejected` is the sole error variant returning exit code `4`.
    pub fn contract_zero_limits_and_exit_codes<E: FrontendPluginEngine>(engine: &E) {
        let mut cfg = tier1_cfg();
        cfg.limits.timeout_ms = 0;
        let mut runner = FakePluginRunner::with_outputs(vec![]);
        let err = engine
            .compile_tier1(&mut runner, &cfg, "s", "n")
            .expect_err("zero timeout_ms must fail closed");
        assert!(matches!(err, FrontendPluginError::InvalidConfig { .. }));
        assert_eq!(err.exit_code(), 2);
        assert!(runner.calls.is_empty());

        assert_eq!(
            FrontendPluginError::KernelRejected {
                domain: "d".to_string(),
                source_name: "s".to_string(),
                detail: "bad proof".to_string(),
            }
            .exit_code(),
            4
        );
    }

    /// Oracle: `[Q9]` (Codex R40 P2) `DeclErrorKind::Limit` and `DeclErrorKind::Schema`
    /// MUST be preserved as `FrontendPluginError::Limit` and `FrontendPluginError::Schema`
    /// (exit code `2`), never flattened into `FrontendPluginError::Spec`.
    /// Syntax errors in `dsl_text` continue to return `FrontendPluginError::Spec`.
    pub fn contract_decl_error_kind_limit_and_schema_preserved<E: FrontendPluginEngine>(
        engine: &E,
        solver_cfg: &SolverConfig,
    ) {
        let limit_err = FrontendPluginError::Limit {
            detail: "steps 17 exceeds max_steps 16".to_string(),
        };
        assert_eq!(limit_err.exit_code(), 2);
        assert!(
            limit_err.to_string().contains("LIMIT ERROR (plugin):"),
            "unexpected Display for Limit: {limit_err}"
        );

        let dsl_over_limit = FIXTURE_DSL_GOOD.replace("steps 1", "steps 17");
        assert_ne!(dsl_over_limit, FIXTURE_DSL_GOOD);

        // 1. Tier 1 compile with steps 17 (> max_steps = 16) returns Limit, not Spec.
        let tier1_over_limit_json = Json::Object(vec![
            (
                "protocol".to_string(),
                Json::Str(FRONTEND_PLUGIN_PROTOCOL.to_string()),
            ),
            ("ok".to_string(), Json::Bool(true)),
            (
                "schema_toml".to_string(),
                Json::Str(FIXTURE_SCHEMA_TOML.to_string()),
            ),
            ("dsl_text".to_string(), Json::Str(dsl_over_limit.clone())),
            ("origin".to_string(), Json::Str("limit-test/1.0".to_string())),
        ])
        .to_json_string();
        let mut t1_runner = FakePluginRunner::with_outputs(vec![ok_output(&tier1_over_limit_json)]);
        let err_t1 = engine
            .compile_tier1(&mut t1_runner, &tier1_cfg(), "raw src", "over_limit.custom")
            .expect_err("steps 17 exceeding max_steps = 16 must fail closed");
        assert!(
            matches!(err_t1, FrontendPluginError::Limit { .. }),
            "expected FrontendPluginError::Limit for Tier 1 steps 17, got {err_t1:?}"
        );
        assert_eq!(err_t1.exit_code(), 2);
        if let FrontendPluginError::Limit { detail } = &err_t1 {
            assert!(
                detail.contains("max_steps") || detail.contains("16"),
                "expected Limit detail to mention max_steps or 16, got {detail:?}"
            );
        }

        // 2. Tier 2 Path A lowering with steps 17 returns Limit without invoking Path B.
        let mut t2_runner = FakePluginRunner::with_outputs(vec![ok_output(&tier2_lower_ok_json(
            &dsl_over_limit,
            None,
        ))]);
        let err_t2 = engine
            .compile_and_validate_tier2(
                &mut t2_runner,
                &tier2_cfg(),
                "fixture source",
                "over_limit.fxp",
                TvScope::DeclaredHorizon,
                solver_cfg,
            )
            .expect_err("Tier 2 Path A steps 17 exceeding max_steps = 16 must fail closed");
        assert!(
            matches!(err_t2, FrontendPluginError::Limit { .. }),
            "expected FrontendPluginError::Limit for Tier 2 Path A steps 17, got {err_t2:?}"
        );
        assert_eq!(err_t2.exit_code(), 2);
        assert_eq!(
            t2_runner.calls.len(),
            1,
            "Path B must not be invoked when Path A fails with Limit"
        );

        // 3. Malformed [steps.bad] macro schema template (undeclared placeholder) returns Schema,
        //    not Spec.
        let bad_macro_schema = r#"[domain]
name = "badph"
[features]
state_machine = false
sequences = true
[steps.bad]
params = [{ name = "x", type = "flag" }]
steps = [{ suffix = "go", clauses = "when {missing} set {x}" }]
"#;
        let tier1_bad_schema_json = Json::Object(vec![
            (
                "protocol".to_string(),
                Json::Str(FRONTEND_PLUGIN_PROTOCOL.to_string()),
            ),
            ("ok".to_string(), Json::Bool(true)),
            (
                "schema_toml".to_string(),
                Json::Str(bad_macro_schema.to_string()),
            ),
            ("dsl_text".to_string(), Json::Str(FIXTURE_DSL_GOOD.to_string())),
            ("origin".to_string(), Json::Str("schema-test/1.0".to_string())),
        ])
        .to_json_string();
        let mut schema_runner =
            FakePluginRunner::with_outputs(vec![ok_output(&tier1_bad_schema_json)]);
        let err_schema = engine
            .compile_tier1(
                &mut schema_runner,
                &tier1_cfg(),
                "raw src",
                "bad_schema.custom",
            )
            .expect_err("malformed [steps.bad] placeholder must fail closed");
        assert!(
            matches!(err_schema, FrontendPluginError::Schema { .. }),
            "expected FrontendPluginError::Schema for malformed [steps.bad], got {err_schema:?}"
        );
        assert_eq!(err_schema.exit_code(), 2);

        // 4. A syntax error in dsl_text still returns Spec (not Limit or Schema).
        let tier1_bad_dsl_json = Json::Object(vec![
            (
                "protocol".to_string(),
                Json::Str(FRONTEND_PLUGIN_PROTOCOL.to_string()),
            ),
            ("ok".to_string(), Json::Bool(true)),
            (
                "schema_toml".to_string(),
                Json::Str(FIXTURE_SCHEMA_TOML.to_string()),
            ),
            (
                "dsl_text".to_string(),
                Json::Str("mode bmc\nsteps 1\nnot_a_real_keyword foo\n".to_string()),
            ),
            ("origin".to_string(), Json::Str("spec-test/1.0".to_string())),
        ])
        .to_json_string();
        let mut spec_runner = FakePluginRunner::with_outputs(vec![ok_output(&tier1_bad_dsl_json)]);
        let err_spec = engine
            .compile_tier1(&mut spec_runner, &tier1_cfg(), "raw src", "bad_dsl.custom")
            .expect_err("DSL syntax error must fail closed");
        assert!(
            matches!(err_spec, FrontendPluginError::Spec { .. }),
            "expected FrontendPluginError::Spec for DSL syntax error, got {err_spec:?}"
        );
        assert_eq!(err_spec.exit_code(), 2);
    }
}
