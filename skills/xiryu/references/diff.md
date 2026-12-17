# Find a changed execution between declarative versions

Use `xiryu diff --domain D [--depth N] [--max-states N] [--json] OLD NEW`
to discover one shortest finite history that distinguishes two versions.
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
Each witness is replayed on both translated models. The other side must
reject the final step. Unreachable local changes do not count.

| Exit | Status | Meaning |
| --- | --- | --- |
| 0 | `MATCH` | Complete explicit search found the same finite named histories. |
| 1 | `REMOVED` / `ADDED` | A legal initial state or named step exists only on the old / new side. |
| 1 | `CHANGED` | The same action at a common state leads to two different states. Both traces are shown. |
| 2 | Error on stderr | Invalid input, unsupported correspondence, tool or validation failure. No verdict. |
| 3 | `INCOMPLETE` | A depth boundary or state budget stopped exploration. No complete match claim. |

The default is exploration to closure with 50,000 states. `--max-states`
also caps each candidate enumeration before post-state filtering.
`--depth N` counts actions from initialization, independently of either
specification's horizon. A depth cutoff rules out differences through N
steps. A budget cutoff can interrupt a layer earlier.

`--json` emits one `xiryu-diff/v1` object with `schema`, `status`, `detail`,
`scope`, `evidence`, `changes`, `step`, `old_trace` and `new_trace`.
Absent witnesses and their step are null. Each trace starts with a full
`state`, then records `action` and resulting `state` using domain labels.
For another domain supply its own observation map when replaying JSONL.

Always report `changes`. It lists structural differences in parsed
requirements, assumptions, fairness, mode and horizon. Assumptions also
restrict the compared histories. Properties and fairness do not filter
finite steps. A match carries no certificate for the comparison, no
equivalence guarantee for requirements or infinite fair runs and no claim
about deployed code. Check each model separately for safety and liveness.
