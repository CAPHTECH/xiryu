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
(`[true]` to `[1]` is a change), in the text and in the JSON `changes[].set`. With `-v`, the unconfirmed
translator `.xry` trace uses the core diff form. `--full-trace` (on `check --domain` and `domain verify`) prints
full steps, identical to the output before Issue #36.

## `check --domain --json` (`xiryu-domain-check/v1`)

A new versioned schema rather than an extension of `xiryu-check/v1`: a domain result has different evidence
(the Assurance level, a witness in domain terms, a translator trace that is not independently confirmed) and no
`#:` property attribution, so mixing them into `xiryu-check/v1` records would change what its `trace` and
`violated` keys mean. `xiryu-check/v1` is unchanged.

- Top level: `schema, exit_code, domain, results` (`exit_code` is the maximum over results, as in the human
  output).
- Each result: `spec, status, exit_code, mode, steps, phase, detail, assurance, scope, unmodeled, witness,
  translator_trace, hint, error`.
  - `assurance`: the level of the Assurance line (`translator+semantics+evaluate`, `declarative+tv+explore`,
    `none`, ...), null if the result has no Assurance line (`REJECTED` passthrough, errors).
  - `scope` / `unmodeled`: the two halves of the Scope line.
  - `witness`: null, `{title, format: "diff", loop_start, initial, changes}` (each `changes` entry holds the step
    fields `step`, `transition`, `user`, `role`, `loop_start`, `action` that are present, plus `set`, the state
    fields whose value changed), or `{title, format: "full", loop_start, steps}` (`--full-trace`, or a witness that
    cannot be diffed).
  - `translator_trace`: null unless `-v` (as in the human output); otherwise the core `trace` form
    (`{kind, format, loop_start, initial, changes}` or `states`).
  - `status` of an error record: `SPEC ERROR`, `ERROR` or `DOMAIN MISMATCH` (`exit_code` 2, `error` set).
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

## Native `xiryu check --json`

Decision: keep delegation. The native binary hands `check --json` / `--json-out` (with or without `--domain`) to
`xiryu.py`, which is the only producer of `xiryu-check/v1` and `xiryu-domain-check/v1`.

- Why: `xiryu-check/v1` attributes a violation to the violated properties with their `#:` annotations
  (`violated`) by replaying the trace through the pure-Python trace checker and annotation reader. The native
  binary has neither. A native JSON would have to drop or mark that field, so the two CLIs would print different
  JSON for the same spec. With one producer the output is the same by construction.
- Because the whole command line goes to `xiryu.py`, an argparse refusal of `check --json-out PATH ...` removes
  a stale report at PATH also through the native binary. The native binary does not accept argparse's abbreviations (except those of `--help`), so
  `check --json-o PATH ...` is refused by the native parser (exit 2) and PATH is not touched.
- Without Python or a checkout the native binary exits 2 with one line
  `[xiryu] ERROR: `xiryu check --json` / `--json-out` is not implemented in the native binary and runs through
  xiryu.py, which needs ...` and prints nothing on stdout (never a partial JSON).
- The native human output (`check`, `check --domain` for declarative DSFLs, `domain verify`) is native and
  includes the Scope line and the diff witnesses.
- Tests: `tests/test_domain_agent_output.py` compares native and `xiryu.py` human output (timings normalized),
  native `--json` with `xiryu.py --json`, and the exit-2 path with no Python on `PATH`;
  `tests/test_agent_output.py` does the same for core `.xry`.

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
- The native binary delegates `guard` (with `--json`) to `xiryu.py`, so both CLIs print the same JSON.
- Unchanged: the `[guard]` lines, `[guard] Result:` (the GitHub Action looks for `[guard] Result: PASS`),
  verdicts, exit codes and SARIF. Only the text of the Scope line changed: it was a fixed sentence and now
  carries the counts above.
- Tests: `tests/test_guard_agent_output.py` (JSON against the human report of the same run, the Scope counts,
  documents with a dropped unit or result or an overclaiming scope are rejected, native delegation);
  `tests/test_skill_contract.py` checks the `guard` rows of SKILL.md (exit codes, JSON keys, flags, examples).
