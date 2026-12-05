# Interpreting xiryu results

Source of truth: `xiryu-forge/runner.py`, `bmc_compiler.py`, `mutator.py`, `xiryu.py`.

## What each mode actually checks

Let N = `steps`.

| Mode | Phases (stop at the first non-VERIFIED one) | VERIFIED means |
| :--- | :--- | :--- |
| `bmc` | one SAT query: `init`, `rule` at 0..N, `trans` at 0..N-1, some `forbid` holds at some step 0..N | No path of **exactly N transitions** from `init` hits a `forbid` state. Bounded. |
| `induction` | base case = the bmc query above; inductive step = N+2 states **without `init`**, all `forbid`s false at 0..N, some `forbid` true at N+1 | Base + step both UNSAT ⇒ no `forbid` state is reachable at **any** depth (k-induction with k = N+1). Unbounded, given the model. |
| `ltl` | one SAT query for a lasso: states 0..N with state N equal to some earlier state l (`[LOOP START]`), and a goal that never becomes true on it | No lasso-shaped counterexample with ≤ N+1 distinct positions. Bounded; complete only if N ≥ number of reachable states. |

Facts that follow from the encoding:
- `rule` lines are **assumptions** at every step (also inside the inductive step). They are never checked.
- `forbid` lines are the **only** checked safety properties; in induction mode all of them are proved together
  (each is assumed for steps 0..N of the inductive step). That is why a helper invariant must be a `forbid`.
- bmc ignores paths that cannot be extended to N transitions (deadlocks hide bugs; see xry-dsl.md).
- ltl has no fairness: any repeating loop the transitions allow counts, including "nothing happens forever"
  if a self-loop is allowed. Runs that end in a deadlock are ignored.

## VIOLATION

Trace format: one line per step with the variables that are **true** (`s==v` for enums/ints; false booleans
are not shown; `(none)` = all false).

- **bmc**: a real path from `init` in the model. Extra steps after the violating one are arbitrary filler.
  The trace is not necessarily the shortest; rerun with smaller `steps` to find the minimal depth.
- **ltl**: `[LOOP START] Step l` marks where the cycle starts; the last step equals Step l and the run repeats
  l..N-1 forever. The goal of the property is false at every step of the loop (and of the prefix after the trigger).
- **induction**: the output does not say which phase failed. Use the trace length:
  - N+1 states (Step 0..N) and Step 0 satisfies `init` → base case: a **real** counterexample.
  - N+2 states (Step 0..N+1) → inductive step: a **counterexample to induction (CTI)**. Step 0 may be unreachable.

### Handling a CTI (do not report it as a bug)

1. Check reachability: copy the spec, set `mode bmc` and a larger `steps`; if bmc finds the violation, it is real.
2. If it looks unreachable, find a fact that is true in all reachable states and excludes the CTI's Step 0
   (e.g. "charging ⇒ attempts ≥ 1"). Express it as a conjunction to forbid and **add it as another `forbid`**:
   `forbid state==charging and attempts==0`. Rerun. Both the property and the helper are now proved.
3. Raising `steps` (k) also helps sometimes, but not when the CTI can stutter in a loop of unreachable states.
4. Do **not** add the helper as `rule`: that assumes it without proof, and a wrong `rule` hides real violations.
   If you must use a `rule` helper, prove it separately (its own spec with `forbid` of its negation) and say so.

## VERIFIED — checklist before you report it

1. Is the result bounded? bmc: "no violation within N steps". ltl: "no lasso counterexample up to N".
   Only induction gives "for all depths".
2. Is the property present? No `forbid` (bmc/induction) or no `eventually`/`always_eventually` (ltl) ⇒ meaningless.
   Check the `mode` line is spelled exactly `bmc`, `induction`, or `ltl`.
3. Is it vacuous? Contradictory `init`/`rule`/`trans`, or a forbidden state that is simply unreachable for
   modelling reasons, also give VERIFIED. **Reachability probe**: copy the spec, replace the `forbid` with a
   `forbid` of a state that should be reachable (e.g. the premise of the property, like `forbid console_open`),
   and expect VIOLATION. If the probe says VERIFIED, the original VERIFIED tells you nothing.
   To find out why, probe something trivially reachable (e.g. `forbid <var that becomes true at step 1>`):
   VERIFIED again ⇒ no path of N transitions exists at all (contradiction or deadlock); VIOLATION ⇒ paths
   exist and only the target state is unreachable — replay that trace to see which line blocks it.
4. Run `meta` and explain WARNs (below).
5. State the assumptions: every `rule`, the `init`, and modelling choices (frame conditions, self-loops).

## `meta` output

`meta` first runs `check`; if that is not VERIFIED it prints `FAIL: Base spec must be VERIFIED` and exits 1.
Then for every line that starts with `rule ` or `trans ` it deletes that one line and reruns:
- `PASS (caught): '<line>'` — without this line the property fails, so the line is needed for the proof.
- `WARN (redundant or weak check -> VERIFIED): '<line>'` — the property still holds without it. Possible reasons:
  the line is irrelevant to this property (common for frame conditions or transitions that only add behaviour),
  another line implies it, the property is too weak, or the model is vacuous (all lines WARN → suspect vacuity).
  A WARN is not a bug by itself; explain each one.
Exit 0 only if there was no WARN. `init`, `enum`/`int` constraints and `forbid` lines are never mutated, and a spec
without `rule`/`trans` lines passes `meta` trivially. `meta` is a smell detector, not a vacuity proof; use the
reachability probe too.

## REJECTED

- From `check`: the solver said UNSAT but `xiryu-kernel` refused the DRAT proof (`Detail: REJECTED: Step k failed RUP check` or
  `Proof ended without deriving empty clause`). Neither VERIFIED nor VIOLATION; report it as an infrastructure problem.
  (The kernel checks RUP steps only, so a proof with RAT steps would also be rejected.)
- From `prove`: the proof term of the named def does not type-check (or the file did not parse). It does **not** show
  the statement is false; but if the statement is false no proof can pass (e.g. `2 = 1`).

## Crashes are not results

A Python traceback (exit 1) means the spec was not checked at all. Common ones:

| Message | Cause | Fix |
| :--- | :--- | :--- |
| `Undefined variable: a and b at step 0` | `and` outside `not (...)` / LHS of `->` | split into several lines |
| `Undefined variable: a or b` | `or` in `forbid`, in `not (...)`, or on the LHS of `->` | separate `forbid` lines / rewrite as clause |
| `Undefined variable: x at step N+1` | `next.` inside `rule` or `forbid` | move to `trans` |
| `Undefined variable: not x at step 1` | `next.not x` | `not next.x` |
| `Undefined variable: c__d` | `c==d` with a variable on the right | enumerate values |
| `Undefined variable: (a` | parentheses | flatten |
| `Unsupported syntax: ...` | unknown keyword or missing space after it | see xry-dsl.md |
| `LTL mode requires steps >= 1` / `requires at least one 'eventually'` | ltl config | fix `steps` / add property |
| `FileNotFoundError: ... 'cadical'` / `.../target/debug/xiryu-kernel` | setup | troubleshooting.md |
