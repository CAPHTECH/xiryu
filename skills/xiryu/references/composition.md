# Check interacting requirements

Use native `compose` for declarative DSFLs (scalars plus finite `struct` / `map` / `rel` / `set` / `pool` cells and bounded nondeterministic actions) and Boolean .xry components, cross-component safety and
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

## Check required actions

Use `--strategy auto` for a single model whose only obligations are required
actions. For example, six independent [channels](../../../examples/composition/channels/independent.json)
cycle through four phases each. From the repository root run

```sh
x=xiryu-forge-rs/target/release/xiryu
m=examples/composition/channels/independent.json
"$x" compose --strategy auto --json "$m"                # SAFE, exit 0
"$x" compose --strategy full --json "$m"                # INCOMPLETE, exit 3
"$x" compose --max-tuples 30000 --json "$m"             # SAFE, exit 0
"$x" compose --strategy auto --depth 0 --json "$m"      # INCOMPLETE, exit 3
```

Read `schema` first. A reduced success uses `xiryu-compose-reachability/v1`.
Here `strategy` is `local`, `checked_states` is 24 and `required_actions` is 24.
`result` is SAFE and `exit_code` is 0. Each action can occur on some path.
This gives no single schedule containing all actions, progress guarantee,
graph, implementation check or kernel proof.

After validating the whole model and checking that every component can
start, the checker takes each owner of required actions and includes all
guard dependencies and synchronization partners transitively. Outside
components can remain idle. If any of these checks needs multiple components,
the reduced strategy is `contracts`. Counts sum the reachable states of
these projections, including repeated work when they overlap. The complete
product here has 4,096 reachable states. Depth and tuple limits apply to
each search separately, including a fresh full search on fallback.

The default `full` strategy returns `xiryu-compose/v1`. Use it for consumers
that expect this schema or need concrete state counts. Comparisons, graph
export and external operations always use full search. Without forbidden
patterns, auto falls back to full search if no action is required, a
projection covers all components, or a projection is blocked or unfinished.
Auto can cost more than full search. Invalid inputs still exit 2.

## Retry a tuple limit automatically

Choose a starting strategy for a single model with forbidden patterns.

| Situation | Start with | Reason |
| --- | --- | --- |
| Small product or a concrete graph needed | `full` | Direct exploration avoids retries. |
| Unknown structure and no cache wanted | `auto` | Preserve a completed full report and try other searches after a tuple cutoff. |
| Independent groups, especially after local edits | `impact` | Search the dependency scopes directly and revalidate unchanged scopes. |
| Many states agree on forbidden conditions and refinement previously needed splits | `refine-cached` | Reuse compatible partitions across runs. |

The [M14 measurements](../../../research/composition-strategies/M14.md)
show the cost of unsuccessful attempts. A cached run can still take as
long as a fresh one. When the result is INCOMPLETE, inspect the cutoff
and increase the relevant limit if feasible before drawing conclusions.

For a single model with forbidden patterns (including imported rules),
`--strategy auto` starts with full search. If that search reaches
`TupleLimit`, auto tries [refinement](#refine-abstract-counterexamples)
with the same limits. If refinement is inconclusive, auto tries the
[dependency scopes](#recheck-affected-requirements) with those limits and
no cache access. Neither retry applies to comparisons, graph export,
external operations or `--incremental`. A depth cutoff alone never triggers them.

```sh
x=xiryu-forge-rs/target/release/xiryu
d=research/composition-abstraction
"$x" compose --strategy full --json --max-tuples 14 "$d/approved.json"  # INCOMPLETE (3)
"$x" compose --strategy auto --json --max-tuples 14 "$d/approved.json"  # SAFE (0)
"$x" compose --strategy auto --json --max-tuples 14 "$d/pending.json"   # VIOLATION (1)
"$x" compose --strategy auto --json --max-tuples 10 "$d/pending.json"   # INCOMPLETE (3)
```

Read `schema` before interpreting the result. A completed refinement returns
`xiryu-compose-refinement/v1`. Its `round_states` counts only abstract
searches. A successful final retry returns SAFE (0) with
`xiryu-compose-impact/v1`, fresh scopes in `checked`, empty `reused` and
zero `validated_states`. These counts exclude the earlier attempts. If both
retries are inconclusive, auto keeps the original `xiryu-compose/v1` report,
including partial violation traces, and INCOMPLETE (3). A retry error exits 2.
Each refinement round and each dependency scope gets its own search
budget, so `--max-tuples` does not cap total work.
When you expect the concrete search to run out
of tuples, use `--strategy refine` to try the abstraction first. It took
less time and memory in both [expanded publication examples](../../../research/composition-strategies/README.md).

## Refine abstract counterexamples

Use `compose --strategy refine` for a single model with forbidden patterns
when many local states agree on the conditions in those patterns. This is
separate from the standalone `refine` command. Try the two publication policies
from the [abstraction experiment](../../../research/composition-abstraction/README.md).

```sh
x=xiryu-forge-rs/target/release/xiryu
d=research/composition-abstraction
"$x" compose --strategy refine --json "$d/approved.json"           # SAFE, exit 0
"$x" compose --strategy refine --json "$d/pending.json"            # VIOLATION, exit 1
"$x" compose --strategy refine --depth 0 --json "$d/pending.json"  # INCOMPLETE, exit 3
```

Read `schema` first. With `xiryu-compose-refinement/v1`, `round_states` counts
reachable abstract states in each search. Each entry in `splits` explains a
rejected candidate. It gives the `target` (`rule:NAME` or `require:OWNER.OP`),
the `actions` grouped by step, the first infeasible `step` (starting at 1)
and the `owner` whose states were separated.

Both policies initially admit submit → publish → reject in the abstraction.
With approval required, step 2 cannot run after submission. The checker
separates pending and approved drafts, then searches again. Both rounds
reach four abstract states (`[4, 4]`). The final `violations` map is empty.
When publishing a pending draft is allowed, the same path replays on the
original model. Inspect `violations.live_draft` for the concrete trace,
including the initial state. The search took one round (`[4]`).

Each component initially groups states by the truth of its forbidden
conditions. The abstraction preserves all concrete steps but may allow
extra ones. A failed replay triggers a split and a new search. SAFE requires
a complete search without violations and a concrete path for each required
action. VIOLATION gives a replayed trace per violated rule. Neither result
establishes progress or implementation conformance.

Comparisons, graph export, external operations and models without forbidden
patterns use full search (`xiryu-compose/v1`). A blocked, contradictory or
incomplete abstract search also falls back to full search. Depth and tuple
limits apply separately to each round and to fallback. Repeated searches
can cost more than full search. Invalid inputs still exit 2.

## Reuse refined partitions

Choose `compose --strategy refine-cached` in a trusted working directory
when you repeatedly check a model with forbidden patterns and see the same
splits. It starts the next search with any compatible local partitions.
Try the publication example in a temporary directory from the repository root.

```sh
x=xiryu-forge-rs/target/release/xiryu
d=$(mktemp -d)
mkdir "$d/model" "$d/composition-change"
cp research/composition-abstraction/concrete.dsl "$d/model/"
cp research/composition-change/site.dsl "$d/composition-change/"
m="$d/model/policy.json"
cp research/composition-abstraction/approved.json "$m"
"$x" compose --strategy refine-cached --json "$m"                 # SAFE (0), [4, 4]
"$x" compose --strategy refine-cached --json "$m"                 # SAFE (0), [4]
"$x" compose --strategy refine-cached --json --max-tuples 8 "$m"  # SAFE (0), [4]
cp research/composition-abstraction/pending.json "$m"
"$x" compose --strategy refine-cached --json --max-tuples 14 "$m" # VIOLATION (1), [6]
"$x" compose --strategy refine-cached --json --max-tuples 13 "$m" # VIOLATION (1), [4]
"$x" compose --strategy refine-cached --json --max-tuples 14 "$m" # VIOLATION (1), [4]
```

On completion, `xiryu-compose-refinement-cached/v1` adds `reused` to
the [refinement fields](#refine-abstract-counterexamples). It lists owners
whose saved partitions were used in the completed attempt. The first run
splits draft states. The second reports `reused: ["draft"]` and checks four
abstract states in one round. Changing the publication guard still lets
the checker use the draft partition. It now replays the concrete violation
on the **current** model. Read `violations.live_draft` for the three actions.

If the saved partitions prevent completion, the checker retries fresh
refinement before falling back to full search. At 13 tuples the fresh
attempt succeeds with `reused: []`. It needs no extra splits, so its empty
snapshot replaces the draft partition. Raising the limit back to 14 starts
fresh. Alternating policies can lose useful splits this way. Counts and splits
describe only the completed attempt. Each search gets the original limits. Extra attempts
can increase total cost. A hit does not guarantee a speedup.

Only this strategy reads or replaces
`.xiryu-cache/<manifest filename>.partitions.json` beside the model.
The file contains local fingerprints and block numbers indexed by private
state. A hit requires a matching engine version and local domain. The
partition must preserve every current forbidden test and distinguish more
states than the initial grouping. The checker rebuilds the product, searches
again and verifies concrete paths for required actions and reported violations.
Missing, incompatible or malformed entries are ignored. Delete the file to
start fresh. Only completed SAFE or VIOLATION reports can update the file.
A write failure warns on stderr and preserves the verdict.

Comparisons, graph export, external operations and models without forbidden
patterns use full search without accessing this file. On full fallback
read `xiryu-compose/v1`. Use `--strategy refine` for ordinary refinement
without a cache.

## Recheck affected requirements

Use `compose --strategy impact` in a trusted working directory when a model
has forbidden patterns and some components can change independently. Each
rule starts with the owners it observes (plus its declared owner for a
guarantee or assumption). Each required action starts with its owner.
Include guard dependencies and synchronization partners transitively.
Requirements with identical owner sets share a search.

Try adding an independent log to checkout. Then require a second log action
and finally remove the guard that protects paid orders.

```sh
x=xiryu-forge-rs/target/release/xiryu
d=$(mktemp -d)
cp examples/composition/{stock.xry,payment.xry,checkout.json} "$d/"
m="$d/checkout.json"
python3 - "$m" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
doc = json.loads(p.read_text())
doc["components"]["log"] = "stock.xry"
doc["require"].append("log.reserve")
p.write_text(json.dumps(doc))
PY
"$x" compose --strategy full --max-tuples 5 --json "$m"  # INCOMPLETE (3)
"$x" compose --strategy auto --max-tuples 5 --json "$m"  # SAFE (0), 5 fresh, no cache
"$x" compose --strategy impact --json "$m"  # SAFE (0), 5 checked, 0 validated
"$x" compose --strategy impact --json "$m"  # SAFE (0), 0 checked, 5 validated
python3 - "$m" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
doc = json.loads(p.read_text())
doc["require"].append("log.release")
p.write_text(json.dumps(doc))
PY
"$x" compose --strategy impact --json "$m"  # SAFE (0), 2 checked, 3 validated
python3 - "$m" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
doc = json.loads(p.read_text())
del doc["guards"]["stock.release"]
p.write_text(json.dumps(doc))
PY
"$x" compose --strategy impact --json "$m"  # VIOLATION (1), full search
```

In `xiryu-compose-impact/v1`, SAFE (0) establishes all current forbidden
patterns are avoided and every required action can occur. Inspect `checked`
for fresh searches and `reused` for revalidated scopes. Both list `owners`,
`rules`, `required` and `states`. The totals `checked_states` and
`validated_states` count overlapping scopes separately. Here only the two
log states need a fresh search after adding `log.release`. Removing the guard
produces the full witness `stock.reserve → payment.charge → stock.release`.

Only reduced SAFE under explicit `--strategy impact` can update
`.xiryu-cache/<MODEL basename>.impact.json`
beside the model. The CLI checks every component has a feasible start.
For matching projected models, engine version and limits, it checks saved
states and distances against current starts, every enabled transition,
safety and required actions. Missing or invalid entries trigger fresh
searches. A write failure warns. Each scope gets the specified search limits.
Even a cache hit visits states and edges, so elapsed time may increase.

If any scope covers the entire product, a forbidden pattern is empty or a
scope fails to establish SAFE, read the ordinary full result
(`xiryu-compose/v1`). Comparisons, graph export, external actions and models
without forbidden patterns also use full search. Use `compose OLD MODEL`
to compare versions. Impact checks only current requirements and cannot
establish preservation of deleted rules or implementation conformance.

## Reuse required action paths

Use `--incremental` for repeated required-action checks in a trusted working
directory. It enables the projection checks of `--strategy auto` and keeps
full search for forbidden patterns. Explicit `full`, `impact`, `refine` and `refine-cached`
conflict with `--incremental` (exit 2), even if followed by another strategy.
Only `--incremental` accesses the required-action cache.

From the repository root, run these commands on a fresh copy. The edit removes
one requirement on c5 while keeping its four transitions.

```sh
x=xiryu-forge-rs/target/release/xiryu
d=$(mktemp -d)
cp examples/composition/channels/{channel.dsl,independent.json} "$d/"
m="$d/independent.json"
"$x" compose --incremental --json "$m"    # SAFE (0), 6 checked, 24 fresh states
"$x" compose --incremental --json "$m"    # SAFE (0), 6 reused, 0 fresh states
python3 - "$m" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
doc = json.loads(p.read_text())
doc["require"].remove("c5.advance3")
p.write_text(json.dumps(doc))
PY
"$x" compose --incremental --json "$m"    # SAFE (0), only c5 checked, 4 fresh states
"$x" compose --incremental --json --depth 0 "$m"  # INCOMPLETE (3), full search
```

On reduced success, `xiryu-compose-incremental/v1` lists owner names in
`checked` (fresh search) and `reused` (replayed paths). `checked_states`
counts only fresh searches. Zero still involves loading and validating the
model, checking initial conditions and replaying paths. `required_actions`
counts operations across both lists, 24 before the edit and 23 after it.

Each owner needs matching projected states, transitions, initial conditions,
required actions, guard and synchronization dependencies, limits and version.
Every required action must occur on a valid replay in the current projection.
An invalid or missing entry triggers a new search. If projection fails, read
the full `xiryu-compose/v1` report. A hit establishes
reachability only. It does not reproduce a full graph, attest to historical
search costs or guarantee a speedup.

A successful reduction can replace `.xiryu-cache/<manifest filename>.cache.json`
next to the manifest. It contains action names and private state indices.
Keep this disposable file local. Delete it for a cold run. Full search, errors
and cutoffs leave the last successful snapshot untouched. A failed write
warns on stderr and leaves the verdict intact.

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

## Compare changed requirements

Run `compose OLD MODEL` to see whether a change affects reachable behavior,
requirements or both. For example, add a rule forbidding all captured payments
without changing any operation.

```sh
x=xiryu-forge-rs/target/release/xiryu
d=$(mktemp -d)
cp examples/composition/{checkout.json,stock.xry,payment.xry} "$d/"
python3 - "$d" <<'PY'
import json, pathlib, sys
d = pathlib.Path(sys.argv[1])
doc = json.loads((d / "checkout.json").read_text())
doc["forbid"]["no_payment"] = {"payment.paid": True}
(d / "revised.json").write_text(json.dumps(doc))
PY
"$x" compose --json "$d/checkout.json" "$d/revised.json"  # CHANGED (1)
"$x" compose --json "$d/revised.json"                     # VIOLATION (1)
```

Both summaries cover three states. Only `old.safe` is true.
`delta.changed_rules` lists `no_payment`. Both `added` and `removed` are null.
Read `model.violations.no_payment` for the reserve and charge steps. The
new rule fails, but no previously satisfied rule regressed.

Within a comparison the CLI can reuse the complete baseline graph, including
one with blocked actions. This requires matching component and state layouts,
public values, initial conditions, operation names and synchronization.
For each operation group with changed guards or transitions, the CLI checks
the ordered successor states at every reachable private state. When they all
agree, it reuses the paths and checks the candidate rules and required
actions again. Otherwise it explores the candidate independently. A cutoff
on the baseline also requires a separate candidate search.

This is automatic for all comparison strategies. It creates no cache,
does not increase either search budget and keeps `xiryu-compose/v1`.
The report has no reuse indicator. MATCH does not rule out edits to
unreachable transitions. Compare model files separately to audit those edits.
See the [comparison measurements](../../../research/composition-strategies/M15.md).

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
as `diff`. Use BMC or induction with named operations (deterministic or bounded
nondeterministic such as `havoc` or disjunctive timeouts/errors) and scalar
Boolean, integer, enum, or finite `struct` / `map` / `rel` / `set` / `pool` cell
fields (using dotted/indexed display names like `idp.revoked[alice]`,
`app.cfg.fail_closed`, `cluster.pods[0].healthy`, `acl.members[alice]`).
Global raw transitions, `queue` / `bag` container internals
(`is_container_internal`), fairness and temporal obligations are unsupported
(`ERROR`, exit 2). Components retain initial conditions, assumptions and local
forbidden valuations, including those unreachable before a change. Each forbidden
valuation becomes a named product rule.
Compare matching field types, integer ranges and enum label sets. Changes to
these domains exit 2 even if the same values are reachable. Component import
errors (including rejected validation, malformed dotted names, and local
enumeration limits) stop with exit 2.
Import enforces finite budgets: at most `4096` local reachable states, `100000`
state/action pairs, `4096` forbidden valuations, and `256` nondeterministic
successor branches per state/action step per component. Product limits
(`--depth` / `--max-tuples`, exiting `3` `INCOMPLETE`) are separate.
No induction, temporal, or DRAT kernel proof transfers to the product.

Optional `external = ["owner.op", ...]` classifies partner or environment
actions in TOML/JSON manifests (empty/malformed, duplicate, or unknown entries
exit `2`). When `external` is omitted, `xiryu-compose/v1` preserves the exact
baseline schema (no `external_actions` or `external` keys emitted). When at
least one external action is declared, `model.external_actions`,
`delta.impact.external_actions`, and `delta.impact.first_divergence.*.external`
are included. See [`examples/composition/multi_vendor/`](../../../examples/composition/multi_vendor/README.md):

```sh
x=xiryu-forge-rs/target/release/xiryu
d=examples/composition/multi_vendor
"$x" compose --json --graph "$d/safe.toml"          # SAFE, exit 0
"$x" compose --json "$d/unsafe.toml"                # VIOLATION, exit 1
"$x" compose --json "$d/safe.toml" "$d/unsafe.toml" # CHANGED, exit 1
"$x" compose --json --depth 1 "$d/safe.toml"        # INCOMPLETE, exit 3
```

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
For example, `compose` can inspect a map cell such as `idp.revoked[alice]`,
but the bracketed name cannot be exported as a protocol identifier (exit 2).

The correct driver yields CONFORMS (0) with 12 resets and 24 steps including
8 rejections. The buggy version releases stock after payment and yields
CONFORMANCE_VIOLATED (1), GUARD_FALSE at step 3. This tests the observed
serial paths. It does not cover hidden state, concurrent implementation
schedules or histories that reach the same abstract state by other paths.

## Replay one difference

Use a paired plan when a comparison found a difference and you can drive
both versions through the same operations. From a checkout with a release
build and CaDiCaL, run the following against the disposable editorial drivers.
The final two commands deliberately test the opposite implementation.

```sh
x=xiryu-forge-rs/target/release/xiryu
d=research/composition-change
out=$(mktemp -d)/pair
"$x" test plan generate --compose "$d/reopened.json" --against "$d/original.json" \
  --observe draft --refusals --out "$out"
replay_editor() {
  side="$out/$1"
  "$x" conformance --domain protocol "$side/model.dsl" "$side/obs.toml" \
    --plan "$side/plan.json" --json --cmd "$2"
}
replay_editor old "python3 -B $d/editor.py"
replay_editor model "python3 -B $d/editor.py --reopen-live"
replay_editor old "python3 -B $d/editor.py --reopen-live"
replay_editor model "python3 -B $d/editor.py"
```

Generation emits `xiryu-compose-plan/v1` with GENERATED (0). In the
`witness`, only the old version can approve and then refuse reopening.
The full `actions` list restores the intervening publication. Each directory
contains a protocol, observation map, action mapping and one bound
`strict_probe` for those same three requests. Check each mapping and keep
each plan with its own files. Generation runs no driver.

| Plan | Driver | Expected replay |
|---|---|---|
| old | original | CONFORMS (0), one rejection |
| model | reopened | CONFORMS (0), no rejections |
| old | reopened | CONFORMANCE_VIOLATED (1), GUARD_FALSE at step 3 |
| model | original | CONFORMANCE_VIOLATED (1), ENABLED_REJECTED at step 3 |

Repeat `--observe` for a joint view. Use `--refusals` to observe failed
attempts and `--suggest-observations` to try additional owners if needed.
`owners` gives the final view and `only_in` the side admitting the witness.
By default the generator selects one shortest visible witness, then finds a shortest
sequence for that witness using only whole operation groups declared by
both versions. A difference at reset needs no requests. The other version
can diverge earlier in the sequence. Drivers must handle hidden requests
and report the full state. This checks just one serial case per version.

Both products must be comparable, complete, SAFE and suitable for the
deterministic protocol with a single reset. The generator checks the
selected steps and replay budget before writing into a new directory.
BLOCKED or VIOLATION exits 1. Invalid input, unsupported protocols and
existing output paths give errors (2). INCOMPLETE (3) produces no plan.
Read `reason` for NoDifference, NoCommonPath, ProductLimit, PairLimit,
CandidateLimit or LiftLimit. NoCommonPath concerns the selected witness
only. Another difference could have a shared path. In addition to the
comparison limits, `--max-tuples` separately bounds distinct pairs of
internal state and witness position during recovery, including reset and
completion.

## Find the shortest shared input

Use `--shortest-common` after NoCommonPath or when you want the fewest
requests to send to a driver. For example, a new stock service adds
`extra` and disables `release`. The first visible difference uses
`extra`, which the old service does not declare. Both services still
declare `reserve` and `release`.

```sh
x=xiryu-forge-rs/target/release/xiryu
d=$(mktemp -d)
cp examples/composition/stock.xry "$d/old.xry"
cat > "$d/model.xry" <<'XRY'
mode bmc
steps 3
var reserved
init not reserved
action reserve: not reserved => next.reserved
action release: false => not next.reserved
action extra: not reserved => next.reserved
forbid false
XRY
for side in old model
do
  printf '{"components":{"v":"%s.xry"},"require":["v.reserve"]}\n' "$side" > "$d/$side.json"
done
stock_plan() {
  "$x" test plan generate --compose "$d/model.json" --against "$d/old.json" \
    --observe v --out "$d/pair" "$@"
}
stock_plan                    # INCOMPLETE (3), NoCommonPath
stock_plan --shortest-common  # GENERATED (0)
```

The first command leaves the output path free. The second generates
`actions` equal to `[["v.reserve"],["v.release"]]` with `only_in` set to
`old`. Only the old model can apply both requests. Replay the two plans
against the implementations to check that prediction.

The search tries both directions. Each request must be a whole group
declared on both sides. Hidden steps count, a synchronized group costs
one request and reset costs zero. With `--refusals`, a visible refusal
also costs one request. The other model may use **any** of its own
operations to explain the observed history, including private hidden
paths. A different response to one particular input can still be
consistent with the same set of visible histories.

With `--suggest-observations`, first try the selected owners, then the
fewest additional owners in name order. Minimize requests within the
first successful view. `--max-tuples` bounds distinct pairs of a source
state and a set of compatible opposite states separately per direction
and view. A matched reset counts. Revisits and unmatched endpoints are free.
The product and candidate limits still apply.

NoCommonDifference means no shared input produced a visible history unique
to one version in any view searched. CommonLimit means at least one
direction ran out of space for the next search depth. The search finishes
checking for differences at the current depth and stops before going
deeper in either direction. Both reasons return INCOMPLETE (3) and write
no files. The same safety, protocol and replay limits apply as for
[the default paired plan](#replay-one-difference).

## Cover multiple differences

Use `--cover-differences` when one change could mask another in a single
probe. Here the new service accepts rush reservations and stops releasing
stock. Run this from a checkout with a release build and CaDiCaL.

```sh
x=xiryu-forge-rs/target/release/xiryu
d=$(mktemp -d)
cat > "$d/old.xry" <<'XRY'
mode bmc
steps 3
var reserved
init not reserved
action reserve: not reserved => next.reserved
action rush: false => next.reserved
action release: reserved => not next.reserved
forbid false
XRY
sed -e 's/rush: false/rush: not reserved/' -e 's/release: reserved/release: false/' \
  "$d/old.xry" > "$d/model.xry"
for side in old model
do
  printf '{"components":{"v":"%s.xry"},"require":["v.reserve"]}\n' "$side" > "$d/$side.json"
done
"$x" test plan generate --compose "$d/model.json" --against "$d/old.json" \
  --observe v --refusals --cover-differences --out "$d/pair"
```

Expect GENERATED (0), schema `xiryu-compose-suite/v1`, `difference_count`
4 and two entries in `cases`. Each input distinguishes the versions in
both directions because refusals are visible.

| Shared input from reset | Old | Model |
|---|---|---|
| `v.rush` | refused | applied |
| `v.reserve`, then `v.release` | applied, applied | applied, refused |

The report links each case ID and full `actions` sequence to its
`differences`. Each difference gives the admitting side (`only_in`) and
its visible `witness`. The plans in `old/` and `model/` contain the same
two strict probes, each bound to its own protocol. Replay each plan with
its corresponding driver as in [Replay one difference](#replay-one-difference).
Generation does not run either implementation.
If the fixture can reset safely after a mismatch, add
[`--continue-on-violation`](test-plans.md#continue-after-a-case-violation)
to each `conformance --plan` invocation. Match each `plan.results` ID to
the generated case. A failed case can stop before the distinguishing
request, and `NOT_RUN` cases give no evidence.

For the selected owners, the search follows shared inputs until the
opposite model can no longer explain the visible history, including
through its own hidden operations. Each such first difference is keyed
by side, observed pre-state, whole final request group, outcome and
observed post-state. Keep one shortest input per key, counting hidden
steps. Identical inputs share a case. Different resets give one empty
case covering both initial observations. This covers neither later
changes behind an already distinguishing prefix nor every history or
root cause. The number of cases need not be minimal.

The suite includes the [shortest shared input](#find-the-shortest-shared-input)
search rules. Adding `--shortest-common` is optional. With
`--suggest-observations`, only the first successful view is covered.
NoCommonDifference or a search cutoff such as CommonLimit gives
INCOMPLETE (3) with no output directory, even if some cases were found.
Exceeding the plan limits (10,000 cases or 1,000 requests per case) or
the shared replay budget gives an error (2) before writing the plans.

## Summarize paired replays

Use `test plan summarize DIR OLD_REPORT MODEL_REPORT` to review saved
results in the order of the generated differences. Keep the full output
directory from `--cover-differences`. The generator also saves its stdout
as `DIR/suite.json`. For an older pair, save the original generation JSON
there if you still have it, or generate and replay a fresh pair.

From a built checkout, compare the two editorial drivers. Both sides
request approval, publication and reopening. The old driver refuses the
last request and the new driver accepts it.

```sh
x=xiryu-forge-rs/target/release/xiryu
d=research/composition-change
work=$(mktemp -d)
pair="$work/pair"
"$x" test plan generate --compose "$d/reopened.json" --against "$d/original.json" \
  --observe draft --observe site --refusals --cover-differences --out "$pair" || exit $?
replay() {
  "$x" conformance --domain protocol "$pair/$1/model.dsl" "$pair/$1/obs.toml" \
    --plan "$pair/$1/plan.json" --continue-on-violation --cmd "$2" --json-out "$work/$1.json"
}
replay old "python3 -B $d/editor.py" || exit $?
replay model "python3 -B $d/editor.py --reopen-live" || exit $?
"$x" test plan summarize "$pair" "$work/old.json" "$work/model.json"
```

Expect GENERATED (0), two CONFORMS replays (0) and a
`xiryu-compose-summary/v1` report with CONFORMS (0). One case covers
two differences. Each row of `differences` gives the `case_id`, admitting
side (`only_in`), expected visible history (`witness`) and both case
results (`old`, `model`). Here all four case status entries read PASS.
`counts` counts differences, so it reports two CONFORMS.

To see a mismatch, replay the old driver against the new plan in the
same shell. The following commands intentionally exit 1.

```sh
replay model "python3 -B $d/editor.py"
"$x" test plan summarize "$pair" "$work/old.json" "$work/model.json"
```

Expect CONFORMANCE_VIOLATED (1) on both rows. Both refer to the same
`ENABLED_REJECTED` at step 3 on `draft_reopen`. A violation can occur
before the distinguishing step. The witness describes the model's
history, even when a driver never reached it. Step 0 means reset.

An invalid projection takes precedence (INVALID_TRACE, 5), followed by a
violation (1), then INCOMPLETE (3) for an incomplete or unrun case. Only
two passing cases yield CONFORMS for a difference. Overall coverage can
still be insufficient (3) when every difference passed. The top-level
`old` and `model` give the original run statuses. Inconsistent or missing
inputs give an error (2) without a summary.

Summarization reads the suite, each side's `plan.json` and `mapping.json`
and the two reports. It checks the plan bytes against the reported digest,
the embedded document, ordered requests, observed prefixes and verdicts.
For each run where every case passed, it also checks the action coverage
totals against the observations. A failed run may lack the final observation.
It runs no driver. Use trusted artifacts and record driver revisions
separately. These checks do not authenticate a report or establish
conformance outside the replayed cases.

## Review an intentional change

When a new policy retires an old guarantee, compare both compositions even if each
is SAFE. From a built checkout, replay the [editorial decision E1](../../../research/composition-change/README.md):

```sh
x=xiryu-forge-rs/target/release/xiryu
d=research/composition-change
"$x" compose --json "$d/original.json" "$d/reopened.json"
```

Expect CHANGED (exit 1). The third operation, `draft.reopen`, breaks the old
`live_draft` prohibition. Check the approval record separately. E1 permits that
change and still requires withdrawal to remain reachable. Run
`python3 -B tests/test_composition_change.py` (OK, exit 0) for both fixed Plans
and the mismatched drivers. These serial checks leave published content identity,
atomicity and concurrent schedules unchecked.

## Compare visible histories

Use `compose --observe OWNER OLD MODEL` to check whether a difference
is visible to selected components. Repeat `--observe` for a joint view.
Both models must have comparable columns, including hidden ones. Specify
component names present in both models. A single manifest, an unknown name
or `--graph` with this comparison is an error (2).

Try the editorial example with a release build and CaDiCaL. Both versions
are safe under their own policies. Only the revised policy allows a draft
to reopen while its page stays online.

```sh
x=xiryu-forge-rs/target/release/xiryu
d=research/composition-change
old="$d/original.json"
new="$d/reopened.json"
"$x" compose --json --observe site "$old" "$new"                  # EQUIVALENT, CHANGED (1)
"$x" compose --json --observe draft "$old" "$new"                 # EQUIVALENT, CHANGED (1)
"$x" compose --json --observe site --observe draft "$old" "$new"  # DIFFERENT, CHANGED (1)
"$x" compose --json --observe site --max-tuples 1 "$old" "$new"   # INCOMPLETE (3)
```

Each component alone can still alternate between its two states.
Together they expose a history possible only in `model`: approve, publish,
reopen. The page stays online as the draft returns to editing. Look at
`delta.regressions.violations.live_draft` even when the site view agrees.

Read `xiryu-compose-observation/v1` in two parts.

- `full_result`, `old`, `model` and `delta` retain the ordinary comparison,
  including hidden changes, blocked requirements and violations. The report
  is unsuitable for redacting private information.
- `observation.owners` lists the selected names once in sorted order.
  `observation.result` is EQUIVALENT for equal finite history sets or DIFFERENT
  for a difference. For DIFFERENT, `only_in` identifies `old` or `model` and
  `witness` gives one shortest distinguishing history by visible step count.
  Its first frame gives the selected initial state and empty actions.
  Each later frame gives the selected actions of one atomic group and the
  resulting public state of all selected components. Visible self-loops count.
  The other members of a synchronized group are omitted. Steps involving
  only hidden components are silent. The default view excludes refusals.
  Both views exclude timing, fairness, infinite behavior and implementation
  conformance.

The checker keeps all possible internal states after each observed prefix,
including those reached by hidden steps. This can require exponentially many
pairs of state sets. `--max-tuples` limits each product search and separately
the number of distinct pairs. A product cutoff gives `reason: ProductLimit`,
a pair cutoff gives `reason: PairLimit`. In either case the observation and
overall verdict are INCOMPLETE (3). Inapplicable reason, side and witness
fields are null. DIFFERENT gives CHANGED (1). EQUIVALENT keeps the ordinary
verdict and exit code, so equality alone does not establish safety.

## Compare attempts including refusals

Use `--refusals` with `--observe OWNER OLD MODEL` when a caller can see
whether an operation was accepted. With a release build and CaDiCaL, try
the editorial comparison from the repository root.

```sh
x=xiryu-forge-rs/target/release/xiryu
d=research/composition-change
old="$d/original.json"
new="$d/reopened.json"
"$x" compose --json --observe draft "$old" "$new"                      # EQUIVALENT, CHANGED (1)
"$x" compose --json --observe draft --refusals "$old" "$new"           # DIFFERENT, CHANGED (1)
"$x" compose --json --observe draft --refusals --suggest-observations "$old" "$new"  # ALREADY_DIFFERENT (1)
"$x" compose --json --observe draft --refusals "$old" "$old"           # EQUIVALENT, MATCH (0)
"$x" compose --json --observe draft --refusals --max-tuples 1 "$old" "$new"  # INCOMPLETE (3)
```

In the old model, publication can happen out of sight after approval.
Reopening can then be refused. The new model always allows reopening
from the approved state. Both models still admit the same sequences of
applied draft operations. With refusals, `observation.only_in` is `old`
and the shortest witness has three frames.

| Actions | Outcome | Draft state |
|---|---|---|
| (none) | initial | editing |
| draft.approve | applied | approved |
| draft.reopen | refused | approved |

Read `xiryu-compose-refusals/v1` like the visible history report. Each
witness frame also has an `outcome`. If requested, `suggestion` uses the
same attempt semantics for every candidate and witness. A difference
gives CHANGED (1), equality keeps the ordinary verdict and a cutoff gives
INCOMPLETE (3). The full summaries, `full_result` and `delta` still describe
the underlying products. Omitting `--observe` is an error (2).

Each version admits attempts of its own declared operation groups,
including groups that can never run. An undeclared group supplies no
attempt. A synchronized group is tried as a unit, even if some members
are hidden. At a concrete state, an attempt is refused exactly when the
group has no successor. Refusal leaves that state unchanged and cannot
satisfy a required operation. A successful self-loop counts as applied.
After a refusal, only states consistent with it remain possible, and hidden
steps may run again. Hidden steps can make both outcomes possible after
the same visible history. Use this mode only if the caller can observe
the outcome. The model assumes a refusal has no side effects.

## Find missing observations

When a change is invisible to your current observers, add
`--suggest-observations` to a two-model `--observe` comparison. This asks
which additional components would let you see **a** difference in finite
histories. The original observers stay selected. Use the release build and
CaDiCaL from the previous example.

```sh
x=xiryu-forge-rs/target/release/xiryu
d=research/composition-change
old="$d/original.json"
new="$d/reopened.json"
"$x" compose --json --observe site --suggest-observations "$old" "$new"                  # FOUND, CHANGED (1)
"$x" compose --json --observe site --observe draft --suggest-observations "$old" "$new"  # ALREADY_DIFFERENT, CHANGED (1)
"$x" compose --json --observe site --suggest-observations "$old" "$old"                  # NONE, MATCH (0)
"$x" compose --json --observe site --suggest-observations --max-tuples 1 "$old" "$new"   # INCOMPLETE (3)
```

In the first report, `observation.result` stays EQUIVALENT and `full_result`
stays CHANGED. The suggestion adds `draft`. The witness shows the new
model approving, publishing and reopening the draft while the page stays
online. Repeat the comparison with both observers to check that history.

Read `suggestion.result` in `xiryu-compose-suggestion/v1` alongside the
original observation, both safety summaries and `delta`.

- FOUND gives one smallest set of extra component names in `added`.
  Ties use lexicographic order of the sorted names. For this joint view,
  `only_in` and `witness` give the side and one shortest distinguishing
  history as above. The overall verdict is CHANGED (1).
- ALREADY_DIFFERENT means the original `observation` already has a witness.
  NONE means no extension using components common to both versions can
  expose a difference. A rule can still have changed. Both results retain
  the original comparison verdict and exit code.
- INCOMPLETE (3) means the search stopped. Check `reason` for ProductLimit,
  PairLimit or CandidateLimit. The same `--max-tuples` value independently
  bounds each product, the pairs in each observation comparison and the
  number of extra sets tried. The original view costs no candidate slot.
  An unfinished earlier candidate prevents a minimum claim.

Only FOUND supplies extra names and a new witness. Other results use an
empty `added` list and null `only_in` and `witness`. Only INCOMPLETE has a
non-null `reason`. Candidate count can grow exponentially. The minimum is
by component count. Instrumentation cost, individual fields, coverage of
every change and the behavior of a running implementation remain unchecked.

## Check exploration limits

Before raising limits on a product of many components, check which combinations
must actually be possible. On Linux with a release build and CaDiCaL, run
`python3 -B research/composition-limits/measure.py` from the checkout. It exits 0
after checking 15 trials and a counterexample. Six independent four-phase
components reach TupleLimit (INCOMPLETE, exit 3) with the default budget and
finish with 4,096 states and 24,576 edges at `--max-tuples 30000` (SAFE, exit 0).
The [measurements](../../../research/composition-limits/README.md) include graph
serialization. A missing graph after a cutoff leaves the edge count unknown.
Adding synchronization changes the allowed histories and can hide a violation.
The final projection illustrates the loss of a distinction when only the public
site is observed. Use [visible histories](#compare-visible-histories) to
check all finite prefixes under an explicit observation choice.

## Evaluate local checks

Use these [checkout experiments](../../../research/compositional/README.md) to
decide whether a product search can be reduced. Run from a trusted, built Linux
checkout with Rust, Python 3.11+ and CaDiCaL. Each command exits 0 when the
expected outcomes, including the negative controls, are reproduced.

```sh
python3 -B research/compositional/measure.py
(cd xiryu-forge-rs && cargo test --release --test compositional_changes -- --nocapture --test-threads=1)
python3 -B research/composition-abstraction/check.py
python3 -B research/composition-impact/check.py --no-graph
python3 -B research/compositional/history/replay.py
```

- For independent components with product initial states and no shared guards,
  synchronization or cross-component rules, Rust `compose::contracts::Cache`
  can check reachability of each required action locally. Use the CLI for a
  complete graph. Its graph traversal can establish blockage even when the Rust
  fallback (`Product::check`, enumerating histories) hits a tuple limit.
  An incomplete search alone never establishes safety.
- For [interacting components and edits](../../../research/compositional/changes.md),
  check each assumption against its environment. Compare a warm cache with an
  empty one and a complete product. The ten revisions agree where complete.
  Reuse counts alone do not establish a speedup.
- [Replay abstract violations](../../../research/composition-abstraction/README.md)
  on the concrete product. Both coarse models report VIOLATION (1). Splitting
  pending from approved recovers SAFE (0) in one and VIOLATION (1) in the other.
- For [change impact](../../../research/composition-impact/README.md), omit
  `--no-graph` with Git and codegraphen 0.20.0 to check the empty test selections.
  Both modes run all four tests. A missing tool or changed selection fails the
  comparison (1), even if the regression tests behave as expected.
- For [historical replay](../../../research/compositional/history/README.md),
  Git must contain both revisions and Cargo must build them offline. With tar
  installed the script compares rule-specific witnesses before and after the
  fix. This single known regression cannot predict savings on another project.

These experiments exercise finite models and selected implementations.
The [automatic CLI strategy](#check-required-actions) reuses the Enabled
projections with graph traversal. Only [incremental mode](#reuse-required-action-paths)
persists paths across processes.

## Measure known regressions

When a direct regression already covers the input, measure how long it takes
to generate, replay and summarize both histories. From a built xiryu checkout
with Python 3.9 and a trusted full clone of grantjenks/python-sortedcontainers:

```sh
python3.9 -B research/paired-replay/measure.py /path/to/python-sortedcontainers
```

This executes historical Python code. Expect exit 0 and two lines (slice,
extend) with five trials and medians in milliseconds. Compare paired_fix
with direct_pair (one run per revision each). The driver supplies both
inputs. Costs for this single two-step case do not predict larger runs.
Each trial requires a direct
failure on the parent and success on the fix, CONFORMS (0) for the
historical pair and CONFORMANCE_VIOLATED (1) when the parent replaces
the fix. The old model describes a known rejection. Two difference rows
per case refer to one regression. These selected examples measure replay
cost and reproducibility. They cannot estimate discovery on unseen bugs.

## Replay unseen changes

To check what a generated plan misses, freeze the probes and the inclusion
criteria before reading the fixes. Use the same requirement plan on both
revisions when testing one unchanged requirement. A hypothetical refusal
model used to generate inputs need not describe the historical parent.

Reproduce the fixed SortedDict study from a built checkout using Python 3.9
and a trusted full clone. This runs historical Python code.

```sh
p=research/blind-dict
python3.9 -B "$p/replay.py" /tmp/sorted > /tmp/m25.jsonl &&
  diff -u "$p/results.jsonl" /tmp/m25.jsonl &&
  python3.9 -B "$p/confirm.py" /tmp/sorted
```

Expect ten CONFORMS records (each CLI exit 0) and a silent diff (0).
The runner can also record violations and exit 0, so inspect the records.
The separate follow-up exits 0 after confirming a NameError vs a count of
2 and missing vs complete key iteration after in-place union. Iterating
values did not exercise count. A passing replay covers only the specified
inputs and observations. These examples are now known regressions.
