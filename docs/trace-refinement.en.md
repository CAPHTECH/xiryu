# Serial trace refinement with `xiryu trace refine`

```sh
xiryu trace refine examples/trace_refine/approval.xry examples/trace_refine/obs.toml examples/trace_refine/good.json
xiryu trace refine --jsonl --json-out report.json SPEC.xry obs.toml run1.jsonl run2.jsonl
xiryu trace refine --require-action-coverage SPEC.xry obs.toml traces/*.json
xiryu trace refine --domain state_machine --jsonl examples/trace_refine/approval.dsl examples/trace_refine/obs_dsl.toml examples/trace_refine/good_dsl.jsonl
xiryu trace refine --emit-certificate certs/ SPEC.xry obs.toml failing.json
xiryu trace refine --jsonl --strict-obs --check-properties examples/trace_refine/approval.xry examples/trace_refine/obs_e2e.toml examples/trace_refine/e2e_partitioned.jsonl
xiryu trace refine --json SPEC.xry obs.toml run.json     # one compact JSON line for agents
```

`trace refine` checks that traces recorded from an implementation (raw JSON snapshots, one per step) refine an abstract `.xry` spec. It is the dynamic counterpart of [`xiryu refine`](refinement.en.md): instead of a design spec, the lower level is a finite set of observed runs, and instead of `map.txt`, a projection `obs.toml` maps each raw JSON snapshot to the abstract variables. This is Phase 1 of issue #29 (serial traces; concurrent histories are checked for linearizability with `--concurrent`, see [trace-concurrent.en.md](trace-concurrent.en.md); LCOV source attestation and the stdio driver are later phases).

**Assurance.** A pass is `CONFORMS`: every given trace is explained by the spec. It is not a proof (`refine` proves `REFINES` for all design states with DRAT certificates; `trace refine` only covers the observed runs), and by default it does not check the spec's properties (`--check-properties` checks `forbid` along every explanation, see below): prove them on the spec with `check`, and use refinement transitivity (implementation trace ⊑ `.xry` ⊑ requirements) to carry them over. Since Issue #457 Steps 1 and 3, `trace refine` (both serial and `--concurrent`) runs natively in Rust (`xiryu-forge-rs`; `xiryu-forge/trace_refine.py` and `xiryu-forge/trace_concurrent.py` are retained as parity references). The checker runs CaDiCaL and `xiryu-kernel` only for a `.dsl` spec's translation validation (`--domain`) and for `--emit-certificate`.

A log that has every variable of the spec, in its names, needs no `obs.toml`: use [`trace check`](../skills/xiryu/references/trace-check.md), with `--domain` for a `.dsl`.

## Declarative `.dsl` upper spec (`--domain`)

With `--domain DOMAIN`, SPEC is a declarative `.dsl` of that declarative domain (a built-in template such as `state_machine` or `workflow`, a `domains/<name>` directory with `domain.toml`, or a `.toml` schema path). The spec goes through the same pipeline as `refine --domain`: the declarative engine emits `.xry`, and its kernel-certified 1-step translation validation must pass; `DOMAIN MISMATCH` or an incomplete validation exits 2 with no verdict (this needs CaDiCaL and `xiryu-kernel`). A Python DSFL (such as `approval_flow`) is rejected with exit 2, and so is a `mode bmc` `.dsl` with `steps 0` (its translation validation skips the step relation, which a trace needs). There is no second translator: the trace is checked against the emitted `.xry`.

`obs.toml`, the traces and the report use the `.dsl` names: `[map]` keys and `hidden` entries are the domain variable names (`state`, a flag name, `pool[0].field` for container slots; the emitted names such as `wf_state` are also accepted), enum results are the domain labels (`draft`; the emitted `st_draft` is also accepted), and a step's `action` is the transition label (`submit`; or the emitted `act_submit`). A name that would denote two different emitted names is an error, and so is mapping one variable twice under two names (exit 2). Reports print domain names and labels. `#:` annotations are read only for `.xry` specs.

## Trace input

JSON (default) `{"steps": [{"state": <any JSON>, "action": "<abstract action>" | null, "outcome": "applied" | "rejected" | "error"}, ...]}` or, with `--jsonl`, one such object per line. `state` is the raw snapshot; `action` optionally names the abstract action the implementation claims it performed (step 0 has none); `outcome` (optional, default `"applied"`) is described below. JSON is parsed strictly: duplicate keys, `NaN` / `Infinity`, unknown keys and an empty trace are errors (exit 2). Numbers with a fraction or exponent are exact decimals (no binary floating point): `0.1 + 0.2 == 0.3` is true; such numbers must have a decimal exponent within ±1000, and arithmetic that would round is an error. Several TRACE files are checked independently; at most one may be `-` (stdin).

### `outcome`: applied / rejected / error

Passive E2E logs also record requests the implementation refused. Each step may carry `outcome`:

| `outcome` | Meaning | Admissible step `s -> s'` |
| :--- | :--- | :--- |
| `applied` (default; also what a step without `outcome` means, so existing traces are unchanged) | the step happened | as in [Step semantics](#step-semantics) |
| `rejected` (for example HTTP 403 / 409, a business-rule refusal) | the request named by `action` (required) was refused | the action's guard is **false** in `s` and `s' == s` (abstract state unchanged). A valid negative step: no `StutterDecreases` obligation (`rank` may stay the same but must not increase, else `REJECTED_RANK_INCREASED`, so relabelling internal steps as rejections cannot reset the ranking; `RankNonNeg` still applies) and no `trans` |
| `error` (unexpected failure, e.g. HTTP 500) | the implementation failed | none: the trace fails at this step with `OUTCOME_ERROR` (exit 1); the snapshot is not projected |

A rejected step narrows the belief set to the states where the guard is false. If the guard holds in every belief state the reason is `REJECTION_GUARD_TRUE` (the spec would have applied the request: an over-rejecting implementation); if the guard is false somewhere but the abstract state changed, `REJECTED_STATE_CHANGED`. Step 0 must not carry `action` or an `outcome` other than `applied`; `rejected` without `action`, or any other value, is an error (exit 2). Rejected steps are never counted as action or transition coverage; they are counted as negative coverage (`coverage.rejected_steps`, `coverage.actions_rejected`: actions seen rejected in a refining trace).

This step schema (`state` + `action` + `outcome`) is the one #29 Phase 3 builds on: a concurrent operation record (`--concurrent`, [trace-concurrent.en.md](trace-concurrent.en.md)) adds an interval (`start_seq`, `end_seq`) and `args` / `response` to the same `action` / `outcome` fields, so `applied` / `rejected` keep the meaning above (applied = the spec action fired; rejected = guard false, state unchanged) and `error` stays an immediate violation.

### `partition_by`: logs with several entities

`partition_by = "$.request_id"` in `obs.toml` splits each TRACE file by the value of that path in every record's `state` (a `$.field...` path; it counts as read for `unmapped_fields`). Every record must have the key, as a string or an integer (not `null`, boolean or decimal), all of one kind; otherwise exit 2. The records of one key keep their order and are checked as one trace, reported as `FILE["key"]` with `"partition": key`. The first record of each partition is its step 0 (no `action` / `outcome`). Partitions are checked independently: interactions between entities (a cross-entity invariant, or one request changing two entities) are not checked; model such entities in one spec state instead.

### Capturing snapshots without torn reads

Each `state` must be one consistent snapshot of the entity. A snapshot assembled from several separate reads while other requests run can mix two versions (a torn read): it can make a correct implementation fail, or hide a real interleaving bug by producing a state no single version had. Capture patterns that avoid it:

- **Snapshot-isolated read**: read everything the projection needs in one database transaction at `REPEATABLE READ` / `SERIALIZABLE` (PostgreSQL, MySQL InnoDB consistent snapshot), or one `SELECT` that joins the rows, right after the request commits. Do not compose a snapshot from several API calls.
- **Database audit log / CDC at commit boundaries**: emit one record per committed transaction from an audit trigger or change-data-capture stream (the row images after the commit), keyed by the entity id for `partition_by`. The record order is the commit order of that entity.
- **Request outcome next to the snapshot**: write `action` / `outcome` from the same middleware that wraps the transaction, after it commits or rolls back, so a `rejected` record carries the unchanged post-state.
- Keep wall-clock timestamps and unrelated fields out of the projection (`ignore`), and do not reorder records by timestamps from different machines.

## `obs.toml`

```toml
schema = "xiryu-obs/v1"          # required
hidden = ["audited"]             # abstract variables the snapshot cannot show (belief tracking)
rank = "count($.jobs, not @.done)"   # optional ranking function over the concrete state (alias: "@rank")
ignore = ["$.id", "$.updated_at", "$.rows[*].ts"]   # JSON values deliberately not projected
unmapped_fields = "reject"       # default; "allow" disables the unmapped-field check

[map]                            # one entry per abstract variable that is not `hidden`
st = 'case { $.status == "DRAFT" -> draft; $.status == "PENDING" -> submitted; else -> approved }'
sod_ok = 'not is_null($.approved_by) and $.approved_by != $.requester_id'
ever_rejected = "ghost.was_rejected"
lines = "len($.lines)"

[ghost.was_rejected]             # history variable, updated across steps
type = "bool"                    # or "int" with range = [lo, hi], or "enum" with values = [...]
init = "false"                   # evaluated on step 0 (`$` only)
next = 'ghost.was_rejected or ($prev.status == "PENDING" and $.status == "DRAFT")'
```

`partition_by = "$.path"` splits multi-entity logs (see above). Every abstract variable must be either mapped or `hidden`; unknown keys, unknown variables or ghosts, malformed expressions (including invalid string escapes and nesting deeper than 64) and malformed `#:` annotations in the spec are errors (exit 2). A non-integral or non-numeric `rank` value is an error (exit 2).

### Expressions

- Literals: integers, decimals (`12.50`), double-quoted JSON strings, `true`, `false`, `null`.
- Paths: `$` is the current snapshot, `$.a.b`, `$.items[0]`, `$["key with spaces"]`. `$prev` (previous snapshot) is allowed only in ghost `next`; `@` (current element) only inside the predicate of `count` / `any` / `all` or the value expression of whole-map `object($path, value_expr[, default = expr])`. `ghost.NAME` reads a ghost (the previous value inside `next`, the current value elsewhere).
- Operators: `and`, `or`, `not` (boolean operands only, short-circuit left to right, so a type error in an operand that is not evaluated is not reported; `any`, `all` and `contains` also stop at the first decisive element), `==`, `!=` (scalars of the same kind, or `null`; comparing a string with a number, or arrays/objects, is an error), `<`, `<=`, `>`, `>=` (numbers), `+`, `-`, `*` (exact), unary `-`. Comparisons do not chain.
- Functions: `exists(path)`, `is_null(e)`, `coalesce(e1, e2, ...)` (first non-null argument, where only an argument that is itself a path may be undefined; an undefined path deeper inside an argument is still an error; all null/undefined gives `null`), `len(e)` (array, object or string), `count(arr, pred)`, `any(arr, pred)`, `all(arr, pred)`, `contains(arr, e)`, `clamp(e, lo, hi)`.
- `case { cond -> value; ...; else -> value }`: all conditions are evaluated; exactly one must hold (or none, with `else`). For an enum target a result may be a bare value name (`draft`); a string expression is also accepted if it names a declared value.

### Fail-closed projection

| Situation | Result |
| :--- | :--- |
| A path does not resolve (missing key, index out of range, field of a non-object) outside `exists` / `coalesce` | `ERROR`, exit 2 (names trace, step, item and path) |
| Type error (e.g. `len` of a number, string compared with number, non-boolean `and` operand, string for a `bool` variable) | `ERROR`, exit 2 |
| `case` with two true branches, or none and no `else`; int outside the declared range (no implicit saturation, use `clamp` explicitly); non-integral number for an int; string outside an enum; int ghost outside its `range` or enum ghost outside its `values`; whole-map `object($path, ...)` where `$path` is missing or not a JSON object, has any extra/unknown key outside `dom(m)` (even with `default`), misses a key in `dom(m)` without `default`, uses a non-canonical decimal key (such as `"007"`) for an integer key domain, or produces a cell value outside the cell's type/enum/range | `INVALID_TRACE` `MAP_NOT_TOTAL`, exit 5 |
| A JSON value that no mapping, ghost or `rank` expression references through a `$` path (an ordinary `$` path covers its whole subtree, whereas `object($path, expr)` covers only the leaf paths read through `@` — never unprojected sibling or nested fields; `$prev` paths do not cover the current snapshot; a JSON key named `*` is an ordinary key) and that is not under an `ignore` pattern; empty arrays/objects count as values | `INVALID_TRACE` `UNMAPPED_FIELD`, exit 5 |

Totality and exclusivity are checked on every observed snapshot, not statically for all possible JSON.

### Soundness audit and `--strict-obs`

A projection can make `CONFORMS` meaningless (for example a mapping that ignores the snapshot). Every run reports `obs_audit.findings` and repeats each warning in `assurance_warnings` (text: `[trace] Assurance warning: ...`):

| Code | Severity | When |
| :--- | :--- | :--- |
| `CONSTANT_PROJECTION` | warning | a `[map]` expression (or `rank`) reads no `$` path, directly or through a ghost whose `init` / `next` reads `$` / `$prev` (transitively): its value never depends on the implementation |
| `HIDDEN_VARIABLES` | info | lists the `hidden` variables |
| `EXCESSIVE_HIDDEN` | warning | more than half of the abstract variables are `hidden` |
| `UNMAPPED_ALLOW` | warning | `unmapped_fields = "allow"` |
| `BROAD_IGNORE` | warning | an `ignore` pattern made only of `[*]` (or `$` itself): everything at that depth is unchecked |
| `EXCESSIVE_IGNORE` | warning | over all projected snapshots, more JSON leaf values were covered only by `ignore` than were read by a mapping (`obs_audit.leaf_values` gives the counts) |

With `--strict-obs` any warning is an error (exit 2, no report): the static ones before any trace is checked (the CLI has already read the trace files), `EXCESSIVE_IGNORE` after projection. The checks are syntactic or counting heuristics: a mapping such as `$.x == $.x` is constant but is not detected, and a small `ignore` can still hide the one field that matters. They flag weakened projections for review; they do not prove a projection adequate. Keep `obs.toml` (like the requirements spec) under review and let agents change only the implementation and the tests.

## Step semantics

For each trace the checker keeps a belief set: all abstract states (values of the `hidden` variables enumerated, at most 4096 combinations) consistent with the projected observation, the spec's `assume` / `rule` constraints, and, at step 0, `init` (skipped with `--no-check-init`). A step `s -> s'` between belief states is admissible when

- the action is labelled: its guard holds in `s`, its effect (with the automatic frame) and every `trans` line hold on `(s, s')`;
- the action is not labelled: `s' == s` (abstract stutter), or some action matches as above (inferred), or, for a spec without actions, `s' != s` and `trans` holds;
- with `rank`: a step with `s' == s` additionally needs `rank` to decrease strictly (like `StutterDecreases` in `refine`, this also applies to a labelled abstract self-loop). `rank` must be `>= 0` in every state (`RankNonNeg`).

As in `refine`'s `Step` obligation, an abstract stutter need not satisfy `trans`. The next belief set is every `s'` reachable by an admissible step. When it becomes empty, the trace fails at that step: the reported prefix (`failing_prefix_length`) is the shortest prefix that cannot be explained. With no `hidden` variables the belief set has at most one state.

Reason codes: `INIT_VIOLATED`, `ASSUME_VIOLATED`, `GUARD_FALSE` (labelled action's guard is false in every belief state), `EFFECT_MISMATCH`, `NO_MATCHING_TRANSITION`, `STUTTER_NOT_DECREASING`, `RANK_NEGATIVE`, `OUTCOME_ERROR`, `REJECTION_GUARD_TRUE`, `REJECTED_STATE_CHANGED`, `REJECTED_RANK_INCREASED` (exit 1; `FORBID_REACHED` with `--check-properties`, see below); `MAP_NOT_TOTAL`, `UNMAPPED_FIELD` (exit 5). A labelled action not declared in the spec is an error (exit 2). Belief tracking stops with exit 2 after 500000 state-pair checks per trace.

After a trace conforms, belief states and steps that lie on no complete explanation are pruned backwards; each step then reports its possible explanations (`<stutter>`, `<trans>`, `<rejected>` or action names), the unique abstract state if there is one, ghost values and `rank`. Each step also has an `internal` object, `{"action", "explanations", "certain_label"}`, with the same labels in the spec's internal names (emitted `.xry` names for a `.dsl` spec, `@a0.1` for an indexed-action instance; identical to the displayed names for a `.xry` spec without maps). It is what `trace attest` reads; a failing trace's steps carry only `internal.action`.

## Specs with `map` / `set` (Issue #119)

Serial `trace refine` (and `trace attest`, `conformance`, `distinguish`) accepts `.xry` specs and declarative `--domain` specs with `map` / `set` and indexed actions (`trace refine --concurrent` still stops with exit 2 for `.xry` maps). Inputs use public names, converted once to internal names: a step's `action` names an instance as printed (`lock(alice)`), and `[map]` keys and `hidden` entries name cells (`"locked[alice]" = 'contains($.held, "alice")'`; the key needs TOML quotes). Every cell must be mapped or `hidden`, like any other variable. An internal name (`@a0.0`, `@0.1`), an unknown key, a template name without its key (`lock`), a whole map in `hidden`, or a whole map mapped without `object(...)` is an error (exit 2). Reports (text, `--json`, `--json-out`) show public names in states, `diff`, `near_miss`, coverage, `hidden`, the obs audit and `forbid` text; the internal names appear only in each step's `internal` field.

### Whole-map JSON object projection (`object(...)`, Phase 3)

Instead of writing one `[map]` entry per cell, a 1-arg `map` / `set` (in `.xry` or declarative `--domain`, including per-field projection `"u.status"` of a 1-arg record-valued DSFL map or pool) can project a JSON object onto all cells at once ([finite-data-structures.md](proposals/finite-data-structures.md) §5.6):

```toml
[map]
locked = 'object($.locks, @)'                              # scalar values directly under $.locks[k]
status = 'object($.users, @.status)'                       # nested field per key
counts = 'object($.users, @.n, default = 0)'               # optional explicit default for missing keys
```

- **Syntax and static checks (exit 2 on failure):** `object($path, value_expr[, default = default_expr])` is allowed only at the top level of a `[map]` entry for a 1-arg `map` / `set` (or 1-arg record-map / pool field). Using `object(...)` on a scalar variable, undeclared name, multi-arg `map` / `rel`, bare record-valued map, or mixing whole-map `object(...)` with per-cell `[map]` or `hidden` entries for the same map is an `ObsError` (exit 2). The first argument must be a `$...` JSON path; `@` is allowed inside `value_expr` (not inside `default`); `default` is checked against the cell's type, enum values, and integer range.
- **Total key-domain checking (`MAP_NOT_TOTAL`, exit 5):** at runtime, `$path` must exist and be a JSON object (`dict`), else `INVALID_TRACE` (`MAP_NOT_TOTAL`, exit 5).
  - **Extra/unknown keys** outside the declared finite key domain `dom(m)` ALWAYS fail with `MAP_NOT_TOTAL` (exit 5), even when `default` is specified.
  - **Missing keys** (`k ∈ dom(m)` absent from the JSON object) fail with `MAP_NOT_TOTAL` (exit 5) unless `default = ...` was explicitly given, in which case `default_expr` supplies the value.
  - **Integer key domains** (e.g. `-1..2`) match exact canonical decimal strings (`"-1"`, `"0"`, `"1"`, `"2"`): non-canonical keys such as `"007"`, `"+1"`, or `"-0"` are rejected as unknown keys (`MAP_NOT_TOTAL`, exit 5), never silently normalized. Label key domains match literally (`"007"` and `"7"` stay distinct).
  - Each projected cell value is validated against the cell's type, enum members, and integer bounds (mismatch → `INVALID_TRACE` `MAP_NOT_TOTAL`, exit 5).
- **Read-path-only unprojected-field coverage:** unlike ordinary `$` paths (which cover their whole subtree), `object($path, value_expr)` covers **only the exact leaf paths read through `@`** (plus empty containers along those paths). For example, `locked = 'object($.locks, @)'` covers only scalar leaves at `$.locks[*]` (not nested fields if a value is an object), and `status = 'object($.users, @.status)'` covers only `$.users[*].status` — an unprojected sibling field like `$.users.alice.secret` still triggers `UNMAPPED_FIELD` (exit 5) when `unmapped_fields = "reject"`.
- **Soundness audit:** `object($.locks, @)` counts as reading `$` (no false `CONSTANT_PROJECTION` warning, so `--strict-obs` passes). Only a `default`-less `object(...)` whose `value_expr` reads neither `@`, `$`, nor an observing ghost triggers `CONSTANT_PROJECTION`.
- **Infinite / dynamic keys:** for independent entities use `partition_by`; for cross-entity properties fix a finite test domain in the spec (automatic slot assignment / `first_seen` is deferred).

### Diagnostics for agents (near miss, `--json`)

A failing trace's `diagnostic` includes `diff` (the mapped variables whose observed value changed from the previous step, `{var: [before, after]}`) and, for a failed applied step, `near_miss`: over the reported belief sample (at most 8 states), the candidate next states and the labelled action (or every action for an unlabelled step), the combination with the fewest mismatches, with `failing_guard` (guard conjuncts false in `s`), `failing_effect` (written effect conjuncts false on `(s, s')`), `frame_violations` (variables outside the effect that changed), `failing_trans`, `stutter_without_rank_decrease` and `mismatches` (their total). Conjuncts are printed in `.xry` syntax (emitted names for a `.dsl` spec; states and actions use `.dsl` names). The search stops after 20000 pairs (`"searched": "truncated"`). The near miss is a hint for the next edit; it never changes a verdict. `--json` prints the whole report as one compact JSON line on stdout instead of the text (as `trace check --json`, #26); `--json-out PATH` still writes the indented report. The report also carries `scope` / `unmodeled` like `trace check`.

## Transitivity premises (`premises`, `--check-properties`)

`CONFORMS` carries the spec's properties over to the implementation only by transitivity (implementation traces ⊑ spec, and the spec satisfies its `forbid` / `invariant`). `trace refine` does not run `check`; the report states the premises in `premises`:

- `spec_properties`: the reminder that the spec must be `xiryu check`ed (`VERIFIED`) separately; `spec_mode` and `spec_steps`.
- `max_abstract_depth_upper_bound`: over the refining traces, the number of steps that may be a non-stutter abstract step (steps explained only as a stutter or a rejection are not counted). In `mode bmc` with `steps K`, a value above K adds the warning `BMC_BOUND_EXCEEDED`: a bmc `VERIFIED` covers runs of at most K steps, so states the trace reached later are outside what was verified. `mode induction` has no such bound.
- `--check-properties` evaluates the spec's `forbid` / negated `invariant` lines (their disjunction) on the explained abstract states of each refining trace. If every complete explanation (a path through the pruned belief graph; they differ only through `hidden` variables) passes through a forbidden state, the trace is `PROPERTY_VIOLATED` (`FORBID_REACHED`, exit 1, at the first step by which every explanation has done so; `diagnostic.explanation_sample` lists explained states of that step): the spec itself allows this run, so the spec is not verified or the run is beyond its bound. If only some explanations reach a forbidden state, a `FORBID_POSSIBLE` warning is added per step. `properties_checked_on_traces` records the option, and `spec_properties` then says the check covered only these traces.
- With `--no-check-init` the traces are not established as runs from `init`: the warning `UNCHECKED_START` is added (and `premises.depth_note`), and no `BMC_BOUND_EXCEEDED` judgement is made.

## Coverage

Over the traces that conform, an action counts as covered when it is the unique explanation of some step (`actions_covered`); actions that only appear in ambiguous steps are `actions_possibly_covered`. With `--require-action-coverage`, an otherwise conforming run exits 3 (`COVERAGE_INSUFFICIENT`) unless every action is covered. The report also counts certain stutter steps and distinct abstract states / transitions.

### Transition coverage ratio

`transitions_covered / reachable_transitions` (`transition_coverage_ratio`, rounded to 4 places) relates the observed abstract transitions to all reachable ones:

- Denominator (`reachable_transitions`): the distinct pairs `(s, s')` such that `s` is reachable from `init` and an action's guard holds in `s` and its effect (with the automatic frame) and every `trans` line hold on `(s, s')` (for a spec without actions: `s' != s` and `trans`), where every state satisfies `assume` / `rule`. This is exactly the set of non-stutter steps a trace may be explained by. Reachability is unbounded (it is not cut at the spec's `steps`) and computed by explicit enumeration; `reachable_abstract_states` is also reported. An action self-loop (`s' == s`) is a transition.
- Numerator (`transitions_covered`): the observed transitions (a step whose explanation is certain and is not a stutter, between two uniquely determined abstract states, in a conforming trace) that lie in the denominator. Unlabelled steps that could also be stutters, or whose states are ambiguous because of `hidden`, are not counted, so the ratio can only under-report.
- If the enumeration needs more than 300000 candidate evaluations, nothing is invented: `reachable_transitions`, `transitions_covered` and the ratio are `null`, `reachable_transitions_note` says why, and the text report prints the observed count with `ratio unavailable`. The verdict and exit code do not depend on it.
- Self-check: with `init` checked, every observed transition must lie in the computed set; otherwise the run stops with exit 2 (internal disagreement, no verdict). With `--no-check-init` a trace may start in an unreachable state; its transitions are counted in `transitions_outside_reachable` instead of the numerator.

## Non-conformance certificate (`--emit-certificate DIR`)

When a trace is `REFINEMENT_VIOLATED` because its belief set became empty (`INIT_VIOLATED`, `ASSUME_VIOLATED`, `GUARD_FALSE`, `EFFECT_MISMATCH`, `NO_MATCHING_TRANSITION`, `STUTTER_NOT_DECREASING`, `REJECTION_GUARD_TRUE`, `REJECTED_STATE_CHANGED`; a rejected step is encoded as "guard false and `s' == s`"), `--emit-certificate DIR` writes `DIR/traceN.cnf` and `DIR/traceN.drat` (N is the trace's position in the report's `traces` list, from 0; with `partition_by` each partition is one entry). The CNF says: there are abstract states `s_0 .. s_{L-1}` (L = `failing_prefix_length`) that agree with the projected observations on every mapped variable, satisfy the spec's rules (and `init` at step 0 unless `--no-check-init`), and are linked by admissible steps (the labelled action, or for an unlabelled step a stutter or some action / `trans` step; `s' != s` where the rank does not decrease). CaDiCaL refutes it, and the files are written only after `xiryu-kernel` accepted the DRAT proof for exactly these CNF bytes. Re-check with `xiryu-kernel DIR/trace0.cnf DIR/trace0.drat` (prints `VERIFIED (UNSAT)`, exit 0).

Trust: the kernel checks the proof; the projection and the CNF encoding are untrusted frontend code. As a cross-check, the one-step-shorter prefix (which the belief tracker explained) is encoded the same way, must be satisfiable, and its model must replay as an explanation under the concrete evaluator. A kernel rejection of any DRAT proof exits `4` (`REJECTED`, unless superseded by `INVALID_TRACE` `5`) and writes **zero** certificate files; a solver/tool error or encoder/checker disagreement exits `2` and writes **zero** certificate files (all writes are deferred until every proof, the dynamic `--strict-obs` audit, and reachability checks succeed; each `.cnf`/`.drat` pair is staged exclusively with `create_new` and backed up/rolled back on rename failure, surfacing any recovery error in the diagnostic). `--json-out` (normalized before checking) and certificate destinations may not alias any input file (including symlinks, dangling symlinks, hardlinks/file identities, and recursive `include`/`extends` inputs) or each other (exit `2`). `RANK_NEGATIVE`, `REJECTED_RANK_INCREASED` (concrete rank values, no belief set involved) and `OUTCOME_ERROR` get `"status": "NOT_APPLICABLE"`; `INVALID_TRACE` traces get no certificate. The report entry (`certificate`) gives the paths (only once published), the prefix length, the CNF size and the cross-check. Without `--emit-certificate` (and without `--domain`, whose translation validation uses CaDiCaL and `xiryu-kernel`), `trace refine` runs no solver.

## `trans` lines and action names

`trace refine` evaluates `trans` with the step's action name, `refine` and `trace check` without it. The `.xry` grammar (and therefore the `.xry` emitted for a `.dsl`) cannot reference an action inside `trans` (`trans go -> ...` is an undeclared-variable error), so the three commands give the same result on every spec; nothing was changed. If a spec's `trans` ever contained an action reference, `trace refine` stops with exit 2 instead of silently diverging.

## Exit codes and report

`0` `CONFORMS`, `1` `REFINEMENT_VIOLATED` or (`--check-properties`) `PROPERTY_VIOLATED`, `2` error (no report; includes `--strict-obs` rejections), `3` `COVERAGE_INSUFFICIENT`, `4` `REJECTED` (`xiryu-kernel` rejected a DRAT proof for `--emit-certificate`), `5` `INVALID_TRACE`. Across several traces `INVALID_TRACE` takes precedence over `REJECTED`, then `REFINEMENT_VIOLATED`, then `PROPERTY_VIOLATED`, then coverage. Coverage is counted over the traces that refine the spec (`CONFORMS` and `PROPERTY_VIOLATED`). `--json-out PATH` writes the `xiryu-trace-refine/v1` report (`--json-out -` prints only the JSON).

## Not implemented

Liveness/fairness on lassos is not implemented. Concurrent (interval) histories are checked with `--concurrent` ([trace-concurrent.en.md](trace-concurrent.en.md)); without it, an interval record is an unknown key (exit 2). LCOV source attestation (Phase 2) is a separate command, [`trace attest`](source-attestation.en.md); `trace refine` itself does not read LCOV. The stdio driver is a separate command, [`xiryu conformance`](conformance-driver.en.md) (#29 Phase 4).
