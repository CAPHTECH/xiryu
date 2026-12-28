# Concurrent trace refinement (linearizability) with `xiryu trace refine --concurrent`

```sh
xiryu trace refine --concurrent --jsonl examples/trace_refine/counter.xry examples/trace_refine/obs_counter.toml examples/trace_refine/counter_linearizable.jsonl   # CONFORMS (linearized), exit 0
xiryu trace refine --concurrent --jsonl examples/trace_refine/counter.xry examples/trace_refine/obs_counter.toml examples/trace_refine/counter_lost_update.jsonl    # NON_LINEARIZABLE, exit 1
xiryu trace refine --concurrent --jsonl --emit-certificate certs/ SPEC.xry obs.toml history.jsonl
```

This is Phase 3 of issue #29. [Serial `trace refine`](trace-refinement.en.md) needs one snapshot per step in one order. When an implementation serves requests concurrently, a log only shows overlapping operation intervals, and a full snapshot cannot be taken while requests are in flight. `--concurrent` checks such a history for **linearizability** against the `.xry` spec: is there one serial order of the operations that respects real time and that the spec explains?

**Assurance.** A pass is `CONFORMS (linearized)`: the observed histories are linearizable. It is not a proof: other runs and other interleavings are not covered, and the spec's own properties must be proved with `check` (refinement transitivity, as for serial traces). Since Issue #457 Step 3, `trace refine --concurrent` runs natively in Rust (`xiryu-forge-rs`; `xiryu-forge/trace_concurrent.py` is retained as the parity reference). CaDiCaL and `xiryu-kernel` run only for `--emit-certificate`.

## History input

JSON `{"history": [record, ...]}` or, with `--jsonl`, one record per line. The same strict JSON rules as serial traces apply (duplicate keys, `NaN`, unknown keys and lone surrogates are errors, exit 2). Records are sorted by their sequence numbers, so the file order does not matter. There are two kinds:

| Record | Keys | Meaning |
| :--- | :--- | :--- |
| snapshot | `seq`, `state` | a quiescent snapshot of the implementation state (projected by `[map]` like a serial step) taken at logical time `seq` |
| operation | `action`, `start_seq`, `end_seq`, optional `outcome`, `args`, `response`, `id` | one request: `action` names the abstract action it performs, `[start_seq, end_seq]` is its interval (invocation and response), `outcome` is `applied` (default) / `rejected` / `error` as in serial traces, `args` / `response` are raw JSON projected by `[op.ACTION]`, `id` (a string; default `#N` with N the record's index in the file, so only this default depends on the file order) names it in reports |

Sequence numbers are **logical**: non-negative integers from one monotone counter at a single observation point (a test harness, a proxy, a database sequence). Do not use wall-clock timestamps of several machines. Fail-closed rules (exit 2, no verdict):

- every number is used once (an invocation, a response and a snapshot each take their own number), and `end_seq > start_seq`;
- an operation without `start_seq` / `end_seq` (an incomplete or pending operation) is not supported;
- there must be a snapshot before every operation (the initial snapshot);
- a snapshot must be **quiescent**: no operation interval contains its `seq`;
- the `action` must be declared in the spec, and `id`s must be unique;
- at most 24 operations may be pending at the same time (`limits.max_concurrency`).

A serial trace given to `--concurrent`, or a concurrent history given without it, is an error (exit 2): the serial format rejects the interval keys, so an unordered interval log cannot be checked as if it were serial.

## `obs.toml` for operations: `[op.ACTION]`

`--concurrent` uses the same `obs.toml` (`[map]`, `hidden`, `ignore`, `unmapped_fields`) for snapshots and adds one optional table per action:

```toml
[op.inc]
post = { ctr = "$.response.value" }       # abstract state right after the operation's linearization point
pre = { ctr = "$.args.expected" }         # abstract state right before it
rejected = { closed = '$.response.error == "closed"' }   # state at a rejected operation (unchanged)
ignore = ["$.response.request_id"]        # operation JSON deliberately not projected
```

Expressions are the projection language of serial traces, evaluated on the operation document `{"args": ..., "response": ...}` (only the keys the record has). Each entry constrains one abstract variable (mapped or `hidden`); the value goes through the same fail-closed typing (`MAP_NOT_TOTAL` for an out-of-range int or unknown enum value, exit 5; undefined path or type error, exit 2). `pre` / `post` apply to `applied` operations, `rejected` to `rejected` ones. With `unmapped_fields = "reject"` (the default), every JSON value of an operation's `args` / `response` must be read by its applicable entries or covered by the table's `ignore` (`UNMAPPED_FIELD`, exit 5); an operation with neither `args` nor `response` has nothing to check (an `args` / `response` that is present but `null` or `{}` is a value like any other and must be read or ignored). So an applied `inc` whose `post` reads `$.response.value` must carry a response (exit 2 otherwise), and a response body nobody projects is reported instead of silently dropped.

`partition_by`, ghost variables and `rank` are not supported with `--concurrent` (exit 2): ghosts and `StutterDecreases` need consecutive snapshots, which a concurrent history does not have. `--domain` and `--check-properties` are also refused (exit 2). The soundness audit (`obs_audit`, `--strict-obs`) runs as for serial traces and additionally flags an `[op.*]` entry that reads no JSON value (`CONSTANT_PROJECTION`) or an all-wildcard `ignore` (`BROAD_IGNORE`); the JSON leaves of operations' `args` / `response` are counted in `obs_audit.leaf_values` together with the snapshots' leaves, so an `[op.*] ignore` that drops more values than the mappings read also gives `EXCESSIVE_IGNORE`.

## Semantics

A history is linearizable when there is a total order of its operations such that:

1. **Real time**: if `end_seq(j) < start_seq(i)`, then j comes before i. Overlapping operations may be ordered either way.
2. **Snapshots**: every operation that ended before a snapshot's `seq` comes before it, every later one after it; at that point the abstract state agrees with the snapshot's projection.
3. **Replay**: starting from an abstract state consistent with the first snapshot (and `init`, unless `--no-check-init`), each `applied` operation fires its action (guard, effect with the automatic frame, `trans`, `assume` / `rule`) and satisfies its `pre` / `post` projections; each `rejected` operation leaves the state unchanged, its action's guard is false there, and its `rejected` projection holds. `error` is an immediate violation (`OUTCOME_ERROR`).

Only operations change the abstract state: internal steps (timers, background jobs) must be recorded as operations too, otherwise a state change between two snapshots with no operation in between is `NON_LINEARIZABLE`. `hidden` variables are tracked as a belief set, as in serial traces, across snapshots.

The verdict therefore covers what the history shows: two increments that both answer `1` and leave the counter at `1` (a lost update) have no admissible order. The same two increments without responses and without a final snapshot are linearizable, because nothing observed rules it out.

## Search, complexity and budget

Quiescent snapshots split the history into independent segments; the operations between two snapshots form one segment, which starts from the belief set left by the previous one. Each segment is searched breadth-first over (set of linearized operations, abstract state), with memoisation (the Wing–Gong / Lowe approach): an operation can be placed next when every operation that ended before it started is already placed. The sets that occur are down-sets of the interval order, so their number is at most about `2k · 2^w` for a segment with k operations and at most w pending at once, and each is expanded with at most w candidates: the work is `O(k · 2^w · w · |S|)` successor checks, where `|S|` is the number of abstract states reachable in the segment (successor sets are cached per action and state).

Bounds (exit 2, no verdict, never `CONFORMS`):

| Limit | Value | Report |
| :--- | :--- | :--- |
| operations pending at once (w) | 24 | `limits.max_concurrency` |
| search work per history (expansions plus successor candidates) | 2,000,000 | `limits.work_budget`; `search_steps` per history |
| assignments of the variables one action writes | 65,536 | `limits.max_successor_assignments` |
| clauses of a certificate CNF | 5,000,000 | (`--emit-certificate` only) |

## Verdicts and the linearization witness

| Status | Exit | When |
| :--- | :--- | :--- |
| `CONFORMS` (`"linearizability": "linearized"`) | 0 | every history is linearizable |
| `NON_LINEARIZABLE` | 1 | `NO_LINEARIZATION`: some segment has no admissible order (`failed_event.kind = "segment"`), or no admissible order ends in the following snapshot's state, or two snapshots without operations between them differ (`"snapshot"`) |
| `REFINEMENT_VIOLATED` | 1 | `INIT_VIOLATED` (first snapshot), `ASSUME_VIOLATED` (a snapshot violates `assume` / `rule`), `OUTCOME_ERROR` (a segment has an `error` operation) |
| `COVERAGE_INSUFFICIENT` | 3 | `--require-action-coverage` and some action is never applied in a linearizable history |
| `REJECTED` | 4 | `xiryu-kernel` rejected a DRAT proof for `--emit-certificate` (all certificate writes are deferred across the batch, so zero files are written) |
| `INVALID_TRACE` | 5 | `MAP_NOT_TOTAL` / `UNMAPPED_FIELD` (snapshot or operation projection) |
| error | 2 | see above; no report |

Across histories, `INVALID_TRACE` takes precedence, then `REJECTED`, then `REFINEMENT_VIOLATED`, then `NON_LINEARIZABLE`, then coverage. Events are checked in sequence order and the first failing event decides a history's status.

For a linearizable history the report gives `linearization` (the operations in order, with `id`, `action`, `outcome` and interval) and `linearization_states` (abstract states before the first and after each operation). The order is chosen backwards so that the states of consecutive segments agree, and it is then **replayed** by a separate checker that reads only the raw intervals, the projections and the spec (real-time order, snapshot positions and states, `init`, `assume` / `rule`, every action step); if the replay disagrees the run stops with exit 2 (internal disagreement) instead of reporting `CONFORMS`. For a failing segment, `diagnostic.longest_partial_linearization` shows how far an admissible order got and `not_placeable` lists every operation left after it (including ones only waiting for real-time predecessors); they are hints, not part of the verdict.

## Non-linearizability certificate (`--emit-certificate DIR`)

For a `NON_LINEARIZABLE` history (and for `INIT_VIOLATED` / `ASSUME_VIOLATED`), `--emit-certificate DIR` writes `DIR/traceN.cnf` and `DIR/traceN.drat` (N is the history's position in `traces`). The CNF encodes the failing prefix (the events up to and including the failing one, `prefix_events`):

- state variables `s_0 .. s_N` (N operations in the prefix) with the spec's atom layout, every `s_p` satisfying the domain and rule constraints, `s_0` satisfying `init` (unless `--no-check-init`), and every snapshot fixing the mapped variables of the state at its position;
- for each operation i and position p of its segment, a variable `x[i][p]` ("i is linearized p-th"): each operation takes exactly one position and each position exactly one operation of the segment (positions that real time already excludes, before the number of operations that must precede i or after those that must follow it, are left out); real time is kept by `x[i][p] ∧ x[j][q] → false` for `end_seq(j) < start_seq(i)` and `q ≥ p`;
- `x[i][p]` implies the step `s_{p-1} → s_p` of operation i: guard, effect, `trans` and its `pre` / `post` values for an applied operation; guard false, unchanged state and its `rejected` values for a rejected one.

CaDiCaL refutes it, and the files are written only after `xiryu-kernel` accepted the DRAT proof for exactly these CNF bytes (the same route as serial `--emit-certificate`). As a cross-check, the prefix that is one event shorter must be satisfiable, and its model (the order read from `x`, the states from `s`) must replay as a linearization under the replay checker above; any disagreement or solver error exits 2, a proof refused by `xiryu-kernel` exits 4 (`REJECTED`), and all certificate writes are deferred across the batch so zero files are written if any history fails certification or errors. The cross-check guards the encoding of the shorter prefix against over-constraint; it does not separately test the failing event's own clauses (the explicit search and the encoder would have to be wrong in the same direction). Re-check with `xiryu-kernel DIR/trace0.cnf DIR/trace0.drat`.

Trust: the kernel checks the proof; the history parsing, the projection and the CNF encoding are untrusted Rust (`xiryu-forge-rs`). The CNF and the explicit search are compared on random small histories in `tests/test_trace_concurrent.py` (`EncodingDifferentialTest`: the CNF is satisfiable exactly when the search finds an order). `OUTCOME_ERROR` gets `"status": "NOT_APPLICABLE"`, and `INVALID_TRACE` histories get no certificate. Without `--emit-certificate`, `NON_LINEARIZABLE` is the explicit search's verdict.

## Report

`--json-out PATH` / `--json` write the `xiryu-trace-refine/v1` report with `"mode": "concurrent"`: `status`, `exit_code`, `linearizability`, `assurance`, `limits`, `assurance_warnings`, `premises` (as for serial traces; `max_abstract_depth_upper_bound` is the largest number of applied operations of a linearizable history, compared with `steps` of a `mode bmc` spec for `BMC_BOUND_EXCEEDED`; `UNCHECKED_START` under `--no-check-init`), `obs_audit`, `coverage` (`actions_covered` = applied in some linearizable history, `actions_rejected`, `applied_operations`, `rejected_operations`, `overlapping_action_pairs` = action pairs whose operations overlapped in time), `traces` (per history: `operations`, `snapshots`, `segments`, `max_concurrency`, `search_steps`, `status`, `reason_code`, `linearization`, `failed_event`, `failing_prefix_events`, `diagnostic`, `certificate`), `scope` and `unmodeled`.

## Capturing concurrent histories

- Take `start_seq` when the request enters the system under test and `end_seq` when its response leaves, from one counter at the same point (for example an atomic counter in the test harness or the proxy that forwards every request).
- Record every operation that can change the projected state, including background jobs, as operations.
- Take snapshots only when no request is in flight (start, end, and any barrier in between), with the torn-read-free patterns of [serial traces](trace-refinement.en.md#capturing-snapshots-without-torn-reads).
- Put what the response says about the state into `[op.ACTION]` (`post` for the value after the operation, `pre` for a compare-and-set expectation): without responses or snapshots, few histories can be refuted.

### Outboxes and queues

Model each observable transition as its own action. For example, an enqueue can commit an outbox row
before any consumer sees the message. Give enqueue its own interval, ending at the acknowledgement.
Record the worker's processing attempt separately. Give each retry a new operation ID and model
duplicate suppression explicitly, so a repeated delivery can leave the business state unchanged.
Carry the message key in the projected data if the model needs to correlate attempts.

Use one counter for the producer and workers. A possible history has an initial snapshot at 0,
enqueue at [1, 2], processing at [3, 4], a retry at [5, 6], duplicate suppression at [7, 8]
and a snapshot at 9. Capture the last snapshot only after all workers have stopped changing the
projected state. If the producer and workers run concurrently, keep the observed overlaps.

## Scope decisions (#80)

- Keep rejecting incomplete intervals. A missing response leaves the outcome unknown, so dropping
  the operation or assuming success could change which histories conform.
- Keep one history per check. Partitioning needs a rule that establishes independence between entities.
  Ghost updates and `rank` need consecutive states in a specified order. Concurrent `.dsl` support
  would also need agreed projection and certificate rules.
- Keep reporting the observed `overlapping_action_pairs`. A `structure` conflict describes what can happen
  in a model state. An observed interval overlap does not establish that the actions ran in that state.
  Dividing the two sets' sizes would give a misleading coverage percentage.

`--check-properties` remains unsupported. The CNF solver runs only for certificates.
