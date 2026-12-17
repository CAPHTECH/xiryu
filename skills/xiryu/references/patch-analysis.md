# Patch impact and finite DSFL composition

Use a **source checkout** with Cargo and CaDiCaL on PATH (or set
`XIRYU_CADICAL`). Set `XIRYU_HOME` to its root. These are embedded Rust
experiments and library APIs. The CLI has no patch input command.

## Reproduce the examples

```bash
# expect-exit: 0
# expect-stdout: Rank 1: [(0, 1)], 5 unordered pairs
set -e
cd "${XIRYU_HOME:?set XIRYU_HOME to the checkout}"
(cd xiryu-kernel && cargo build --locked --release)
export XIRYU_KERNEL="$PWD/xiryu-kernel/target/release/xiryu-kernel"
cd xiryu-forge-rs
cargo test --locked --example patch_analysis
cargo run --locked --example patch_analysis
```

Exit 0 means the fixture produced its expected results, including intentional
violations. Report the scenario and verdict. Use release mode for timing.
Find the files below in `xiryu-forge-rs/examples/patch_analysis/`.

## Choose the check

- **Impact and laws**. Inspect `bank()` in `model.rs`. Device 0 is the API,
  1 the bank. States are update masks. The trace `[0, 2]` means the bank
  updated first and broke compatibility. Check independent isolation,
  protocol extension and exchange laws in `laws.rs` even if both encodings
  agree. Exchange covers final observations only.
- **Projection**. For fixed mandatory links and instantaneous failures,
  retain the service and its transitive suppliers. Check the forward mapping
  in `reduction.rs` and replay each reduced witness in the full model.
  A hidden prerequisite forces fallback to `[0, 4, 6]`. Report the depth,
  fallback and total cost. Fewer variables alone do not imply faster checks.
- **Repair**. Read `synthesis.rs` pairs as (earlier, later). The best candidate
  adds API before bank. Rank by fewest added constraints then most unordered
  pairs. Recheck safety, a completion path, absence of premature deadlocks
  and rollback from mask 1 on the full model. A budget cutoff leaves
  optimality open. The example does not apply changes.
- **Calibration**. In `replay.rs`, compare completion and actual activation
  against the same observations. Keep missing data and out-of-model cases
  separate from matches. The activation decision covers the simulated case
  only. Preserve the business requirement and record human decisions before
  extending that interpretation. See `results.md` for the historical inputs.

## Compose domains from Rust

Use `xiryu_forge_rs::compose` and adapt `composition/product.rs`.
Give each domain private state indices, initial choices, public columns and
local edges. Synchronize named operations atomically. Guards read the same
prestate. A participant cannot also fire alone. See `composition.md` for
the limited Boolean `Domain::from_xry` adapter and explicit table format.

1. Call `product.check(limits)` for reachable histories. Inspect `status`,
   `safe()` and rule violations. `Blocked` identifies unreachable required
   operations. Replay a concrete trace with `product.replay(trace)`.
2. For repeated safety checks retain a `contracts::Cache` and call
   `cache.check(&product, limits)` with the current product. Inspect checked
   and reused obligations, failures and full fallback. Insufficient guarantees
   alone do not show an outage. Request `counterexample(rule)` and replay it.
   See `contracts.md` for invalidation and limits.
3. For eventual completion or recovery call `product.progress(&response, limits)`.
   Specify trigger, goal, normal termination and fairness as in
   `composition/product/progress.rs`. Every trigger needs a goal now or later
   on every fair maximal run. Finite stops count, including deadlocks. An
   empty normal pattern classifies all stops as normal. Inspect `stops` even
   on success. A possible recovery path alone cannot establish this response.

Choose joint readiness for an actual synchronized operation. Weak fairness
requires action under continuous enablement, strong fairness under recurring
enablement. Local readiness ignores partners. Check `gaps` before relying on
that hypothesis. The intermittent partner illustrates the difference.

| Example output prefix | Interpretation |
| --- | --- |
| `AG Concurrent: safe=false` | Retirement can break the common method during update. |
| `Circular wait: Violated` | Inspect the stopped trace and unsatisfied prestate guards. |
| `Intermittent, weak: Violated` | Retry may postpone finish indefinitely. |
| `Intermittent, strong: Satisfied` | Recurring joint readiness suffices under strong fairness. |
| `Partner unavailable, local hypothesis: NoFairExecution` | The assumption excludes all executions. |
| `Restore possible: Violated` | A path exists but a fair run can miss recovery. |
| `Restore fair: Satisfied` | Weak fairness suffices for continuously enabled restore. |
| `No outage: UnreachableTrigger` | The backup prevents this trigger. |
| `OnActivation split-lag: Match` | Activation explains this simulated observation. |

For a violation inspect `trigger_at`, `loop_start`, readiness and the fairness
audit. Replay the stem and one closed walk. `NoInitial`, `NoFairTrigger` and
`Incomplete` also preclude a success claim. At a cutoff the total trigger
count is unknown. See `progress.md` for the semantics. These explicit finite
product checks issue no kernel certificate and reuse no local liveness proof.
