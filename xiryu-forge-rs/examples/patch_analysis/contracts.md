# Reusing safety checks for finite products (#183)

The [contract checker](../../src/compose/contracts.rs) accepts the same
`Product` and `Limits` as the [explicit checker](composition.md). Keep one
`compose::contracts::Cache` between calls. Pass the current product on every
call, including after a change. The checker validates the wiring again.

```rust
use xiryu_forge_rs::compose::{contracts::Cache, Limits, Product};

fn check_twice(product: &Product) -> Result<(), String> {
    let limits = Limits { depth: 4, tuples: 64 };
    let mut cache = Cache::default();
    for _ in 0..2 {
        let result = cache.check(product, limits)?;
        println!("safe={} checked={:?} reused={:?} failures={:?}",
                 result.safe(), result.checked, result.reused, result.failures);
        if let Some(trace) = result.counterexample("common method") {
            product.replay(trace)?;
            for step in trace {
                println!("{:?} {:?}", step.actions, step.observations);
            }
        }
    }
    Ok(())
}
```

## Inference rule

A rule holds in a state when its forbidden pattern does not match. For each
owner i let Aᵢ and Gᵢ denote the conjunctions of its assumptions and guarantees.
An empty conjunction holds. First require a global initial state. Initial
patterns are conjunctions of equalities to constants, so a valid choice per
owner suffices. Then discharge four kinds of obligation.

| Obligation | Check |
| --- | --- |
| Local(i) | At every reachable observation, Aᵢ implies Gᵢ. A state violating an assumption gives no evidence against this conditional claim. |
| Environment(i) | Aᵢ holds initially and after every reachable step, including steps of other owners. No assumption or guarantee filters reachability. |
| Enabled(i) | Each required operation of i occurs on at least one reachable path. Different operations may use different paths. |
| Business(rule) | Every combination of declared state rows of the owners read by the rule that satisfies the in-scope guarantees also satisfies the rule. |

The first three checks use the #182 transition semantics. Start with the
owner and every owner read by its relevant rules. Repeatedly include guard
providers and every partner of a retained synchronization. A global step
either disappears with no change to these owners or projects to a legal
step with all joint guards read before any write. Conversely, every local
step can execute with omitted owners idle. This uses disjoint ownership,
fixed public functions and the absence of fairness or mandatory scheduling.
The checks cover initial states, all reachable successors and terminal states.
A cutoff cannot establish an obligation.

The environment check independently establishes the premises needed to use
the local results. Thus two providers that fail together cannot justify each
other by both satisfying conditional guarantees. The cycle test also accepts
providers that actually keep their commitments. For each business rule,
use only guarantees reading a subset of its owners. Dropping other premises
makes the implication harder to establish. Enumerating even unreachable
rows can expose a gap in the contract without any executable violation.

## Evidence and reuse

`Assessment.failures` explains why direct composition failed. In that case
`fallback` contains the full #182 search. A safe fallback resolves an
insufficient contract. An empty initial set, unreachable required operation,
or incomplete full search cannot yield a positive verdict. A false
`safe()` alone does not establish a business violation. Use
`counterexample(rule)` for a concrete prefix. Projected failures are extended
with valid initial states for omitted owners and checked by full replay,
including observations and violation labels. The checker keeps a witness
for each distinct rule failure it finds while discharging an obligation.
If a lifted trace exposes an earlier business outage that later recovers,
the prefix ending at the outage is also available. These witnesses survive
a subsequent cutoff in the full search. Static implication failures alone
supply no trace.

After an environment failure, an additional enumeration can diagnose
`ContradictoryAssumptions` if no declared tuple satisfies all assumptions.
The diagnostic enumerates only owners whose observations appear in the
assumptions. Every other owner has a nonempty domain, so any satisfying
row can be extended arbitrarily. If this enumeration exhausts its budget,
`AssumptionConsistencyLimit` accompanies the environment failure and no
contradiction is inferred. The tuple limit applies separately to each
obligation, diagnostic and fallback. The depth limit applies to each search.
The cache retains only successful obligations from the preceding check.

| Change | Recheck | Still reusable when inputs match |
| --- | --- | --- |
| Initial choices, local edges or guards | Affected reachability projections, including transitive guard readers | Static business implications |
| Connected guarantee | Its owner's local obligation and business implications that use it | Independent environment and operation checks |
| Public column or state layout | Projections and implication tables containing the owner | Checks outside those scopes |
| Synchronization | Projections whose groups or membership changed | Static business implications |
| Required flag | The owner's operation coverage | State-only claims |
| Either limit | All obligations | None |

Comparison uses structural equality of the projected inputs and limits.
Reordering declarations can cause extra work. The cache is process-local
and stores no kernel certificates. It makes no claim about completion on
all executions, temporal properties or fairness.

## Comparison with full exploration

Run from the repository root with CaDiCaL on PATH for the original example.

```sh
set -e
(cd xiryu-kernel && cargo build --release)
cd xiryu-forge-rs
cargo test -p xiryu-forge-rs --lib compose::contracts
cargo test --example patch_analysis
cargo build --release --example patch_analysis
for i in 1 2 3 4 5 6 7 8 9 10 11; do
    target/release/examples/patch_analysis
done
```

The [comparison](composition/product/contracts.rs) runs the full checker
first on the identical input. It checks every rule's violation presence,
replays the reported paths and requires membership in the baseline prefixes.
Depth is three for the first four cases and four thereafter. Each search
has a 64-tuple budget. Times are per-row medians of 11 release runs on
Linux x86-64, Ryzen 9 9955HX, Rust 1.99.1. Convert each duration to µs and
take the sixth sorted value for each checker. Both timers exclude fixture
construction and the comparison itself. Contract time includes validation,
projection, cache management, replay, diagnostics and any fallback.

| Case | Verdict | Full states | Contract work | Checked / reused | Fallback | Full µs | Contract µs |
| --- | --- | ---: | ---: | ---: | --- | ---: | ---: |
| Patch only | Safe | 3 | 21 | 5 / 0 | Yes | 23.655 | 49.072 |
| Auth only | Safe | 2 | 16 | 5 / 0 | Yes | 7.193 | 26.961 |
| Concurrent | Violation | 6 | 36 | 6 / 0 | Yes | 25.618 | 109.326 |
| Ordered | Safe | 4 | 29 | 6 / 0 | Yes | 11.722 | 52.499 |
| Cutover | Violation | 5 | 41 | 8 / 0 | Yes | 18.264 | 93.896 |
| Backup | Safe | 5 | 43 | 8 / 0 | Yes | 22.021 | 91.702 |
| Strengthened after backup | Safe | 5 | 13 | 2 / 7 | No | 18.193 | 46.668 |
| Strengthened with empty cache | Safe | 5 | 45 | 9 / 0 | No | 16.691 | 92.514 |
| Strengthened unchanged | Safe | 5 | 0 | 0 / 9 | No | 16.911 | 25.828 |
| Lost route | Violation | 5 | 37 | 7 / 2 | Yes | 16.701 | 107.182 |

Full states count distinct reachable tuples. Contract work adds distinct
states per fresh projection, rows inspected for implications and diagnostics,
and full fallback states. A tuple may count several times. Zero means no
fresh exploration or enumeration. Initial checks and cache comparison still
cost time. The example reduced repeated work but full exploration was faster
even on the unchanged input.

The original guarantees allow a hypothetical retired service during an
unfinished patch. For the backup example, add the claim that retirement
implies patch completion. The existing guard must establish it. No action
or expectation changes. That claim closes the gap in the common-method
proof. The cold comparison uses a separate cache. Removing the backup then
produces a real outage at the joint retirement and cutover step.

The regression suite also compares 1,024 products with the baseline. It
varies all pairs of two-state transition relations, synchronization and a
cross-owner guard, reusing one cache across the changes. This is a finite
check of the implementation under the stated assumptions.
