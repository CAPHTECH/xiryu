# Safety refinement with `xiryu refine`

```sh
python3 xiryu.py refine examples/refine/design.xry examples/refine/requirements.xry examples/refine/map.txt
python3 xiryu.py check examples/refine/requirements.xry
```

The design splits approval into manager and finance review. Both reviews map to `submitted`, so manager sign-off and a return for re-review can leave the requirement state unchanged. The return counter has no requirement counterpart.

The requirement spec must use `mode bmc` or `mode induction`. The design spec can use any mode; `refine` does not check its properties or fairness assumptions.

## Mapping file

Write exactly one `<requirement variable> := <expression>` per requirement variable, in any order. Blank lines, full-line `#` comments, and an initial UTF-8 BOM are allowed. Expressions refer to current design variables only (`next.` is not allowed), even when computing the image of the successor state.

- Bool: a `.xry` boolean expression, e.g. `authorized := manager_ok and finance_ok`.
- Int: a `.xry` integer expression (integer constants, design ints, parentheses, `+` and `-`), e.g. `remaining := 2 - returns`.
- Enum: `stage := case (phase==draft) -> draft | (phase!=draft) -> submitted`. Each parenthesized condition is a `.xry` boolean expression and each result is a declared value of the requirement enum. Evaluate all conditions; there is no branch priority. Several true conditions may name the same value, but the set of distinct matched values must have exactly one element on every legal design state.

Unknown or missing variables, duplicate assignments, malformed or ill-typed expressions, and unknown enum results are input errors. A well-formed enum mapping with zero or multiple matching values, or an int mapping outside the requirement range, violates `MapTotal` if it occurs on a legal design state.

## What is checked

A legal state satisfies its declarations (finite domains) and `rule` lines. `refine` checks these implications, each with a separate CNF for the implication's negation:

| Obligation | Required implication |
| --- | --- |
| `DRuleInit` | Every design initial state in its declared domains satisfies all design `rule` lines. |
| `DRuleStep(action)` | Every design step from a legal state to a state in the declared domains preserves all design `rule` lines. The successor rules are not assumed. |
| `MapTotal` | Every legal design state maps into the requirement variable domains. |
| `Init` | Every legal initial design state maps to a state satisfying the requirement `init` lines. |
| `Rule` | Every legal design state maps to a state satisfying the requirement `rule` lines. |
| `Step(action)` | Every pair of legal design states related by the design `trans` lines and this action maps to either an identical pair of requirement states (stutter) or a pair related by the requirement `trans` lines and some requirement action. |

An action is its guard and effect, including automatic frame conditions. Where there are no actions, the step relation is just the conjunction of the `trans` lines (an actionless design gets `DRuleStep(trans)` and `Step(trans)`). Action names need not correspond. After `DRuleInit` passes, the command checks that the design has at least one legal initial state; if not, it reports a vacuous design (exit 2). It then proves the design rules 1-inductive before relying on them for refinement. The local step obligations may report unreachable counterexamples, and enabledness is not checked.

`REFINES` (exit 0) means the design has a legal initial state, and `xiryu-kernel` accepted a DRAT proof of UNSAT for each negated obligation. `REFINEMENT VIOLATION` (exit 1) names the first failed obligation and shows the design state `s` (and `s'` for a step). Failures of mapping obligations include the mapped values; an undefined enum image lists its distinct `matches`. A `DRuleInit` failure shows an initial state that does not satisfy the design rules. A `DRuleStep` failure may require revising the design or strengthening the rules with an invariant that holds initially and is preserved. The SAT model is checked against the CNF and the implication is re-evaluated on the concrete states before printing. Invalid input, vacuous designs, tool/proof errors and replay disagreements return exit 2 with no verdict.

## What follows about safety

`refine` does not check `forbid` or transfer a design-side property automatically; check the requirements separately with `xiryu check`. If refinement succeeds and requirements `check` returns `VERIFIED`, every reachable design state `s` in the covered horizon satisfies `not Bad_R(map(s))`, where `Bad_R` is the disjunction of the requirement `forbid` expressions. This holds even if the design `rule` lines are removed: the initial and step obligations proved that those rules already hold on every reachable state of the design without them. The design's `trans` lines are trusted as part of the model's transition relation rather than verified independently, so restricting behavior with `trans` can hide violations. In BMC mode the coverage is through design depth N for a requirement check through depth N. After compressing stutters, the requirement prefix is no longer than the design prefix, and the compiler checks all depths 0 through N. In induction mode this applies at every depth.

This prototype does not prove liveness, fairness, progress, absence of deadlock, or reverse inclusion. It requires a functional state mapping; relational or history-dependent mappings are outside its scope unless history is represented in the design state itself. The refinement encoding and `.xry` compiler are trusted to express the obligations; the kernel certifies the resulting UNSAT CNFs, not that encoding.
