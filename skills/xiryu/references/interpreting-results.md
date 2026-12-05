# Interpreting xiryu results

Source of truth: `xiryu-forge/runner.py`, `bmc_compiler.py`, `mutator.py`, `xiryu.py`.

## What each mode actually checks

Let N = `steps`. Before any phase, a **vacuity check** asks whether `init` + all `rule`s are satisfiable at
step 0; if not (kernel-certified), the result is `VACUOUS` (exit 3) and no phase runs.

| Mode | Phases (stop at the first SAT one) | VERIFIED means |
| :--- | :--- | :--- |
| `bmc` | one query per depth d = 0..N: `init`, `rule` at 0..d, `trans` at 0..d-1, some `forbid` holds at step d | No `forbid` state is reachable from `init` within N transitions. Bounded. Detail `VERIFIED UP TO N STEPS (BMC)`. |
| `induction` | base cases = the bmc queries above; inductive step = N+2 states **without `init`**, all `forbid`s false at 0..N, some `forbid` true at N+1 | Base + step all UNSAT ⇒ no `forbid` state is reachable at **any** depth (k-induction, k = N+1). Detail `INFINITE-STEP VERIFIED (k-Induction)`. |
| `ltl` | one SAT query for a lasso: states 0..N with state N equal to some earlier state l (`[LOOP START]`), and a goal that never becomes true on it | No lasso-shaped counterexample with at most N transitions. Bounded; complete only if N ≥ number of reachable states. Detail `NO LASSO WITHIN N STEPS (bounded LTL)`. |

Facts that follow from the encoding:
- `rule` lines are **assumptions** at every step (also inside the inductive step). They are never checked.
- `forbid` lines are the **only** checked safety properties; in induction mode all of them are proved together
  (each is assumed for steps 0..N of the inductive step). That is why a helper invariant must be a `forbid`.
- bmc/induction check every depth separately, so a state that has no successor does not hide violations
  reached before it.
- ltl has no fairness: any repeating loop the transitions allow counts, including "nothing happens forever"
  if a self-loop is allowed. Runs that end in a deadlock are not infinite and are never counterexamples.

## VIOLATION (exit 1)

Trace format: one line per step with the variables that are **true** (`s==v` for enums/ints; false booleans
are not shown; `(none)` = all false). Title line `Counterexample Trace:`.

- **bmc / induction**: a real path from `init` in the model, ending at the **shallowest** depth where a
  `forbid` holds (the last step is the violating one). In induction mode a VIOLATION always comes from a base case.
- **ltl**: `[LOOP START] Step l` marks where the cycle starts; the last step equals Step l (the closing line
  reads `Step N equals Step l: Steps l..N-1 repeat forever`) and the run repeats l..N-1 forever. The trace
  always has N transitions (the requested bound), even if a shorter lasso exists: it is not a shortest
  counterexample. The goal of the property is false at every step of the loop (and of the prefix after the trigger).

## INCONCLUSIVE (exit 3, induction only)

All base cases passed (nothing bad within N steps from `init`, kernel-certified), but the inductive step found
N+2 states that satisfy `rule`/`trans`, avoid every `forbid` for N+1 states and hit one at the end. It is printed
under `Counterexample-to-Induction (CTI) Trace (Step 0 may be unreachable):`. It is **neither a proof nor a bug**.

1. Check reachability: copy the spec, set `mode bmc` and a larger `steps`; if bmc finds a violation, it is real.
2. If it looks unreachable, find a fact that holds in all reachable states and excludes the CTI's Step 0
   (e.g. "charging ⇒ attempts ≥ 1"). Express its negation as a conjunction and **add it as another `forbid`**:
   `forbid state==charging and attempts==0`. Rerun. Both the property and the helper are now proved.
3. Raising `steps` (k) also helps sometimes, but not when the CTI can stutter in a loop of unreachable states.
4. Do **not** add the helper as `rule`: that assumes it without proof, and a wrong `rule` hides real violations.

## VACUOUS (exit 3)

`init` and the `rule`s cannot hold together at step 0, so there is no initial state and every property would be
"verified". Find the contradicting lines (e.g. `init a` and `rule not a`, or two enum values forced at once).

## VERIFIED (exit 0) — checklist before you report it

1. Quote the Detail line. bmc: "no violation within N steps". ltl: "no lasso counterexample within N steps".
   Only induction gives "for all depths".
2. Contradictory `init`/`rule` are reported as VACUOUS, but a forbidden state that is unreachable only because
   `trans`/`rule` are too strong still gives VERIFIED. **Reachability probe**: copy the spec, replace the `forbid`
   with a `forbid` of a state that should be reachable (e.g. the premise of the property), and expect VIOLATION.
   If the probe says VERIFIED, the original VERIFIED tells you nothing; probe simpler states to find the blocking line.
3. Run `meta` and explain WARNs and UNDECIDEDs (below).
4. State the assumptions: every `rule`, the `init`, and modelling choices (frame conditions, self-loops).

## `meta` output

`meta` first runs `check`; if that is not VERIFIED it prints `FAIL: Base spec must be VERIFIED` and exits 1.
Then for every line that starts with `rule ` or `trans ` it deletes that one line and reruns:
- `PASS (caught): '<line>'` — the mutant gives VIOLATION: the line is needed for the property.
- `WARN (redundant or weak check -> VERIFIED): '<line>'` — the property still holds without it. Possible reasons:
  the line is irrelevant to this property (common for frame conditions in the "safe" direction), another line
  implies it, the property is too weak, or the model is vacuous. A WARN is not a bug by itself; explain each one.
- `UNDECIDED (mutant -> <STATUS>; not counted as caught): '<line>'` — the mutant was INCONCLUSIVE, VACUOUS,
  REJECTED or a SPEC ERROR, so the deletion was not shown to matter. In induction mode a larger `steps` can let the
  base case find the mutant's violation (then it becomes PASS).
Exit 0 only if every mutant was PASS. `init`, `enum`/`int` constraints and `forbid` lines are never mutated, and a spec
without `rule`/`trans` lines passes `meta` trivially. `meta` is a smell detector, not a vacuity proof.

## REJECTED

- From `check` (exit 4): the solver said UNSAT but `xiryu-kernel` refused the DRAT proof (`Detail: REJECTED: Step k failed
  RUP check` or `Proof ended without deriving empty clause`). Neither VERIFIED nor VIOLATION; report it as an
  infrastructure problem. (The kernel checks RUP steps only, so a proof with RAT steps would also be rejected.)
- From `prove` (exit 1): the proof term of the named def does not type-check (or the file did not parse). It does **not**
  show the statement is false; but if the statement is false no proof can pass (e.g. `2 = 1`).

## Errors are not results (exit 2, one line on stderr, no `Result:` line)

`[xiryu] SPEC ERROR: <msg>` means the spec was not checked at all. Common ones:

| Message (after `SPEC ERROR: `) | Cause | Fix |
| :--- | :--- | :--- |
| `Unsupported literal or expression form 'a and b'` | `and` outside `not (...)` / LHS of `->` | split into several lines |
| `Unsupported literal or expression form 'a or b'` | `or` in `forbid`, in `not (...)`, or on the LHS of `->` | separate `forbid` lines / rewrite as a clause |
| `` `next.` is only allowed in `trans`, not in `rule a -> next.a` `` | `next.` in `init`/`rule`/`forbid`/LTL | move to `trans` |
| ``Invalid literal 'next.not b': write `not next.x`, not `next.not x` `` | `next.not x` | `not next.x` |
| `Unknown value or unsupported comparison in 'c==d'` | `c==d` with a variable on the right, or an undeclared value | enumerate values |
| `Unsupported literal or expression form '(a)'` / `'a # note'` | parentheses / trailing comment | flatten / comment on its own line |
| `Unsupported syntax: ...` | unknown keyword or missing argument | see xry-dsl.md |
| `` `mode bmc` needs at least one `forbid` property; nothing to verify `` | no property (also an empty file) | add a `forbid` |
| `Unknown mode 'BMC'` / `` `steps` needs a non-negative integer `` | header typo | `mode bmc` / `steps 3` |
| `` `forbid` is a safety property; use `mode bmc` or `mode induction` `` / `` `eventually`/`always_eventually` require `mode ltl` `` | property kind does not match the mode | fix `mode` |
| `LTL mode requires steps >= 1` / `requires at least one 'eventually' or 'always_eventually'` | ltl config | fix `steps` / add property |

`[xiryu] ERROR: <msg>` is a setup problem (tools, file path): see troubleshooting.md.
