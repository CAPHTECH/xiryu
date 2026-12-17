# Patch impact experiments (#173, #174, #175, #176, #177)

See [results for #178](results.md) for measurements, failure cases and limits
of all five experiments.

Run from a checkout with CaDiCaL on PATH or set XIRYU_CADICAL. The tests use
the Rust parser and exhaustive enumeration. The example also runs the native
BMC verifier with the kernel and a single solver thread.

```sh
(cd xiryu-kernel && cargo build --release)
cd xiryu-forge-rs
cargo test --example patch_analysis
cargo run --release --example patch_analysis
```

These experiments use a small, embedded Rust model. They add no public CLI
commands. Edit `bank()` in model.rs to inspect the input. In the baseline, the
API (0) accepts protocol 1 and adds protocol 2 on update. The bank (1) replaces
protocol 1 with 2. Device 2 depends on 3 in a disjoint component. A state is
a bit mask of updated devices. Thus the run `[0, 2]` starts with no updates
and upgrades the bank first, immediately breaking the API.

Each device updates once. A mandatory edge points from consumer to supplier.
A link requires at least one common protocol. The reference propagates failures
backwards until stable, including around cycles. A compatible cycle with no
originating failure remains available. The translator enumerates incompatible
version pairs along all mandatory paths from the service and emits a Boolean
BMC spec. For these inputs, `agrees` checks every initial valuation, state pair
per action (including frames), and forbidden state after parsing. It caps the
model at eight devices because the state-pair check costs O(4^n) per action.

## Independent laws

| Premise | Transformation | Required observation |
| --- | --- | --- |
| Two disjoint groups, no shared resources | Update device 2 alone | API availability stays unchanged |
| Both endpoints share a protocol, compatibility is existential | Add protocol 3 to the API | The service stays available |
| Two deterministic updates are independently enabled and write disjoint bits | Exchange updates 0 and 2 | Final version mask and availability agree |

These requirements come from the example's domain assumptions. The test suite
also injects shared errors before both consumers see the input, including an
invented dependency, a highest-protocol-only policy and a dropped operation.
Agreement still holds on the corrupted input. The relations fail and report
the law, both original test inputs, operation sequences and observations.
Run `cargo test --example patch_analysis common_mode -- --nocapture` to inspect
them. An inapplicable pair cannot count as a pass. The exchange law says
nothing about intermediate safety.

## Projection and replay

Keep the service and its transitive suppliers. Drop other device bits and
their incident ordering edges. Exhaustively check the initial mapping,
availability equality and each full update's projection to either one
reduced step or the same reduced state. Removing hidden steps cannot make
a witness longer. A violation within depth k must therefore have a reduced
witness within k. This argument assumes fixed links, instantaneous propagation
and the single-device effects above. Dynamic dependencies, delayed failures,
shared-resource contention, fairness and liveness are outside this model.

Check the reverse direction for each reported witness by replaying from zero
with hidden bits clear. If projection or replay fails, recheck the complete
model. If that cannot decide, return an error. The second fixture adds a
hidden prerequisite. The shorter witness fails replay, so the full model
supplies `[0, 4, 6]`. The third fixture enforces API before bank and is safe.

Compare the same depth (4) and machine for both variants. The first fixture
has 16 versus 4 possible valuations and 37 variables / 163 clauses versus
19 / 45 in the depth-4 safety formula. Counts describe the generated formula,
even when verification stops earlier. Timings include translation, checks,
formula measurement and solving. The reduced total includes dependency
analysis, replay and any fallback. Small, single-run timings do not establish
a speedup. The full enumeration here is a bounded research check.

## Precedence synthesis

Pairs mean (earlier, later). For each violating prefix, branch only on allowed
edges that disable a step of that prefix. Every successful extension must do
this. Deduplicate edge sets and stop extending accepted candidates. Cycles
and missing paths cannot be repaired by further restricting execution.
The search budget counts candidate evaluations. An unfinished search cannot
establish impossibility or optimality.

For every candidate the program compares the complete model with native BMC.
The explicit search separately requires a completion path, no deadlock
before completion, and a reachable checkpoint after the API upgrade alone
(mask 1) with a rollback path to zero. A rollback may retrace a legal forward
edge only for a reversible update. This models recovery on demand, outside
the forward safety trace. It does not guarantee eventual completion of an
arbitrary scheduler or minimize downtime.

The first-ranked repair adds only (0, 1). Five of six device pairs remain
unordered. Ties prefer more unordered pairs after transitive closure. The
example never writes changes to the input. Results apply only to the listed
precedence options and modeled faults.

## Composing the patch and authentication domains (#176)

See [the finite product API](composition.md) for the reusable #182 checker,
its network extension and the comparison with the original four scenarios.

The same example command runs four additional checks in `composition.rs`.
This fixture splits a client update into start and finish events. The service
needs one common authentication method at every step, including during an
update. Protocol bits 1 and 2 denote the old and new methods respectively.

| Owner | Private writes | Published guarantees | Environment requirement |
| --- | --- | --- | --- |
| Patch client | `patch_start` sets `started`, then `patch_finish` sets `finished` | Always supports old. Supports new before start and after finish. Publishes completion. | While updating, authentication must still offer old. |
| Authentication | `auth_retire` sets `retired` | Always supports new. Supports old until retirement. | After retirement, the client must support new. |

Operations are atomic. Each leaves the other owner's fields unchanged.
Both initially support both methods. No environment requirement filters
reachable states. The checker evaluates the offers in the initial state and
after each operation using the mandatory link from the patch experiment.
An unmet requirement means there is no common method. Only the ordered
scenario synchronizes retirement with the client's published completion flag.

| Scenario | Allowed operations | Observed prefixes | Prefixes ending in a violation |
| --- | --- | ---: | ---: |
| PatchOnly | Client updates with authentication fixed | 3 | 0 |
| AuthOnly | Retirement with the client fixed | 2 | 0 |
| Concurrent | All interleavings respecting start before finish | 9 | 2 |
| Ordered | Start, finish, then retire | 4 | 0 |

The counts include the initial observation. Both `patch_start → auth_retire`
and `auth_retire → patch_start` leave the client with only the old method and
the service with only the new one. A subsequent finish restores compatibility,
so inspecting just the final state would miss both failures.

For this fixture, the three events fire at most once. The checker enumerates
all prefixes through depth three using the parsed guards and framed effects.
It checks operation labels, all three state flags (including published completion),
both protocol offers and safety against a separate table of complete runs
and their prefixes. It rejects a contradictory initialization, a blocked
required operation or an incomplete terminal state.
The native BMC result must agree, and any returned witness must follow a
violating prefix by matching the enumerated state at every step.
Run `cargo test --example patch_analysis composition` for the focused
regressions. This checks two fixed finite domains.
It establishes no general liveness or arbitrary composition theorem.

## Replaying activation lag (#177)

The commands above also replay decision [D177-1](proposal.md). Every sample
is synthetic. Each case starts at tick 0 with the unchanged `bank()` topology,
all devices on their old configuration and the API up. The requirement is
continuous availability. A correct prediction of downtime still indicates a
service violation.

In `replay.rs` and `replay/evaluation.rs`, each successive tick records
completion and activation deltas, the expected cumulative masks and an API
probe. Only the deltas enter the predictor. Zero records no event. Each
supported step checks both masks, even after an earlier prediction error.
A state mismatch fails the run. A missing expected state marks an unsupported
event. A missing probe is `None`. Completion and activation in one tick are simultaneous.
Activation can follow completion, but each event can happen only once per
device. The model assumes complete event logs. Missing activation records
cannot be distinguished from delayed activation.

Both versions consume the same input. V1 (`OnCompletion`) uses completed
devices for compatibility. V2 (`OnActivation`) uses activated devices.
At each supported tick, replay compares the versions used for prediction
with the corresponding expected mask, even when both versions predict the
same availability. The probe supplies only the comparison label.
Each trace counts once at its first disagreement or gap. A miss predicts
up during downtime. A false alarm predicts down during uptime.
A missing probe or an unsupported operation
makes the trace inconclusive. A match requires agreement through recovery
when recovery is recorded.

The four development traces cover lag, simultaneous activation and both
historical update orders. The candidate also runs the three #173 law pairs
through the same predictor, with completion followed by activation.
The tests cover false alarms on joint completion, order-dependent predictions
and incorrect activation masks that preserve availability.

The six evaluation cases were authored separately after the proposal.
Counts use all six traces as the denominator, including inconclusive traces.

| Model | Misses | False alarms | Inconclusive |
| --- | --- | --- | --- |
| V1 | 1/6 | 1/6 | 2/6 |
| V2 | 0/6 | 0/6 | 2/6 |

V1 misses the outage in `split-lag` at tick 2 and raises a false alarm in
`bank-waits` at tick 1. Both models lack a probe in `probe-gap` and encounter
a second update in `repeat-upgrade`. These small, same-author simulations
exercise one improvement cycle. Generalization and effectiveness on real
incidents remain untested.
