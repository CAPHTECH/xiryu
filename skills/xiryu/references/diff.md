# Find a changed execution between declarative versions

Use `xiryu diff --domain D [--allow FILE] [--depth N] [--max-states N] [--json] OLD NEW`
to discover one shortest finite history that distinguishes two versions, or (with `--allow`)
to declare intended first-divergence changes and verify that no out-of-scope difference
exists along common prefixes.
Use `meta --check-properties` to audit a single version for weak requirements.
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
| 2 | Error on stderr | Invalid input, invalid `--allow` file, unsupported correspondence, tool or validation failure. No verdict. |
| 3 | `INCOMPLETE` | A depth boundary or state budget stopped exploration. No complete match/allowed claim. |
| 4 | `REJECTED` | `xiryu-kernel` rejected a DRAT proof (1-step TV or out-of-scope certification). No verdict. |

The default is exploration to closure with 50,000 states. `--max-states`
also caps each candidate enumeration before post-state filtering.
`--depth N` counts actions from initialization, independently of either
specification's horizon. A depth cutoff rules out differences through N
steps. A budget cutoff can interrupt a layer earlier.

`--json` emits one `xiryu-diff/v1` object with `schema`, `status`, `detail`,
`scope`, `evidence`, `changes`, `step`, `old_trace`, `new_trace`, `bounds`,
`assumptions`, `kernel_proof`, `allowances` and `unused_allowances`.
Absent witnesses and their step are null. Each trace starts with a full
`state`, then records `action` and resulting `state` using domain labels.
For another domain supply its own observation map when replaying JSONL.

Always report `changes`, `bounds`, `assumptions`, `kernel_proof`, and
`unused_allowances`. `changes` lists structural differences in parsed
requirements, assumptions, fairness, mode and horizon. Assumptions also
restrict the compared histories. Properties and fairness do not filter
finite steps. Without `--allow`, a `MATCH` carries no diff certificate;
with `--allow`, check `kernel_proof.status == "ACCEPTED"` and `bounds.complete == true`
before claiming closure, and remember that post-allowance paths, requirements,
infinite fair runs, and deployed code remain unchecked. Check each model
separately for safety and liveness.
