# Find a changed execution between declarative versions

For a design review across hypothetical requirements, see the [membership example](../../../examples/design_debt/README.md). It pairs refinement with required action availability. The [scenario review](../../../examples/design_debt/README.md#scenarios) also replays SQLite histories against both versions, records ambiguous choices as undecided, and compares six finite designs with independent capability requirements.

Use `xiryu diff --domain D [--allow FILE] [--depth N] [--max-states N] [--json] OLD NEW`
to discover one shortest finite history that distinguishes two versions, or (with `--allow`)
to declare intended first-divergence changes and verify that no out-of-scope difference
exists along common prefixes.
Use `meta --check-properties` to audit a single version for weak requirements.
For design reviews, inspect JSON `changes` even on MATCH (exit 0). The
[tenant regression example](../../../examples/design_debt/README.md#regression)
removes seven requirements without changing a named execution. Check the
independent obligation list too, since a mutation audit can only exercise
properties present in the model.
Use `refine` for a mapped safety simulation that can stutter or match a
different action. Use `trace refine` to check an existing observation record.

## Payment example

From a built checkout with CaDiCaL available, run in Bash.

```bash
set -e
cd "${XIRYU_HOME:?set XIRYU_HOME to the checkout}"
x=xiryu-forge-rs/target/release/xiryu
old=examples/api/payment_v2_design.dsl
tmp=$(mktemp -d)
sed 's/auth_retries < 2/auth_retries < 1/' "$old" > "$tmp/guard.dsl"
sed 's/auth_retries > 2/auth_retries > 1/' "$tmp/guard.dsl" > "$tmp/both.dsl"
"$x" meta --domain workflow --check-properties "$tmp/guard.dsl"
for spec in "$old" "$tmp/both.dsl"; do
  "$x" meta --domain workflow --check-properties --strict --depth 10 --verify-mutants-tv "$spec"
  "$x" refine --design-domain workflow --req-domain state_machine "$spec" \
    examples/api/payment_v1_req.dsl examples/api/payment_v1_v2_map.txt
done
"$x" diff --domain workflow --json "$old" "$tmp/both.dsl" > "$tmp/diff.json" || test "$?" = 1
python3 -c 'import json,sys
d=json.load(sys.stdin)
assert d["status"]=="REMOVED" and d["step"]==4
for step in d["old_trace"]: print(json.dumps(step))' < "$tmp/diff.json" > "$tmp/retry.jsonl"
obs=examples/api/payment_diff_obs.toml
"$x" trace refine --domain workflow --jsonl "$old" "$obs" "$tmp/retry.jsonl"
"$x" trace refine --domain workflow --jsonl "$tmp/both.dsl" "$obs" "$tmp/retry.jsonl" || test "$?" = 1
```

Changing just the guard gives F1 a vacuity warning (exit 0 without strict
mode). Changing the guard and requirement together lets both versions
pass the strict audit (four weakening mutants caught, four property checks
passed) and refine the public v1 model, all exit 0. In both changes the
second retry disappears. The first difference is step 4 after
`submit_payment → dispatch_async_checks → retry_gateway_timeout → retry_gateway_timeout`.
The old replay reports `CONFORMS` (0), the new one `GUARD_FALSE` at step 4
(1). Reverse the inputs for `ADDED`. Review whether losing the retry is intended.

## Declaring intended changes with `--allow FILE`

When a behavioral change is intentional (such as reducing gateway timeout retries from 2 to 1),
declare it in a `xiryu-diff-allow/v1` TOML file and pass `--allow FILE` (repeatable) so `diff`
continues searching all other paths for unintended differences:

```toml
schema = "xiryu-diff-allow/v1"

[[allow]]
id = "drop-second-retry"
direction = "removed"       # "removed" / "old-only" or "added" / "new-only"
action = "retry_gateway_timeout"
pre = "state == gateway_retry and auth_retries == 1"
post = "state == gateway_retry and auth_retries == 2"
reason = "Limit gateway timeout retries from 2 to 1"
```

Run the payment allowance check (and confirm that mixing in a weakened approval guard is still caught):

```bash
set -e
cd "${XIRYU_HOME:?set XIRYU_HOME to the checkout}"
x=xiryu-forge-rs/target/release/xiryu
old=examples/api/payment_v2_design.dsl
allow=examples/api/payment_diff_allow.toml
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
sed -e 's/auth_retries < 2/auth_retries < 1/' -e 's/auth_retries > 2/auth_retries > 1/' "$old" > "$tmp/both.dsl"
sed 's/when risk_passed and gateway_authed/when risk_passed/' "$tmp/both.dsl" > "$tmp/weakened.dsl"
# Only the declared 2nd-retry removal is present -> ALLOWED (exit 0, DRAT-certified)
"$x" diff --domain workflow --allow "$allow" "$old" "$tmp/both.dsl"
# Mixing in weakened approval -> ADDED (exit 1) with concrete witness on complete_authorization
"$x" diff --domain workflow --allow "$allow" "$old" "$tmp/weakened.dsl" || test "$?" = 1
```

### Allowance rules and evaluation contract

Each `[[allow]]` entry requires all four behavioral fields (`direction`, `action`, `pre`, `post`)
and optional `id` and `reason` (unknown keys, empty `allow`, or duplicate `id`s exit 2):

- **`direction`**:
  - `"removed"` (alias `"old-only"`): legal step exists only in `old` (`new` has no legal successor for `(s, action)`).
  - `"added"` (alias `"new-only"`): legal step exists only in `new` (`old` has no legal successor for `(s, action)`).
  - Opposite-direction differences are never exempted. `CHANGED` steps (both sides enable the action with different post-states) and step-0 initial-state differences are never exempted by `--allow`.
- **`action`**: exact expanded action label present in the models (unknown action names exit 2). Other actions are never exempted.
- **`pre`**: declarative state expression (no `next.`, no `unchanged(...)`) evaluated on the **common pre-divergence state** (shared identically by both `old` and `new`, and validated to lower identically in both models).
- **`post`**: declarative state expression (no `next.`, no `unchanged(...)`) evaluated strictly on the **diverging version's post-state**:
  - `old`'s post-state (`post@old`) for `"removed"` / `"old-only"`;
  - `new`'s post-state (`post@new`) for `"added"` / `"new-only"`.

### Scope, soundness, and what remains unchecked

- **Never modifies model `assume`**: allowances filter only out-of-scope difference checks; neither model's `assume`/`rule` declarations are altered, so violation paths on other edges are never erased.
- **Does not stop on the first allowed divergence**: when a step matches an allowance, search records the match and continues exploring every other action and every other common reachable state.
- **Post-allowance continuations are unchecked**: comparison targets the **first** difference arising from a common execution prefix. States or differences reachable **only** after taking an allowed diverged step are outside the common-prefix graph and are **not checked** (stated verbatim in `scope`). If a state is also reachable through another common prefix, differences from it are still caught.
- **DRAT certification by `xiryu-kernel`**:
  - On complete closure (within 4,096 common states), `diff --allow` certifies 4 DRAT obligations (`InitDiff`, `ClosureInit`, `ClosureStep`, `OutOfScopeDiff`) with `xiryu-kernel` proving that no finite common prefix of any length leads to a disallowed first divergence.
  - On a `--depth N` cutoff (up to depth 128), `diff --allow` still certifies `InitDiff` and `BoundedOutOfScopeDiff(1..=N)` via `xiryu-kernel`, while returning `INCOMPLETE` (exit 3) to distinguish the search cutoff from closure.
  - On a `--max-states` cutoff, `kernel_proof.status` is `NOT_RUN` and the command returns `INCOMPLETE` (exit 3).
  - If `xiryu-kernel` rejects any DRAT proof (during 1-step TV or out-of-scope certification), the command returns `REJECTED` (exit 4).
- **Unused allowances**: if an allowance rule never matched any explored common-prefix divergence (for example, identical models, unreachable `pre`, wrong `direction`/`post`, or a `--depth` cutoff before the divergence), it is listed in `unused_allowances` and printed on `[xiryu] Unused allowances (never matched): ...`. Do not treat an unused allowance as confirmation that the intended change took effect.
- **Declaration changes are not approved**: changes to `requirements` (e.g., deleted `forbid`), `assumptions`, `fairness`, `mode`, or `horizon` live outside action-sequence comparison. They are always listed in `changes` (with `assumptions` reported explicitly) and flagged as not approved by `--allow`.
- **Never auto-widen allowances**: when `diff --allow` reports a disallowed witness, investigate whether the change is a regression or genuinely intended; do not blindly broaden `pre`/`post` or add wildcards to make exit 0 pass.

## Comparison contract

Supply one declarative template or TOML file. Both inputs need the same
ordered state declarations, value domains and unique expanded action labels.
Action declaration order is immaterial. Matching a different action with the
same effect would hide an operation loss. Mismatched schemas, actionless
models, empty legal initial sets, or multiple legal successors encountered
for one state and label give an error. A witness or cutoff may precede a
nondeterministic branch. Neither certifies global determinism.

Trace replay accepts both domain and internal names. Avoid collisions such
as actions `go` and `act_go` in the protocol domain. The checker rejects
ambiguous action names, variable names and values within a single enum
before exploration (exit 2).

The checker validates each translation using one-step DRAT obligations,
including transitions even when a model declares `steps 0`.
It enumerates all initial states satisfying assumptions and compares the
sets at step 0. Then it explores common reachable states breadth first,
comparing enabled labels and full successor valuations, including frames,
transition constraints and post-state assumptions. At a common state the
future choices depend only on that state, so the first path to it suffices.
Each disallowed witness is replayed on both translated models. The other side
must reject the final step. Unreachable local changes do not count.

| Exit | Status | Meaning |
| --- | --- | --- |
| 0 | `MATCH` | Complete exploration found no finite named execution difference (with `--allow`: also DRAT-certified; every allowance was unused). |
| 0 | `ALLOWED` | With `--allow`: >= 1 declared allowance matched and complete exploration + DRAT proof found zero out-of-scope first divergences (post-allowance continuations and declaration changes remain unchecked). |
| 1 | `REMOVED` / `ADDED` | A disallowed legal initial state or named step exists only on the old / new side. |
| 1 | `CHANGED` | The same action at a common state leads to two different states. Both traces are shown. Never exempted by `--allow`. |
| 1 | `OLD_ONLY_ACCEPTED` / `NEW_ONLY_ACCEPTED` | Dual-domain only: syntax/lowering acceptance differs so only one declarative schema accepts `SPEC` (with 1-step TV passing on the accepted side). |
| 2 | `BOTH_REJECTED` / `TV_FAILED` / `INCOMPARABLE` | Dual-domain structured stdout outcomes (empty stderr): both schemas rejected `SPEC`, translation validation / replay / certification failed (`DOMAIN MISMATCH`), or state declarations/labels/determinism/initial sets could not be aligned. Never reported as `MATCH`. |
| 2 | Error on stderr (`[xiryu] ERROR:` / `[xiryu] SPEC ERROR:`) | Invalid CLI arguments, invalid schema or `--allow` file, Python DSFL passed to declarative diff, or tool/parse error without dual-domain classification. Empty stdout; no verdict. |
| 3 | `INCOMPLETE` | A depth boundary or state budget stopped exploration. No complete match/allowed claim. |
| 4 | `REJECTED` | `xiryu-kernel` rejected a DRAT proof (1-step TV or out-of-scope certification). No verdict. |

The default is exploration to closure with 50,000 states. `--max-states`
also caps each candidate enumeration before post-state filtering.
`--depth N` counts actions from initialization, independently of either
specification's horizon. A depth cutoff rules out differences through N
steps. A budget cutoff can interrupt a layer earlier.

`--json` emits one `xiryu-diff/v1` object with `schema`, `status`, `detail`,
`scope`, `evidence`, `changes`, `step`, `old_trace`, `new_trace`, `bounds`,
`assumptions`, `kernel_proof`, `allowances`, `unused_allowances`,
`old_spec_sha256`, `new_spec_sha256`, `affected_actions`, `affected_vars`,
`affected_properties`, and `code_refs` (merged non-URL `#: src:` annotations
from both sides, sorted and deduplicated). `code_refs` are author-declared
references, not proof that code matches the model. For declarative specs with
`sequence` blocks, changing a sequence step also includes its implicit
`<sequence>.pc` variable in `affected_vars` (even when the DSL does not
explicitly assign `<sequence>.pc`). When an action's `modified` list is empty
(such as native Tier 2 `sql_migration` actions), `diff` also derives written
variables from lowered action effects (`next.*` references, excluding
`unchanged(...)` frame clauses), so `affected_vars` includes variables written
by changed actions even when they do not differ in the final witness state. Absent witnesses and their
step are null. Each trace starts with a full
`state`, then records `action` and resulting `state` using domain labels.
For another domain supply its own observation map when replaying JSONL.

## Comparing old vs new declarative DSFL definitions (`--old-domain` / `--new-domain`)

Before releasing a declarative `domain.toml` change, keep `SPEC` fixed and compare how the old and new schema definitions interpret it:

```bash
xiryu diff --old-domain OLD_DOMAIN_OR_TOML --new-domain NEW_DOMAIN_OR_TOML [--allow FILE] [--depth N] [--max-states N] [--json] SPEC
```

Runnable example comparing a tightened `[exprs.guard_ok]` macro (`n < 2` -> `n < 1`):

```bash
tmp=$(mktemp -d)
cat >"$tmp/old.toml" <<'EOF'
[domain]
name = "d_old"
extends = "protocol"
[exprs.guard_ok]
expr = "n < 2"
EOF
cat >"$tmp/new.toml" <<'EOF'
[domain]
name = "d_new"
extends = "protocol"
[exprs.guard_ok]
expr = "n < 1"
EOF
cat >"$tmp/spec.dsl" <<'EOF'
mode bmc
steps 3
int n 0..3
init n == 0
action step: guard_ok => next.n == n + 1
forbid false
EOF
xiryu diff --old-domain "$tmp/old.toml" --new-domain "$tmp/new.toml" --json "$tmp/spec.dsl"
```

- **Independent loading & 1-step DRAT TV**: Each domain loads its own schema, parses `SPEC`, emits Path A `.xry` + Path B semantics independently, and runs `validate_translation_for` (`TvScope::IncludeTransitions`).
- **Acceptance & comparison statuses**:
  - `MATCH` (`0`) / `ALLOWED` (`0`) / `REMOVED` | `ADDED` | `CHANGED` (`1`) / `INCOMPLETE` (`3`): when both schemas accept `SPEC` with aligned state declarations and operation labels, runs the same finite execution search, witness replay, and `--allow` DRAT certification as single-domain `diff`.
  - `OLD_ONLY_ACCEPTED` (`1`) / `NEW_ONLY_ACCEPTED` (`1`): syntax/lowering acceptance changed so only one schema accepts `SPEC` cleanly (with TV passing on the accepted side).
  - `BOTH_REJECTED` (`2`): neither schema accepts `SPEC` (emitted on stdout, empty stderr).
  - `TV_FAILED` (`2`): 1-step translation validation failed on either/both schemas, explicit witness replay hit `DOMAIN MISMATCH`, or DRAT out-of-scope certification contradicted explicit search (emitted on stdout, empty stderr).
  - `INCOMPARABLE` (`2`): both passed TV, but state declarations, value domains, operation label sets, action presence (`diff requires named operations`), replay alias uniqueness (action/variable/enum value), empty legal initial sets, or determinism assumptions could not be aligned (emitted on stdout with `comparable: false`, empty stderr; never reported as `MATCH`).
  - `REJECTED` (`4`): `xiryu-kernel` rejected a DRAT proof.
- **`--allow` in dual-domain mode**: `--allow` file existence, size limits, UTF-8, TOML syntax, and `xiryu-diff-allow/v1` structure/key/ID checks run upfront before loading either domain (invalid `--allow` files exit `2` on stderr even on early exits such as `OLD_ONLY_ACCEPTED`). Once both schemas align, `pre` expressions must lower identically under both `old` and `new` schema contexts (divergent macro expansions exit `2`), while `post` lowers under `old` schema for `removed`/`old-only` and `new` schema for `added`/`new-only`.
- **`--json` (`xiryu-diff/v1`)**: Dual-domain runs add `"domain_comparison": { old_domain, new_domain, old_schema_name, new_schema_name, spec, old_status, new_status, old_error, new_error, comparable }` without altering single-domain output. Allowed values for `old_status` / `new_status` are `"accepted"`, `"rejected"`, `"tv_failed"`, `"tv_rejected"`, or `"error"` (when paired with `"tv_rejected"` on the other side); `comparable` is `true` (comparable), `false` (incomparable), or `null` (acceptance/TV failure prior to model alignment or replay/certification mismatch).
- **What remains unchecked**: Property (`forbid`, `eventually`, `always_eventually`) and fairness equivalence remain explicitly unchecked (`scope` always states `"Property and fairness equivalence unchecked"`). Cutoffs (`INCOMPLETE`) and non-alignable interpretations (`INCOMPARABLE`, `TV_FAILED`, `BOTH_REJECTED`) never count as behavior matches.

Always report `changes`, `bounds`, `assumptions`, `kernel_proof`, and
`unused_allowances`. `changes` lists structural differences in parsed
requirements, assumptions, fairness, mode and horizon. Assumptions also
restrict the compared histories. Properties and fairness do not filter
finite steps. Without `--allow`, a `MATCH` carries no diff certificate;
with `--allow`, check `kernel_proof.status == "ACCEPTED"` and `bounds.complete == true`
before claiming closure, and remember that post-allowance paths, requirements,
infinite fair runs, and deployed code remain unchecked. Check each model
separately for safety and liveness.

## Cross-checking contract drift with `codegraphen` (optional)

When `codegraphen` is installed and indexes the repository's language (with
`.dsl` / `.aflow` / `.sqlm` listed under `[spec] extensions` in
`.codegraphen.toml`), feed `xiryu`'s JSON reports directly into `codegraphen`
to flag unmodeled side-effect boundaries, stale verification evidence, and
asymmetric code-vs-spec changes (without adding any dependency to `xiryu`):

```bash
# Step 1: check + structured evidence (spec_sha256, scope_kind, bound_steps, kernel_certified, code_refs)
xiryu check --domain workflow --json --evidence spec.dsl > /tmp/check.json
codegraphen evidence --action ingest --format xiryu --path /tmp/check.json
codegraphen audit --check-test-coverage

# Step 2: spec diff + affected declarations and code_refs
xiryu diff --domain workflow --json old.dsl new.dsl > /tmp/diff.json
codegraphen evidence --action ingest --format xiryu --path /tmp/diff.json
codegraphen diff-impact --git-diff
```

- `code_refs` are extracted from non-URL `#: src:` annotations and are
  author-declared hints, not proof that the code matches the model.
- Ingested `xiryu` evidence remains unreviewed (`ReviewStatus::Unreviewed`);
  check `scope_kind`, `scope`, and `unmodeled` verbatim before relying on it.
- See [docs/evidence-bridge.en.md](../../../docs/evidence-bridge.en.md) for the
  lossless `xiryu-evidence/v1` / `xiryu-contract-evidence/v1` / `xiryu-diff/v1`
  bridge contract, fail-closed rules, and `codegraphen 0.17.0` caveats (`sync`
  before `ingest`; `grounding` is accepted exit `0` but silently dropped by
  `codegraphen 0.17.0` — along with `exit_code`, `meta_status`, `conformance_status`,
  `extracted_source_status`, plugin metadata, `shared_frontend`, `stages`, and
  `assumptions[]`; `diff_status`/`judgment_status`/`trace_check_status` are kept
  when non-null strings and `status` is normalized; retain the original envelope
  if needed, tracked in `CAPHTECH/codegraphen#1`).
- When `codegraphen` is unavailable or the target language is unsupported
  (for example Elixir), fall back to a manual boundary inventory or the
  existing `project-adapter` workflow.

For a finite database design, see the [relational frontend](../../../examples/design_debt/README.md#relational). Run `python3 -B examples/design_debt/relational/test_relational.py -v` from a built checkout after reviewing both unsandboxed Tier 2 commands. Compare action effects with an independent oracle even after one-step translation validation. Two paths can share the same misunderstanding. See the example for SQLite comparisons, rollout choices and rollback limits.

When operation order affects future choices, compare [two grant histories](../../../examples/design_debt/README.md#futures) with `check` and `capability --req`. The observed loss is conditional on the modeled history. Cost and regret estimates are separate assumptions.
