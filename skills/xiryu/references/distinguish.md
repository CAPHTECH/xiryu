# Observational distinguishing sequences and `#29` stdio replay

Use `xiryu distinguish` to find a shortest input sequence that observationally distinguishes
two finite deterministic state-transition models under an `obs.toml` observation contract,
and optionally replay that sequence against a real implementation over the `#29`
`xiryu-stdio/v1` protocol.

When to use which command:
- `xiryu distinguish`: compare two deterministic models (old vs new spec via `--compare`, or
  an existing `#4` `meta` mutation via `--mutant ID`) under `obs.toml`, get the shortest
  observationally distinguishing input sequence, suggest hidden observations or undriven `env`
  actions when indistinguishable, and optionally replay on an implementation via `--cmd`.
- `xiryu diff`: compare full internal states of two declarative DSFL versions without an
  `obs.toml` projection or implementation driver (`references/diff.md`).
- `xiryu meta`: audit whether a single spec's constraints and properties are non-trivial.
- `xiryu trace refine`: check an existing recorded implementation log (`JSON`/`JSONL`) against
  one spec under `obs.toml`.
- `xiryu conformance`: run randomized active testing (including parallel firings) of an
  implementation over `xiryu-stdio/v1` against one `.xry` or declarative `.dsl` (`--domain`) spec.

## End-to-end example: selecting a `meta` mutation, checking logs, and replaying on an implementation

From a built checkout with CaDiCaL and `xiryu-kernel` available, run in Bash. This example
selects an existing `#4` `meta` mutation (`M1`: weakening `action book`'s guard to `true` on
`examples/conformance/booking.xry`), and reports **model distinguishability**, **existing log
comparison**, and **implementation replay** separately:

```bash
set -e
cd "${XIRYU_HOME:?set XIRYU_HOME to the checkout}"
x=xiryu-forge-rs/target/release/xiryu
spec=examples/conformance/booking.xry
obs=examples/conformance/obs.toml
impl=examples/conformance/booking_impl.py
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# 1. Inspect existing #4 meta mutations directly (no display-label parsing)
"$x" distinguish --list-mutants "$spec"
# Property-strengthening mutation P1 leaves transitions unchanged -> exit 3 (NO_DIFFERENCE)
"$x" distinguish --mutant P1 "$spec" "$obs" || test "$?" = 3

# 2. Model distinguishability (without --cmd):
#    Without --env close, `close` is an undriven env action -> exit 3 (UNDRIVEN_ENV_ONLY) with suggestion
"$x" distinguish --mutant M1 "$spec" "$obs" || test "$?" = 3
#    With --env close -> shortest distinguishing sequence ["close", "book"] (exit 0, Replay: UNPLAYED)
"$x" distinguish --mutant M1 --env close "$spec" "$obs"

# 3. Implementation replay via #29 stdio driver (separates measured trace from model verdicts)
#    On `correct`: matches original (left), diverges from M1 (right)
"$x" distinguish --mutant M1 \
  --cmd "python3 $impl correct" \
  --trace-out "$tmp/correct.jsonl" \
  "$spec" "$obs"
#    On `guard_bug`: matches M1 (right), diverges from original (left)
"$x" distinguish --mutant M1 \
  --cmd "python3 $impl guard_bug" \
  --trace-out "$tmp/guard_bug.jsonl" \
  "$spec" "$obs"

# 4. Existing log comparison via `trace refine` on the recorded JSONL traces
"$x" trace refine --jsonl "$spec" "$obs" "$tmp/correct.jsonl"
"$x" trace refine --jsonl "$spec" "$obs" "$tmp/guard_bug.jsonl" || test "$?" = 1
```

What each step reports separately:
1. **Mutant listing & property-only check**: `M1` is `weakening / weaken_action_guard` at
   `booking.xry:13` (`leaves_transitions_unchanged=false`), while `P1` is
   `property_strengthening / int_boundary` at `booking.xry:24`
   (`leaves_transitions_unchanged=true`, `NO_DIFFERENCE / PROPERTY_ONLY_MUTATION`, exit `3`).
2. **Model distinguishability**: under `obs.toml` with `close` drivable, the shortest
   distinguishing sequence is `["close", "book"]` (step 2: original expects `rejected` with
   `seats=3, open=false`; `M1` expects `applied` with `seats=2, open=false`), with
   `Replay: UNPLAYED (NO_CMD)`.
3. **Implementation replay**: `correct` yields `Replay: MATCHES_LEFT` (`Exact observation:
   matches=left`, `Conformance semantics: left=CONFORMS; right=CONFORMANCE_VIOLATED (NEVER_APPLIED)`),
   while `guard_bug` yields `Replay: MATCHES_RIGHT` (`left=GUARD_FALSE`).
4. **Existing log comparison**: `trace refine --jsonl` on `correct.jsonl` reports `CONFORMS`
   (exit `0`), and on `guard_bug.jsonl` reports `REFINEMENT_VIOLATED (GUARD_FALSE)` (exit `1`).

## Reuse of `#4` `meta` mutations

`xiryu distinguish` never parses `meta` display labels and does not implement a second mutation
generator. It calls `xiryu-forge meta-generate`, which runs the same Rust generators as
`xiryu meta` (`decl_meta.rs` / `xry_meta.rs`) and returns structured records containing:
- the resolved original spec text,
- exact mutation IDs (`M*` weakening, `L*` liveness-support, `P*` property-strengthening),
- mutation category, kind, source location (`file`, `line`, `original_line`), and
- `mutation_scope` (`transitions`, `fairness_only`, `property_only`) plus
  `leaves_transitions_unchanged`.

Property-strengthening (`P*`) and fairness-only mutations leave the finite transition relation
unchanged. Selecting one reports `NO_DIFFERENCE` (`PROPERTY_ONLY_MUTATION` or
`FAIRNESS_ONLY_MUTATION`, exit `3`) and `Replay: UNPLAYED`.

## Observation contract (`obs.toml`) and `applied` / `rejected` semantics

- **Forward projection only (no inverse mapping)**: `obs.toml` maps implementation raw JSON to
  the abstract variables listed in `[map]` (`V_obs`). Variables in `hidden` (`V_hid`) are not
  observed. `distinguish` never invents raw JSON from abstract states: on the model side it
  restricts each abstract state `s` to `V_obs`, and on the implementation side it projects raw
  JSON through `trace_refine._project` into the same `V_obs` domain.
- **Search order and limits** — Both `distinguish` and `meta --obs` finish checking
  driven actions at the current BFS depth before returning a witness. Encountered
  nondeterminism at that depth invalidates the result, even if an earlier action
  distinguished the pair. A witness does not establish determinism at deeper states.
  When the visited-state budget prevents adding a pair, the search can still
  report a shortest witness from this layer. It never expands the partial next
  layer or claims closure in that case.
- **Hidden state & undriven `env` actions**:
  - Product-automaton BFS explores `(s_left, s_right)` pairs so differences that begin in hidden
    variables and surface later in `V_obs` or outcomes are still found at minimum length.
  - If differences exist only in `hidden` variables (`HIDDEN_ONLY_DIFFERENCE`) or only via
    `undriven_env` actions (`UNDRIVEN_ENV_ONLY`), `distinguish` exits `3` (`NO_DIFFERENCE`),
    sets `replay.status = "UNPLAYED"` (never claiming replay succeeded), and re-checks to report
    `suggested_observations` and `suggested_env_actions`.
  - With `--cmd`, the implementation's `handshake.env` determines which `env`-role actions are
    drivable (`--env` is rejected with `--cmd`).
- **`applied` / `rejected` contract (`trace refine` vs `conformance`)**:
  - Deterministic model steps are `applied` when the action's guard holds and yields a unique
    legal successor, and `rejected` (state unchanged) otherwise.
  - Replay reports **two** evaluations separately for each model:
    - `exact_observation` (aligned with serial `trace refine`): rejecting an action when the
      model would apply it fails with `REJECTION_GUARD_TRUE`.
    - `conformance_semantics` (`#29` `conformance`): per-step `rejected` with unchanged abstract
      state is allowed even when the spec guard holds; rejecting every enabled attempt fails with
      `NEVER_APPLIED`.
  - Example ("1st succeeds, 2nd rejected"): on a 2-retry spec (`auth_retries < 2`) vs 1-retry
    spec (`auth_retries < 1`) with an implementation that applies the 1st retry and rejects the
    2nd (state unchanged):
    - `exact_observation` (and `trace refine --jsonl`) distinguishes them (`left` fails with
      `REJECTION_GUARD_TRUE`, `right` matches -> `MATCHES_RIGHT`),
    - `conformance_semantics` (and `xiryu conformance`) reports `CONFORMS` on both (because the
      1st retry succeeded so `NEVER_APPLIED` does not fire; rejecting every retry triggers
      `NEVER_APPLIED`).

## Declarative DSFL -> `.xry` conformance (`--domain`)

Both `xiryu conformance --domain NAME_OR_TOML` and `xiryu distinguish --domain NAME_OR_TOML`
compile declarative `.dsl` specs through Path A (`.xry`) and Path B (`BSemantics`), run
**1-step DRAT translation validation covering all transitions unconditionally** (including
`mode bmc` with `steps 0`, failing closed with exit `2` on `DOMAIN MISMATCH` or incomplete TV),
read `#: x.conformance.role:` annotations from the `.dsl`, and map names unambiguously via
`trace_refine._Naming`:
- Over `xiryu-stdio/v1` (`handshake`, `step`, `parallel`) and in reports, actions use domain
  action labels (e.g. `retry_gateway_timeout`), mapped to emitted `.xry` actions
  (`act_retry_gateway_timeout`) in `action_name_mapping`.
- `obs.toml` maps raw JSON to domain variable names and domain enum labels.
- Ambiguous action, variable, or enum names and Python DSFLs are rejected fail-closed (exit `2`).

### Test the same payment workflow in Python and Node.js

From a built checkout, run each target against the same spec and observation map.

```sh
for target in 'python3 -B examples/conformance/payment/payment.py' 'node examples/conformance/payment/payment.mjs'
do
  xiryu-forge-rs/target/release/xiryu conformance --domain workflow \
    examples/api/payment_v2_design.dsl examples/api/payment_diff_obs.toml \
    --require-enabled --require-action-coverage --episodes 20 --depth 12 --seed 1 \
    --cmd "$target" || exit $?
done
```

Both return CONFORMS (0). Change `--cmd "$target"` to `--cmd "$target 1"` to limit retries to one.
The second retry then yields CONFORMANCE_VIOLATED (1), ENABLED_REJECTED. Inspect `violation.log` with `--json`.
Use this option only when the implementation must accept every request that can fire in every
state consistent with the observations. Otherwise keep the default refusal policy.
This checks sampled serial steps only. Run `check` separately for model properties.

## Exit codes and JSON schema (`xiryu-distinguish/v1`)

| Exit | Status | Meaning |
| :---: | :--- | :--- |
| `0` | `DISTINGUISHED` / `MUTANTS_LISTED` | Shortest distinguishing sequence found (and if `--cmd` was run, replay matched left or right: `MATCHES_LEFT` or `MATCHES_RIGHT`); or `--list-mutants` succeeded. |
| `1` | `REPLAY_MISMATCH` | Replayed implementation matched neither model (`MISMATCH_BOTH`: `RESPONSE_MISMATCH`, `IMPLEMENTATION_ERROR`, or `REJECTED_STATE_CHANGED`). |
| `2` | `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` | Invalid spec/obs/arguments, nondeterministic initial state or action, mismatched inputs, TV/`DOMAIN MISMATCH`, unknown mutant ID, or `--cmd` spawn/timeout/protocol/exit error. No verdict. |
| `3` | `NO_DIFFERENCE` / `INCOMPLETE` | No observational difference within horizon / state budget / current `obs.toml` / drivable actions (includes `PROPERTY_ONLY_MUTATION`, `FAIRNESS_ONLY_MUTATION`, `HIDDEN_ONLY_DIFFERENCE`, `UNDRIVEN_ENV_ONLY`, `DEPTH_LIMIT`, `STATE_BUDGET`). |
| `5` | `INVALID_TRACE` | Implementation snapshot failed `obs.toml` projection (`MAP_NOT_TOTAL`, `UNMAPPED_FIELD`, etc.). |

## Scope and limits (what remains unchecked)

- Requires finite, deterministic models (unique legal initial state, at most one legal successor
  per `(state, action)`) sharing the same public action set, action roles, and mapped `obs.toml`
  variable domains.
- `NO_DIFFERENCE` / `INCOMPLETE` reports the exact search horizon, explored product states, and
  evidence, and **never** establishes full model indistinguishability, property equivalence, or
  implementation equivalence.
- Replay is dynamic testing of a single generated input sequence through `obs.toml` — not a
  proof about other runs, unobserved state, or unmodeled properties.

## Classify meta survivors

Use this when a property still passes after weakening a spec. From a checkout with
Python 3.11+, the built forge and kernel, and CaDiCaL, run the following from the repo root.

```sh
d=examples/meta_obs
x=xiryu-forge-rs/target/release/xiryu
"$x" meta --domain "$d/flags.toml" "$d/mark.dsl" --obs "$d/visible.toml" --json-out visible.json
"$x" meta --domain "$d/flags.toml" "$d/mark.dsl" --obs "$d/hidden.toml" --json-out hidden.json
"$x" meta --domain "$d/flags.toml" "$d/mark.dsl" --obs "$d/hidden.toml" --obs-depth 1 --json-out limited.json
```

Each audit exits 1 with one SURVIVED weakening. M1 drops the effect that sets
`recorded`. In `survivor_observations.mutants`, expect DISTINGUISHED with
`input_sequence: ["finish"]`, OBSERVATIONALLY_EQUIVALENT with `reached_closure: true`,
then INCOMPLETE with `stopped_by: "depth_limit"`. Use the same options without
`--domain` for a core .xry spec. The IDs match `distinguish --list-mutants`.
For a custom schema, `meta --obs` uses the file selected by the native audit.
Use a lowercase `.toml` suffix to run the same schema through standalone
`distinguish`, whose Python domain lookup requires that suffix for file paths.

Give `--obs` a file path. As with `distinguish`, `-` denotes stdin and cannot
supply the contract. Use `./-` for a file literally named `-`. An unreadable
contract gives ERROR for each survivor. Using the same file for `--obs` and
`--json-out` is a CLI error (exit 2) before the audit starts.

When a mutation deletes a directive, its preceding `#:` annotations become
ordinary comments in the generated model. They cannot change the next
action's role. The original model still undergoes annotation validation.
This also applies to `distinguish --mutant` and directives from included files.

Only weakening rows with status SURVIVED contribute to `total` and `counts`.
Each gets one status. The explicit product BFS compares initial observations,
then applied/rejected outcomes and mapped states after each input. It excludes
env actions. Only exhaustion of the reachable product without a difference
establishes observational equivalence under that contract. This says nothing
about hidden state, other inputs, full semantics, properties or implementations.
There is no replay or equivalence certificate.

Use `--obs-depth N` (0–1000, default 8) and `--obs-max-states N` (1–1000000,
default 50000 per pair) independently of meta's verification depth. Either cutoff
without a witness gives INCOMPLETE (`depth_limit` or `state_budget`). The same status applies when
initial or successor enumeration exceeds its cap (`enumeration_limit`) or when a
model exceeds 5,000,000 candidate checks in one comparison (`state_check_limit`).
Each survivor starts with a fresh check budget. If the hidden variables span
more than 4,096 possible assignments, the observation loader stops before BFS.
This gives INCOMPLETE (`hidden_assignment_limit`) for every survivor in `meta`.
Standalone `distinguish` still rejects that contract with exit 2.

Inspect `detail` for UNSUPPORTED (such as nondeterminism or incompatible action
sets) and ERROR (such as an unreadable contract or a helper failure).
The native audit checks that an equivalence result reports closure and that a
distinguishing result includes an input sequence within the depth limit.
An empty sequence denotes a difference at reset. Inconsistent rows get ERROR.
These checks do not independently replay the sequence or certify the search.

Classification never changes the score or audit exit. Without `--obs` the field
is absent. An audit that stops before generating a report has no classification.
