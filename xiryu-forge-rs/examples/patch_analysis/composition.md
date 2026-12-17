# Finite products of DSFL components (#182)

The [Rust API](../../src/compose.rs) explores a finite product explicitly.
The [working example](composition/product.rs) builds local transition tables
from Boolean Xiryu actions, then connects them through observations. Run
from the repository root with CaDiCaL available for the original example.

```sh
(cd xiryu-kernel && cargo build --release)
cd xiryu-forge-rs
cargo test -p xiryu-forge-rs --lib compose::
cargo test --example patch_analysis
cargo run --release --example patch_analysis
```

## Connecting a component

A `Domain` owns one private state index in `0..states`. Supply the allowed
initial indices and one `Action` per operation. Each edge is a pair of local
source and target indices. Several targets permit nondeterminism. Multiple
fields can be encoded together in one local state.

Alternatively, [Domain::from_xry](../../src/compose/xry.rs) enumerates the
parsed initial predicate, guards and framed effects. Use BMC with up to
eight Boolean declarations, at least one ordinary named action and
`forbid false`. Without actions, transitions or state rules, BMC leaves
the next valuation unconstrained. The adapter rejects this case.
Use an explicit `havoc` action for nondeterminism or an actionless manual
`Domain` for an inert owner.

Bit i of each index corresponds to declaration i. The adapter checks all
state pairs per action. Maps, indexed actions, global rules, transition
constraints and temporal properties are outside this fragment. Express
the actual safety properties as product rules. The product limits replace
the component's BMC depth. Import itself runs outside those limits.

```rust
use xiryu_forge_rs::compose::{Domain, Limits, Product, Value};

let mut gate = Domain::from_xry("gate", "mode bmc
steps 1
var open
init not open
action enter: not open => next.open
forbid false")?;
gate.public.insert("ready".into(), vec![Value::Bool(false), Value::Bool(true)]);
gate.actions[0].required = true;
let product = Product { domains: vec![gate], ..Default::default() };
let report = product.check(Limits { depth: 1, tuples: 2 })?;
assert!(report.safe());
product.replay(&report.prefixes[1])?;
```

Only columns in `public` can be read through the interface. Each column
assigns a Boolean or integer to every state, with one type throughout.
Names use `domain.column` and `domain.operation`. A name component cannot
be empty or contain a dot. A pattern is a conjunction of equalities.
An empty pattern always matches.

* `Product.initial` filters the Cartesian product of initial indices.
* An action needs a local edge and a matching public guard. Each group in
  `sync` replaces its members' solo execution. Guards see the same prestate.
  All combinations of enabled targets commit atomically. Nonparticipants
  keep their states. Each owner writes at most once in a group, and each
  action can belong to at most one group.
* A `Rule` marks a forbidden observation pattern. Assumptions and guarantees
  identify the component making the claim. Safety rules can span components.
  The checker records every matching rule initially and after each step.
  Violations never prune paths. This checks all obligations directly without
  assuming any of them to prove another.

## Reading results

Invalid wiring returns an error with the offending owner, operation, rule
or synchronization index. For valid wiring, inspect `Report.status` and
the `violations` on steps. Only `Complete` with no violations passes
`safe()`. A completed search can contain counterexamples. The verdict
is fixed when the search returns, even if you drain the prefix list.

| Status | Meaning |
| --- | --- |
| Complete | All reachable states have been expanded or shown terminal. All required operations occurred on some path. |
| ContradictoryInitial | No initial tuple satisfies all conditions. |
| Blocked | The listed required operations were unreachable after complete exploration. This is an existential check per operation. |
| DepthLimit | An enabled operation at the depth boundary belongs to a state whose successors have not been explored. |
| TupleLimit | The initial or successor tuple budget ran out. Rejected initial tuples also count. |

The last two statuses are inconclusive. Recorded violations remain evidence.
The breadth-first traversal retains distinct histories up to the depth bound,
including histories reaching the same state. At the boundary a previously
expanded state needs no further expansion for state safety. The budget counts
candidate tuples, not bytes or wall time. Memory grows with the number and
length of stored prefixes. Use small limits for exploratory runs.

For a violating prefix, pass the trace to `Product::replay` on the same
model. It checks the initial choice, qualified operation groups, guards,
edges, frames, public values and violation labels. The in-memory trace
retains local indices to disambiguate hidden choices. The printed public
values alone need not identify a unique private state.

## Reference comparisons

The four original scenarios use the [#176 reference table](composition.rs).
All 18 prefixes matched on operation names, public flags and offers, and
violations. Each concurrent failure breaks both owners' assumptions and the
common-method requirement. The patch needs old during its update.
Authentication needs new after retirement, which is checked against
`auth.retired` separately from the advertised offer `auth.old`.
Each prefix counts once.

With a third owner, authentication retirement synchronizes with network
cutover after patch completion. The endpoints share the new method, but
`net.routes` falls to zero until restoration unless a backup remains.
Both variants matched the separate five-row flat reference through recovery.
Tests remove synchronization and misreport one working route as two.
The latter preserves safety but changes the observation.

One release run on Linux x86-64, Ryzen 9 9955HX, Rust 1.99.1 measured
`Product::check` including validation and prefix storage. Import, comparison
and independent replay were outside the timer. These are sample timings.

| Fixture | Depth | Tuple limit | States | Prefixes | Violating prefixes | Time (µs) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Patch only | 3 | 64 | 3 | 3 | 0 | 21.350 |
| Authentication only | 3 | 64 | 2 | 2 | 0 | 3.336 |
| Concurrent | 3 | 64 | 6 | 9 | 2 | 27.452 |
| Ordered | 3 | 64 | 4 | 4 | 0 | 7.394 |
| Cutover | 4 | 64 | 5 | 5 | 1 | 18.635 |
| Cutover with backup | 4 | 64 | 5 | 5 | 0 | 11.672 |
| 2 independent owners | 2 | 2048 | 4 | 5 | 0 | 4.168 |
| 4 independent owners | 4 | 2048 | 16 | 65 | 0 | 50.125 |
| 6 independent owners | 6 | 2048 | 64 | 1957 | 0 | 2532.209 |

The last three rows use one mandatory one-shot action per owner and no
safety rules. They check reachability counts against the power set and
all partial permutations. The checker has no fixed domain count.
It provides an explicit baseline for small systems. The separate
[contract checker (#183)](contracts.md) reuses successful obligations and
falls back to this baseline. The [progress checker (#184)](progress.md)
uses the complete product to check completion and recovery under fairness
assumptions. Kernel certification of the product remains out of scope.
