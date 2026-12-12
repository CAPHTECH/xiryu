# Safety refinement with `xiryu refine`

```sh
# Pure .xry <-> .xry refinement
python3 xiryu.py refine examples/refine/design.xry examples/refine/requirements.xry examples/refine/map.txt
python3 xiryu.py check examples/refine/requirements.xry

# Declarative .dsl refinement (same domain, cross-domain, or mixed .dsl <-> .xry)
python3 xiryu.py refine --domain workflow design.dsl req.dsl map.txt
python3 xiryu.py refine --design-domain workflow --req-domain state_machine examples/api/payment_v2_design.dsl examples/api/payment_v1_req.dsl examples/api/payment_v1_v2_map.txt
python3 xiryu.py refine --design-domain cluster design.dsl req.xry map.txt
```

The design splits approval into manager and finance review. Both reviews map to `submitted`, so manager sign-off and a return for re-review can leave the requirement state unchanged. The return counter has no requirement counterpart.

The requirement spec must use `mode bmc` or `mode induction`. The design spec can use any mode; `refine` does not check its properties or fairness assumptions.

## Declarative `.dsl` domains (`--domain`, `--design-domain`, `--req-domain`)

`refine` accepts pure `.xry` specs, declarative `.dsl` specs on both sides (`--domain D`, or `--design-domain D1 --req-domain D2`), or mixed `.dsl` and `.xry` specs (setting only `--design-domain D1` or `--req-domain D2`; side-specific flags override `--domain`). Each domain argument may be a built-in declarative template (`workflow`, `state_machine`, `protocol`, `cluster`, `config_policy`, `db_migration`), a `domains/<name>` directory containing `domain.toml`, or a `.toml` schema path (for a concrete shipped cross-domain example, see `examples/api/payment_v2_design.dsl` (`workflow`) refining `examples/api/payment_v1_req.dsl` (`state_machine`) via `examples/api/payment_v1_v2_map.txt`).

Before compiling refinement obligations, each declarative `.dsl` side runs through `load_declarative_schema` → `parse_declarative_spec` → Path A (`emit_xry`) + Path B (`build_semantics`) → **kernel-certified 1-step DRAT translation validation** (`domain_tv.validate_translation`). If TV fails (`DOMAIN MISMATCH`) or cannot complete, `refine` exits `2` with no verdict. Custom Python DSFLs (such as `approval_flow`) are rejected cleanly with `[xiryu] ERROR` and exit `2` (`` `refine --domain` received Python DSFL 'approval_flow'; `refine --domain` supports declarative .toml DSFLs only ``).

## Mapping file

Write exactly one `<requirement variable> := <expression>` per requirement variable, in any order. Blank lines, full-line `#` comments, **trailing `# ...` comments** (across bool, int, and `case` enum mappings, preserving 1-based line numbers in diagnostics), and an initial UTF-8 BOM are allowed. Expressions refer to current design variables only (`next.` is not allowed), even when computing the image of the successor state.

- Bool: a `.xry` boolean expression (or, with `--design-domain` / `--domain`, a declarative domain boolean expression including `state == ...`, flags, records, bounded `pool` slots/quantifiers/`count`, `queue`/`bag` queries, and `[exprs.*]` macros), e.g. `authorized := manager_ok and finance_ok` # trailing comment ok.
- Int: a `.xry` (or declarative domain) integer expression (integer constants, design ints/counters/container `.len`/`.count(...)`, parentheses, `+` and `-`), e.g. `remaining := 2 - returns`.
- Enum: `stage := case (phase==draft) -> draft | (phase!=draft) -> submitted`. Each parenthesized condition is a boolean expression and each result is a declared value of the requirement enum (or, with `--req-domain` / `--domain`, the domain's state/enum/record label such as `draft`, `none`, or a declared `user`). Evaluate all conditions; there is no branch priority. Several true conditions may name the same value, but the set of distinct matched values must have exactly one element on every legal design state.

When the requirement spec uses a declarative domain, LHS requirement variable names in `map.txt` accept domain display names (`state`, declared variable names, `pool[i].field`, `queue.len`, `queue[i]`, `bag.len`, `bag.count(item)`, or lowered `.xry` names). Unknown or missing variables, duplicate assignments, malformed or ill-typed expressions, and unknown enum results are input errors. A well-formed enum mapping with zero or multiple matching values, or an int mapping outside the requirement range, violates `MapTotal` if it occurs on a legal design state.

## What is checked

A legal state satisfies its declarations (finite domains) and `rule` / `assume` lines. `refine` checks these implications, each with a separate CNF for the implication's negation:

| Obligation | Required implication |
| --- | --- |
| `DRuleInit` | Every design initial state in its declared domains satisfies all design `rule` / `assume` lines. |
| `DRuleStep(action)` | Every design step from a legal state to a state in the declared domains preserves all design `rule` / `assume` lines. The successor rules are not assumed. |
| `MapTotal` | Every legal design state maps into the requirement variable domains. |
| `Init` | Every legal initial design state maps to a state satisfying the requirement `init` lines. |
| `Rule` | Every legal design state maps to a state satisfying the requirement `rule` / `assume` lines. |
| `Step(action)` | Every pair of legal design states related by the design `trans` lines and this action maps to either an identical pair of requirement states (stutter) or a pair related by the requirement `trans` lines and some requirement action. |
| `RankNonNeg` | Only with a ranking function: every legal design state has `rank(s) >= 0`. |
| `StutterDecreases(action)` | Only with a ranking function: every step as in `Step(action)` whose two states map to the same requirement state (a stutter) strictly decreases the rank, `rank(s') < rank(s)`. |

A ranking function is optional. Declare it in `map.txt` as `@rank = <int expression over design variables>`, or as `rank = ...` when the requirement has no variable named `rank` (a duplicate is an error and `case` is not allowed; when the product of the domains of the variables in `rank(s)` and `rank(s')` exceeds the compiler's integer-comparison limit, the expression's value span must be at most 512). With it, `RankNonNeg` and `StutterDecreases` together rule out an infinite run of design steps that all stutter in requirement terms. They do not otherwise establish liveness or progress.

An action is its guard and effect, including automatic frame conditions (and `havoc`). Where there are no actions, the step relation is just the conjunction of the `trans` lines (an actionless design gets `DRuleStep(trans)` and `Step(trans)`). Action names need not correspond. After `DRuleInit` passes, the command checks that the design has at least one legal initial state; if not, it reports a vacuous design (exit 2). It then proves the design rules 1-inductive before relying on them for refinement. The local step obligations may report unreachable counterexamples, and enabledness is not checked unless `--check-deadlock-free` is given (below).

`REFINES` (exit 0) means the design has a legal initial state, and `xiryu-kernel` accepted a DRAT proof of UNSAT for each negated obligation (plus 1-step DRAT TV for any declarative `.dsl` input). `REFINEMENT VIOLATION` (exit 1) names the first failed obligation (using domain transition/action labels when `<design>` is a declarative `.dsl`) and shows the design state `s` (and `s'` for a step) formatted with domain variable names and state/enum/record labels. Failures of mapping obligations include the mapped values `map(s)` / `map(s')`; an undefined enum image lists its distinct `matches`. A `DRuleInit` failure shows an initial state that does not satisfy the design rules. A `DRuleStep` failure may require revising the design or strengthening the rules with an invariant that holds initially and is preserved. The SAT model is checked against the CNF and the implication is re-evaluated on the concrete states before printing. Invalid input, vacuous designs, Python DSFLs passed to `--domain`, tool/proof/TV errors and replay disagreements return exit 2 with no verdict.

## What follows about safety

`refine` does not check `forbid` / `invariant` or transfer a design-side property automatically; check the requirements separately with `xiryu check` (or `xiryu check --domain <req_domain>`). If refinement succeeds and requirements `check` returns `VERIFIED`, every reachable design state `s` in the covered horizon satisfies `not Bad_R(map(s))`, where `Bad_R` is the disjunction of the requirement `forbid` / negated `invariant` expressions. This holds even if the design `rule` / `assume` lines are removed: the initial and step obligations proved that those rules already hold on every reachable state of the design without them. The design's `trans` lines are trusted as part of the model's transition relation rather than verified independently, so restricting behavior with `trans` can hide violations. In BMC mode the coverage is through design depth N for a requirement check through depth N. After compressing stutters, the requirement prefix is no longer than the design prefix, and the compiler checks all depths 0 through N. In induction mode this applies at every depth.

Without the options below, this prototype does not prove liveness, fairness, progress, absence of deadlock, or reverse inclusion. `--check-deadlock-free` (alias `--check-enabledness`) adds the obligation `DeadlockFree`: every legal design state that is not terminal has a valid successor (DRAT-certified CEGAR; `--terminal EXPR`, repeatable and OR-ed, marks intended terminal states; `--max-states N`, default 50000, bounds the CEGAR iterations, and running past it is an error with no verdict). A dead state is reported as `REFINEMENT VIOLATION: DeadlockFree` (exit 1). `--check-liveness` (requirements in `mode ltl` / `ltl_complete` only) pulls the requirements' `eventually` / `always_eventually` goals back through the map and checks them on the design with `ltl_complete`, raising `steps` up to `--liveness-steps N` (default: the larger of 16 and the specs' `steps`); a fair lasso is `REFINEMENT VIOLATION: Liveness` (exit 1), and no conclusion within that bound is an error (exit 2). Reverse inclusion is never checked. It requires a functional state mapping; relational or history-dependent mappings are outside its scope unless history is represented in the design state itself. The refinement encoding and `.xry` compiler are trusted to express the obligations; the kernel certifies the resulting UNSAT CNFs, not that encoding.
