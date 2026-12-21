# Check interacting requirements

Use native `compose` for finite Boolean components, cross-component safety and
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
  Each component uses BMC, up to eight Boolean variables, named framed
  actions and literal `forbid false`. Put real safety rules in the manifest.
  The importer rejects local safety predicates, maps, global transition
  constraints and temporal properties. All variables are observable.
- A pattern is a conjunction of Boolean equalities. An empty pattern is
  true. Optional `initial` filters the Cartesian product of local initial
  states. `guards` adds preconditions to local operations.
- Operations interleave by default. For example,
  `"sync": [["stock.reserve", "payment.charge"]]` replaces both solo steps
  with one atomic operation. Guards read the same prestate. This would
  block checkout with the example's charge guard. Each member must come
  from a different component and may belong to only one group.
- Supply at least one named `forbid` pattern or one `require` action.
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

This is explicit model exploration. It gives no kernel proof, translation
validation, guarantee of requirement completeness or implementation test.
