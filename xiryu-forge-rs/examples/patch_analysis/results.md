# Patch impact results (#178)

The four-device example exposes an unsafe update order. Requiring the API
to update before the bank removes that failure while leaving five of six
device pairs unordered. Two other experiments show where that conclusion
stops applying. An authentication change can interrupt an update in progress,
and a completion event can precede configuration activation.

## Reproduce the measurements

Use [commit 999994e](https://github.com/CAPHTECH/xiryu/commit/999994ec2c89035281e26f2590da012f0185a190)
with the checked-in Cargo lockfiles. The measurements used Linux x86-64,
an AMD Ryzen 9 9955HX, Rust and Cargo 1.99.1, CaDiCaL 2.1.3 and one solver
thread. Run from the repository root with CaDiCaL on PATH.

```sh
set -e
(cd xiryu-kernel && cargo build --locked --release --target-dir target)
export XIRYU_KERNEL="$PWD/xiryu-kernel/target/release/xiryu-kernel"
export XIRYU_CADICAL="$(command -v cadical)"
cd xiryu-forge-rs
cargo test --locked --example patch_analysis
cargo test --locked --example patch_analysis common_mode -- --nocapture
cargo build --locked --release --target-dir target --example patch_analysis
for run in 1 2 3 4 5 6 7 8 9 10 11; do
    target/release/examples/patch_analysis
done
```

All 23 tests passed. The focused command repeats one of them to print the
injected failures. The 11 runs produced identical output apart from timings.
The counts below describe one suite and one example run. Repetitions
contribute only to timing statistics.

## What the checks establish

| Check | Evidence | Limit |
| --- | --- | --- |
| Solver evidence | For UNSAT, the kernel checks a DRAT proof against the generated CNF. For SAT, [the Rust solver adapter](../../src/solver.rs) validates the assignment. | A checked formula can encode the wrong requirement. |
| Translation on these inputs | [agrees](model.rs) compares initialization, forbidden states and every action on every pair of valuations. The four-device instance has 16 valuations and 4 × 16 × 16 transition comparisons. | This compares the reference with the parsed Boolean model. The proposed proof through CNF in #165 remains separate. |
| Projection (#174) | [reduction.rs](reduction.rs) checks the mapping of full states and steps, then attempts to replay each reduced witness. | A hidden prerequisite can invalidate the reverse mapping. |
| Domain assumptions (#173) | [laws.rs](laws.rs) checks expected relations independently of agreement between implementations. | These three relations cover only their stated [premises](README.md#independent-laws). |

## Fixed dependencies and ordering (#173–175)

In [bank()](model.rs), the API (0) needs the bank (1). Device 2 needs 3
in a separate component. All start on protocol 1. The API adds protocol 2,
and the bank switches to 2 alone. A mask records completed devices.
The trace `[0, 2]` updates the bank first and leaves no common protocol.

**Laws.** All three pairs met their premises and passed. Each of three
shared faults escaped translation agreement and broke its intended law. An
invented dependency on device 2 plus an incompatible post-update protocol
broke isolation. Selecting only the highest protocol broke extension.
Dropping the first update broke exchange. This is 3/3 targeted detections.
Exchange checks the final observation only.

**Projection.** At depth four the projection kept devices 0 and 1. It
reduced possible valuations from 16 to 4 and CNF variables from 37 to 19 in
all three cases. These are sizes of the depth-four safety formulas even when
a shorter counterexample ended the search. The table reports full and
reduced clause counts, then median elapsed milliseconds with the observed
range in parentheses.

| Added order | Clauses, full → reduced | Full ms | Reduced total ms | Full witness after replay or fallback |
| --- | --- | --- | --- | --- |
| None | 163 → 45 | 3.212 (3.067–3.631) | 3.147 (2.979–3.675) | `[0, 2]` |
| 2 before bank | 167 → 45 | 4.442 (4.220–4.992) | 7.447 (7.176–7.992) | `[0, 4, 6]` |
| API before bank | 167 → 49 | 7.967 (7.629–8.198) | 7.572 (7.377–7.835) | None |

For each case, convert durations to milliseconds. Sort the 11 `full:` times
and take the sixth value. Repeat for the 11 `total including fallback:`
times. The latter includes dependency analysis, preservation checks, replay
and any second solve. Both paths include translation, formula measurement
and verification. The full baseline ran first each time. These tiny cases do
not establish a speedup.

Both unsafe cases were detected (0/2 missed). Of two reduced witnesses, one
replayed directly. In the other case, removing device 2 erased its ordering
constraint. The reduced witness `[0, 2]` was legal in the projection but
failed when replayed with device 2 still pending. The full solver found
`[0, 4, 6]` at additional cost. Final verdicts agreed in 3/3 cases. A separate
test compared violation existence on chains, branches, cycles and
disconnected graphs without ordering constraints at depths 0 through 4
(20/20 agreements).

**Synthesis.** [synthesis.rs](synthesis.rs) allowed edges (0,1), (2,1),
(0,2) and (1,0), earlier device first. The search evaluated five sets
including the empty set within a budget of 64. The empty set and (2,1) alone
failed. Native BMC checked safety to depth four for all five sets. For the
three safe sets, explicit search also found a completion path, no early
deadlock and a rollback path from the reachable API-only checkpoint (mask 1)
to zero. All four updates were reversible in this experiment.

| Ranked additions | Added edges | Unordered pairs after transitive closure |
| --- | --- | --- |
| (0,1) | 1 | 5/6 |
| (0,1), (2,1) | 2 | 4/6 |
| (0,2), (2,1) | 2 | 3/6 |

One edge is minimal because the empty set fails. Search stops extending
accepted sets, so further safe supersets may exist.
Unordered pairs measure scheduling freedom. Neither
elapsed downtime nor rollback from every reachable state was evaluated.

## Crossing the model boundary (#176–177)

**Authentication.** [composition.rs](composition.rs) uses a separate
three-event fixture. At depth three, violating prefixes numbered 0/3 for the
patch alone, 0/2 for retirement alone, 2/9 for concurrent execution and 0/4
for retirement after completion. Counts include initialization per scenario.
All 18 prefixes matched the flat reference on actions, state flags, protocol
offers and verdicts. The native witness was `[0, 1, 5]` in the composition's
own encoding (bits 0, 1 and 2 record start, finish and retirement). The two
failing prefixes are start → retire and retire → start. Finishing restores
communication in both cases. Start → finish → retire remains safe
throughout. Checking only final states would miss both outages.

**Activation lag.** [Decision D177-1](proposal.md) accepts the activation
model for simulations only. At tick 1 the bank alone has activated, even
though both devices report completion. V1 assumes immediate activation and
misses the outage. V2 uses the activation events to predict the outage and
recovery at tick 2. V2 passed all four development traces and the three law
pairs. The six [evaluation traces](replay/evaluation.rs) were written after
the proposal. Each trace counts once, as a match or by its first error or
gap. Both versions check the recorded completion and activation masks and
the version mask used for each prediction. A mask mismatch aborts the run
instead of counting as a prediction error.

| Predictor | Matches | Misses | False alarms | Inconclusive |
| --- | --- | --- | --- | --- |
| V1 completion | 2/6 | 1/6 | 1/6 | 2/6 |
| V2 activation | 4/6 | 0/6 | 0/6 | 2/6 |

Both versions lack a probe in one case and encounter an unsupported repeat
update in another. The same author created both sets of simulations. Real
incident prediction and generalization remain untested.

## What to reuse

For another domain, keep the full-model comparison, witness replay with
fallback, separate checks for safety and feasible operations, and a held-out
set with explicit unknowns. Replace the protocol predicate, dependency
semantics, ownership rules, timing assumptions and recovery checkpoints
with domain-specific ones. For example, a supplier whose failure propagates
one tick later needs a pending-failure state before projection can be justified.

The next composition tasks separate arbitrary finite-domain connections
(#182), reuse of safety results (#183), and progress and fairness (#184).
The fixed two-domain example establishes none of these general guarantees.
