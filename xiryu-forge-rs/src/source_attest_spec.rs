//! Persistent BoDD Phase A boundary for Issue #457 **Step 2/3**: native Rust
//! `xiryu trace attest` (keeping `xiryu-forge/source_attest.py` untouched as the
//! `PY_REF_ONLY` parity reference).
//!
//! Zero external crate dependencies (uses only `std`, `crate::annotations`, `crate::cnf`,
//! `crate::trace_json`, and `crate::trace_refine_spec`). Zero TCB (`xiryu-kernel/`,
//! `xiryu-proof/`) edits. `xiryu-forge/source_attest.py`, `src/conformance/obs.rs`, and
//! Step 1's `trace_refine_{spec,impl}.rs` remain untouched.
//!
//! ## Resolved Phase A Decisions (`[Q1]`..`[Q9]`)
//!
//! - **`[Q1]` CLI flags & CPython 3.13 `argparse` parity**:
//!   Accepted flags (with unique prefix abbreviation, `--opt=val`, and `--` separator),
//!   matching `xiryu-forge/delegate.py:708-764`:
//!   `-h`/`--help`, `--lcov PATH` (repeatable, **required**), `--src-root DIR`,
//!   `--path-map FROM=TO` (repeatable), `--jsonl`, `--no-check-init`, `--json-out PATH`,
//!   `--json` (compact single-line stdout).
//!   Positionals: `SPEC` (1), `OBS` (1), `TRACE` (1 or more, `TRACE+`).
//!   Note: `trace attest` does **not** accept `--domain`, `--strict-obs`,
//!   `--require-action-coverage`, `--emit-certificate`, `--check-properties`, or `--concurrent`;
//!   unknown or ambiguous flags (e.g. `--j`, `--js`) exit `2`.
//!   **CPython 3.13 `TRACE+` positional termination**: once `TRACE+` has started and a
//!   subsequent option flag terminates it, further post-option positionals MUST NOT resume
//!   `TRACE+` — they fail as `DispatchDecision::Unrecognized` (exit `2`).
//!   A bare `"-"` after an option that takes a value (e.g. `--lcov -`, `--json-out -`) is
//!   accepted as that option's value (stdin/stdout marker), never rejected as an option flag.
//!   Missing required `--lcov` returns `DispatchDecision::Error` (exit `2`).
//!   **Exact `-h`/`--help` and `Unrecognized` parity (Codex #5)**:
//!   - `--help=x` returns `DispatchDecision::Error` (exit `2`, `"argument -h/--help: ignored explicit argument 'x'"`).
//!   - `-hx` returns `DispatchDecision::Help` (exit `0`; `-h` takes no argument and triggers immediately).
//!   - `DispatchDecision::Unrecognized(args)` holds only the unrecognized token(s) joined by `" "`
//!     (e.g. `"t2.json"`), NEVER a duplicated `"unrecognized arguments: "` prefix.
//!
//! - **`[Q2]` `--path-map` normalization & `--src-root` resolution**:
//!   Each `--path-map` entry is parsed on the first `'='` into non-empty `(from, to)`.
//!   Matching is first-match-wins against each LCOV `SF:` path:
//!   1. `f = from.trim_end_matches(&['/', '\\'])`.
//!   2. If `f` is empty (`from` is `/` or `///` etc.): if `sf` starts with `'/'` or `'\\'`,
//!      rewrite to `to.trim_end_matches(&['/', '\\']) + "/" + sf.trim_start_matches(&['/', '\\'])`;
//!      otherwise skip this rule.
//!   3. If `sf == f || sf == from`, rewrite to `to`.
//!   4. If `sf` starts with `f + "/"` or `f + "\\"`, rewrite to
//!      `to.trim_end_matches(&['/', '\\']) + &sf[f.len()..]`.
//!   5. Otherwise keep `sf` unchanged.
//!   Note: matching `source_attest.py:293-304`, `..` segments are not rejected syntactically in
//!   `--path-map`; after mapping, relative paths require `--src-root DIR` (else exit `2`), and
//!   all mapped paths are canonicalized via [`SourceFs::canonicalize`] (matching
//!   `os.path.normcase(os.path.realpath(p))`). Multiple `SF:` records resolving to the same
//!   canonical path are merged by summing hits.
//!
//! - **`[Q3]` LCOV parsing, merging & integer overflow safety**:
//!   Matches `source_attest.py:85-282`:
//!   - Strips optional leading UTF-8 BOM (`\u{feff}`); splits on `"\n"` (1-based line numbers);
//!     trims each line; ignores blank lines and `#comment` lines anywhere.
//!   - Recognized record keys (16): `TN`, `VER`, `SF`, `FN`, `FNDA`, `FNF`, `FNH`, `FNL`,
//!     `FNA`, `BRDA`, `BRF`, `BRH`, `DA`, `LF`, `LH`, `MCDC`.
//!   - All integer fields accept 1..=19 ASCII digits (`_UINT_RE`); line numbers must be `>= 1`.
//!     Line and function hit totals use `u128` so summing multiple 19-digit records never
//!     overflows silently.
//!   - `end_of_record` enforces `LF == lines.len()`, `LH == count(hits > 0)`,
//!     `FNF == fn_pairs.len()` and (when names are unique) `FNH == count(fnda > 0)` (when no
//!     `FNL`/`FNA` appeared), otherwise `FNH <= FNF` (when both present), and `BRH <= BRF`
//!     (when both present).
//!   - `FN:start,end,name` (when `end` is 1..=19 ASCII digits) enforces `end >= start` and
//!     adds `end` to `referenced_lines`; otherwise splits on first comma only so signatures with
//!     commas (e.g. `ns::f(int, int)`) parse intact.
//!   - `FNL` indices must be unique per record; every parsed `FNL` **start line** (as well as
//!     its optional `end` line) is added to `referenced_lines` immediately even when no `FNA`
//!     references that index (**intentional soundness correction vs `xiryu-forge/source_attest.py`**,
//!     Codex #4: Python only recorded `FNL` start lines through `FNA`, allowing stale
//!     `FNL:123,9999` without `FNA` to return false `ATTESTED` exit `0`).
//!     `FNA` requires a preceding `FNL` index; `FNDA` requires a preceding `FN` name in the same record.
//!   - `BRDA` supports 4+ comma-separated fields (lcov 2.x branch expressions with commas) and
//!     optional `'e'` prefix on block id; `BRDA` and `MCDC` lines are added to `referenced_lines`.
//!   - Truncated records (EOF inside `SF:`), stray `end_of_record`, nested `SF:`, `TN:` inside
//!     `SF:`, duplicate summary counts (`LF`/`LH`/`FNF`/`FNH`/`BRF`/`BRH`), empty/non-printable
//!     `SF:` paths, and zero-record files all fail closed with [`AttestError`] (exit `2`).
//!   - **All LCOV files are parsed and merged before refinement runs**, so a malformed LCOV
//!     always exits `2` even if the trace violates refinement or is invalid.
//!
//! - **`[Q4]` `#: src:` grammar, foreign line breaks & stale-coverage checks**:
//!   Matches `source_attest.py:322-466`:
//!   - Entries containing `"://"` are [`SrcKind::Url`] (unchecked).
//!   - Splits on first `'#'` into `(before, anchor_opt)`.
//!   - Line suffix regex `^(.*?):(\d+)(?::\d+)?$` rejects non-ASCII digits and >9-digit line
//!     numbers. After stripping a leading Windows drive `^[A-Za-z]:(?=[/\\])`, any remaining
//!     `':'` in the path is a malformed-location error (never silently treated as a bare path).
//!   - Combining `:LINE` with `#anchor` is an error. Line numbers must be `>= 1`.
//!   - `#@NAME` requires `NAME` matching `^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$`.
//!     Markers are matched with `(?<![\w-])xiryu-anchor:[ \t]*(NAME)(?![\w.-])` (exact match
//!     against Unicode word boundary semantics). Zero or >1 matches (including multiple matches
//!     on one line) fail closed (exit `2`).
//!   - `#fn:NAME` requires non-empty trimmed `NAME`. Missing function records (`FN`/`FNL`),
//!     unknown function names, or ambiguous function start lines fail closed (exit `2`).
//!   - Any other `#anchor` fails closed (exit `2`).
//!   - Relative `src:` paths resolve against `base_dir` (parent of `SPEC`; error if `None`).
//!   - Source files are decoded as strict UTF-8 with optional leading BOM stripped. Any line
//!     break other than LF/CRLF (lone `\r`, `\u{2028}`, `\u{2029}`, `\u{0085}`) fails closed
//!     (exit `2`). Trailing empty element after final `\n` is popped.
//!   - **Stale coverage check** (once per canonical file present in merged coverage): if any
//!     line in `cov.lines`, `cov.functions` start lines, or `cov.referenced_lines` (`FN`/`FNL`
//!     end lines, `BRDA`, `MCDC`) exceeds `source_lines.len()`, fail closed (exit `2`).
//!   - `#: src:` lines past EOF fail closed (exit `2`, `"line drift?"`).
//!
//! - **`[Q5]` Step 1 `TraceRefineReport` cross-check via [`TraceRefinePort`]**:
//!   Reuses Step 1's [`TraceRefineReport`], [`LoadedSpec`], [`TraceInput`], [`Outcome`],
//!   [`TraceRefineStatus`], and label constants (`STUTTER_LABEL`, `TRANS_LABEL`,
//!   `REJECTED_LABEL`) through [`TraceRefinePort`].
//!   Before reading any verdict/explanation field, the engine enforces all 4 checks from
//!   `source_attest.py:486-594`:
//!   1. **Shape & allowed status**: `report.status` MUST be one of `CONFORMS`,
//!      `INVALID_TRACE`, or `REFINEMENT_VIOLATED` (other statuses fail closed with exit `2`),
//!      `report.traces` MUST be non-empty, and every trace entry must have a valid status in
//!      that same set.
//!   2. **Binding to raw inputs** (for `CONFORMS`): re-parse and partition the engine's own
//!      immutable copy of the input traces via [`TraceRefinePort::parse_input_traces`]. Verify
//!      trace count, trace names in order, step counts, `step.index == t`,
//!      `step.outcome == input_outcome`, declared public action lookup (`spec.public_names`
//!      reverse map — undeclared or internal names written in input fail closed with exit `2`),
//!      and `step.internal.action == expected_internal_action`.
//!   3. **Recomputation equality** (for `CONFORMS`): invoke [`TraceRefinePort::refine`] a second
//!      time with the exact same inputs and `check_init`, and verify the returned
//!      [`TraceRefineReport`] equals the first report in every field (top-level metadata,
//!      `check_init`, `exit_code`, `coverage`, `hidden`, `premises`, `traces`, `steps`,
//!      `observed`, `abstract_state`, `explanations`, `certain_label`, `internal`, etc.).
//!   4. **Explanation rule** ([`SourceAttestEngine::check_explanation_rule`], catching a
//!      consistently wrong producer):
//!      - `internal.explanations` is strictly sorted and deduplicated.
//!      - `t == 0`: `action == None && outcome == Applied && explanations.is_empty() && certain_label == None`.
//!      - `outcome == Rejected`: `action in names && explanations == ["<rejected>"] && certain_label == Some("<rejected>")`.
//!      - `outcome == Applied && action.is_some()`: `action in names && explanations == [action] && certain_label == Some(action)`.
//!      - `outcome == Applied && action.is_none()`: `!explanations.is_empty() && explanations ⊆ unlabelled_ok && certain_label == (only label if len == 1 else None) && (!contains("<stutter>") || obs[t] == obs[t-1])`, where `unlabelled_ok = names ∪ {"<stutter>"} ∪ ({"<trans>"} if names.is_empty() else ∅)`.
//!      - `outcome == Error`: never conforms (exit `2`).
//!
//! - **`[Q6]` Fired-action attribution & exit-code precedence**:
//!   Reads only `steps[].internal` (never display labels). Skips `<stutter>`, `<trans>`, and
//!   `<rejected>`. Rejects any label not in `spec.actions` (exit `2`). Lists at most
//!   [`MAX_LISTED_STEPS`] (5) `{trace, step}` occurrences per action. Public names
//!   (`spec.public_names`) appear only in report fields and error messages.
//!   - If refinement status is `INVALID_TRACE` -> exit `5` (`actions`/`unattested_actions`/`unfired_actions` = `None`).
//!   - If refinement status is `REFINEMENT_VIOLATED` -> exit `1` (`actions`/`unattested_actions`/`unfired_actions` = `None`).
//!   - If refinement status is `CONFORMS`:
//!     - Per fired action (in `spec.actions` order):
//!       - no `src:` -> `UNATTESTED` (`SRC_MISSING`)
//!       - only URLs / bare paths -> `UNATTESTED` (`SRC_NOT_CHECKABLE`)
//!       - any checked location `!= HIT` -> `UNATTESTED` (`SRC_NOT_EXECUTED`)
//!       - otherwise -> `ATTESTED` (`reason_code: None`)
//!     - No fired actions -> `UNATTESTED_SOURCE_EXECUTION` (exit `4`, `NO_FIRED_ACTION`).
//!     - Any unattested action -> `UNATTESTED_SOURCE_EXECUTION` (exit `4`, `UNATTESTED_ACTION`).
//!     - All fired actions attested -> `ATTESTED` (exit `0`, `reason_code: None`).
//!   - Any input, LCOV, source, annotation, report-consistency, or I/O error -> exit `2` (no
//!     verdict, writes no `--json-out` file).
//!   - Precedence: `ERROR (2)` (for LCOV/input errors checked up front) > `INVALID_TRACE (5)` >
//!     `REFINEMENT_VIOLATED (1)` > `UNATTESTED_SOURCE_EXECUTION (4)` > `ATTESTED (0)`.
//!
//! - **`[Q7]` Exact JSON (`xiryu-trace-attest/v1`) & text report parity**:
//!   Schema string is **exact** `"xiryu-trace-attest/v1"` (`source_attest.py:42`).
//!   Top-level JSON key order MUST match `source_attest.py:766-856`:
//!   `schema`, `status`, `exit_code`, `reason_code`, `assurance`, `check_init`, `refinement`,
//!   `lcov`, `actions`, `unattested_actions`, `unfired_actions`, `scope`, `unmodeled`
//!   (`tests/test_source_attest.py:114` pins `list(rep)[-2:] == ["scope", "unmodeled"]`).
//!   - `--json`: writes indented JSON to `--json-out PATH` (when `PATH != "-"`) and prints
//!     compact single-line JSON + `"\n"` to stdout.
//!   - `--json-out -` (without `--json`): prints 2-space indented JSON + `"\n"` to stdout.
//!   - Otherwise: writes indented JSON to `--json-out PATH` (if given) and prints
//!     `format_text_report(report)` to stdout, escaping untrusted strings via
//!     `crate::meta_common::printable`.
//!   - Note: `lcov.hits` is always
//!     `"cumulative over all --lcov inputs (not per trace or per action)"`.
//!   - Displayed `lcov.src_root` (Codex #6 & Round 2 #4) normalizes redundant separators
//!     and `.` segments matching Python `str(Path(src_root))`:
//!     `"./"` / `".///"` -> `"."`, `"/a//b/./c/"` -> `"/a/b/c"`, `"a/b/"` -> `"a/b"`,
//!     leading POSIX double-slash `"//dir"` / `"//dir/"` / `"//"` preserved (`"//dir"`, `"//"`)
//!     while 3+ leading slashes `"///dir"` / `"///"` collapse to `"/dir"` / `"/"`; preserves `..`.
//!
//! - **`[Q8]` Safe output protection (`keep_inputs`) & stdin rules**:
//!   - **ONLY literal `"-"`** means stdout for `--json-out`. `./-`, `./-/`, `-/`, trailing
//!     slashes, symlinks, and hardlinks are regular filesystem paths and MUST be checked
//!     against CLI inputs (`spec`, `obs`, all `traces`, all `lcovs`, and any host-resolved
//!     `include`d files) before reading inputs, calling [`TraceRefinePort`], or writing any
//!     file. Resolved local `#: src:` source files referenced by the spec (Codex #1 & Round 2
//!     #1) are collected after attestation completes and checked before writing `--json-out`
//!     (not before reading inputs).
//!   - Specifically, `run_cli` MUST call [`AttestSink::check_output_path`] **twice** when
//!     `args.json_out` is `Some(p)` with `p != "-"`: (1) upfront with CLI inputs before any
//!     file read or `TraceRefinePort` call, and (2) again immediately before
//!     [`AttestSink::write_json_file`] with CLI inputs plus **ALL** resolved local `#: src:`
//!     file paths collected after attestation from the loaded spec's `SpecAnnotations::by_loc`
//!     (unconditionally — regardless of verdict `ATTESTED` / `UNATTESTED_SOURCE_EXECUTION` /
//!     `REFINEMENT_VIOLATED` / `INVALID_TRACE` or whether an action fired; skipping URLs,
//!     stripping `#anchor` and optional `:LINE[:COL]` suffix without erroring on non-action
//!     annotation anchors, and resolving relative paths against `base_dir`). Any collision
//!     returns `AttestError` (exit `2`) with nothing written to `--json-out` and nothing
//!     printed to stdout.
//!   - Stdin targets (`-`, plus on non-Windows `/dev/stdin`, `/dev/fd/0`, `/proc/self/fd/0`,
//!     `/proc/<digits>/fd/0`): `SPEC` and `OBS` MUST NOT be stdin targets; at most one of
//!     `SPEC`, `OBS`, `TRACE...`, `--lcov...` may be a stdin target (exit `2`).
//!     On Unix, when stdin is backed by a regular file, the host adapter adds fd 0's `(dev, ino)`
//!     identity to the protected set (and fails closed if all fd-0 metadata paths fail to stat);
//!     on Windows / non-Unix without `windows-sys`, protection uses canonical-path checks only.
//!
//! - **`[Q9]` Preservation of `xiryu-forge/source_attest.py`**:
//!   `source_attest.py` stays untouched as the `PY_REF_ONLY` parity reference. Phase C wiring
//!   updates CLI dispatch and README coverage tables separately; Phase A does not edit CLI
//!   wiring, `obs.rs`, or `trace_refine_{spec,impl}.rs`.

use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};

use crate::annotations::SpecAnnotations;
use crate::trace_json::PyVal;
use crate::trace_refine_spec::{LoadedSpec, Outcome, TraceInput, TraceRefineReport, TraceRefineStatus};

pub const SCHEMA_VERSION: &str = "xiryu-trace-attest/v1";
pub const MAX_LISTED_STEPS: usize = 5;
pub const MAX_LINE_DIGITS: usize = 9;
pub const MAX_UINT_DIGITS: usize = 19;

pub const LCOV_HITS_NOTE: &str = "cumulative over all --lcov inputs (not per trace or per action)";

/// Fail-closed attestation input, consistency, or I/O error (always exit code `2`, no verdict).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AttestError {
    pub message: String,
}

impl AttestError {
    pub fn new(message: impl Into<String>) -> Self {
        Self {
            message: message.into(),
        }
    }

    pub fn exit_code(&self) -> u8 {
        2
    }
}

impl std::fmt::Display for AttestError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for AttestError {}

/// Top-level attestation verdict.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AttestStatus {
    Attested,
    UnattestedSourceExecution,
    RefinementViolated,
    InvalidTrace,
}

impl AttestStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Attested => "ATTESTED",
            Self::UnattestedSourceExecution => "UNATTESTED_SOURCE_EXECUTION",
            Self::RefinementViolated => "REFINEMENT_VIOLATED",
            Self::InvalidTrace => "INVALID_TRACE",
        }
    }

    pub fn exit_code(self) -> u8 {
        match self {
            Self::Attested => 0,
            Self::RefinementViolated => 1,
            Self::UnattestedSourceExecution => 4,
            Self::InvalidTrace => 5,
        }
    }
}

/// Top-level reason code when status is [`AttestStatus::UnattestedSourceExecution`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AttestReason {
    NoFiredAction,
    UnattestedAction,
}

impl AttestReason {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::NoFiredAction => "NO_FIRED_ACTION",
            Self::UnattestedAction => "UNATTESTED_ACTION",
        }
    }
}

/// Per-action attestation status.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ActionAttestStatus {
    Attested,
    Unattested,
}

impl ActionAttestStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Attested => "ATTESTED",
            Self::Unattested => "UNATTESTED",
        }
    }
}

/// Per-action failure reason code.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ActionReason {
    SrcMissing,
    SrcNotCheckable,
    SrcNotExecuted,
}

impl ActionReason {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::SrcMissing => "SRC_MISSING",
            Self::SrcNotCheckable => "SRC_NOT_CHECKABLE",
            Self::SrcNotExecuted => "SRC_NOT_EXECUTED",
        }
    }
}

/// Certainty of action firing across surviving trace explanations.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FiredKind {
    Certain,
    Possible,
}

impl FiredKind {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Certain => "certain",
            Self::Possible => "possible",
        }
    }
}

/// Parsed kind of a `#: src:` annotation entry.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SrcKind {
    Line,
    Anchor,
    Function,
    Url,
    PathOnly,
}

impl SrcKind {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Line => "line",
            Self::Anchor => "anchor",
            Self::Function => "function",
            Self::Url => "url",
            Self::PathOnly => "path_only",
        }
    }

    pub fn is_checked(self) -> bool {
        matches!(self, Self::Line | Self::Anchor | Self::Function)
    }
}

/// Result of checking one `#: src:` location against merged LCOV coverage.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LocationResult {
    Hit,
    NotExecuted,
    NotInstrumented,
    FileNotInLcov,
    Unchecked,
}

impl LocationResult {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Hit => "HIT",
            Self::NotExecuted => "NOT_EXECUTED",
            Self::NotInstrumented => "NOT_INSTRUMENTED",
            Self::FileNotInLcov => "FILE_NOT_IN_LCOV",
            Self::Unchecked => "UNCHECKED",
        }
    }
}

/// Parsed CLI arguments for `xiryu trace attest`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CliArgs {
    pub spec: String,
    pub obs: String,
    pub traces: Vec<String>,
    pub lcovs: Vec<String>,
    pub src_root: Option<String>,
    pub path_maps: Vec<String>,
    pub jsonl: bool,
    pub check_init: bool,
    pub json_out: Option<String>,
    pub json_compact: bool,
}

/// Result of classifying raw `argv` (words after `trace attest`) with CPython 3.13 argparse rules.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DispatchDecision {
    Run(CliArgs),
    Help,
    Error(String),
    Unrecognized(String),
}

/// One raw LCOV input `(display_name, text)`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LcovInput {
    pub name: String,
    pub text: String,
}

/// Parsed coverage summary for one LCOV source file (`SF:`).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct FileCoverage {
    /// Line number (1-based) -> summed `DA` hit count.
    pub lines: BTreeMap<u64, u128>,
    /// Function name -> set of declared start lines (`FN` / `FNL`).
    pub functions: BTreeMap<String, BTreeSet<u64>>,
    /// Function name -> summed hit count (`FNDA` / `FNA`).
    pub function_hits: BTreeMap<String, u128>,
    /// True if any `FN` or `FNL` record appeared for this file.
    pub has_function_records: bool,
    /// Additional line numbers referenced by `FN`/`FNL` end lines, `BRDA`, and `MCDC` (stale check).
    pub referenced_lines: BTreeSet<u64>,
}

/// One `--path-map FROM=TO` prefix rewrite rule.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PathMap {
    pub from: String,
    pub to: String,
}

/// Parsed `#: src:` entry.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SrcLocation {
    pub raw: String,
    pub kind: SrcKind,
    pub path: Option<String>,
    pub line: Option<u64>,
    pub name: Option<String>,
}

impl SrcLocation {
    pub fn is_checked(&self) -> bool {
        self.kind.is_checked()
    }
}

/// In-memory request for [`SourceAttestEngine::attest`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AttestRequest {
    pub spec_text: String,
    pub obs_text: String,
    pub traces: Vec<TraceInput>,
    pub lcovs: Vec<LcovInput>,
    pub base_dir: Option<PathBuf>,
    pub source_name: Option<String>,
    pub obs_name: String,
    pub jsonl: bool,
    pub check_init: bool,
    pub src_root: Option<PathBuf>,
    pub path_maps: Vec<PathMap>,
}

/// Arguments passed to [`TraceRefinePort::refine`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TraceRefineCall {
    pub spec_text: String,
    pub obs_text: String,
    pub traces: Vec<TraceInput>,
    pub base_dir: Option<PathBuf>,
    pub source_name: Option<String>,
    pub obs_name: String,
    pub jsonl: bool,
    pub check_init: bool,
}

/// Minimal step tuple returned when re-parsing raw input traces for report binding.
#[derive(Debug, Clone, PartialEq)]
pub struct RawStepSummary {
    pub action: Option<String>,
    pub outcome: Outcome,
}

/// Minimal trace summary (post-`partition_by` splitting) for binding checks against `TraceRefineReport`.
#[derive(Debug, Clone, PartialEq)]
pub struct ParsedTraceSummary {
    pub name: String,
    pub steps: Vec<RawStepSummary>,
}

/// One trace entry inside `report.refinement.traces`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RefinementTraceSummary {
    pub trace: String,
    pub status: TraceRefineStatus,
    pub reason_code: Option<String>,
    pub failed_step: Option<usize>,
}

/// `report.refinement` section.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RefinementSummary {
    pub status: TraceRefineStatus,
    pub traces: Vec<RefinementTraceSummary>,
}

/// `report.lcov` section.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LcovSummary {
    pub inputs: Vec<String>,
    pub source_files: usize,
    pub src_root: Option<String>,
    pub path_map: Vec<(String, String)>,
    pub hits: String,
}

/// One `{trace, step}` occurrence inside `ActionReport::at`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StepOccurrence {
    pub trace: String,
    pub step: usize,
}

/// One checked/unchecked `#: src:` location entry inside `ActionReport::locations`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LocationReport {
    pub src: String,
    pub kind: SrcKind,
    pub checked: bool,
    pub file: Option<String>,
    pub line: Option<u64>,
    pub function: Option<String>,
    pub anchor: Option<String>,
    pub hits: Option<u128>,
    pub result: LocationResult,
}

/// One fired action entry inside `TraceAttestReport::actions`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActionReport {
    pub action: String,
    pub fired: FiredKind,
    pub steps: usize,
    pub at: Vec<StepOccurrence>,
    pub status: ActionAttestStatus,
    pub reason_code: Option<ActionReason>,
    pub locations: Vec<LocationReport>,
}

/// Top-level `xiryu-trace-attest/v1` report.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TraceAttestReport {
    pub schema: String,
    pub status: AttestStatus,
    pub exit_code: u8,
    pub reason_code: Option<AttestReason>,
    pub assurance: String,
    pub check_init: bool,
    pub refinement: RefinementSummary,
    pub lcov: LcovSummary,
    pub actions: Option<Vec<ActionReport>>,
    pub unattested_actions: Option<Vec<String>>,
    pub unfired_actions: Option<Vec<String>>,
    pub scope: String,
    pub unmodeled: String,
}

/// Minimal representation of an observed step state map used in explanation-rule checks.
#[derive(Debug, Clone, PartialEq)]
pub struct StepObsCheck {
    pub index: usize,
    pub outcome: Outcome,
    pub internal_action: Option<String>,
    pub internal_explanations: Vec<String>,
    pub internal_certain_label: Option<String>,
    pub observed: BTreeMap<String, PyVal>,
}

/// Minimal trace representation for [`SourceAttestEngine::check_explanation_rule`].
#[derive(Debug, Clone, PartialEq)]
pub struct TraceObsCheck {
    pub trace: String,
    pub steps: Vec<StepObsCheck>,
}

// ------------------------------------------------------------------ Ports

/// Side-effect boundary for reading LCOV coverage inputs (files or stdin `"-"`).
pub trait CoverageReader {
    /// Read one `--lcov` argument (`"-"` reads stdin UTF-8 with display name `"<stdin>"`).
    fn read_lcov(&self, arg: &str) -> Result<LcovInput, AttestError>;
}

/// Side-effect boundary for source file loading, directory checks, and path canonicalization.
pub trait SourceFs {
    /// True if `path` exists and is a directory (used to validate `--src-root`).
    fn is_dir(&self, path: &Path) -> bool;

    /// Canonical absolute path matching `os.path.normcase(os.path.realpath(p))`.
    fn canonicalize(&self, path: &Path) -> Result<PathBuf, AttestError>;

    /// Read raw bytes of a source, spec, obs, or trace file.
    fn read_bytes(&self, path: &Path) -> Result<Vec<u8>, AttestError>;

    /// Read stdin as UTF-8 for a `TRACE` argument equal to literal `"-"`.
    fn read_stdin_utf8(&self, what: &str) -> Result<String, AttestError>;

    /// Resolve `(base_dir, source_name)` for `spec_path` (`include` base directory).
    fn include_base(&self, spec_path: &Path) -> (Option<PathBuf>, Option<String>);
}

/// Side-effect boundary wrapping Step 1's native `trace refine` engine and annotation reader.
pub trait TraceRefinePort {
    /// Parse and validate the abstract `.xry` spec (including `include`s).
    fn load_spec(
        &self,
        spec_text: &str,
        base_dir: Option<&Path>,
        source_name: Option<&str>,
    ) -> Result<LoadedSpec, AttestError>;

    /// Read and validate `#:` annotations attached to `spec`.
    fn read_annotations(
        &self,
        spec: &LoadedSpec,
        spec_text: &str,
        base_dir: Option<&Path>,
        source_name: Option<&str>,
    ) -> Result<SpecAnnotations, AttestError>;

    /// Re-parse and partition raw input traces independently of belief tracking (report-binding check).
    fn parse_input_traces(
        &self,
        spec: &LoadedSpec,
        obs_text: &str,
        obs_name: &str,
        traces: &[TraceInput],
        jsonl: bool,
    ) -> Result<Vec<ParsedTraceSummary>, AttestError>;

    /// Run Step 1 serial `trace refine`. Called twice for `CONFORMS` reports to verify recomputation equality.
    fn refine(&self, call: &TraceRefineCall) -> Result<TraceRefineReport, AttestError>;
}

/// Side-effect boundary for safe output protection (`keep_inputs`) and writing reports.
pub trait AttestSink {
    /// Refuse (exit `2`) if `json_out` would overwrite any input file (`spec`, `obs`, `traces`,
    /// `lcovs`, any host-resolved `include`d file, or any resolved `#: src:` source file).
    ///
    /// Contract:
    /// - ONLY literal `"-"` means stdout and is exempt.
    /// - `./-`, `./-/`, `-/`, trailing slashes, symlinks, and hardlinks are treated as regular
    ///   filesystem paths and MUST be normalized / identity-checked against all inputs.
    /// - MUST be called before reading inputs, invoking [`TraceRefinePort`], or writing any file,
    ///   and called again before [`Self::write_json_file`] with resolved local `#: src:` paths.
    fn check_output_path(
        &self,
        json_out: Option<&str>,
        inputs: &[&str],
    ) -> Result<(), AttestError>;

    /// Write the formatted JSON payload to `path` (creating parent directories as needed).
    fn write_json_file(&self, path: &str, payload: &str) -> Result<(), AttestError>;

    /// Write output text to stdout.
    fn write_stdout(&self, text: &str) -> Result<(), AttestError>;
}

// ------------------------------------------------------------------ Engine Contract

/// Persistent contract for Step 2 native `xiryu trace attest`.
pub trait SourceAttestEngine {
    /// Parse `argv` (words after `trace attest`) with CPython 3.13 `argparse` semantics.
    fn classify_dispatch(&self, argv: &[String]) -> DispatchDecision;

    /// Parse one LCOV tracefile text into `{SF path as written: FileCoverage}`.
    /// Fail-closed (`AttestError`, exit `2`) on anything malformed, truncated, or empty.
    fn parse_lcov(&self, text: &str, name: &str) -> Result<BTreeMap<String, FileCoverage>, AttestError>;

    /// Parse one `--path-map FROM=TO` flag value.
    fn parse_path_map(&self, spec: &str) -> Result<PathMap, AttestError>;

    /// Apply `path_maps` (first match wins) to an LCOV `SF:` path.
    fn apply_path_map(&self, sf: &str, path_maps: &[PathMap]) -> String;

    /// Parse one `#: src:` entry for `action` (public name used in error messages).
    fn parse_src_entry(&self, entry: &str, action: &str) -> Result<SrcLocation, AttestError>;

    /// Merge parsed LCOV inputs into canonical-path coverage using `src_root`, `path_maps`, and `fs`.
    fn merge_coverage(
        &self,
        parsed: &[(String, BTreeMap<String, FileCoverage>)],
        src_root: Option<&Path>,
        path_maps: &[PathMap],
        fs: &dyn SourceFs,
    ) -> Result<BTreeMap<PathBuf, FileCoverage>, AttestError>;

    /// Verify Part 4 (the explanation rule) on `CONFORMS` traces (internal action names).
    fn check_explanation_rule(
        &self,
        traces: &[TraceObsCheck],
        action_names: &[String],
    ) -> Result<(), AttestError>;

    /// Compute `(scope, unmodeled)` contract strings for `report`.
    fn scope_contract(&self, report: &TraceAttestReport) -> (String, String);

    /// Refine traces via `refine_port`, validate the returned `TraceRefineReport`, and attest
    /// every fired action's `#: src:` locations against `req.lcovs`.
    ///
    /// Postconditions:
    /// - Parses and merges ALL LCOV inputs before invoking `refine_port.refine`.
    /// - Runs all 4 report-consistency checks before trusting any field of `TraceRefineReport`.
    /// - Calls `refine_port.refine` twice on `CONFORMS` to confirm recomputation equality.
    /// - Sets `report.exit_code == report.status.exit_code()`.
    /// - Populates `report.scope` and `report.unmodeled` using [`Self::scope_contract`].
    fn attest(
        &self,
        req: &AttestRequest,
        fs: &dyn SourceFs,
        refine_port: &dyn TraceRefinePort,
    ) -> Result<TraceAttestReport, AttestError>;

    /// Full CLI orchestration: stdin validation, `keep_inputs` check, `--src-root` validation,
    /// reading inputs through Ports, attestation, JSON/text emission, and exit code return.
    ///
    /// Postconditions:
    /// - Calls `sink.check_output_path` BEFORE reading files or invoking `refine_port`.
    /// - When `args.json_out` is `Some(p)` with `p != "-"`, calls `sink.check_output_path` again
    ///   immediately before `sink.write_json_file` with CLI inputs plus **ALL** resolved local
    ///   `#: src:` file paths from the spec's `SpecAnnotations::by_loc` regardless of verdict
    ///   (`ATTESTED`, `UNATTESTED_SOURCE_EXECUTION`, `REFINEMENT_VIOLATED`, `INVALID_TRACE`) or
    ///   whether actions fired.
    /// - Only literal `"-"` for `args.json_out` routes JSON to stdout.
    /// - Never writes `--json-out` or prints stdout on any `AttestError` (exit `2`).
    fn run_cli(
        &self,
        args: &CliArgs,
        coverage: &dyn CoverageReader,
        fs: &dyn SourceFs,
        refine_port: &dyn TraceRefinePort,
        sink: &dyn AttestSink,
    ) -> Result<u8, AttestError>;

    /// Render the human-readable `[trace] ...` report matching `source_attest.py::format_text_report`.
    fn format_text_report(&self, report: &TraceAttestReport) -> String;

    /// Render `xiryu-trace-attest/v1` JSON with exact key order (`compact`: single-line for `--json`;
    /// otherwise 2-space indented for `--json-out`).
    fn render_json(&self, report: &TraceAttestReport, compact: bool) -> String;
}
