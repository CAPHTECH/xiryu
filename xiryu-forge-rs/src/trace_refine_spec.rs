//! Persistent BoDD Phase A boundary for Issue #457 **Step 1**: native Rust serial
//! `xiryu trace refine` (keeping `--concurrent` and `trace attest` delegated until Steps 3 and 2).
//!
//! Zero external crate dependencies (uses only `std`, `crate::cnf`, `crate::conformance`, and
//! `crate::trace_json`). Zero TCB (`xiryu-kernel/`, `xiryu-proof/`) edits.
//! `xiryu-forge/trace_refine.py` remains untouched as the `PY_REF_ONLY` parity reference and
//! `--concurrent` fallback until Step 3 lands.
//! `src/conformance/obs.rs` and `tests/golden/obs_projection.golden.json` remain untouched.
//!
//! ## Resolved Phase A Decisions (`[Q1]`..`[Q9]`)
//!
//! - **`[Q1]` Reuse of `src/conformance/obs.rs` without golden regression**:
//!   `crate::conformance::Obs::load` already parses and validates `xiryu-obs/v1` including
//!   `scalars`, `objects` (`object(...)` for 1-arg `map`/`set`/record fields), `hidden`, `ghost`,
//!   `rank`/`@rank`, `unmapped_fields`, `ignore`, `partition_by` syntax, and static `audit()`.
//!   Phase B MUST NOT break `src/conformance/obs.rs` or `tests/golden/obs_projection.golden.json`.
//!   The two pieces `Obs` does not yet expose publicly (`partition_by` path AST and per-snapshot
//!   leaf read/ignored/unmapped counters for `obs_audit.leaf_values` + `EXCESSIVE_IGNORE`) are
//!   handled locally in `trace_refine_impl.rs` (via `xiryu_decl_ir::toml::parse_toml` and
//!   `crate::conformance::expr`) so `obs.rs` stays untouched.
//!
//! - **`[Q2]` `--concurrent` delegation boundary (Step 1 -> Step 3)**:
//!   [`TraceRefineEngine::classify_dispatch`] parses `argv` (words after `trace refine`) using
//!   CPython 3.13 `argparse` semantics:
//!   - `--concurrent` (or any unambiguous prefix such as `--con`) before `--` returns
//!     [`DispatchDecision::DelegateConcurrent`] so Phase C routes ONLY concurrent runs to
//!     `xiryu-forge/delegate.py` until Step 3 lands natively.
//!   - `--concurrent` combined with `--domain` or `--check-properties` returns
//!     [`DispatchDecision::Error`] (exit 2), matching `trace_refine.py:_run_trace_refine_cli`.
//!   - After `--`, tokens are strictly positional; `trace refine -- --concurrent obs.toml t.json`
//!     returns [`DispatchDecision::Native`] with `spec == "--concurrent"`.
//!   - Serial `xiryu trace refine` runs natively in Step 1 (`cli-coverage` splits
//!     `` `trace refine` `` native and `` `trace refine --concurrent` `` delegated; `trace attest`
//!     remains delegated until Step 2). Kernel DRAT proof rejection returns exit code `4`
//!     (`REJECTED`).
//!
//! - **`[Q3]` Preservation of `xiryu-forge/trace_refine.py`**:
//!   `trace_refine.py` is kept untouched so `delegate.py` continues serving `--concurrent`,
//!   `tests/test_import_closure.py` stays green, and Python unit/parity tests importing internal
//!   helpers remain intact as reference tests.
//!
//! - **`[Q4]` Exact CPython 3.13 `argparse` parity & input-overwrite protection (`keep_inputs`)**:
//!   Accepted flags (with unique prefix abbreviation, `--opt=val`, and `--` separator):
//!   `-h`/`--help`, `--jsonl`, `--json-out PATH`, `--no-check-init`, `--require-action-coverage`,
//!   `--domain DOMAIN`, `--emit-certificate DIR`, `--strict-obs`, `--check-properties`,
//!   `--concurrent`, `--json`.
//!   Positionals: `SPEC` (1), `OBS` (1), `TRACE` (1 or more).
//!   Ambiguous prefixes (e.g. `--js`) return [`DispatchDecision::Error`] (exit 2).
//!   **CPython 3.13 `TRACE+` positional termination**: once `TRACE+` has started and a subsequent
//!   option flag terminates it, further post-option positionals MUST NOT resume `TRACE+` — they
//!   are rejected as unrecognized arguments (exit 2), e.g. `SPEC OBS TRACE --json TRACE` -> exit 2.
//!   `SPEC` and `OBS` MUST NOT be stdin targets (`-`, `/dev/stdin`, `/dev/fd/0`, `/proc/<pid>/fd/0`);
//!   at most one `TRACE` may be stdin (exit 2).
//!   Before invoking [`SpecLoader`] or [`KernelCertifier`], [`ReportSink::check_output_path`] MUST
//!   be called to refuse (exit 2) any `--json-out` path that aliases an input file (`spec`, `obs`,
//!   `traces`, or `--domain` `.toml` file) or matches `trace[0-9]+\.(cnf|drat)` inside
//!   `--emit-certificate DIR`.
//!
//! - **`[Q5]` Exit codes & multi-trace precedence**:
//!   - `0` [`TraceRefineStatus::Conforms`] (`"CONFORMS"`)
//!   - `1` [`TraceRefineStatus::RefinementViolated`] (`"REFINEMENT_VIOLATED"`) or
//!     [`TraceRefineStatus::PropertyViolated`] (`"PROPERTY_VIOLATED"`)
//!   - `2` `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` (usage, malformed `obs.toml`,
//!     `--strict-obs` warning, `keep_inputs` / cert-collision refusal, stdin violation,
//!     malformed JSON/JSONL, unknown top-level/record keys, missing/empty `steps`,
//!     non-`"applied"` outcome or named action at step 0 of any trace or partition,
//!     undefined/non-scalar/mixed `partition_by` keys, `action` ref in step formula,
//!     hidden/pair/work limit exceeded, encoder/checker disagreement, CaDiCaL/IO/internal error)
//!   - `3` [`TraceRefineStatus::CoverageInsufficient`] (`"COVERAGE_INSUFFICIENT"`) when
//!     `--require-action-coverage` is set and `actions_uncovered` is non-empty
//!   - `4` [`TraceRefineStatus::Rejected`] (`"REJECTED"`) when `xiryu-kernel` rejects a DRAT proof
//!     for a failing-prefix UNSAT obligation
//!   - `5` [`TraceRefineStatus::InvalidTrace`] (`"INVALID_TRACE"`) for projection failures
//!     (`MAP_NOT_TOTAL` or `UNMAPPED_FIELD`)
//!
//!   Precedence across all traces in one invocation:
//!   `INVALID_TRACE` (5) > `REJECTED` (4) > `REFINEMENT_VIOLATED` (1) > `PROPERTY_VIOLATED` (1)
//!   > `COVERAGE_INSUFFICIENT` (3) > `CONFORMS` (0).
//!
//! - **`[Q6]` `prefix_cnf` + `xiryu-kernel` DRAT certification boundary**:
//!   Only `REFINEMENT_VIOLATED` traces whose `reason_code` is in [`ReasonCode::is_certifiable`]
//!   (`INIT_VIOLATED`, `ASSUME_VIOLATED`, `GUARD_FALSE`, `EFFECT_MISMATCH`,
//!   `NO_MATCHING_TRANSITION`, `STUTTER_NOT_DECREASING`, `REJECTION_GUARD_TRUE`,
//!   `REJECTED_STATE_CHANGED`) produce prefix proof obligations when `certificate_dir` is set.
//!   - When `failing_prefix_length >= 2`, the engine MUST first encode prefix `length - 1` and call
//!     [`KernelCertifier::check_sat`]. A non-SAT outcome or failed concrete replay is an
//!     encoder/checker disagreement -> [`TraceRefineError::Error`] (exit 2), writing **no** files.
//!   - **Exact step disjunction (`trace_refine.py:2523-2532`)**:
//!     - `outcome == "rejected"` (requires `action` = `Some`): `not a.guard and same`.
//!     - `action == Some(a)`: `a.guard and a.effect and *spec.transitions`.
//!     - `action == None` with actions: `same or OR(a.guard and a.effect and *spec.transitions)`
//!       (`spec.transitions` applies ONLY to non-stutter alternatives, never to `same`).
//!     - `action == None` without actions: `same or (not same and *spec.transitions)`.
//!     - When `!stutter_ok` (rank did not strictly decrease): additionally assert `not same`.
//!   - **Certificate stem numbering, deferred batch publication & path honesty**:
//!     - Certificate stem index uses the **flattened report trace index** (`results.len()` before
//!       each partition), NOT the input-file index `ti`, so two failing partitions of one file
//!       produce `trace0.{cnf,drat}` and `trace1.{cnf,drat}`.
//!     - The engine MUST defer ALL certificate writes until every trace / partition certificate
//!       has been checked, dynamic `--strict-obs` audit (incl. `EXCESSIVE_IGNORE`) has passed, and
//!       reachability self-check has passed. When all checks pass with zero kernel rejections,
//!       publish the entire batch via [`ReportSink::write_certificates`].
//!     - If ANY trace returns [`KernelCertResult::Rejected`] (exit 4) or any error (exit 2),
//!       **zero** certificate files may be written.
//!     - **Path honesty (`CertificateInfo`)**: initialize `cnf` and `drat` to `None` on every
//!       accepted certificate record and populate them **only** after
//!       [`ReportSink::write_certificates`] returns `Ok(paths)`. When publication is suppressed
//!       (e.g. another trace returned `Rejected`), `status` remains
//!       [`CertificateStatus::KernelAccepted`], `cnf` and `drat` MUST remain `None` (never
//!       dangling paths pointing to absent/stale files), and `detail` distinguishes proof
//!       acceptance from withheld file publication.
//!   - The engine then encodes prefix `length` and calls [`KernelCertifier::certify_unsat`].
//!   - On [`KernelCertResult::Accepted`], the engine stages `(stem, cnf_bytes, drat_bytes)` and
//!     records [`CertificateStatus::KernelAccepted`] with `cnf: None, drat: None` until batch
//!     publication succeeds.
//!   - On [`KernelCertResult::Rejected`], the engine records [`CertificateStatus::KernelRejected`],
//!     suppresses batch publication across the whole run (zero files written), and finishes with
//!     [`TraceRefineStatus::Rejected`] (exit 4) unless superseded by `INVALID_TRACE` (5).
//!   - Non-certifiable violations (e.g. `OUTCOME_ERROR`, `RANK_NEGATIVE`, `REJECTED_RANK_INCREASED`)
//!     record [`CertificateStatus::NotApplicable`].
//!   - Note: Python `trace_refine.py:2619` exited `2` on kernel rejection; Step 1 native contract
//!     explicitly promotes kernel rejection to exit `4` (`REJECTED`) so a proof rejection is never
//!     masked as a generic tool error.
//!
//! - **`[Q7]` Belief-set refinement, stutter/rank/outcome, and budgets**:
//!   - Hidden variables span at most [`MAX_HIDDEN_ASSIGNMENTS`] (4,096) abstract valuations;
//!     exceeding it returns [`TraceRefineError::Obs`] (exit 2).
//!   - Per-trace belief state-pair checks are bounded by [`MAX_PAIR_CHECKS`] (500,000); exceeding
//!     it returns [`TraceRefineError::Error`] (exit 2).
//!   - Reachable-transition denominator work is bounded by [`MAX_REACH_WORK`] (300,000); exceeding
//!     it sets reachable coverage fields to `None` rather than inventing a denominator.
//!   - Specs with `taken(...)` action references in step formulas return [`TraceRefineError::Error`]
//!     (exit 2).
//!   - `outcome` values: `"applied"` (default when key is **absent**; explicit `"outcome": null`
//!     is rejected with exit 2), `"rejected"` (MUST name an `action`; missing/null `action` is
//!     rejected with exit 2; guard false, state unchanged, rank must not increase), `"error"`
//!     (immediate `REFINEMENT_VIOLATED` / `OUTCOME_ERROR` without projecting the snapshot, even
//!     when `"state": null`). Step 0 of **every trace and every partition** MUST NOT specify an
//!     `action` or an `outcome` other than `"applied"` (or absent); validate all partitions'
//!     step-0 constraints before checking traces and fail with [`TraceRefineError::Error`] (exit 2),
//!     NOT `INVALID_TRACE` (exit 5).
//!   - Raw trace JSON/JSONL parsing MUST use strict JSON rules matching `conformance::strict_json`
//!     (rejecting duplicate keys, `NaN`/`Infinity`, lone surrogates, and excessive decimal
//!     exponents), reject unknown record keys (only `state`, `action`, `outcome` allowed), and
//!     preserve arbitrary JSON values in `state` (non-object snapshots are valid input to `obs.toml`).
//!   - **Actionless `<trans>` edges (`trace_refine.py:2152-2157`)**:
//!     When a spec has no actions, an unlabelled step adds `<stutter>` if `s == c` (without checking
//!     `spec.transitions`), and adds `<trans>` ONLY if `s != c` and all `spec.transitions` hold.
//!     Reachable transitions for actionless specs likewise exclude self-loops (`c != s`).
//!     If `s == c` and rank does not strictly decrease, the edge is blocked (`STUTTER_NOT_DECREASING`).
//!   - **`partition_by` rules (`trace_refine.py:1732-1755`)**:
//!     Partition keys MUST be strings or integers (`bool` is rejected with exit 2). Key-type
//!     homogeneity (`str` vs `int`) is checked **per input TRACE file** (not across separate files),
//!     and partitions are grouped in O(n) preserving first-seen key order.
//!   - Backward pruning retains only states/edges on complete explanations. `abstract` is `Some`
//!     iff `explained_belief_size == 1`; `certain_label` is `Some` iff every surviving edge at that
//!     step has the exact same single label.
//!
//! - **`[Q8]` `--check-properties` semantics**:
//!   Evaluates the disjunction of `spec.forbids` (`forbid` / negated `invariant` lines) along
//!   surviving paths in the pruned belief graph. If every complete explanation passes through a
//!   forbidden state, the trace is [`TraceRefineStatus::PropertyViolated`] with
//!   [`ReasonCode::ForbidReached`] (exit 1) and `failed_step` = first dead step.
//!   - When `--check-properties` is enabled and every surviving explanation hits a forbid,
//!     `diagnostic.item` MUST be the lexicographically smallest (`BTreeSet`-sorted, deduplicated)
//!     rendered forbid text at `failed_step` (`trace_refine.py:2231-2238`), NOT the first declared
//!     match.
//!   - When only some explanations hit a forbid, the trace stays `CONFORMS` and records **one**
//!     `PropertyWarning` **per step** (not per forbid) with `forbid = sorted_unique_texts.join(" | ")`
//!     and `detail = "{hits} of {explained} explanations satisfy a forbid"` (`trace_refine.py:2241-2246`),
//!     plus a matching `FORBID_POSSIBLE` entry in `assurance_warnings`.
//!
//! - **`[Q9]` Report schema (`xiryu-trace-refine/v1`), coverage, premises & JSON parity**:
//!   - `schema == "xiryu-trace-refine/v1"`. `assurance` always discloses dynamic conformance of
//!     the observed traces only (not a proof). `scope` and `unmodeled` are always non-empty.
//!   - Action coverage counts only traces whose status is `CONFORMS` or `PROPERTY_VIOLATED`; an
//!     action counts as covered only where it is the unique `certain_label` of a step (rejected
//!     steps count only under `actions_rejected` / `rejected_steps`).
//!   - **Transition coverage (`trace_refine.py:2850, 2882`)**:
//!     `distinct_abstract_transitions` (and `transitions_outside_reachable`) counts `(prev_abs,
//!     cur_abs)` edges ONLY when both endpoints are uniquely determined (`Some`) AND
//!     `certain_label` is `Some(lab)` where `lab != STUTTER_LABEL && lab != REJECTED_LABEL`.
//!     `transition_coverage_ratio` is rounded to 4 decimal places (`(x * 10_000.0).round() /
//!     10_000.0`) when `reachable_transitions > 0`, and `None` otherwise. Reachability MUST be
//!     computed **independently** of `check_init` (report `transitions_outside_reachable` even
//!     under `--no-check-init`, return `None` fields on budget exhaustion, and fail closed with
//!     [`TraceRefineError::Error`] exit 2 when `check_init && transitions_outside_reachable > 0`).
//!   - **Transitivity premises & warnings (`trace_refine.py:2844-2853, 2925-2934`)**:
//!     `premises.max_abstract_depth_upper_bound` is the maximum across `CONFORMS` /
//!     `PROPERTY_VIOLATED` traces of the count of steps (`index > 0`) whose `explanations` are NOT
//!     a subset of `{STUTTER_LABEL, REJECTED_LABEL}` (0 when no trace conforms or violates a
//!     property). When `!check_init`, set `premises.depth_note = Some("--no-check-init: traces
//!     may start in a non-initial state, so the depth says nothing about the bmc bound")` and emit
//!     `"UNCHECKED_START: ..."` in `assurance_warnings`. Otherwise, when `spec.mode == "bmc"` and
//!     `max_abstract_depth_upper_bound > spec.steps`, emit `"BMC_BOUND_EXCEEDED: ..."` in
//!     `assurance_warnings`.
//!   - **Failing-trace prefix retention (`trace_refine.py:2024, 2036, 2257`)**:
//!     Both `REFINEMENT_VIOLATED` and `INVALID_TRACE` traces MUST retain all already-explained
//!     prefix `steps` (`0..failed_step`) and set `failing_prefix_length = Some(failed_step + 1)`.
//!   - **JSON key-omission & exact formatting parity (`trace_refine.py:2036, 2974`, `tests/golden/spec_ir.golden.json`)**:
//!     `render_json` MUST emit the exact `trace_refine.py` top-level/nested field order and prose
//!     strings:
//!     - `assurance`: `"dynamic conformance of the observed traces only; not a proof"`
//!     - `premises.spec_properties`:
//!       - unchecked: `"not checked by trace refine: the spec's forbid/invariant carry over to the implementation only if `xiryu check` on this spec returns VERIFIED (refinement transitivity)"`
//!       - checked (`--check-properties`): `"checked on the explained states of these traces only (--check-properties); for other runs the spec's forbid/invariant carry over to the implementation only if `xiryu check` on this spec returns VERIFIED (refinement transitivity)"`
//!     - `coverage.reachable_transitions_note` (computed): `"denominator: distinct (s, s') action/`trans` steps from abstract states reachable from `init` under `assume`/`rule` (unbounded, not limited to `steps`); numerator: those that are the certain explanation of a step between uniquely determined states"`
//!     - `coverage.counted_over`: `"traces that refine the spec (CONFORMS, or PROPERTY_VIOLATED under --check-properties); an action counts as covered only where it is the unique explanation of a step; rejected steps count only as negative coverage"`
//!     - `scope`: `"{n_traces} observed trace(s) ({n_steps} explained steps) through the obs.toml projection, not a proof about other runs"`
//!     - `unmodeled`: `"runs other than these traces, implementation state not read by obs.toml, interleavings between partitions, the spec's own properties (see premises)"`
//!     - `coverage.transition_coverage_ratio`: Python float formatting (at least one decimal place,
//!       e.g. `0.0`, `0.1714`, `0.1429`).
//!     - Omit optional keys when absent/empty:
//!       - `"spec_domain"` when `None`
//!       - `"premises.depth_note"` when `None`
//!       - `"traces[].property_warnings"` on early-fail `InvalidTrace` / `RefinementViolated`
//!       - `"traces[].certificate"` when `None`
//!       - `"traces[].diagnostic.explanation_sample"` when `None`
//!       - `"traces[].diagnostic.diff"` when `failed_step == 0` or `observed` is `None` (or empty)
//!       - `"traces[].diagnostic.near_miss"` when `None`
//!       - On early-fail `InvalidTrace` / `RefinementViolated` prefix `steps[]`, emit only
//!         `index`, `action`, `outcome`, `observed`, `ghost`, `rank`, `belief_size`, and
//!         `internal: {"action": ...}` (omit `abstract`, `explained_belief_size`, `explanations`,
//!         `certain_label`, and `internal.explanations`/`internal.certain_label`).
//!     - `diagnostic.detail` MUST match `trace_refine.py` with NO `{trace_name}` / `{trace_name} step N:` prefix (e.g. `"step 4 -> 5 does not match \`approve\` effect, auto-frame, or \`trans\`"` and `"map st: no case branch holds and there is no \`else\` branch (not exhaustive)"`).
//!     - State/belief/diff dict keys (`observed`, `abstract`, `prev_belief_sample`, `explanation_sample`, `diff`, `near_miss.from`, `near_miss.to`) MUST be serialized in `report.var_order` (`obs.order()`: `[map]` order followed by `hidden` order, display-renamed when applicable), NOT `BTreeMap` alphabetical order. `var_order` itself is internal to Rust and MUST NOT be emitted as a JSON key.
//!     - `near_miss.failing_effect` (and `failing_guard`/`failing_trans`) MUST render the failing
//!       boolean AST conjunct(s) (e.g. `"next.sod_ok"`), NOT the action name; `_effect_core` strips
//!       the automatic frame conjunct when `frame_vars` is non-empty.
//!   - `EXCESSIVE_IGNORE` warning (`trace_refine.py:2803-2805`): exact detail format
//!     `"{ignored} JSON leaf values were covered only by `ignore`, more than the {read} read by a mapping"`.
//!   - `assurance_warnings` order (`trace_refine.py:2912, 2925-2937`): `obs_audit` warnings
//!     (`"{code}: {detail}"`), then depth warnings (`UNCHECKED_START:` or `BMC_BOUND_EXCEEDED:`),
//!     then `FORBID_POSSIBLE:` warnings (always **after** depth warnings).
//!   - Suppressed/withheld `KERNEL_ACCEPTED` certificate text line (`cnf: None, drat: None`):
//!     format with `detail` (e.g. `"[trace]   certificate: KERNEL_ACCEPTED ({detail})"`), NEVER
//!     blank path placeholders like `"KERNEL_ACCEPTED   (prefix of ... steps)"`.
//!   - **Exact text report parity (`trace_refine.py:3025-3094`, `tests/golden/spec_ir.golden.json`)**:
//!     `format_text_report` MUST match `trace_refine.py::format_text_report`:
//!     - `[trace] Result: {status}`
//!     - `[trace] Detail: trace refinement ({n} trace{s}; dynamic conformance, not a proof), check_init={true|false}, hidden={comma|-}, ghosts={comma|-}, rank={true|false}`
//!     - `[trace] Action coverage: {cov}/{tot}[ (uncovered: {comma})], stutter_steps={s}, abstract_transitions={d}`
//!     - `[trace] Transition coverage: {cov}/{reach} reachable abstract transitions[ ({pct:.1f}%)][, {outside} observed outside the reachable set]`
//!       (or `[trace] Transition coverage: {d} observed; ratio unavailable ({note})` when `None`)
//!     - optional `[trace] Negative coverage: {r} rejected step(s); actions rejected: {comma}` when `rejected_steps > 0`
//!     - `[trace] Premise: {spec_properties} (mode {spec_mode}, steps {spec_steps}; refining traces take <= {max_depth} abstract steps)`
//!     - `[trace] Assurance warning: {w}` for each warning
//!     - `[trace] {trace}: CONFORMS ({n} steps)` or
//!       `[trace] {trace}: {status} ({reason_code}) at step {failed_step}: {diagnostic.detail}`
//!   - `--json` prints compact single-line JSON on stdout (and still writes indented JSON to
//!     `--json-out PATH` when `PATH != "-"`). `--json-out -` prints indented JSON on stdout only.
//!     Otherwise `--json-out PATH` writes indented JSON and stdout receives the `[trace]` text
//!     report.
//!
//! - **`[Q10]` `diagnostic.item` parity (`trace_refine.py:1829, 1844-1927`, `test_trace_refine_maps.py:818`)**:
//!   - On `UNMAPPED_FIELD`: `diagnostic.item` MUST be `Some(first_unmapped_path)` (e.g.
//!     `"$.users.alice.secret"`).
//!   - On `MAP_NOT_TOTAL`: `diagnostic.item` MUST be `Some("map <name>")` for whole-map
//!     `object(...)` failures (missing object path, non-object, unexpected key, missing key) or
//!     `Some("<item>")` (e.g. `"map st"`, `"map slot[0]"`, `"ghost.g init"`, `"rank"`) matching the
//!     prefix before the first `':'` in `conformance::obs::Miss::Step`.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use crate::cnf::{CompiledCnf, Spec};
use crate::conformance::Names;
use crate::trace_json::PyVal;

pub const SCHEMA_VERSION: &str = "xiryu-trace-refine/v1";
pub const OBS_SCHEMA: &str = "xiryu-obs/v1";

pub const MAX_HIDDEN_ASSIGNMENTS: usize = 4_096;
pub const MAX_PAIR_CHECKS: usize = 500_000;
pub const MAX_REPORTED_UNMAPPED: usize = 10;
pub const MAX_REPORTED_BELIEF: usize = 8;
pub const MAX_AGGREGATE_STEPS: i64 = 1_000_000;
pub const MAX_REACH_WORK: usize = 300_000;
pub const MAX_NEAR_MISS_PAIRS: usize = 20_000;

pub const STUTTER_LABEL: &str = "<stutter>";
pub const TRANS_LABEL: &str = "<trans>";
pub const REJECTED_LABEL: &str = "<rejected>";

/// Top-level or per-trace refinement verdict.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TraceRefineStatus {
    Conforms,
    RefinementViolated,
    PropertyViolated,
    CoverageInsufficient,
    Rejected,
    InvalidTrace,
}

impl TraceRefineStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Conforms => "CONFORMS",
            Self::RefinementViolated => "REFINEMENT_VIOLATED",
            Self::PropertyViolated => "PROPERTY_VIOLATED",
            Self::CoverageInsufficient => "COVERAGE_INSUFFICIENT",
            Self::Rejected => "REJECTED",
            Self::InvalidTrace => "INVALID_TRACE",
        }
    }

    pub fn exit_code(self) -> u8 {
        match self {
            Self::Conforms => 0,
            Self::RefinementViolated | Self::PropertyViolated => 1,
            Self::CoverageInsufficient => 3,
            Self::Rejected => 4,
            Self::InvalidTrace => 5,
        }
    }
}

/// Machine-readable failure reason codes matching `trace_refine.py`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReasonCode {
    AssumeViolated,
    InitViolated,
    GuardFalse,
    EffectMismatch,
    NoMatchingTransition,
    StutterNotDecreasing,
    RankNegative,
    MapNotTotal,
    UnmappedField,
    OutcomeError,
    RejectionGuardTrue,
    RejectedStateChanged,
    ForbidReached,
    RejectedRankIncreased,
}

impl ReasonCode {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::AssumeViolated => "ASSUME_VIOLATED",
            Self::InitViolated => "INIT_VIOLATED",
            Self::GuardFalse => "GUARD_FALSE",
            Self::EffectMismatch => "EFFECT_MISMATCH",
            Self::NoMatchingTransition => "NO_MATCHING_TRANSITION",
            Self::StutterNotDecreasing => "STUTTER_NOT_DECREASING",
            Self::RankNegative => "RANK_NEGATIVE",
            Self::MapNotTotal => "MAP_NOT_TOTAL",
            Self::UnmappedField => "UNMAPPED_FIELD",
            Self::OutcomeError => "OUTCOME_ERROR",
            Self::RejectionGuardTrue => "REJECTION_GUARD_TRUE",
            Self::RejectedStateChanged => "REJECTED_STATE_CHANGED",
            Self::ForbidReached => "FORBID_REACHED",
            Self::RejectedRankIncreased => "REJECTED_RANK_INCREASED",
        }
    }

    /// Whether a `REFINEMENT_VIOLATED` trace with this reason admits a belief-set UNSAT
    /// DRAT certificate (`CERT_REASONS` in `trace_refine.py`).
    pub fn is_certifiable(self) -> bool {
        matches!(
            self,
            Self::InitViolated
                | Self::AssumeViolated
                | Self::GuardFalse
                | Self::EffectMismatch
                | Self::NoMatchingTransition
                | Self::StutterNotDecreasing
                | Self::RejectionGuardTrue
                | Self::RejectedStateChanged
        )
    }
}

/// Step outcome declared in a trace record.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Outcome {
    Applied,
    Rejected,
    Error,
}

impl Outcome {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Applied => "applied",
            Self::Rejected => "rejected",
            Self::Error => "error",
        }
    }
}

/// Severity of an `obs.toml` soundness audit finding.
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

/// Status of a non-conformance DRAT proof certificate.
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
pub enum TraceRefineError {
    /// Invalid `.xry` or declarative spec (`[trace] SPEC ERROR:` / exit 2).
    Spec(String),
    /// Invalid `#:` annotation (`[trace] ANNOTATION ERROR:` / exit 2).
    Annotation(String),
    /// Static `obs.toml` error, including `--strict-obs` rejection or hidden-var limit (exit 2).
    Obs(String),
    /// CLI usage / flag conflict error (exit 2).
    Usage(String),
    /// Internal, I/O, solver, `keep_inputs`, stdin, or encoder/checker disagreement error (exit 2).
    Error(String),
}

impl TraceRefineError {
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

/// Parsed CLI arguments for `xiryu trace refine`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CliArgs {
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

/// Result of classifying raw `argv` (the arguments after `trace refine`) before execution.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DispatchDecision {
    /// Run natively in Step 1 (`concurrent == false`).
    Native(CliArgs),
    /// Delegate to `xiryu-forge/delegate.py` until Step 3 lands native concurrent support.
    DelegateConcurrent(CliArgs),
    /// Print help text and exit 0.
    Help,
    /// `xiryu trace refine: error: ...` (exit 2).
    Error(String),
    /// `xiryu: error: unrecognized arguments: ...` (exit 2).
    Unrecognized(String),
}

/// One raw trace input passed to the engine.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TraceInput {
    pub name: String,
    pub text: String,
}

/// Full engine request (I/O-free inputs ready for [`TraceRefineEngine::run`]).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RefineRequest {
    pub spec_arg: String,
    pub spec_text: String,
    pub base_dir: Option<PathBuf>,
    pub source_name: Option<String>,
    pub spec_path: Option<PathBuf>,
    pub obs_arg: String,
    pub obs_text: String,
    pub traces: Vec<TraceInput>,
    pub jsonl: bool,
    pub json_out: Option<String>,
    pub check_init: bool,
    pub require_action_coverage: bool,
    pub domain: Option<String>,
    pub certificate_dir: Option<PathBuf>,
    pub strict_obs: bool,
    pub check_properties: bool,
    pub json_compact: bool,
    pub reach_budget: usize,
}

/// Parsed and validated abstract spec paired with its public/domain naming table.
pub struct LoadedSpec {
    pub spec: Spec,
    pub names: Names,
    pub domain: Option<String>,
    /// Leading `spec.rules` entries emitted by the domain translation itself (not user `assume`/`rule`).
    pub domain_expr_count: usize,
}

/// Outcome of a SAT cross-check on the `(failing_prefix_length - 1)` prefix.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum KernelSatResult {
    /// Satisfiable with one assignment per 1-indexed DIMACS variable (`assignment[0]` unused or var 1 at index 0; see doc).
    ///
    /// Contract: `assignment[v - 1]` is the boolean truth value of DIMACS variable `v` (`1..=cnf.num_vars`).
    Sat(Vec<bool>),
    Unsat,
}

/// Outcome of certifying an UNSAT prefix CNF via CaDiCaL + `xiryu-kernel`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum KernelCertResult {
    /// `xiryu-kernel` accepted the DRAT proof for `cnf_bytes`.
    Accepted {
        cnf_bytes: Vec<u8>,
        drat_bytes: Vec<u8>,
    },
    /// `xiryu-kernel` rejected the DRAT proof (maps to exit 4 `REJECTED`, never writes files).
    Rejected { detail: String },
}

/// Single finding in `obs_audit.findings`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ObsAuditFinding {
    pub code: String,
    pub severity: AuditSeverity,
    pub detail: String,
}

/// Leaf-value coverage counts across all projected snapshots.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct LeafCounts {
    pub read: usize,
    pub ignored: usize,
    pub unmapped: usize,
}

/// `obs_audit` section of `xiryu-trace-refine/v1`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ObsAudit {
    pub findings: Vec<ObsAuditFinding>,
    pub leaf_values: LeafCounts,
    pub strict: bool,
}

/// Internal (emitted `.xry`) labels preserved for downstream `trace attest` (Step 2).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StepInternal {
    pub action: Option<String>,
    pub explanations: Vec<String>,
    pub certain_label: Option<String>,
}

/// Per-step entry in `TraceResult::steps`.
#[derive(Debug, Clone, PartialEq)]
pub struct StepRecord {
    pub index: usize,
    pub action: Option<String>,
    pub outcome: Outcome,
    pub observed: BTreeMap<String, PyVal>,
    pub ghost: BTreeMap<String, PyVal>,
    pub rank: Option<i128>,
    pub belief_size: usize,
    pub explained_belief_size: usize,
    pub abstract_state: Option<BTreeMap<String, PyVal>>,
    pub explanations: Vec<String>,
    pub certain_label: Option<String>,
    pub internal: StepInternal,
}

/// Closest admissible-looking step (diagnostic only; never alters a verdict).
#[derive(Debug, Clone, PartialEq)]
pub struct NearMiss {
    pub action: String,
    pub mismatches: usize,
    pub from: BTreeMap<String, PyVal>,
    pub to: BTreeMap<String, PyVal>,
    pub failing_guard: Vec<String>,
    pub failing_effect: Vec<String>,
    pub frame_violations: Vec<String>,
    pub failing_trans: Vec<String>,
    pub stutter_without_rank_decrease: bool,
    pub searched: String,
}

/// Structured failure diagnostic for a trace result.
#[derive(Debug, Clone, PartialEq)]
pub struct Diagnostic {
    pub detail: String,
    pub item: Option<String>,
    pub action: Option<String>,
    pub observed: Option<BTreeMap<String, PyVal>>,
    pub prev_belief_size: Option<usize>,
    pub prev_belief_sample: Option<Vec<BTreeMap<String, PyVal>>>,
    pub explanation_sample: Option<Vec<BTreeMap<String, PyVal>>>,
    pub outcome: Outcome,
    pub diff: BTreeMap<String, (PyVal, PyVal)>,
    pub near_miss: Option<NearMiss>,
}

/// Warning emitted when some (not all) explanations satisfy a `forbid` under `--check-properties`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PropertyWarning {
    pub step: usize,
    pub forbid: String,
    pub detail: String,
}

/// DRAT certificate metadata attached to a `REFINEMENT_VIOLATED` trace when `--emit-certificate` is set.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CertificateInfo {
    pub status: CertificateStatus,
    pub detail: String,
    pub claim: Option<String>,
    pub cnf: Option<String>,
    pub drat: Option<String>,
    pub prefix_length: Option<usize>,
    pub num_vars: Option<usize>,
    pub num_clauses: Option<usize>,
    pub cross_check: Option<String>,
    pub trusted: Option<String>,
}

/// Per-trace (or per-partition) refinement result.
#[derive(Debug, Clone, PartialEq)]
pub struct TraceResult {
    pub trace: String,
    pub partition: Option<PyVal>,
    pub status: TraceRefineStatus,
    pub reason_code: Option<ReasonCode>,
    pub failed_step: Option<usize>,
    pub failing_prefix_length: Option<usize>,
    pub diagnostic: Option<Diagnostic>,
    pub property_warnings: Vec<PropertyWarning>,
    pub certificate: Option<CertificateInfo>,
    pub steps: Vec<StepRecord>,
}

/// Action and transition coverage summary across conforming (and `PROPERTY_VIOLATED`) traces.
#[derive(Debug, Clone, PartialEq)]
pub struct CoverageReport {
    pub actions_total: usize,
    pub actions_covered: Vec<String>,
    pub actions_possibly_covered: Vec<String>,
    pub actions_uncovered: Vec<String>,
    pub stutter_steps: usize,
    pub rejected_steps: usize,
    pub actions_rejected: Vec<String>,
    pub distinct_abstract_states: usize,
    pub distinct_abstract_transitions: usize,
    pub reachable_abstract_states: Option<usize>,
    pub reachable_transitions: Option<usize>,
    pub transitions_covered: Option<usize>,
    pub transition_coverage_ratio: Option<f64>,
    pub transitions_outside_reachable: Option<usize>,
    pub reachable_transitions_note: String,
    pub counted_over: String,
}

/// Transitivity premises disclosed in every `xiryu-trace-refine/v1` report.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PremisesReport {
    pub spec_mode: String,
    pub spec_steps: usize,
    pub spec_properties: String,
    pub max_abstract_depth_upper_bound: usize,
    pub properties_checked_on_traces: bool,
    pub depth_note: Option<String>,
}

/// Top-level `xiryu-trace-refine/v1` report.
#[derive(Debug, Clone, PartialEq)]
pub struct TraceRefineReport {
    pub schema: String,
    pub status: TraceRefineStatus,
    pub exit_code: u8,
    pub assurance: String,
    pub check_init: bool,
    pub hidden: Vec<String>,
    pub ghosts: Vec<String>,
    pub rank: bool,
    pub require_action_coverage: bool,
    pub assurance_warnings: Vec<String>,
    pub premises: PremisesReport,
    pub obs_audit: ObsAudit,
    pub partition_by: Option<String>,
    pub spec_domain: Option<String>,
    pub coverage: CoverageReport,
    pub traces: Vec<TraceResult>,
    pub scope: String,
    pub unmodeled: String,
    /// Display-ordered variable names (`obs.order()`: `[map]` order then `hidden` order) used by
    /// `render_json` to preserve Python dict insertion order in state/belief/diff objects without
    /// emitting `"var_order"` as a JSON key.
    pub var_order: Vec<String>,
}

// ------------------------------------------------------------------ Ports

/// Side-effect boundary for parsing `.xry` or declarative `--domain` specs and validating `#:` annotations.
pub trait SpecLoader {
    fn load_spec(
        &self,
        spec_text: &str,
        base_dir: Option<&Path>,
        source_name: Option<&str>,
        domain: Option<&str>,
        spec_path: Option<&Path>,
    ) -> Result<LoadedSpec, TraceRefineError>;
}

/// Side-effect boundary for SAT cross-checking and `xiryu-kernel` DRAT proof certification.
pub trait KernelCertifier {
    /// Solve `cnf` to confirm that a shorter explainable prefix is satisfiable before certifying UNSAT.
    fn check_sat(&self, cnf: &CompiledCnf) -> Result<KernelSatResult, TraceRefineError>;

    /// Run CaDiCaL + `xiryu-kernel` on `cnf`. Returns [`KernelCertResult::Rejected`] (exit 4)
    /// when `xiryu-kernel` rejects the DRAT proof, or [`TraceRefineError::Error`] (exit 2) for
    /// solver/tool/encoder-disagreement failures.
    fn certify_unsat(&self, cnf: &CompiledCnf) -> Result<KernelCertResult, TraceRefineError>;
}

/// One staged certificate pair ready for batch publication after all checks pass.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PendingCertificate {
    pub out_dir: PathBuf,
    pub stem: String,
    pub cnf_bytes: Vec<u8>,
    pub drat_bytes: Vec<u8>,
}

/// Side-effect boundary for path guards (`keep_inputs`, certificate collision) and output writes.
pub trait ReportSink {
    /// Validate that `json_out` does not overwrite any path in `inputs` or any `trace[0-9]+.(cnf|drat)`
    /// inside `certificate_dir`. MUST be called before invoking [`SpecLoader`] or writing any file.
    ///
    /// Implementations that pre-resolve additional protected paths (such as recursive domain
    /// `extends` files discovered by the host CLI) MUST union/preserve them rather than allowing
    /// the engine's `inputs` slice to overwrite or narrow the protected set.
    fn check_output_path(
        &self,
        json_out: Option<&str>,
        certificate_dir: Option<&Path>,
        inputs: &[&str],
    ) -> Result<(), TraceRefineError>;

    /// Persist `stem.cnf` and `stem.drat` inside `out_dir`. MUST only be called after
    /// [`KernelCertResult::Accepted`].
    fn write_certificate(
        &self,
        out_dir: &Path,
        stem: &str,
        cnf_bytes: &[u8],
        drat_bytes: &[u8],
    ) -> Result<(PathBuf, PathBuf), TraceRefineError>;

    /// Persist a complete batch of accepted certificates.
    ///
    /// Production host sinks (e.g. `HostReportSink`) MUST implement atomic batch publication:
    /// preflight all destinations against protected paths and duplicates, stage exclusively
    /// (`create_new(true)`), back up existing targets, publish, and roll back / surface any
    /// recovery error on failure.
    ///
    /// The default implementation is a sequential fallback calling [`Self::write_certificate`]
    /// **without** rollback, intended only for simple in-memory test doubles.
    fn write_certificates(
        &self,
        certs: &[PendingCertificate],
    ) -> Result<Vec<(PathBuf, PathBuf)>, TraceRefineError> {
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

    fn write_json_file(&self, path: &str, payload: &str) -> Result<(), TraceRefineError>;
    fn write_stdout(&self, text: &str) -> Result<(), TraceRefineError>;
}

// ------------------------------------------------------------------ Engine Contract

/// Persistent contract for Step 1 native serial `xiryu trace refine`.
pub trait TraceRefineEngine {
    /// Parse `argv` (words after `trace refine`) using CPython 3.13 argparse semantics and route
    /// `--concurrent` (respecting `--`) to [`DispatchDecision::DelegateConcurrent`].
    fn classify_dispatch(&self, argv: &[String]) -> DispatchDecision;

    /// Execute serial trace refinement against `req` using injected Ports.
    ///
    /// Postconditions:
    /// - Calls `sink.check_output_path` BEFORE calling `loader.load_spec` or `certifier`.
    /// - Rejects empty `req.traces`, stdin `spec_arg`/`obs_arg`, or multiple stdin `traces` with exit 2.
    /// - Never calls `sink.write_certificate` unless `certifier.certify_unsat` returned `Accepted`.
    /// - Sets `report.exit_code == report.status.exit_code()`.
    /// - Applies precedence `INVALID_TRACE (5) > REJECTED (4) > REFINEMENT_VIOLATED (1)
    ///   > PROPERTY_VIOLATED (1) > COVERAGE_INSUFFICIENT (3) > CONFORMS (0)`.
    fn run(
        &self,
        req: &RefineRequest,
        loader: &dyn SpecLoader,
        certifier: &dyn KernelCertifier,
        sink: &dyn ReportSink,
    ) -> Result<TraceRefineReport, TraceRefineError>;

    /// Render the human-readable `[trace] ...` summary report.
    fn format_text_report(&self, report: &TraceRefineReport) -> String;

    /// Render the `xiryu-trace-refine/v1` JSON report (`compact`: single-line for `--json`;
    /// otherwise 2-space indented for `--json-out`).
    fn render_json(&self, report: &TraceRefineReport, compact: bool) -> String;
}
