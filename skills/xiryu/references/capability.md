# Checking required action sequences (`capability`) and conditional enabledness (`must_enable`)

Use `xiryu capability --domain D [--req FILE] [--capability SPEC] [--must-enable SPEC] [--depth N] [--max-states N] [--json] SPEC`
to pin **positive business requirements** directly against a single declarative DSFL model, standalone without needing an older spec version.

## When to use `capability` / `must_enable` vs `diff` vs `trace refine`

- **`capability`** (`[name:] a1 -> a2 -> ...`): checks **existential reachability of a named action sequence** from a legal initial state (`init` + `assume`/`rule`). Use it to keep required user/business flows possible (for example, "a payment must still be able to attempt a 2nd gateway retry").
- **`must_enable`** (`[name:] action when expr`): checks **universal conditional enabledness** — in **every** reachable legal state satisfying `expr`, the specified `action` must have at least one legal successor (satisfying guard, effect, auto-frames, `trans` constraints, and post-state `assume`/`rule` constraints). Strictly stronger than deadlock-freedom (`structure` `coverage` / `refine --check-deadlock-free`): another action being enabled does **not** satisfy `must_enable`.
- **`diff`** ([diff.md](diff.md)): compares **two versions** (`OLD` vs `NEW`) to discover a shortest distinguishing finite history. Use `capability` when you want standalone, version-independent positive requirements fixed in a requirement file.
- **`trace refine`**: checks whether **one recorded runtime trace** (from an implementation or log) conforms to a spec under an observation map. It validates an external execution against the model, whereas `capability` / `must_enable` check properties **of the model itself** (whether a sequence exists in the model, or whether every reachable state matching a condition enables an action).
- **`meta` / `refine`**: audit safety/liveness mutation coverage and stuttering safety refinement. Neither detects when both a guard and an upper-bound `forbid` shrink together (e.g. changing both `auth_retries < 2` and `forbid auth_retries > 2` to `1`).

> **Important (keep positive requirements independent):** Always fix required retry counts and positive capabilities as independent business requirements (e.g. in a separate `--req` file checked into version control). Never regenerate them from the current design's guards or `forbid` limits, or simultaneous guard + limit changes will silently pass.

## Payment example (catching simultaneous guard + requirement shrink standalone)

From a built checkout with CaDiCaL available, run in Bash:

```bash
set -e
cd "${XIRYU_HOME:?set XIRYU_HOME to the checkout}"
x=xiryu-forge-rs/target/release/xiryu
design=examples/api/payment_v2_design.dsl
reqs=examples/api/payment_v2_capabilities.txt

# Original design (2 retries): both fixed requirements pass (exit 0, concrete witnesses).
"$x" capability --domain workflow --req "$reqs" "$design"

# Simultaneous change: shrink BOTH guard (< 2 -> < 1) and upper bound (> 2 -> > 1).
# meta --strict and refine still exit 0, but standalone capability catches both losses (exit 1).
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
sed -e 's/auth_retries < 2/auth_retries < 1/' -e 's/auth_retries > 2/auth_retries > 1/' "$design" > "$tmp/both.dsl"
"$x" capability --domain workflow --req "$reqs" --json "$tmp/both.dsl" > "$tmp/cap.json" || test "$?" = 1
python3 -c 'import json,sys
d=json.load(sys.stdin)
assert d["status"]=="UNSATISFIED"
c, m = d["checks"]
assert c["status"]=="UNSATISFIED" and c["ground"]["failing_step"]==4
assert m["status"]=="UNSATISFIED" and m["ground"]["kind"]=="guard_false"
assert m["counterexample"][-1]["state"]["auth_retries"]==1' < "$tmp/cap.json"
```

## Requirement syntax

A `--req FILE` contains line-oriented directives (`#` starts a comment; blank lines are ignored):

```text
capability second_retry_path: submit_payment -> dispatch_async_checks -> retry_gateway_timeout -> retry_gateway_timeout
must_enable retry_available_before_limit: retry_gateway_timeout when state == gateway_retry and auth_retries < 2
```

- The `name:` prefix is optional (unnamed rules are auto-named `C1`, `C2`, ... and `M1`, `M2`, ...). Duplicate explicit names are rejected (`SPEC ERROR`, exit 2).
- Action names must match concrete domain action labels in the declarative spec (e.g. `retry_gateway_timeout`, or user-qualified `<action> by <user>` such as `create_doc by tenant_a`).
- The `when <expr>` condition of `must_enable` accepts any declarative DSFL state expression (states, flags, vars, counters, ints, enums, records, pools/queues/bags, `[exprs.*]` macros; no `next.*`, `actor`, or `unchanged(...)`) and is evaluated on both Path A and Path B.
- The same syntax works directly on the CLI via repeatable `--capability` and `--must-enable` flags (combinable with `--req`).

## Semantics, evidence, and scope

1. **Translation validation & sanity**: validates the spec via 1-step DRAT TV with transitions included (even at `steps 0`) and DRAT-checks that at least one legal initial state exists (`init` + `assume`/`rule`).
2. **`capability` (`a1 -> ... -> ak`)**: builds an exact $k$-step SAT formula from `init` forcing each action in order (including guards, effects, auto-frames, `trans`, and `assume`/`rule` at every step).
   - **SAT** (`SATISFIED`): concrete witness trace is replayed step-by-step on **both** Path A (`.xry`) and Path B (`BSemantics`).
   - **UNSAT** (`UNSATISFIED`): certified by `xiryu-kernel` DRAT proof. Binary search localizes the first failing step (`failing_step`, `failing_action`) and includes a replayed `prefix_witness` for the longest realizable prefix inside `ground` (`witness` stays `null`).
3. **`must_enable` (`action when cond`)**: explores reachable legal states via explicit BFS on Path B (supporting nondeterministic actions with multiple successors) up to `--depth` / `--max-states` (default `50000`, closure when unbounded).
   - At every reachable state satisfying `cond` (cross-checked on Path A and Path B), checks whether `action` has **at least one legal successor** (considering guard, effect, frames, `trans`, and post-state `assume`/`rule`).
   - If a legal successor exists at every reachable matching state and at least one matching state was reached (full BFS closure): **`SATISFIED`** with a concrete replayed `witness` ending in that legal step.
   - If a reachable matching state has **no** legal successor: **`UNSATISFIED`** with a concrete replayed `counterexample` path to that state plus a `xiryu-kernel` DRAT-certified `ground` distinguishing `guard_false` from `no_legal_successor` (guard held, but effect/frame/`trans`/post-state constraints blocked every successor).
   - If full BFS closure finds **0** reachable states satisfying `cond`: **`UNREACHABLE`** (exit 3), explicitly distinct from `SATISFIED`, `UNSATISFIED`, and `INCOMPLETE`.
   - If `--depth` or `--max-states` stops exploration before closure without finding a violation: **`INCOMPLETE`** (exit 3) — **never** reported as "impossible", "unreachable", or "satisfied".
   - If `xiryu-kernel` refuses any DRAT proof: **`REJECTED`** (exit 4) — **never** reported as "impossible".

| Exit | Status | Meaning |
| :---: | :--- | :--- |
| `0` | `SATISFIED` | Every `capability` and `must_enable` check succeeded with concrete replayed witness(es) (and complete reachable-state exploration for `must_enable`). |
| `1` | `UNSATISFIED` | At least one `capability` is DRAT-certified impossible or at least one `must_enable` has a reachable counterexample state with DRAT-certified no legal successor. |
| `2` | Error on stderr | Invalid CLI arguments, requirement syntax, unknown action/expression, Python DSFL, empty legal initial set, `DOMAIN MISMATCH`, or tool failure. Empty stdout. |
| `3` | `UNREACHABLE` / `INCOMPLETE` | No check was `UNSATISFIED` or `REJECTED`, but a `must_enable` condition was unreachable (`UNREACHABLE`), or search stopped at `--depth` / `--max-states` (`INCOMPLETE`). |
| `4` | `REJECTED` | `xiryu-kernel` rejected a DRAT proof; negative claims are not trusted. |

`--json` emits one compact `xiryu-capability/v1` line with `schema`, `status`, `detail`, `scope`, `evidence`, `explored_states`, `complete`, and `checks`. Each check object has `kind`, `name`, `spec`, `status`, `detail`, optional `matched_states` (for `must_enable`), `witness` (non-null only when `SATISFIED`), `counterexample` (reachable path to violating state for `UNSATISFIED` `must_enable`), and `ground` (certified explanation for `UNSATISFIED` / `UNREACHABLE` / `INCOMPLETE` / `REJECTED`).

## What remains unchecked (guarantee scope)

- Results hold **at the model level** under the spec's declared `init`, `assume`/`rule`, and transition definitions.
- **Sequence existence is not guaranteed completion**: `capability` shows that *at least one* execution path can perform the sequence; it does **not** prove the environment or scheduler will choose that path or complete the workflow (use `mode ltl_complete` with explicit fairness assumptions for liveness).
- Safety (`forbid`) and liveness (`eventually` / `always_eventually`) properties in the `.dsl` are not checked by `xiryu capability`; run `xiryu check --domain` separately.
- Real deployed code outside the model is unchecked unless paired with `trace refine` / `conformance`.

## Drive an implementation

Add `--test-paths --json` to include `test_paths` for the matching pre-states of must_enable rules.
Each entry names a rule, its exact public `before` state and the prefix plus target `actions`.
The export is limited to 100,000 total steps (error 2 above that limit). Only consume a SATISFIED report.
See [serial plans](test-plans.md) for generation, coverage, replay and the distinction between witnesses and obligations.
