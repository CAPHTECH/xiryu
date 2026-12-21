# Check interacting requirements

Use native `compose` for scalar declarative DSFLs and Boolean .xry components, cross-component safety and
changes to reachable operations. Use [diff](diff.md) for one declarative DSFL
and [the Rust API](patch-analysis.md) for custom projections or fairness.
`guard compose` checks Docker Compose files separately.

Run from the repository root after building the release binary.

```sh
x=xiryu-forge-rs/target/release/xiryu
d=examples/composition
"$x" compose "$d/checkout.json"                     # SAFE, exit 0
"$x" compose "$d/relaxed.json"                      # VIOLATION, exit 1
"$x" compose --json "$d/checkout.json" "$d/relaxed.json"  # CHANGED, exit 1
"$x" compose --depth 1 "$d/checkout.json"           # INCOMPLETE, exit 3
```

The checkout example reaches three states. Removing the guard on stock
release admits a fourth. Reserve stock, charge, then release stock. Payment
remains captured without inventory. Compare `model.violations.paid_without_stock`
with `delta.added`. In reverse the same path appears in `delta.removed`.

## Write a manifest

```json
{
  "components": {"stock": "stock.xry", "payment": "payment.xry"},
  "guards": {
    "payment.charge": {"stock.reserved": true},
    "stock.release": {"payment.paid": false}
  },
  "require": ["stock.reserve", "payment.charge", "payment.refund", "stock.release"],
  "forbid": {"paid_without_stock": {"payment.paid": true, "stock.reserved": false}}
}
```

- Resolve component paths relative to each JSON file. Keep each version's
  components in its own directory when changing their content.
  Each plain .xry path uses BMC, up to eight Boolean variables, named framed
  actions and literal `forbid false`. Put real safety rules in the manifest.
  The .xry importer rejects local safety predicates, maps, global transition
  constraints and temporal properties. All variables are observable.
- A pattern is a conjunction of Boolean equalities. An empty pattern is
  true. Optional `initial` filters the Cartesian product of local initial
  states. `guards` adds preconditions to local operations.
- Operations interleave by default. For example,
  `"sync": [["stock.reserve", "payment.charge"]]` replaces both solo steps
  with one atomic operation. Guards read the same prestate. This would
  block checkout with the example's charge guard. Each member must come
  from a different component and may belong to only one group.
- The product needs at least one forbidden pattern or required action.
  Supply a named `forbid` pattern or a `require` action in the manifest
  unless a declarative component contributes at least one forbidden
  valuation. A local `forbid false` contributes none.
  Check forbidden patterns initially and after each step. Each required
  action must occur on some path. This does not establish availability
  in every state, progress, deadlock freedom or eventual execution.

## Read xiryu-compose/v1

Plain output keeps the verdict alone on the `[xiryu] Result:` line and the
exploration method on the `[xiryu] Scope:` line. With `--json`, read `result`, `exit_code`, `model` and optional baseline `old` (null in
single mode). Each summary has `status`, `states`, `safe`, `blocked` and
`violations`. Each violation includes one shortest replayed trace with
qualified actions, full state and current rule failures. The initial
step has no actions. Violations never prune exploration.

- **0 SAFE / MATCH** requires complete safe exploration. MATCH also
  requires equal initial states, reachable labelled edges, forbidden
  patterns by name and required operation sets.
- **1 CHANGED** takes precedence over BLOCKED and VIOLATION. Read both
  summaries even for a fix. `delta.added` and `delta.removed` give one
  shortest distinguishing path per direction or null. Inspect
  `changed_rules`, `added_require` and `removed_require` even with no
  changed edges. `delta.regressions` lists previously reachable required
  operations now blocked and previously satisfied old rules now violated,
  including deleted obligations. Its traces carry the candidate's local
  violation labels, which may be empty. Identical unsafe products still
  exit 1 with BLOCKED or VIOLATION.
- **2 ERROR** includes invalid wiring, empty initial products and different
  state columns. Column mismatches take precedence over depth and tuple limits. Read stderr. No JSON is emitted.
- **3 INCOMPLETE** means depth (default 32 actions) or tuple budget
  (default 10000 per product, including rejected initial tuples) ran out.
  Keep reported violations. Absence of a violation is inconclusive.
  `delta` is null on cutoff, in single mode or when no difference exists.
  Component import is outside the budget. Product depth replaces local steps.

The explicit product has no kernel proof. It covers only the declared model.

## Compose declarative requirements

Use [system.toml](../../../examples/composition/system.toml) with CaDiCaL and
the kernel on PATH or configured for the built CLI. Component paths and custom
domain TOML paths resolve relative to the manifest. JSON supports the same
objects. Plain .xry paths can coexist with declarative components.

```toml
require = ["stock.reserve", "payment.charge", "payment.refund", "stock.release"]

[components]
stock = { domain = "protocol", spec = "inventory.dsl" }
payment = { domain = "state_machine", spec = "payment.dsl" }

[guards]
"payment.charge" = { "stock.units" = 1 }
"stock.release" = { "payment.state" = "unpaid" }

[forbid]
paid_without_stock = { "payment.state" = "paid", "stock.units" = 0 }
```

```sh
x=xiryu-forge-rs/target/release/xiryu
d=examples/composition
"$x" compose --json --graph "$d/system.toml"
"$x" compose --json "$d/system.toml" "$d/revised.toml"
```

Expect SAFE (0) with three states and four edges, then CHANGED (1).
Only one SAFE model can export `model.graph`. Its `domains` object lists the declared integer and enum values by qualified field name. Boolean fields always admit both values. On a comparison inspect
`delta.impact`. It lists changed cross-component guards, changes to synchronization
and initial filters, and all actions on added or removed reachable edges.
An affected action can be downstream of another edit. For each old obligation
that regressed, `first_divergence` identifies the earliest step of one shortest
witness absent from the other graph. Read the new violation path in
`delta.regressions.violations`, or the old path under `first_divergence.blocked`.
The release guard fails on step 3 of the candidate path in the old product.
Other reasons include an initial state difference, missing operation group
or local transition difference. This does not isolate a unique causal edit.

Each declarative component goes through the same one-step translation validation
as `diff`. Use BMC or induction with named deterministic operations and scalar
Boolean, integer or enum fields. Global raw transitions, container internals,
fairness and temporal obligations are unsupported. Components retain initial
conditions, assumptions and local forbidden valuations, including those unreachable
before a change. Each forbidden valuation becomes a named product rule.
Compare matching field types, integer ranges and enum label sets. Changes to these domains exit 2 even if the same values are reachable. Component import errors
(including rejected validation and local enumeration limits) stop with exit 2.
Import has a 4096 enumeration budget, at most 4096 local reachable states and
100000 state/action pairs per component. Product limits are separate.
No induction or temporal claim transfers to the product.

## Generate implementation tests

Run from a checkout with the delegated test tools built. Use a fresh directory
and a disposable implementation. Each case resets the target and may write data.

```sh
x=xiryu-forge-rs/target/release/xiryu
d=examples/composition
out=$(mktemp -d)/suite
"$x" test plan generate --compose "$d/system.toml" --out "$out"
"$x" conformance --domain protocol "$out/model.dsl" "$out/obs.toml" --plan "$out/plan.json" --cmd "python3 -B $d/checkout.py"
"$x" conformance --domain protocol "$out/model.dsl" "$out/obs.toml" --plan "$out/plan.json" --cmd "python3 -B $d/checkout.py --bug"
```

Pass the same `--depth N` and `--max-tuples N` as in `compose` to reproduce
its search scope (defaults 32 and 10000). Incomplete search exits 3.
Increasing these bounds leaves the protocol limits in place. Before writing,
generation checks the serial replay budget for a correct, fully observed driver,
counting repeated prefixes after every reset. Exceeding that budget exits 2.
This check runs no driver and cannot predict timeouts or driver errors.

Generation (0) cross-checks reset and all reachable state/action successors in
the generated protocol against the exported graph. It writes a protocol DSL,
a full observation map, a bound `xiryu-test-plan/v1` plan and `mapping.json`.
Use the mapping to implement the flat state and operation names. A synchronized
group is one atomic driver operation. The plan probes every group in each
reachable state along one shortest path, including disabled actions.
The fixture keeps declared values even when no legal path reaches them. For example, applying a disabled charge and returning a declared but unreachable paid state reports GUARD_FALSE. Values outside the declaration can still cause INVALID_TRACE. The fixture encodes the reachable transition graph, with `forbid false` as
a placeholder. Regenerate after source changes. It requires a unique reset,
determinism, distinct protocol identifiers and a small enough model for
the protocol and conformance limits. Unsafe, incomplete and invalid products
do not produce a suite. Existing output directories are refused.

The correct driver yields CONFORMS (0) with 12 resets and 24 steps including
8 rejections. The buggy version releases stock after payment and yields
CONFORMANCE_VIOLATED (1), GUARD_FALSE at step 3. This tests the observed
serial paths. It does not cover hidden state, concurrent implementation
schedules or histories that reach the same abstract state by other paths.
