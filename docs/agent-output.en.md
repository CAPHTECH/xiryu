# Agent output contract: `check --domain`, `guard` and native `--json`

Issue #26 (PR #31) introduced an output contract for core `.xry` `check` / `forge` and `trace check`:
diff-compressed counterexamples (`--full-trace` restores full states), one `[xiryu] Scope: ...; unmodeled: ...`
line per verdict, and compact versioned `--json`. Issue #36 applies the same contract to `check --domain` and
`domain verify` (declarative `.toml` DSFLs and Python DSFLs such as `sql_migration` / `approval_flow`). This page
describes what was added and the decision for native `xiryu check --json`. The agent-facing summary is the
"Agent quick contract" in [skills/xiryu/SKILL.md](../skills/xiryu/SKILL.md), which
`tests/test_skill_contract.py` checks against the implementation.

## What does not change

- Verdicts and exit codes: `VERIFIED` 0, `VIOLATION` 1, `SPEC ERROR` / `ERROR` / `DOMAIN MISMATCH` 2,
  `INCONCLUSIVE` / `VACUOUS` 3, `REJECTED` 4.
- The `[xiryu] Result:` line (including its suffixes), the `[xiryu] Assurance:` line and its levels (mandatory on
  every domain verdict; a `REJECTED` passthrough, Python or declarative DSFL, prints none, as before), and the `[xiryu] Detail:`
  line.
- The witness titles (`Counterexample (confirmed in domain terms):`, `Counterexample from the independent
  reference (domain terms):`, ...) and, with `--full-trace`, the witness lines byte for byte.

## Scope line

Every domain result now ends with exactly one line `[xiryu] Scope: <scope>; unmodeled: <unmodeled>`, after the
Detail line. It is built from the core `check` scope of the lowered `.xry` (`bounded: runs of <= N steps ...`,
`unbounded: ...`, `one N-step run ...`, or `not a proof ...`), where `N` is the `steps` bound actually checked
(after `--auto-steps`), and then:

- A verdict (`VERIFIED` / `VIOLATION` with an assurance other than `none`) adds `; evidence: <...>`, which matches
  the Assurance level:

  | Assurance level | `evidence:` | Added to `unmodeled` |
  | :--- | :--- | :--- |
  | `translator+semantics+evaluate` | 1-step translation validation against `semantics()` (DRAT-certified) and `evaluate()` agrees | a mistake shared by translator, `semantics()` and `evaluate()` |
  | `translator+evaluate` | `evaluate()` agrees (cross-check only; translation not validated) | a mistake shared by translator and `evaluate()` |
  | `translator+semantics` | 1-step translation validation only; `evaluate()` did not run to completion | a mistake shared by translator and `semantics()` |
  | `declarative+tv+explore` | 1-step translation validation against `BSemantics` and explicit-state `explore()` agrees | a mistake in the shared declarative frontend (both sides come from one parse) |
  | `declarative+tv` | 1-step translation validation only; `explore()` skipped or over budget | the same |

- On a verdict, `unmodeled` always says `anything not declared in the spec or not modeled by the DSFL`. A
  non-verdict may name more: `VACUOUS` says `everything: the properties were never evaluated`, `REJECTED` says
  `everything`.
- Every non-verdict starts with `not a proof`: `INCONCLUSIVE`, `VACUOUS`, `REJECTED`, and the no-verdict results
  `reference_budget` (reference over budget), `explicit_budget` (`--require-reference`) and
  `bounded_ltl_beyond_bound` (bounded LTL verified, but explicit search found a longer fair counterexample).
  Errors (exit 2) print no Scope line; in JSON their record has `scope` `not a proof (no verdict)`.

`translation validation` here is the per-instance 1-step check of the translator's `.xry` against the
independently built semantics. It is not a proof that the translator is correct for other specs.

## Diff-compressed witnesses

Domain witnesses are printed as before, but by default Step 0 lists every field and later steps list the
transition (`--t by u (r)-->`) and only the fields whose printed value changed (`(no change)` if none). The title
ends with `[diff: Step 0 is the full state, later steps list only changed fields; --full-trace for full states]`.
`sql_migration`'s `action=...` describes the step, so it is always shown and never diffed. A witness whose steps
list different fields, that has a single step, or in which a value changes while its printed form stays the same
(e.g. a set `["a", "b"]` becoming `["a, b"]`, both printed `{a, b}`), is printed in full without the legend.
The renderer re-expands what it printed and stops with exit 2 if that does not give every full step, or if a
printed `(no change)` / omitted field would hide a value change. Changes are detected type-strictly at every depth
(`[true]` to `[1]` is a change), in the text and in the JSON `changes[].set`. With `-v` (or when no independent
`witness` exists, such as Tier 2 `--frontend-plugin` runs), the unconfirmed translator `.xry` trace uses the core
diff form without a synthetic `step` counter. `--full-trace` (on `check --domain` and `domain verify`) prints
full steps, identical to the output before Issue #36.

## `check --domain --json` (`xiryu-domain-check/v1`)

A new versioned schema rather than an extension of `xiryu-check/v1`: a domain result has different evidence
(the Assurance level, a witness in domain terms, a translator trace that is not independently confirmed) and no
`#:` property attribution, so mixing them into `xiryu-check/v1` records would change what its `trace` and
`violated` keys mean. `xiryu-check/v1` is unchanged.

- Top level: `schema, exit_code, domain, results` (`exit_code` is the maximum over results, as in the human
  output).
- Each result: `spec, status, exit_code, mode, steps, phase, detail, assurance, scope, unmodeled, witness,
  translator_trace, hint, error` (plus optional result-level `frontend_plugin` and `frontend_origins`, described
  below).
  - `frontend_plugin` (optional): emitted on Tier 2 `--frontend-plugin` result records even without `--evidence`,
    including error records (spec read failures, plugin / `DOMAIN MISMATCH` / tier-conflict failures, and
    `--emit-xry` write failures), as `{protocol, mode, domain, sandboxed, distinct_commands}`.
  - `frontend_origins` (optional): array of disclosed `#: x.frontend.origin:` tokens when present on the result.
  - `assurance`: the level of the Assurance line (`translator+semantics+evaluate`, `declarative+tv+explore`,
    `none`, ...), null if the result has no Assurance line (`REJECTED` passthrough, errors).
  - `scope` / `unmodeled`: the two halves of the Scope line.
  - `witness`: null, `{title, format: "diff", loop_start, initial, changes}` (each `changes` entry holds the step
    fields `step`, `transition`, `user`, `role`, `loop_start`, `action` that are present, plus `set`, the state
    fields whose value changed), or `{title, format: "full", loop_start, steps}` (`--full-trace`, or a witness that
    cannot be diffed).
    In a declarative DSFL an int or enum variable named like a step field (or `variables`) is kept apart from it. It
    stands in the state field `variables`: `{"step":1,"transition":"up","variables":{"step":0},"true":[]}`. If one of
    them changes, `set` has the whole `variables` object. The text prints them as `step=0`, like any other variable.
  - `translator_trace`: null unless `-v` for `--domain` declarative/Python runs (as in the human output),
    or emitted without `-v` when no `witness` is present (e.g., native Tier 2 `VerifiedDomain` and Tier 2
    `--frontend-plugin` runs, which never populate `witness` from translator-side pipeline traces); otherwise
    the core `trace` form (`{kind, format, loop_start, initial, changes}` or `states`, with no synthetic `step`
    counter so stuttering steps produce empty diffs).
  - Bounded `mode ltl`: when explicit search finds an infinite fair counterexample beyond `steps`, the result
    is `status: "INCONCLUSIVE"`, `phase: "bounded_ltl_beyond_bound"`, `exit_code: 3`, `assurance: "none"`
    (with `--evidence`, `evidence.assumptions` includes `bounded_ltl_counterexample_beyond_bound`).
  - `status` of an error record: `SPEC ERROR`, `ERROR` or `DOMAIN MISMATCH` (`exit_code` 2, `error` set).
  - `--emit-xry` write failures on native domains and frontend plugins: with `--json` or `--json-out`, `xiryu`
    emits a structured `ERROR` JSON record (`exit_code: 2`, `error` set to `"cannot write --emit-xry <path>: ..."`)
    and overwrites any stale `--json-out` file rather than exiting silently. With `--evidence`, completed stages
    are preserved, `kernel_certified` is forced to `false`, `scope_kind` is forced to `"no_verdict"`, and
    `"emit_xry_export_failed"` and `"no_verdict"` are added to `assumptions`.
  - Pre-TV and `--auto-steps` failure evidence (native Tier 2 domains and Tier 2 `--frontend-plugin`): load
    errors before Path B translation validation report `dsfl_translation.status: "not_run"`, `evidence_kind: "none"`,
    `tv_status: null`, and `native_domain.translation_validated: false` (never fabricated `tv_counterexample`);
    invalid `--auto-steps` arguments report `status: "not_run"` for `cnf_encoding` and `solver`.
- `--json` prints one compact line and nothing else on stdout; gate and progress lines go to stderr. A single
  spec that fails keeps its one-line stderr error. `--json-out PATH` writes the same line to PATH and keeps the
  human output. Within `/v1` keys are only added.
- When argparse refuses a `check` command line that names `--json-out PATH` (an unknown or misspelt option, a
  missing spec, a bad option value; with or without `--domain`), the run exits 2 with the usage error on stderr and
  PATH is removed if it holds a `check` report (a file that starts like the compact `xiryu-check/v1` or
  `xiryu-domain-check/v1` document), so a report of an earlier run is not read as the result of this one. Any
  other file at PATH (e.g. the spec itself in `check --json-out spec.xry`, which argparse refuses for the missing
  spec) and a directory are left alone. `guard` writes an error document there instead
  ([guard.en.md](guard.en.md)); `check` removes the report because neither `xiryu-check/v1` nor
  `xiryu-domain-check/v1` has a run-level error document (every record is one spec's result). Only argparse
  refusals are covered: a run that fails after parsing but before it has a report (e.g. an unknown `--domain`,
  `--emit-xry` without `--domain`) still leaves PATH as it was.
- `check --json-out PATH` (with or without `--domain`) checks first that PATH can be written (it creates missing
  parent directories, opens PATH for appending, and removes what it created): if not, the run exits 2 with one
  `[xiryu] ERROR: cannot write PATH: ...` line before anything is checked or printed (no `Result:` line), as
  `guard --json-out` does. An earlier report at PATH is left as it was.
- `xiryu-check/v1`: when the spec's `#:` annotations do not parse, `violated` is null (the verdict is unchanged),
  stderr gets one `[xiryu] WARNING: ...` line naming the annotation error, and `hint` starts with fixing it,
  because `trace check --from-cex` stops with `ANNOTATION ERROR` until then.
- `detail` contains timings (`kernel-checked in 0.02s`), so two runs are equal only after normalizing them.

## `trace check --json` (`xiryu-trace-check/v1`)

- `earlier_violation`: null, or `{first_bad_step, violated_properties}` for an `INVALID_TRACE` whose steps before
  `invalid_step` already reach a forbidden state. The status and the exit code 5 stay. It is null for liveness modes.
- With `--domain`, the report has `spec_domain` and `tv_obligations_checked`, and names, `expr`, `file` and `line` are those
  of the `.dsl`. `file` and `line` are null for a default property of the domain. A property macro shows its whole line.

## Native `xiryu check --json`

The native CLI writes `xiryu-check/v1` for core specs and `xiryu-domain-check/v1` for declarative
DSFLs without Python. Python DSFLs still use `xiryu-forge/delegate.py`.

- Core reports attribute violations to properties and their `#:` annotations by replaying the trace
  with the native checker. Both CLIs are tested against the same output contract.
- An argument parsing error removes a stale check report at the last explicit `--json-out PATH`.
  The native parser accepts exact option names, so `check --json-o PATH ...` exits 2 and leaves PATH alone.
- The native human output (`check`, `check --domain` for declarative DSFLs, `domain verify`) is native and
  includes the Scope line and the diff witnesses.
- Tests: `tests/test_domain_agent_output.py` compares native and `xiryu-forge/delegate.py` human output (timings normalized),
  native `--json` with `xiryu-forge/delegate.py --json`, and operation without Python on `PATH`;
  `tests/test_agent_output.py` does the same for core `.xry`.

## Opt-in per-stage evidence (`--evidence`, `xiryu-evidence/v1`)

Issue #196 adds an opt-in `--evidence` flag to native `xiryu check` (with `--json` or `--json-out`, for core `.xry` and
declarative `.toml` DSFLs). Without `--evidence`, `xiryu-check/v1` and `xiryu-domain-check/v1` outputs, verdicts, and exit
codes are unchanged. Passing `--evidence` without `--json`/`--json-out`, or on a delegated Python DSFL / `delegate.py`,
exits `2`.

When `--evidence` is passed, each result record adds `evidence` (`schema: "xiryu-evidence/v1"`):
- `shared_frontend`: explicitly records whether `xiryu-decl-ir` is shared between Path A and Path B (`checked_by_tv: false`).
- `stages`: `parsing`, `dsfl_translation`, `cnf_encoding`, `solver`, and `explicit_search`, each separating what was
  actually `checked` or `executed` from `truncated`, `not_applicable`, `failed`, and `not_run`.
- `cnf_encoding.lean_model_reference`: reports `theorem_scope: "lean_model_bool_1step_safety_only"`,
  `proves_rust_binary: false`, `input_within_modeled_fragment`, and `out_of_fragment_reasons`.
- `assumptions`: deduplicated union of remaining trust assumptions across `shared_frontend` and all 5 stages.

Example (same `VERIFIED` / exit `0` verdict, different `explicit_search` evidence for CI gating):
- Complete: `xiryu check --json --evidence --domain examples/declarative/order_flow.toml examples/declarative/order_safe.dsl` (`explicit_search.status == "checked"`, `completed: true`).
- Timeout cutoff: `xiryu check --json --evidence --reference-timeout 0 --domain examples/declarative/order_flow.toml examples/declarative/order_safe.dsl` (`explicit_search.status == "truncated"`, `cutoff_reason: "timeout"`).
- Covered by `tests/test_check_evidence.py`.

## Opt-in BMC UNSAT proof bundles (`--proof-bundle`, `--recheck-bundle`, `xiryu-proof-bundle/v1`)

Issue #199 adds opt-in BMC proof bundle export and relocated solver-free kernel re-verification to native `xiryu check`:

- `--proof-bundle DIR`: valid only on single-spec core `.xry` `mode bmc` runs into a non-existent or empty directory. On `VERIFIED`, writes `inputs/*`, `obligations/bmc_{0..N}.{cnf,drat}`, and atomically finalizes `manifest.json` (`schema: "xiryu-proof-bundle/v1"`). Normal `check` writes no bundle; non-`VERIFIED` outcomes write no `manifest.json`; Python `delegate.py`, `--domain`, `--emit-xry`, `--auto-steps`, and non-`bmc` modes exit `2`.
- `--recheck-bundle --manifest-sha256 HEX [--kernel PATH] BUNDLE_DIR [SPEC.xry]`: runs without CaDiCaL (relocatable to any directory with `PATH=""`). Verifies the pinned manifest SHA-256, absence of duplicate JSON keys, `*.tmp`/symlinks, and unreferenced files/directories, completeness of `bmc@0..=bmc@N`, all byte/SHA-256 digests (and optional live `SPEC.xry` + resolved `include`s), and re-runs `xiryu-kernel` on every saved `(cnf, drat)` pair (`0` `VERIFIED`, `4` `REJECTED`, `2` `ERROR`).
- Under `--json` / `--json-out`, results remain `xiryu-check/v1` with an added `proof_bundle` object (`action: "export"` has `schema, action, bundle_dir, manifest_sha256, spec_sha256, dependency_count, obligation_count, steps`; `action: "recheck"` has `schema, action, bundle_dir, manifest_sha256, spec_sha256, spec_matched_live_input, obligation_count, obligations_checked, drat_checked_obligations, rejected_obligations, steps, rechecked_by_kernel_only`). Under `--evidence`, `--proof-bundle` attaches `evidence.proof_bundle`, while `--recheck-bundle` emits `xiryu-evidence/v1` with `surface: "core_xry_proof_bundle"`, `stages.cnf_encoding.status == "not_run"`, `stages.solver.evidence_kind == "unsat_drat_kernel_rechecked"` (or `stages.solver.status == "not_run"` with `evidence_kind == "none"` on pre-kernel validation errors / `evidence_kind == "kernel_rejected"` on exit 4), and explicit non-claims (`proof_bundle.does_not_prove`: `["spec_to_cnf_translation_soundness", "initial_state_non_vacuity", "producer_authenticity", "unbounded_property_satisfaction"]`). Both human export and recheck outputs end with the mandatory `[xiryu] Scope: ...; unmodeled: ...` line.
- Covered by `tests/test_proof_bundle.py`.

## `xiryu guard`

`xiryu guard` (Issue #25) follows the same contract: one `[xiryu] Scope: ...; unmodeled: ...` line per report and
compact versioned `--json` / `--json-out` (schema `xiryu-guard/v1`, separate from the check schemas because a
guard run aggregates many (unit, check) results under a pack). Details: [guard.en.md](guard.en.md#agent-output-scope-line-and---json).

- The scope says what a guard verdict covers (per unit, per check, bounded, on the facts the pack's extractor
  read, under the pack's checks) and counts every unit and file that is not covered: units without a verdict
  (with their ERROR / INCONCLUSIVE / ... result counts and the units with a skipped file), not-applicable units
  and files, skipped and excluded files, and waived violations. A directory unit with a skipped file has no
  verdict: its checks combine its files. It starts with `not a proof` when no unit has a verdict.
- The JSON lists every selected unit (`outcome` `verdict` / `no_verdict` / `not_applicable`, and the files the
  extractor did not read), every skipped
  file and every (unit, check) result, including `VERIFIED` and `NOT_APPLICABLE`, which the human report
  shows only with `-v`.
- guard prints no witness, so the diff form and `--full-trace` do not apply.
- The native binary produces configuration reports directly. SQL packs use `xiryu-forge/delegate.py` and the same JSON schema.
- Unchanged: the `[guard]` lines, `[guard] Result:` (the GitHub Action looks for `[guard] Result: PASS`),
  verdicts, exit codes and SARIF. Only the text of the Scope line changed: it was a fixed sentence and now
  carries the counts above.
- Tests: `tests/test_guard_agent_output.py` (JSON against the human report of the same run, the Scope counts,
  documents with a dropped unit or result or an overclaiming scope are rejected, native JSON parity);
  `tests/test_skill_contract.py` checks the `guard` rows of SKILL.md (exit codes, JSON keys, flags, examples).
