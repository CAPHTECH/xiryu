# Fair completion and recovery on finite products (#184)

[Product::progress](../../src/compose/progress.rs) checks a response on the
[finite product](composition.md). Run the [client update and authentication
example](composition/product/progress.rs) from the repository root with
CaDiCaL on PATH.

```sh
(cd xiryu-kernel && cargo build --release)
cd xiryu-forge-rs
cargo test -p xiryu-forge-rs --lib compose::progress
cargo test --example patch_analysis product::progress
cargo run --release --example patch_analysis
```

## Reading the result

A response means `G(trigger -> F goal)`. Every occurrence of the trigger
on every fair maximal execution must have a goal at that position or later.
An earlier goal cannot discharge a later trigger. Each pattern is a
conjunction of equalities on public observations. An empty pattern is true.

A state with no outgoing edge ends a maximal finite execution. It is a
normal end if it matches `normal` and a deadlock otherwise. An empty
`normal` therefore classifies every stop as normal. All such executions
count regardless of fairness. For this formula the effect is the same as
repeating the last observation forever. A pending obligation fails even at
a normal end. Check `stops` separately for deadlocks without a pending
obligation. Each stop includes a path and missing source edges or guards.

Three questions can have different answers.

* Operation coverage (#160) asks whether each required action can occur
  somewhere. `status` retains the product result, including `Blocked` when
  exploration completed with missing operations.
* Recovery reachability (#175) asks for a possible path. `goal_reachable`
  checks this from each reachable trigger state, ignoring fairness. It is
  absent without a trigger or a complete graph.
* `verdict` checks all fair executions. `Satisfied` applies only to the
  supplied response and assumptions. Safety rules are observations and
  never remove edges. Check product safety separately.

A depth or tuple cutoff returns `Incomplete` even if all observed paths
look good. The trigger count is then unknown (`None`). Empty stop and gap
lists on a cutoff give no guarantee. An empty initial set gives `NoInitial`.
After complete exploration, the checker first tests for any fair maximal execution (`NoFairExecution`
if absent), then for any reachable trigger (`UnreachableTrigger`), then for
a trigger on some fair maximal execution (`NoFairTrigger`). Only then does
it return `Violated` with a witness or `Satisfied`.

## Fairness and synchronization

Each assumption names an action such as `patch.patch_finish`. A local
action needs a source edge and a true guard in the current global state.
A solo action can then execute. In a synchronization group all members
must be ready in the same prestate and execute together. Taking the group
counts for every member. Fairness is per action, covering all its target
choices collectively. Assumptions are conjoined and filter infinite runs.

* Weak fairness requires infinitely many occurrences if the action stays
  enabled from some point onward.
* Strong fairness requires infinitely many occurrences if the action is
  enabled infinitely often.

Use `Joint` for actual product enablement. `Local` tests the hypothesis
that owner readiness alone creates the obligation to take the whole group.
The first reachable mismatch for each named action is recorded in `gaps`.
With no mismatch, the two enablement predicates agree everywhere reachable,
so joint fairness implies the corresponding local condition. A mismatch
requires separate justification before relying on a local assumption.
The checker reuses no local liveness proof and produces no kernel certificate.

## Example outcomes

The example uses depth 6 and a budget of 128 tuples. Finishing the update
and retiring the old method together requires the update to be finished
already. This deadlocks after start. Removing that synchronization while
keeping the retirement guard lets the client finish first.

With retries, the gate alternates between two phases. The independent flat
reference checks every labeled edge and evaluates the only unfinished
infinite run, alternating between states 1 and 9.

| Availability of finish partner | No fairness | Weak joint | Strong joint | Weak local |
| --- | --- | --- | --- | --- |
| Both phases | Violated | Satisfied | Satisfied | Satisfied |
| One phase | Violated | Violated | Satisfied | Satisfied |
| Neither phase | Violated | Violated | Violated | NoFairExecution |

With one phase available, the local hypothesis hides a real starvation
trace permitted by weak joint fairness. With neither available it excludes
every execution.

For recovery the trigger is zero authentication routes after cutover and
the goal is one route. A retry loop defeats even strong fairness when
restore has no edge. Enabling restore makes recovery possible. Adding weak
fairness on the continuously enabled restore guarantees it. A backup
prevents the outage, yielding `UnreachableTrigger`.

## Why a finite search covers infinite runs

The checker expands each reachable state once in breadth-first order.
The tuple budget counts candidate initial states and all successor tuples
from each expanded state, including parallel action labels and back edges.
`Product::check` retains distinct histories and may exhaust the same budget
earlier. The full private state determines every outgoing edge and public
observation. All paths to the same state admit the same suffixes.

From each trigger the checker searches through goal-free
states for a genuine terminal or a fair cycle. Enablement includes exits
to the goal. A finite graph's infinitely recurring states form a strongly
connected set containing a cycle.

In a cyclic strongly connected component, select an internal taking edge
for each assumption that has one. Without such an edge, weak fairness
needs a disabled state to visit, otherwise discard the component. Strong
fairness excludes every enabling state from recurrence, so remove those
states and recompute components. This preserves any possible fair recurrent
set. Strong connectivity lets one closed walk visit all selected edges
and disabled states. Repeating it satisfies all assumptions.

Witness indices start at zero. `trigger_at` starts the unanswered suffix.
For a loop the last state equals the state at `loop_start`. Repeat the
actions after that index through the last step. The trace includes
per-state readiness and a fairness audit over one loop. The checker replays
the trace and checks the unanswered suffix and audit before returning it.
