//! Persistent BoDD Phase A boundary for Issue #457 **Step 3/3**: native Rust
//! `xiryu trace refine --concurrent` (linearizability checker + `history_cnf` DRAT certification).
//!
//! Zero external crate dependencies (uses only `std`, `crate::cnf`, `crate::conformance`, and
//! `crate::trace_json`). Zero TCB (`xiryu-kernel/`, `xiryu-proof/`) edits.
//! `xiryu-forge/trace_concurrent.py` remains untouched as the `PY_REF_ONLY` parity reference.
//! `src/conformance/obs.rs`, `src/trace_refine_spec.rs`, and `src/trace_refine_impl.rs` remain
//! untouched.
//!
//! ## Resolved Phase A Decisions (`[Q1]`..`[Q9]`)
//!
//! - **`[Q1]` Isolation & reuse of existing boundary types**:
//!   Reuses [`CompiledCnf`], [`Spec`], [`Names`], and [`PyVal`] directly without editing
//!   `src/conformance/obs.rs`, `src/trace_refine_spec.rs`, `src/trace_refine_impl.rs`, or
//!   `xiryu-forge/trace_concurrent.py`.
//!
//! - **`[Q2]` Exact CLI flags & CPython 3.13 `argparse` parity**:
//!   [`ConcurrentTraceEngine::classify_dispatch`] parses `argv` (words after `trace refine`) with
//!   CPython 3.13 `argparse` semantics:
//!   - Accepted flags (unique prefix abbreviation, `--opt=val`, and `--` separator):
//!     `-h`/`--help`, `--jsonl`, `--json-out PATH`, `--no-check-init`, `--require-action-coverage`,
//!     `--domain DOMAIN`, `--emit-certificate DIR`, `--strict-obs`, `--check-properties`,
//!     `--concurrent`, `--json`.
//!   - Positionals: `SPEC` (1), `OBS` (1), `TRACE` (1 or more).
//!   - CPython 3.13 `TRACE+` positional termination: once `TRACE+` begins and an option flag ends
//!     it, subsequent positionals MUST be rejected as unrecognized arguments (exit 2).
//!   - `--concurrent` combined with `--domain` or `--check-properties` returns
//!     [`ConcurrentDispatch::Error`] (exit 2) with exact messages:
//!     `"trace refine --concurrent does not support --domain"` /
//!     `"trace refine --concurrent does not support --check-properties"`.
//!   - After `--`, tokens are strictly positional (`trace refine -- --concurrent obs.toml h.json`
//!     does NOT set `concurrent = true`).
//!   - `SPEC` and `OBS` MUST NOT be stdin targets (`-`, `/dev/stdin`, `/dev/fd/0`,
//!     `/proc/<pid>/fd/0`); at most one `TRACE` may read stdin (exit 2).
//!   - Before invoking [`ConcurrentSpecLoader::load_spec`] or [`ConcurrentKernelCertifier`],
//!     [`ConcurrentReportSink::check_output_path`] MUST be called to refuse (exit 2) any
//!     `--json-out` path that aliases an input file (`spec`, `obs`, `traces`) or collides with
//!     `trace[0-9]+\.(cnf|drat)` inside `--emit-certificate DIR`.
//!
//! - **`[Q3]` Exit codes & multi-history precedence**:
//!   - `0` [`ConcurrentStatus::Conforms`] (`"CONFORMS"`)
//!   - `1` [`ConcurrentStatus::NonLinearizable`] (`"NON_LINEARIZABLE"`) or
//!     [`ConcurrentStatus::RefinementViolated`] (`"REFINEMENT_VIOLATED"`)
//!   - `2` `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` (usage, flag conflicts, malformed JSON/JSONL
//!     or history structure, duplicate seq/id, undeclared action, missing/non-initial/non-quiescent
//!     snapshot, `MAX_CONCURRENCY` exceeded, `work_budget` exceeded, `MAX_SUCCESSOR_ENUM` exceeded,
//!     `MAX_CERT_CLAUSES` exceeded, invalid `obs.toml` or `[op.ACTION]` table, unsupported
//!     `partition_by`/`ghost`/`rank`, `--strict-obs` warning, missing JSON path in op projection,
//!     `keep_inputs`/cert-collision refusal, stdin violation, `taken(...)` action reference in step
//!     formula, spec with zero actions, replay disagreement, encoder/checker disagreement,
//!     CaDiCaL/IO/internal error)
//!   - `3` [`ConcurrentStatus::CoverageInsufficient`] (`"COVERAGE_INSUFFICIENT"`) when
//!     `--require-action-coverage` is set and `actions_uncovered` is non-empty
//!   - `4` [`ConcurrentStatus::Rejected`] (`"REJECTED"`) when `xiryu-kernel` rejects a DRAT proof
//!     for any certifiable failure obligation (native promotion from Python `trace_concurrent.py`'s
//!     inherited exit `2`, mirroring Step 1; writes **zero** certificate files)
//!   - `5` [`ConcurrentStatus::InvalidTrace`] (`"INVALID_TRACE"`) for projection failures
//!     (`MAP_NOT_TOTAL` or `UNMAPPED_FIELD`) on snapshots or operations
//!
//!   Precedence across all histories in one invocation:
//!   `INVALID_TRACE (5) > REJECTED (4) > REFINEMENT_VIOLATED (1) > NON_LINEARIZABLE (1) > COVERAGE_INSUFFICIENT (3) > CONFORMS (0)`.
//!   `report.linearizability` is `Some("linearized")` iff `report.status` is `CONFORMS` or
//!   `COVERAGE_INSUFFICIENT`, else `None`.
//!
//! - **`[Q4]` History parsing, strict JSON & structural validation (`trace_concurrent.py:92-215`)**:
//!   - JSON mode (`jsonl == false`): top-level value must be an object with sole key `"history"`
//!     holding a list of records. Unknown top-level keys -> exit 2.
//!   - JSONL mode (`jsonl == true`): split on `\n`, strip trailing `\r`, skip whitespace-only
//!     lines; each non-empty line parsed independently.
//!   - Strict JSON rules (via `conformance::strict_json`): reject duplicate keys, `NaN`/`Infinity`,
//!     lone surrogates, and excessive decimal exponents.
//!   - Empty history (0 records) -> exit 2.
//!   - Snapshot record (`"state"` key present): allowed keys `{"seq", "state"}`. `"seq"` required,
//!     non-negative integer (bool and float rejected with exit 2). Arbitrary JSON value allowed in
//!     `"state"`.
//!   - Operation record (`"action"` key present): allowed keys
//!     `{"id", "action", "outcome", "start_seq", "end_seq", "args", "response"}`. `"action"` must
//!     be a string; `"start_seq"` and `"end_seq"` required non-negative integers with
//!     `end_seq > start_seq`; `"outcome"` defaults to `"applied"` only when the key is **absent**
//!     (explicit `null` or unknown value rejected with exit 2); `"id"` optional string defaulting
//!     to `"#{idx}"` (0-based record index).
//!   - Record with neither `"state"` nor `"action"` -> exit 2.
//!   - Sequence numbers (`seq`, `start_seq`, `end_seq`) MUST preserve arbitrary-precision
//!     non-negative integer values (e.g. `18446744073709551616` > `u64::MAX`) via [`SeqNum`].
//!   - Structural checks (all exit 2): globally unique sequence numbers across all `seq`,
//!     `start_seq`, `end_seq`; globally unique operation IDs; every operation `action` declared in
//!     `spec.actions`; at least one snapshot; operations sorted by `start_seq`, snapshots sorted by
//!     `seq`; first snapshot precedes every operation (`ops[0].start_seq >= snaps[0].seq`); every
//!     snapshot is quiescent (no op with `start_seq < snap.seq < end_seq`); peak concurrency width
//!     (max intervals containing one point) `<= MAX_CONCURRENCY` (24).
//!   - Events list in `seq` order interleaves `seg` (non-empty list of op indices between two
//!     snapshots) and `snap` (snapshot index).
//!
//! - **`[Q5]` `obs.toml` restrictions, `[op.ACTION]` tables & leaf audit (`trace_concurrent.py:218-323`)**:
//!   - `partition_by`, `ghost`, and `rank` are rejected with [`ConcurrentError::Obs`] (exit 2).
//!   - Top-level `op` (optional; defaults to empty table) must be a table of `[op.ACTION]` tables.
//!     Each `ACTION` must be declared in `spec.actions`. Allowed keys per `[op.ACTION]`:
//!     `pre`, `post`, `rejected`, `ignore`.
//!   - `pre`, `post`, `rejected`: tables `{ var = "expr", ... }` mapping declared abstract
//!     variables to projection expression strings parsed with `allow_ghost = false`,
//!     `allow_prev = false`, `allow_wild = false`. An expression reading no JSON value emits
//!     `CONSTANT_PROJECTION` (`warning`).
//!   - `ignore`: list of `$...` JSON path strings (wildcards allowed). An entry whose segments are
//!     all wildcards emits `BROAD_IGNORE` (`warning`).
//!   - Static `obs_audit.findings` combine base `obs.audit()` findings and `[op.*]` audit findings.
//!     Leaf counting MUST continue traversing inside containers matched by `ignore` so descendant
//!     read mappings take precedence (e.g. `ignore = ["$.obj"]` + `x = "$.obj.x"` on
//!     `{"obj": {"x": false, "extra": 0}}` counts `read = 1, ignored = 1, unmapped = 0`).
//!     When `leaves.ignored > leaves.read`, append dynamic finding `EXCESSIVE_IGNORE` (`warning`)
//!     with detail `"{ignored} JSON leaf values were covered only by `ignore`, more than the {read} read by a mapping"`.
//!   - `--strict-obs` rejects any `warning` finding (static or dynamic) with exit 2.
//!   - Operation projection:
//!     - `outcome == "error"`: immediate `REFINEMENT_VIOLATED` / `OUTCOME_ERROR` for the segment
//!       without projecting any operation in that segment.
//!     - `outcome == "applied"`: check unmapped fields (if `reject_unmapped && op has args/response`)
//!       against `pre + post + ignore`, then evaluate `pre` and `post`.
//!     - `outcome == "rejected"`: check unmapped fields (if `reject_unmapped && op has args/response`)
//!       against `rejected + ignore`, then evaluate `rejected`.
//!     - Unmapped field -> `INVALID_TRACE` / `UNMAPPED_FIELD` (exit 5, `item = Some(first_unmapped_path)`,
//!       obtained structurally from unmapped-path collection rather than splitting prose on `,`,
//!       e.g. `"$[\"x, y\"]"` for key `"x, y"`, `"$.extra"`, or `"$.response.extra"`).
//!     - Out-of-domain value conversion -> `INVALID_TRACE` / `MAP_NOT_TOTAL` (exit 5,
//!       matching `trace_concurrent.py:336-337, 562-563, 602-603`):
//!       - snapshot `MAP_NOT_TOTAL`: `item = Some("map <name>")` (prefix before the first `':'` in
//!         `conformance::obs::Miss::Step`, e.g. `"map ctr"`).
//!       - operation `MAP_NOT_TOTAL`: `item = Some("operation '<id>' [op.<label>] <part>.<var>")`
//!         (using Python `repr(id)` formatting, e.g. `"operation 'i1' [op.inc] post.ctr"`).
//!     - Missing JSON path (`undefined`) or expression evaluation error -> [`ConcurrentError::Error`]
//!       (exit 2, matching `test_missing_response_is_an_error`).
//!
//! - **`[Q6]` Wing-Gong search, budgets & independent replay (`trace_concurrent.py:326-505`)**:
//!   - Spec MUST declare at least one action (`!spec.actions.is_empty()`), MUST NOT declare `map`/`set`
//!     (`spec.maps.is_empty()`; matching `docs/trace-refinement.en.md:129` and `trace_refine.py:2690-2691`),
//!     and MUST NOT reference `taken(...)` inside `spec.transitions` (matching
//!     `trace_refine.py:2738-2744`; LTL fairness clauses such as `fair flip` are allowed).
//!     Violations exit `2`.
//!   - Action write sets MUST come from [`LoadedConcurrentSpec::action_frames`] (`ActionMetadata.frame`
//!     from `parse_with_metadata` / `parse_xry_spec_with_frames`), with
//!     `action_frames.len() == spec.actions.len()` (else exit `2`). Never re-infer auto-frame from
//!     effect syntax (explicit `next.x == x` stays in the action's write set and counts against
//!     [`MAX_SUCCESSOR_ENUM`]).
//!   - Work budget (`req.work_budget`, default [`MAX_LIN_WORK`] = 2,000,000) charges `total` combos
//!     on each uncached `(action, state)` successor enumeration plus 1 per `(state, candidate op)`
//!     check in BFS layer expansion. Exceeding -> [`ConcurrentError::Error`] (exit 2).
//!   - Successor enumeration cap: [`MAX_SUCCESSOR_ENUM`] (65,536) assignments per action firing.
//!     Exceeding -> [`ConcurrentError::Error`] (exit 2).
//!   - Search explores `(linearized bitmask, abstract state)` breadth-first per segment, memoized,
//!     using deterministic ordering (NO randomized `HashMap` iteration order) so multi-witness
//!     histories always return the exact same linearization across runs.
//!     Note: `bitmask` width must support up to `MAX_CONCURRENCY` (24) — or full segment length
//!     when sequential ops lie in the same segment! Phase B MUST use arbitrary-size or bitset keys
//!     (NOT a fixed `u32` mask) when a segment contains > 32 sequential operations.
//!   - On segment failure, the deepest partial linearization hint chooses the minimum mask in the
//!     deepest non-empty layer and the lexicographically smallest state key in that bucket,
//!     recording `longest_partial_linearization` (op IDs) and `not_placeable` (remaining op IDs).
//!   - On full success, backtrack backwards from the lexicographically smallest final belief key
//!     and run the independent concrete replay checker (`permutation`, `len(states) == len(order) + 1`,
//!     real-time order, `assume`/`rule`, `init` when `check_init`, snapshot split & equality,
//!     action guard/effect/`trans`/`pre`/`post`/`rejected`). Any replay mismatch is an internal
//!     disagreement -> [`ConcurrentError::Error`] (exit 2).
//!
//! - **`[Q7]` `history_cnf` encoding, DRAT certification, deferred batch publication & path honesty**:
//!   - Certifiable failures: `REFINEMENT_VIOLATED` or `NON_LINEARIZABLE` with `reason_code` in
//!     [`ConcurrentReasonCode::is_certifiable`] (`INIT_VIOLATED`, `ASSUME_VIOLATED`,
//!     `NO_LINEARIZATION`). `INVALID_TRACE` and `CONFORMS` get `certificate: None`.
//!     `OUTCOME_ERROR` gets `certificate: Some(NotApplicable { detail: "no linearizability certificate for OUTCOME_ERROR" })`
//!     when `certificate_dir` is set.
//!   - `history_cnf(prefix_events)`:
//!     - State variables `s_0..s_N` (`N` = operations in prefix) using `spec.atoms` layout.
//!     - Exactly-one encoding for every enum/int decl at every `t in 0..=N`, plus `spec.rules` at
//!       every `t`, plus `spec.inits` at `t == 0` when `check_init`.
//!     - Snapshot events fix their mapped variables with unit clauses at the current `offset`.
//!     - Segment events create placement vars `x[i][p]` for `p in [offset + 1 + npred, offset + k - nsucc]`,
//!       exactly-one per op and per position, pairwise real-time clauses `-x[a][p] v -x[b][q]`
//!       whenever `ops[b].end < ops[a].start && q >= p`, and guarded step implications:
//!       - `rejected`: `-x => (not act.guard and same)` plus `-x v value_lit(p - 1, var, val)` for `rej`.
//!       - `applied`: `-x => (act.guard and act.effect and *spec.transitions)` plus `pre` at `p - 1`
//!         and `post` at `p`.
//!     - Clause cap: `req.cert_clause_limit` (default [`MAX_CERT_CLAUSES`] = 5,000,000), enforced
//!       during initial state/rule/init emission, during segment and trailing snapshot emission
//!       (including snapshot-only histories), and immediately before returning `CompiledCnf`;
//!       exceeding -> exit 2 (0 certificate files written).
//!   - SAT cross-check when `failing_prefix_events >= 2`:
//!     - Encode `failing_prefix_events - 1` and call [`ConcurrentKernelCertifier::check_sat`].
//!     - `Unsat`, malformed assignment (duplicate/empty position), or failed concrete replay ->
//!       [`ConcurrentError::Error`] (exit 2), writing **zero** certificate files.
//!     - `cross_check` text:
//!       - `n_events < 2`: `"none (the failing event is the first snapshot)"`
//!       - `n_events >= 2`: `"the prefix of {n_events - 1} event(s) is satisfiable and its model replays as a linearization"`
//!   - UNSAT proof certification on `failing_prefix_events`:
//!     - Call [`ConcurrentKernelCertifier::certify_unsat`].
//!     - On [`ConcurrentCertResult::Accepted`], stage [`PendingCertificate`] with stem
//!       `trace{i}` (0-based input history index) and initialize `cnf: None, drat: None` on the
//!       [`ConcurrentCertInfo`] record.
//!     - On [`ConcurrentCertResult::Rejected`], record [`CertificateStatus::KernelRejected`],
//!       suppress batch publication across ALL histories (0 files written), leave any already
//!       accepted records with `status: KernelAccepted, cnf: None, drat: None` and a `detail`
//!       stating publication was withheld, and finish with [`ConcurrentStatus::Rejected`] (exit 4)
//!       unless superseded by `INVALID_TRACE` (5).
//!   - Only AFTER all histories finish certification and dynamic `--strict-obs` passes with zero
//!     kernel rejections, call [`ConcurrentReportSink::write_certificates`] once for the entire
//!     batch and populate `cnf`/`drat` paths from the returned `Vec<(PathBuf, PathBuf)>`.
//!   - Production [`ConcurrentReportSink`] implementations MUST perform batch preflight against
//!     protected paths and duplicates, symlink/alias/hardlink checks, exclusive staging
//!     (`create_new(true)`), backup/publish, and rollback on failure (mirroring Step 1).
//!   - `trusted`: `"xiryu-kernel (DRAT check); the CNF encoding and projection are untrusted Rust"`.
//!
//! - **`[Q8]` Report schema (`xiryu-trace-refine/v1`, `mode: "concurrent"`) & JSON parity**:
//!   - Exact top-level keys (`trace_concurrent.py:982-1002`):
//!     `schema`, `mode` (`"concurrent"`), `status`, `exit_code`, `linearizability`, `assurance`,
//!     `check_init`, `hidden`, `require_action_coverage`, `limits`, `assurance_warnings`,
//!     `premises`, `obs_audit`, `coverage`, `traces`, `scope`, `unmodeled`.
//!   - `assurance`: `"dynamic linearizability of the observed concurrent histories only; not a proof"`.
//!   - `limits`: `{"max_concurrency": 24, "work_budget": <req.work_budget>, "max_successor_assignments": 65536}`.
//!   - `coverage.counted_over`: `"histories that are linearizable (CONFORMS); an action counts as covered when one of its operations was applied; overlapping pairs are operations whose intervals overlap"`.
//!   - `coverage` counts ONLY histories whose status is `CONFORMS`; overlapping action pairs are
//!     unique sorted `"{a} || {b}"` pairs where `!(a.end < b.start || b.end < a.start)`.
//!   - `premises.spec_properties`: `"not checked by trace refine: the spec's forbid/invariant carry over to the implementation only if `xiryu check` on this spec returns VERIFIED (refinement transitivity)"`.
//!   - `premises.max_abstract_depth_upper_bound`: max count of `applied` ops in any `CONFORMS` history.
//!   - Warnings order: `obs_audit` warnings (`"{code}: {detail}"`), then `UNCHECKED_START:` (when
//!     `!check_init`) or `BMC_BOUND_EXCEEDED:` (when `check_init && mode == "bmc" && max_depth > steps`).
//!   - `scope`: `"{n} observed concurrent histor{y|ies} ({n_ops} operations) through the obs.toml projection, not a proof about other runs or interleavings"`.
//!   - `unmodeled`: `"interleavings not observed in these histories, implementation steps not recorded as operations, state not read by obs.toml, the spec's own properties (see premises)"`.
//!   - Per-trace keys:
//!     - Omit `certificate` when `None`.
//!     - On `CONFORMS`: include `linearization_states` and `replay`; `linearized: true`,
//!       `linearization: [...]`, `failed_event: null`, `failing_prefix_events: null`, `diagnostic: null`.
//!     - On failures: omit `linearization_states` and `replay`; `linearized: false`,
//!       `linearization: null`, `failed_event: {...}`, `failing_prefix_events: <1-based>`, `diagnostic: {...}`.
//!     - State dicts (`observed`, `linearization_states[]`, `reachable_sample[]`,
//!       `start_belief_sample[]`) serialized in `report.var_order` (`obs.order()`); `var_order`
//!       itself is internal and MUST NOT be emitted in JSON.
//!
//! - **`[Q9]` Exact text report parity (`tests/golden/spec_ir.golden.json`)**:
//!   - `[trace] Result: {status}` + `" (linearized)"` iff `status == CONFORMS`.
//!   - `[trace] Detail: concurrent trace refinement (linearizability; {n} histor{y|ies}; dynamic conformance, not a proof), check_init={true|false}, hidden={comma|-}`.
//!   - `[trace] Action coverage: {cov}/{tot}[ (uncovered: {comma})], applied={a}, rejected={r}`.
//!   - `[trace] Overlapping action pairs: {comma|none}`.
//!   - `[trace] Premise: {spec_properties} (mode {spec_mode}, steps {spec_steps}; linearizable histories apply <= {max_depth} operations)`.
//!   - `[trace] Assurance warning: {w}` for each warning.
//!   - `[trace] {trace}: CONFORMS (linearized; {ops} operations, {snaps} snapshots, max concurrency {width}): {id1 < id2 | -}`.
//!   - `[trace] {trace}: {status} ({reason_code}) at {snapshot seq S | segment seq A..B}: {detail}`.
//!   - Optional `[trace]   longest admissible prefix: {p1 < p2 | -}; not placeable after it: {stuck}`.
//!   - Optional `[trace]   observed abstract: {compact_sorted_json}`.
//!   - Optional certificate line:
//!     - `KERNEL_ACCEPTED` with `Some(cnf), Some(drat)`:
//!       `[trace]   certificate: KERNEL_ACCEPTED {cnf} {drat} (prefix of {n} events)`
//!     - `KERNEL_ACCEPTED` with withheld paths (`None`):
//!       `[trace]   certificate: KERNEL_ACCEPTED ({detail})`
//!     - Any other status (`NOT_APPLICABLE`, `KERNEL_REJECTED`):
//!       `[trace]   certificate: {status} ({detail})`.
//!   - Unlike serial mode, concurrent mode does NOT emit `Transition coverage:` or `Negative coverage:`.

use std::cmp::Ordering;
use std::collections::BTreeMap;
use std::fmt;
use std::path::{Path, PathBuf};

use crate::cnf::{CompiledCnf, Spec};
use crate::conformance::Names;
use crate::trace_json::PyVal;

pub const SCHEMA_VERSION: &str = "xiryu-trace-refine/v1";
pub const OBS_SCHEMA: &str = "xiryu-obs/v1";

pub const MAX_CONCURRENCY: usize = 24;
pub const MAX_LIN_WORK: usize = 2_000_000;
pub const MAX_SUCCESSOR_ENUM: usize = 65_536;
pub const MAX_CERT_CLAUSES: usize = 5_000_000;
pub const MAX_AGGREGATE_STEPS: i64 = 1_000_000;
pub const MAX_REPORTED_UNMAPPED: usize = 10;
pub const MAX_REPORTED_BELIEF: usize = 8;

/// Canonical arbitrary-precision non-negative logical sequence number (decimal ASCII digits,
/// no leading zeros except `"0"`).
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct SeqNum(pub String);

impl SeqNum {
    pub fn from_u64(v: u64) -> Self {
        Self(v.to_string())
    }

    pub fn parse_decimal(raw: &str) -> Result<Self, String> {
        if raw.is_empty() || !raw.bytes().all(|b| b.is_ascii_digit()) {
            return Err(format!("invalid non-negative integer sequence number: {raw:?}"));
        }
        let trimmed = raw.trim_start_matches('0');
        Ok(Self(if trimmed.is_empty() {
            "0".to_owned()
        } else {
            trimmed.to_owned()
        }))
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl Ord for SeqNum {
    fn cmp(&self, other: &Self) -> Ordering {
        self.0
            .len()
            .cmp(&other.0.len())
            .then_with(|| self.0.as_bytes().cmp(other.0.as_bytes()))
    }
}

impl PartialOrd for SeqNum {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl fmt::Display for SeqNum {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

/// Top-level or per-history concurrent refinement verdict.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ConcurrentStatus {
    Conforms,
    NonLinearizable,
    RefinementViolated,
    CoverageInsufficient,
    Rejected,
    InvalidTrace,
}

impl ConcurrentStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Conforms => "CONFORMS",
            Self::NonLinearizable => "NON_LINEARIZABLE",
            Self::RefinementViolated => "REFINEMENT_VIOLATED",
            Self::CoverageInsufficient => "COVERAGE_INSUFFICIENT",
            Self::Rejected => "REJECTED",
            Self::InvalidTrace => "INVALID_TRACE",
        }
    }

    pub fn exit_code(self) -> u8 {
        match self {
            Self::Conforms => 0,
            Self::NonLinearizable | Self::RefinementViolated => 1,
            Self::CoverageInsufficient => 3,
            Self::Rejected => 4,
            Self::InvalidTrace => 5,
        }
    }
}

/// Machine-readable failure reason codes matching `trace_concurrent.py`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ConcurrentReasonCode {
    NoLinearization,
    InitViolated,
    AssumeViolated,
    OutcomeError,
    MapNotTotal,
    UnmappedField,
}

impl ConcurrentReasonCode {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::NoLinearization => "NO_LINEARIZATION",
            Self::InitViolated => "INIT_VIOLATED",
            Self::AssumeViolated => "ASSUME_VIOLATED",
            Self::OutcomeError => "OUTCOME_ERROR",
            Self::MapNotTotal => "MAP_NOT_TOTAL",
            Self::UnmappedField => "UNMAPPED_FIELD",
        }
    }

    /// `CERT_REASONS` in `trace_concurrent.py`: `{INIT_VIOLATED, ASSUME_VIOLATED, NO_LINEARIZATION}`.
    pub fn is_certifiable(self) -> bool {
        matches!(
            self,
            Self::InitViolated | Self::AssumeViolated | Self::NoLinearization
        )
    }
}

/// Outcome recorded for an operation in a concurrent history.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OpOutcome {
    Applied,
    Rejected,
    Error,
}

impl OpOutcome {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Applied => "applied",
            Self::Rejected => "rejected",
            Self::Error => "error",
        }
    }
}

/// Severity of an `obs.toml` or `[op.ACTION]` soundness audit finding.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AuditSeverity {
    Info,
    Warning,
}

impl AuditSeverity {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Info => "info",
            Self::Warning => "warning",
        }
    }
}

/// Status of a non-linearizability DRAT proof certificate.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CertificateStatus {
    KernelAccepted,
    KernelRejected,
    NotApplicable,
}

impl CertificateStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::KernelAccepted => "KERNEL_ACCEPTED",
            Self::KernelRejected => "KERNEL_REJECTED",
            Self::NotApplicable => "NOT_APPLICABLE",
        }
    }
}

/// Non-verdict errors (always exit code 2).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ConcurrentError {
    /// Invalid `.xry` spec (`[trace] SPEC ERROR:` / exit 2).
    Spec(String),
    /// Invalid `#:` annotation (`[trace] ANNOTATION ERROR:` / exit 2).
    Annotation(String),
    /// Static `obs.toml` / `[op.ACTION]` error, unsupported obs key, or `--strict-obs` rejection (exit 2).
    Obs(String),
    /// CLI usage / flag conflict error (exit 2).
    Usage(String),
    /// Malformed history, budget/width/cap overflow, missing JSON path, `keep_inputs`,
    /// replay disagreement, encoder/checker disagreement, solver/IO/internal error (exit 2).
    Error(String),
}

impl ConcurrentError {
    pub fn exit_code(&self) -> u8 {
        2
    }

    pub fn tag(&self) -> &'static str {
        match self {
            Self::Spec(_) => "SPEC ERROR",
            Self::Annotation(_) => "ANNOTATION ERROR",
            Self::Obs(_) | Self::Usage(_) | Self::Error(_) => "ERROR",
        }
    }

    pub fn message(&self) -> &str {
        match self {
            Self::Spec(m)
            | Self::Annotation(m)
            | Self::Obs(m)
            | Self::Usage(m)
            | Self::Error(m) => m,
        }
    }
}

/// Parsed CLI arguments for `xiryu trace refine` when routing `--concurrent`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConcurrentCliArgs {
    pub spec: String,
    pub obs: String,
    pub traces: Vec<String>,
    pub jsonl: bool,
    pub json_out: Option<String>,
    pub check_init: bool,
    pub require_action_coverage: bool,
    pub domain: Option<String>,
    pub certificate_dir: Option<String>,
    pub strict_obs: bool,
    pub check_properties: bool,
    pub json_compact: bool,
    pub concurrent: bool,
}

/// Result of classifying raw `argv` (words after `trace refine`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ConcurrentDispatch {
    /// Run natively with `--concurrent`.
    Concurrent(ConcurrentCliArgs),
    /// Serial `trace refine` (`--concurrent` not given).
    Serial(ConcurrentCliArgs),
    /// Print help text and exit 0.
    Help,
    /// `xiryu trace refine: error: ...` (exit 2).
    Error(String),
    /// `xiryu: error: unrecognized arguments: ...` (exit 2).
    Unrecognized(String),
}

/// One raw history input passed to the engine.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HistoryInput {
    pub name: String,
    pub text: String,
}

/// Full engine request (I/O-free inputs ready for [`ConcurrentTraceEngine::run`]).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConcurrentRequest {
    pub spec_arg: String,
    pub spec_text: String,
    pub base_dir: Option<PathBuf>,
    pub source_name: Option<String>,
    pub obs_arg: String,
    pub obs_text: String,
    pub histories: Vec<HistoryInput>,
    pub jsonl: bool,
    pub json_out: Option<String>,
    pub check_init: bool,
    pub require_action_coverage: bool,
    pub certificate_dir: Option<PathBuf>,
    pub strict_obs: bool,
    pub json_compact: bool,
    pub work_budget: usize,
    pub cert_clause_limit: usize,
}

/// Parsed and validated abstract spec paired with its public naming table.
pub struct LoadedConcurrentSpec {
    pub spec: Spec,
    pub names: Names,
    /// Leading `spec.rules` entries emitted by domain translation (0 for raw `.xry`).
    pub domain_expr_count: usize,
    /// Declared automatic-frame variable names per action (`ActionMetadata.frame`, aligned with
    /// `spec.actions`). Must have `action_frames.len() == spec.actions.len()`.
    pub action_frames: Vec<Vec<String>>,
}

/// Outcome of a SAT cross-check on the `(failing_prefix_events - 1)` prefix.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ConcurrentSatResult {
    /// Satisfiable; `assignment[v - 1]` is the truth value of 1-indexed DIMACS variable `v`.
    Sat(Vec<bool>),
    Unsat,
}

/// Outcome of certifying an UNSAT `history_cnf` obligation via CaDiCaL + `xiryu-kernel`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ConcurrentCertResult {
    /// `xiryu-kernel` accepted the DRAT proof for `cnf_bytes`.
    Accepted {
        cnf_bytes: Vec<u8>,
        drat_bytes: Vec<u8>,
    },
    /// `xiryu-kernel` rejected the DRAT proof (exit 4 `REJECTED`, zero files written).
    Rejected { detail: String },
}

/// One staged certificate pair ready for all-or-nothing batch publication.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PendingCertificate {
    pub out_dir: PathBuf,
    pub stem: String,
    pub cnf_bytes: Vec<u8>,
    pub drat_bytes: Vec<u8>,
}

/// Brief summary of an operation in `linearization` or `failed_event.operations`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OpBrief {
    pub id: String,
    pub action: String,
    pub outcome: OpOutcome,
    pub start_seq: SeqNum,
    pub end_seq: SeqNum,
}

/// Location of the first event where linearizability or validation failed.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FailedEvent {
    Snapshot {
        seq: SeqNum,
        record: usize,
    },
    Segment {
        first_seq: SeqNum,
        last_seq: SeqNum,
        operations: Vec<OpBrief>,
    },
}

/// Structured failure diagnostic for one history result.
#[derive(Debug, Clone, PartialEq)]
pub struct ConcurrentDiagnostic {
    pub detail: String,
    pub item: Option<String>,
    pub observed: Option<BTreeMap<String, PyVal>>,
    pub reachable_size: Option<usize>,
    pub reachable_sample: Option<Vec<BTreeMap<String, PyVal>>>,
    pub start_belief_size: Option<usize>,
    pub start_belief_sample: Option<Vec<BTreeMap<String, PyVal>>>,
    pub longest_partial_linearization: Option<Vec<String>>,
    pub not_placeable: Option<Vec<String>>,
}

/// DRAT certificate metadata attached to a failing history when `--emit-certificate` is set.
///
/// Path honesty: `cnf` and `drat` MUST be initialized to `None` on acceptance and populated
/// **only** after [`ConcurrentReportSink::write_certificates`] returns `Ok(paths)`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConcurrentCertInfo {
    pub status: CertificateStatus,
    pub detail: Option<String>,
    pub claim: Option<String>,
    pub cnf: Option<String>,
    pub drat: Option<String>,
    pub prefix_events: Option<usize>,
    pub num_vars: Option<usize>,
    pub num_clauses: Option<usize>,
    pub cross_check: Option<String>,
    pub trusted: Option<String>,
}

/// Per-history result entry in `traces[]`.
#[derive(Debug, Clone, PartialEq)]
pub struct HistoryResult {
    pub trace: String,
    pub operations: usize,
    pub snapshots: usize,
    pub segments: usize,
    pub max_concurrency: usize,
    pub status: ConcurrentStatus,
    pub reason_code: Option<ConcurrentReasonCode>,
    pub linearized: bool,
    pub linearization: Option<Vec<OpBrief>>,
    /// Present (`Some`) on `CONFORMS`; omitted (`None`) on failures.
    pub linearization_states: Option<Vec<BTreeMap<String, PyVal>>>,
    /// Present (`Some`) on `CONFORMS`; omitted (`None`) on failures.
    pub replay: Option<String>,
    pub failed_event: Option<FailedEvent>,
    pub failing_prefix_events: Option<usize>,
    pub diagnostic: Option<ConcurrentDiagnostic>,
    pub search_steps: usize,
    pub certificate: Option<ConcurrentCertInfo>,
}

/// Single finding in `obs_audit.findings`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ObsAuditFinding {
    pub code: String,
    pub severity: AuditSeverity,
    pub detail: String,
}

/// Leaf-value coverage counts across projected snapshots and operations.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct LeafCounts {
    pub read: usize,
    pub ignored: usize,
    pub unmapped: usize,
}

/// `obs_audit` section of the concurrent report.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ObsAudit {
    pub findings: Vec<ObsAuditFinding>,
    pub leaf_values: LeafCounts,
    pub strict: bool,
}

/// `limits` section of the concurrent report.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ConcurrentLimits {
    pub max_concurrency: usize,
    pub work_budget: usize,
    pub max_successor_assignments: usize,
}

/// `coverage` section of the concurrent report (counted over `CONFORMS` histories only).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConcurrentCoverage {
    pub actions_total: usize,
    pub actions_covered: Vec<String>,
    pub actions_uncovered: Vec<String>,
    pub applied_operations: usize,
    pub rejected_operations: usize,
    pub actions_rejected: Vec<String>,
    pub overlapping_action_pairs: Vec<String>,
    pub counted_over: String,
}

/// `premises` section of the concurrent report.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConcurrentPremises {
    pub spec_mode: String,
    pub spec_steps: usize,
    pub spec_properties: String,
    pub max_abstract_depth_upper_bound: usize,
    pub properties_checked_on_traces: bool,
    pub depth_note: Option<String>,
}

/// Top-level `xiryu-trace-refine/v1` report with `mode == "concurrent"`.
#[derive(Debug, Clone, PartialEq)]
pub struct ConcurrentReport {
    pub schema: String,
    pub mode: String,
    pub status: ConcurrentStatus,
    pub exit_code: u8,
    pub linearizability: Option<String>,
    pub assurance: String,
    pub check_init: bool,
    pub hidden: Vec<String>,
    pub require_action_coverage: bool,
    pub limits: ConcurrentLimits,
    pub assurance_warnings: Vec<String>,
    pub premises: ConcurrentPremises,
    pub obs_audit: ObsAudit,
    pub coverage: ConcurrentCoverage,
    pub traces: Vec<HistoryResult>,
    pub scope: String,
    pub unmodeled: String,
    /// Internal display order (`obs.order()`) used by `render_json` to preserve insertion order
    /// for state dicts without emitting `"var_order"` as a JSON key.
    pub var_order: Vec<String>,
}

// ------------------------------------------------------------------ Ports

/// Side-effect boundary for parsing `.xry` specs and validating `#:` annotations.
pub trait ConcurrentSpecLoader {
    fn load_spec(
        &self,
        spec_text: &str,
        base_dir: Option<&Path>,
        source_name: Option<&str>,
    ) -> Result<LoadedConcurrentSpec, ConcurrentError>;
}

/// Side-effect boundary for SAT cross-checking and `xiryu-kernel` DRAT proof certification.
pub trait ConcurrentKernelCertifier {
    /// Solve `cnf` to confirm that the `(failing_prefix_events - 1)` prefix is satisfiable.
    fn check_sat(&self, cnf: &CompiledCnf) -> Result<ConcurrentSatResult, ConcurrentError>;

    /// Run CaDiCaL + `xiryu-kernel` on `cnf`. Returns [`ConcurrentCertResult::Rejected`]
    /// (promoted to exit 4 `REJECTED`, 0 files written) when `xiryu-kernel` rejects the proof,
    /// or [`ConcurrentError::Error`] (exit 2) on solver/tool/encoder-disagreement failures.
    fn certify_unsat(&self, cnf: &CompiledCnf) -> Result<ConcurrentCertResult, ConcurrentError>;
}

/// Side-effect boundary for path guards (`keep_inputs`, alias/hardlink/collision) and atomic writes.
pub trait ConcurrentReportSink {
    /// Validate that `json_out` does not overwrite any input path or any `trace[0-9]+.(cnf|drat)`
    /// inside `certificate_dir`. MUST be called before [`ConcurrentSpecLoader::load_spec`] or
    /// any certificate/report write.
    fn check_output_path(
        &self,
        json_out: Option<&str>,
        certificate_dir: Option<&Path>,
        inputs: &[&str],
    ) -> Result<(), ConcurrentError>;

    /// Persist `stem.cnf` and `stem.drat` inside `out_dir`. MUST only be called after
    /// [`ConcurrentCertResult::Accepted`].
    fn write_certificate(
        &self,
        out_dir: &Path,
        stem: &str,
        cnf_bytes: &[u8],
        drat_bytes: &[u8],
    ) -> Result<(PathBuf, PathBuf), ConcurrentError>;

    /// Persist an all-or-nothing batch of accepted certificates.
    ///
    /// Production host sinks MUST preflight all destinations against protected paths and
    /// duplicates (path + file-id/hardlink identity), stage exclusively (`create_new(true)`),
    /// back up existing targets, publish, and roll back on failure (mirroring Step 1).
    ///
    /// The default sequential fallback is intended only for simple in-memory test doubles.
    fn write_certificates(
        &self,
        certs: &[PendingCertificate],
    ) -> Result<Vec<(PathBuf, PathBuf)>, ConcurrentError> {
        let mut out = Vec::with_capacity(certs.len());
        for cert in certs {
            out.push(self.write_certificate(
                &cert.out_dir,
                &cert.stem,
                &cert.cnf_bytes,
                &cert.drat_bytes,
            )?);
        }
        Ok(out)
    }

    fn write_json_file(&self, path: &str, payload: &str) -> Result<(), ConcurrentError>;
    fn write_stdout(&self, text: &str) -> Result<(), ConcurrentError>;
}

// ------------------------------------------------------------------ Engine Contract

/// Persistent contract for Step 3 native `xiryu trace refine --concurrent`.
pub trait ConcurrentTraceEngine {
    /// Parse `argv` (words after `trace refine`) using CPython 3.13 argparse semantics.
    fn classify_dispatch(&self, argv: &[String]) -> ConcurrentDispatch;

    /// Execute concurrent trace refinement (linearizability checking) against `req` using Ports.
    ///
    /// Postconditions:
    /// - Calls `sink.check_output_path` BEFORE calling `loader.load_spec` or `certifier`.
    /// - Rejects empty `req.histories`, stdin `spec_arg`/`obs_arg`, or multiple stdin histories (exit 2).
    /// - Never calls `sink.write_certificate(s)` unless every certifiable obligation returned
    ///   [`ConcurrentCertResult::Accepted`] and all dynamic checks succeeded (0 files written on
    ///   any `Rejected` or error).
    /// - Initializes `cnf`/`drat` to `None` until `sink.write_certificates` succeeds; keeps them
    ///   `None` when publication is withheld.
    /// - Sets `report.exit_code == report.status.exit_code()`.
    /// - Applies precedence `INVALID_TRACE (5) > REJECTED (4) > REFINEMENT_VIOLATED (1)
    ///   > NON_LINEARIZABLE (1) > COVERAGE_INSUFFICIENT (3) > CONFORMS (0)`.
    fn run(
        &self,
        req: &ConcurrentRequest,
        loader: &dyn ConcurrentSpecLoader,
        certifier: &dyn ConcurrentKernelCertifier,
        sink: &dyn ConcurrentReportSink,
    ) -> Result<ConcurrentReport, ConcurrentError>;

    /// Render the human-readable `[trace] ...` summary report matching `trace_concurrent.py`.
    fn format_text_report(&self, report: &ConcurrentReport) -> String;

    /// Render the `xiryu-trace-refine/v1` (`mode: "concurrent"`) JSON report
    /// (`compact == true`: single-line for `--json`; `false`: 2-space indented for `--json-out`).
    fn render_json(&self, report: &ConcurrentReport, compact: bool) -> String;
}
