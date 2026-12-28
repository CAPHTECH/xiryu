# `.xry` language reference (what the compiler actually accepts)

The native CLI and Python worker use `xiryu-forge-rs/src/xry_parser.rs`. Anything invalid is rejected with
`[xiryu] SPEC ERROR: <file>:<line>: <msg>` (or `line N: <msg>` from stdin/in-memory text; exit 2, nothing verified; global mode/property errors omit the whole `<file>:<line>: ` prefix, file name included, when no directive line applies: `[xiryu] SPEC ERROR: <msg>`).

On systems with `/dev/stdin`, pipe a `.xry` spec to `xiryu check /dev/stdin`. The CLI does not treat `check -` as a request to read stdin.

## Lines

One directive per line. Leading/trailing spaces are ignored. `#` starts a comment: both full-line `# ...` comments and trailing `# ...` comments are allowed on all `.xry` lines (including `include` and `action` lines, and respected by `meta`; on `include` lines, a trailing `#` comment must be preceded by whitespace such as `include path.xry # comment`, whereas an unseparated `#` inside a path like `include foo#bar.xry` raises `SPEC ERROR`; control characters and Unicode line separators inside `#` comments remain rejected with `SPEC ERROR`). Keywords are lowercase and must be
followed by a space.

| Directive | Meaning | Notes |
| :--- | :--- | :--- |
| `include <relative_path>` | Inline another `.xry` file relative to this file | Cycles rejected; diamond includes deduplicated; only when the spec path is an ordinary file (not `/dev/stdin`). `mode`/`steps` once in the whole tree. Trailing `#` comments must be preceded by whitespace (`include path.xry # comment`; unseparated `include foo#bar.xry` or empty `include # ...` is a SPEC ERROR). `meta` mutates included lines too. Also check multiple files together via `xiryu-forge/delegate.py check a.xry b.xry`. |
| `mode bmc` / `induction` / `ltl` / `ltl_complete` | Verification mode | Default `bmc`. Any other word (e.g. `mode BMC`) is a SPEC ERROR. |
| `steps N` | Number of transitions N (states 0..N) | Default 0. Non-negative integer. `ltl` and `ltl_complete` need N ≥ 1. `induction` accepts 0. Pass `--auto-steps [MAX]` (default 32) to `check` to search upward on `INCONCLUSIVE` / `VACUOUS (fair_run)`. |
| `var x` | Boolean variable | Name: letters, digits, `_` (not first a digit); not `not`/`and`/`or`/`next`/`unchanged`/`havoc`/`true`/`false`. Declared once. |
| `enum s = a \| b \| c` | One-hot enum; exactly one value holds at each step | Referenced as `s==a`, `s!=a`, or `s1==s2` / `s1!=s2` when `s1` and `s2` declare the exact same `values` tuple. Values: letters, digits, `_`; 1..1024 values; no duplicates; not a reserved word. |
| `int c lo..hi` | Bounded integer, one-hot over lo..hi | Supports `+`, `-` and comparisons (`==`, `!=`, `<`, `<=`, `>`, `>=`), e.g. `next.c == c + 1`, `c < 3`. `lo <= hi`, both bounds within signed 64 bits and at most 4300 digits, at most 1024 values; negative bounds work (`int t -2..1`). Direct comparisons between bare `c` / `next.c` (incl. `(c)`) and an out-of-range integer constant literal (incl. `-1` / `(-1)`) raise `SPEC ERROR` **symmetrically** on LHS or RHS; multi-term arithmetic (`c + 1 == 5`) and two-var comparisons remain valid and evaluate to false when out of range (no wrap-around). Multi-var comparison product capped at `MAX_INT_CMP_PRODUCT` (4096). |
| `map m : <keys> -> <values> [= <default>]` | Finite map: one variable (*cell*) per key | Keys: a signed range `lo..hi` (`0..3`, `-1..1`; both ends within signed 64 bits, 1..1024 keys) or labels `a \| b \| c` (enum-value syntax, 1..1024, no duplicates). Values: `bool`, labels `idle \| busy`, or `lo..hi`. Read a cell as `m[k]` / `next.m[k]` with a constant key (see [Finite maps and sets](#finite-maps-and-sets)). `= <default>` sets every cell at step 0 (`true`/`false`, a label, or an integer). |
| `set s : <keys> [= {k1, k2}]` | Finite set = map from the keys to `bool` | `= {a, b}` makes the listed keys true and every other key false; `= {}` all false. |
| `init <expr>` | Constraint at step 0 | No `next.`, `unchanged(...)`, or `havoc(...)`. |
| `rule <expr>` / `assume <expr>` | Assumption at **every** step 0..N | First-class aliases across all 4 modes, `include`s, `refine`, and `meta`. Not checked. No `next.`, `unchanged(...)`, or `havoc(...)`. |
| `trans <expr>` | Constraint on transitions t → t+1 (t = 0..N-1) | `next.` and `unchanged(...)` allowed (`havoc(...)` not allowed). |
| `action <name>(k in m): <guard> => <effect>` | Indexed action: one action per key of map/set `m` | Inside the action `m[k]` (and `n[k]` for a map `n` with exactly the same keys) is the cell of that key. Shown as `name(key)` in traces. One parameter only. `fair`/`weak_fair`/`strong_fair` on an indexed action is a SPEC ERROR (state a fairness condition over cells instead). |
| `action <name>: <guard> => <effect>` | Named action with automatic frame conditions | Exactly one action runs per step. Variables not under `next.`, `unchanged(...)`, or `havoc(...)` in `<effect>` automatically stay unchanged; `havoc(v1, ...)` strictly in positive top-level conjunction position (`havoc(x)` or `<effect> and havoc(x)`) leaves listed variables free within their declared domain (negated/nested `not havoc(x)`, `not not havoc(x)`, or `... or havoc(x)` is a SPEC ERROR). |
| `fair <expr \| action>` | Justice $\mathbf{G}\mathbf{F}\, P$ | `ltl` / `ltl_complete` only. |
| `weak_fair <action \| enabled -> taken>` | Weak fairness $\mathbf{F}\mathbf{G}\,\mathit{enabled} \to \mathbf{G}\mathbf{F}\,\mathit{taken}$ | `ltl` / `ltl_complete` only. |
| `strong_fair <action \| enabled -> taken>` | Strong fairness $\mathbf{G}\mathbf{F}\,\mathit{enabled} \to \mathbf{G}\mathbf{F}\,\mathit{taken}$ | `ltl` / `ltl_complete` only. |
| `forbid <expr>` | Safety property: `<expr>` must never hold | `bmc` / `induction` only; safety specs need at least one `forbid` or `invariant`. Several lines = none may hold. |
| `invariant <expr>` | Safety property: `<expr>` must always hold | `bmc` / `induction` only; desugars to `forbid not (<expr>)`. May be combined with `forbid` (great for helper invariants in `induction`); rejected in `ltl` / `ltl_complete`. |
| `eventually <expr>` | LTL $\mathbf{F}(\mathit{goal})$ | `ltl` / `ltl_complete` only. |
| `always_eventually <trig> -> <goal>` | LTL $\mathbf{G}(\mathit{trig} \to \mathbf{F}\,\mathit{goal})$ | `ltl` / `ltl_complete` only. |

A property that does not match the mode (`forbid` or `invariant` in ltl/ltl_complete, `eventually`/`fair` in bmc/induction), a bmc/induction
spec without `forbid` or `invariant` (including an empty file), and an ltl/ltl_complete spec without `eventually`/`always_eventually`
are SPEC ERRORs. If `init` and the `rule`/`assume` lines contradict each other the result is `VACUOUS` (exit 3).

## Expressions

General boolean and bounded-integer expressions are parsed with standard precedence (highest to lowest) and compiled to CNF via Tseitin encoding:
1. `( ... )`, `true`, `false`, `unchanged(v1, v2, ...)`, `havoc(v1, v2, ...)`, literals & `==`/`!=` comparisons, integer arithmetic/comparisons
2. `not` (prefix, right-associative)
3. `and` (left-associative)
4. `or` (left-associative)
5. `->` (implication, right-associative: `a -> b -> c` is `a -> (b -> c)`)
6. `<->` (biconditional, left-associative)

- Names in expressions are ASCII: a name token is made of ASCII letters, digits, `_` and `.`. Any other character (`é`, `α`, `٣`, U+200B, ...) ends the token and is a SPEC ERROR (`Unexpected character ...` / `Unexpected token starting at ...`), with the same message from `xiryu-forge/delegate.py` and the native binary.
- Literals & variable equality: `x`, `not x`, `next.x`, `not next.x`, `s==v`, `s!=v`, `next.s==v`, `next.s!=v`, `not next.s==v`, plus `var ==/!= var` (`a == b`, `next.a != b`, `a == next.b`, lowering to `<->` / `not (<->)`) and `enum ==/!= enum` (`s1 == s2`, `next.s1 != s2`, requiring identical declared `values` tuples; cross-kind comparisons, mismatched enum value sets, or an RHS identifier matching both an enum value of the LHS and a declared `enum` variable raise `SPEC ERROR`). `next.not x` is a SPEC ERROR; write `not next.x` (and write `x` / `not x` rather than `x == true`).
- Integer arithmetic & comparisons: within `==`, `!=`, `<`, `<=`, `>`, `>=`, binary `+` and `-` associate
  left-to-right over bounded `int` vars, `next.<var>`, and integer literals (e.g. `next.fails == fails + 1`,
  `x + y != 2`, `c - 1 >= 0`). Direct bare-variable comparisons (`c == 5`, `5 == c`, `c < 5`, `-1 <= c`, `(c) > 5`) against a constant outside `c`'s `lo..hi` domain raise `SPEC ERROR` symmetrically on LHS or RHS.
- `unchanged(v1, v2, ...)` enforces `v <-> next.v` for each listed variable (only allowed in `trans`, `action` effects, and fairness).
- `havoc(v1, v2, ...)` (strictly allowed **only** in positive top-level conjunction position of an `action` `<effect>` — i.e. `havoc(x)` or `<effect> and havoc(x)`, including parenthesized top-level conjuncts — with variable names without `next.`) evaluates to `true` and marks each listed `var`/`enum`/`int` variable as modified so auto-framing leaves `next.v_i` unconstrained within its declared domain. Negated or nested forms — including double negation `not not havoc(x)` as well as `not havoc(x)`, `a or havoc(x)`, or `havoc(x) -> b` — raise `SPEC ERROR`, as does combining `unchanged(v)` and `havoc(v)` in the same action.
- Nesting limit: an expression may be nested at most 100 levels deep; deeper is a `SPEC ERROR` (exit 2) in both CLIs, measured on the tokens after `m[k]` resolution and before parsing. Depth of a group (and of the whole expression) = 1 + its `->`/`<->` tokens + max over the parts its own `and`/`or`/`->`/`<->` separate of (the part's `not`/`+`/`-` tokens + its deepest group); the sign of a number (`n >= -1`) does not count; an unmatched `)` is ignored, an unclosed `(` counts to the end. `a -> b -> c` is 3, `not not x` 3, `((x))` 3, `a and b and ... and z` 1. To reduce depth: `a -> b -> ... -> z` equals `a and b and ... -> z`; a top-level `and` of `init`/`rule`/`assume`/`trans` may be split into same-keyword lines (conjoined) — not `forbid`/`invariant` lines, which are separate properties.
- Several lines with the same keyword (`init`, `rule`, `assume`, `trans`) are conjoined.
- `meta --depth N`: in `induction` mode, when a mutant returns `INCONCLUSIVE`, checks BMC base cases up to depth `N` so deeper counterexamples are caught (`PASS (caught)`).
- **Mathematical structural audit (`structure`):** `"$XIRYU/xiryu-forge-rs/target/release/xiryu" structure [--domain D] [--checks LIST] [--terminal EXPR] [--conserve INT_EXPR] [--monotone EXPR] [--symmetry V1:W1,...] [--actions ACT1,ACT2,...] [--max-states N] [--strict] <spec>` DRAT-certifies guard partition `coverage` + reachable deadlocks over expanded BFS states, action `determinism` & pairwise conflicts, `idempotence` (`stutter` vs `dedup-guarded`), 5-state DRAT diamond `commutativity` (`COMMUTES (diamond + universal enablement, DRAT-certified)` or `COMMUTES (DRAT diamond + reachable enablement)` vs `DIAMOND-SAFE` — incl. on truncated BFS — vs `NON-COMMUTATIVE`), iterative Tarjan `scc` traps (terminal / non-initial absorbing `TRAP SCC`), and 1-step inductive DRAT `--conserve`, `--monotone`, and `--symmetry` obligations (`--strict` exits `1` on any defect, skip, or BFS truncation across `coverage`/`commutativity`/`scc`; exits `0` `PASS`, `1` `FAIL`, `2` `SPEC ERROR`/`ERROR`, `3` `VACUOUS`, `4` `REJECTED`; see `interpreting-results.md`).
- **Safety refinement (`refine`):** `"$XIRYU/xiryu-forge-rs/target/release/xiryu" refine [--domain D] [--design-domain D1] [--req-domain D2] <design> <req> <map.txt>` checks 1-step stuttering safety refinement across `.xry` or declarative `.dsl` specs (`map.txt` uses `<req_var> := <expr>` or `case (<cond>) -> <val> | ...` and supports both full-line and trailing `#` comments; see `docs/refinement.en.md`).

### Frame conditions with raw `trans` are your job

A variable not constrained by any `trans` can change arbitrarily at every step. For "x keeps its value
unless ..." with raw `trans`, say so explicitly (`ev` is the event):

```xry
# expect: VERIFIED (exit 0), Detail: VERIFIED UP TO 3 STEPS (BMC)
mode bmc
steps 3
int c 0..2
var ev
init c==0
trans not ev -> unchanged(c)
trans ev and c==0 -> next.c==1
trans ev and c==1 -> next.c==2
trans ev and c==2 -> next.c==2
rule ev -> c==0
forbid c==2
```
Here `ev` can only happen while `c==0`, so `c` never reaches 2. Delete `trans not ev -> unchanged(c)`
and the same file gives VIOLATION: without that frame line `c` can jump from 1 to 2 on its own.

### `action`: automatic frame conditions

`action <name>: <guard> => <effect>` (name: letters, digits, `_`; declared once):

- If a spec has at least one `action`, **exactly one action runs at every step** (t → t+1); its guard
  holds at t and its effect holds on t → t+1. `trans` lines still apply to every step, in addition to the action.
- Frame: every declared variable that does **not** appear under `next.` (on either side of `==`/`!=` or arithmetic), in `unchanged(...)`, or in a top-level `havoc(...)` conjunct anywhere
  in `<effect>` keeps its value. The frame is computed once for the whole effect, not per `or` branch:
  in `=> next.x or next.y` (or `=> havoc(x, y)`) both `x` and `y` are free in either branch (`havoc(...)` itself cannot appear inside `or` or `not`). Variables read only in the guard keep their value.
- **No implicit stutter.** In a state where no action can run, the run ends (deadlock). bmc/induction
  still check every shallower depth, but `VERIFIED UP TO N STEPS` then also covers depths no run reaches.
  Add `action idle: true => true` if the system may also do nothing.
- An action whose effect contradicts `trans`/`rule` silently never runs (no error, no VACUOUS in bmc/induction);
  `meta` catches this when weakening the guard or deleting the `trans` changes the verdict.

Peterson's mutual exclusion in 6 actions, proved with helper invariants:

```xry
# expect: VERIFIED (exit 0), Detail: INFINITE-STEP VERIFIED (k-Induction)
mode induction
steps 1
var flag0
var flag1
int turn 0..1
enum pc0 = idle | wait | crit
enum pc1 = idle | wait | crit

init not flag0 and not flag1
init pc0==idle and pc1==idle
init turn==0

action p0_req:   pc0==idle => next.pc0==wait and next.flag0 and next.turn==1
action p0_enter: pc0==wait and (not flag1 or turn==0) => next.pc0==crit
action p0_exit:  pc0==crit => next.pc0==idle and not next.flag0

action p1_req:   pc1==idle => next.pc1==wait and next.flag1 and next.turn==0
action p1_enter: pc1==wait and (not flag0 or turn==1) => next.pc1==crit
action p1_exit:  pc1==crit => next.pc1==idle and not next.flag1

forbid pc0==crit and pc1==crit
forbid pc0==idle and flag0
forbid pc0!=idle and not flag0
forbid pc1==idle and flag1
forbid pc1!=idle and not flag1
forbid pc0==crit and pc1==wait and turn==1
forbid pc1==crit and pc0==wait and turn==0
```
Weaken `p0_enter`'s guard to `pc0==wait` and check only the first `forbid` with `mode bmc`, `steps 6`:
the result is a VIOLATION whose last step has both processes in `crit`.

## Finite maps, sets and relations

A `map` / `set` / `rel` is a family of ordinary variables, one per key tuple, so everything above applies to each
cell: `m[k]` or `r[k1, k2]` of a `bool` map/rel is a literal (`m[a]`, `not next.r[a, d1]`), an enum/int-valued cell is compared
like an `enum` / `int` variable (`st[a] == busy`, `st[a] == st[b]`, `n[a] + 1 <= n[b]`), and
`unchanged(m)` / `havoc(m)` cover all cells (`unchanged(m[a])` one cell).

- **Multi-argument maps & `rel` sugar (Phase 1c).** Write `map perm : alice | bob, doc1 | doc2 -> bool = false`
  or `rel owns : alice | bob, doc1 | doc2 = false` (`rel` is sugar for `map ... -> bool`; `set` stays single-key).
  Index with comma-separated keys `owns[alice, doc1]` (public name `owns[alice,doc1]`; internal `@<decl>.<i0>.<i1>`).
  Wrong arity (`owns[alice]`) is a SPEC ERROR.
- **Whole-map equality (Phase 1c).** `m == n`, `m != n`, `next.m == m`, `next.m != m`, `next.m == next.n` are
  supported whenever both maps have identical key domains and value domains, expanding to a per-cell conjunction
  (negated for `!=`). Every cell of a `next.`-prefixed map is added to the action's written set, so
  `action copy: true => next.b == a` frees `b` and frames `a`, while `action bump: true => next.m != m` frees `m`.
  Comparing maps with mismatched keys or values, or with `<`/`<=`/`>`/`>=`, is a SPEC ERROR.
- **Keys & symbolic reads (Phase 3).** `m[k]` (or `r[k1, k2]`) takes constant keys, parameters of the indexed action it is in, bound
  variables of enclosing quantifiers, or — in **read** positions — symbolic index state variables `m[x]` / `r[k1, x]` / `r[x, y]` / `s[x]`. Integer keys
  are compared as numbers (`m[007]`, `m[7]` and `m[+7]` are the same cell); label keys are compared as
  written (`007` and `7` are two different labels). An unknown or out-of-range key, a label that is
  also a declared name (ambiguous), a bare `m` where a cell is expected, and `x[k]` on a non-map are
  SPEC ERRORs. For symbolic reads:
  - A label-key axis requires a declared `enum` variable whose declared values match that axis's labels in the same order.
  - A signed-int key axis `k_lo..k_hi` requires a declared `int` variable whose range `x_lo..x_hi` satisfies `x_lo >= k_lo` and `x_hi <= k_hi`; lowering enumerates only `dom(x)`.
  - Supported in all read positions (`init`, `rule`/`assume`, `trans`, action guards, action effects like `next.out == m[x]` / `next.m[a] == m[x]` / `m[x] -> next.ok`, `forbid`, `invariant`, `eventually`, `always_eventually`, fairness, and quantifier bodies) for `bool`, `enum`, and `int` value maps (including arithmetic `m[x] + 1 <= n[y]`). Symbolic reads never add cells of `m` to an action's written set, so `next.out == m[x]` keeps every cell of `m` auto-framed.
  - Each atomic expression with symbolic reads is capped at `4096` distinct index-variable combinations (`MAX_SYM_INDEX_PRODUCT`) in addition to `NodeBudget` and `ClauseBudget`.
  - **Rejected (`SPEC ERROR`, exit 2):** raw `.xry` symbolic writes (`next.m[x]`, `unchanged(m[x])`, `havoc(m[x])` — raw `.xry` symbolic writes remain deferred; declarative DSFLs with `[features] maps = true` support action-scoped symbolic writes, see `references/domain-dsl.md`), primed indices (`m[next.x]`), arithmetic or unary-sign indices (`m[x + 1]`, `m[-x]`), `bool` index variables, mismatched `enum` domains, out-of-range `int` domains, and symbolic indices on `refine` mapping left-hand sides or `structure --conserve`.
  Spaces inside the brackets are allowed (`m[ a ]`, `r[a, b]`), not before `[`. Very long integer keys are compared by value (`m[0001]` is `m[1]`).
- **Frames.** As for plain variables: in each action (each instance of an indexed action), a cell
  that does not appear under `next.`, in `unchanged(...)` or in `havoc(...)` keeps its value.
  `unchanged(m)` together with `havoc(m[a])` is a SPEC ERROR. `trans` gets no frame.
- **Indexed actions (single or multi-parameter).** `action a(k1 in m1[, k2 in m2, ...]): ...` expands to one
  action per key tuple across the 1-key maps/sets `m1, ...` (at most 1024 instances per declaration, 4096 total),
  named `a(k1)` or `a(k1,k2)`. Parameter names must be distinct and must not be a declared name, an action name,
  a key label of the bound map, an enum value or a reserved word.
- **Bound-variable comparisons (Phase 1c).** Bound variables from indexed-action parameters and/or enclosing
  quantifiers can be compared with `u == v` and `u != v` whenever they range over the exact same key domain
  (for example `action move(u in st, v in st): u != v and ...` or `forall(v in m: v != u -> not m[v])`). Comparing
  bound variables from different key domains, ordered `<` / `<=`, `next.u`, `u == constant`, or bare `u` are SPEC ERRORs.
- **Quantifiers.** `forall(k in m: body)`, `exists(k in m: body)` and `count(k in m: body) <op> c` (`<op>` one of
  `== != < <= > >=`, `c` an integer constant, possibly negative) range over the keys of a 1-key map/set `m`; the body is
  re-read once per key with `m[k]` (and `n[k]` for a map with the same keys on that axis) naming that key's cell, and the
  copies are joined by `and` (`forall`), `or` (`exists`) or "at least / exactly c of them are true" (`count`).
  They may appear in any formula (guards, effects, `init`, `rule`, `assume`, `trans`, properties, `fair`,
  `map.txt` right sides, `structure --terminal` / `--monotone`) and nest. Rules (each a SPEC ERROR):
  - The binder must not be a declared name, a key label of `m`, an enum value, a reserved word, or a name already
    bound by an enclosing quantifier or the action's parameter. `m` must be a declared 1-key map or set.
  - A bound variable may only appear as a map key (`m[k]`, `r[u, d]`) or in `u == v` / `u != v` with another bound
    variable of the same key domain; bare `k`, `m[k] == k`, `next.k`, `k < j`, or `n[k]` on a map with different keys
    is an error.
  - `count(...)` must be written `count(...) <op> <integer>`; `1 <= count(...)`, `count(...) + 1` or a comparison
    with a variable is an error. A threshold whose expansion needs more than 50,000 terms is an error (as in DSFL).
  - `havoc(...)` inside a quantifier is an error (write it outside).
  - Quantifiers may be nested at most 16 deep, and nested quantifiers may range over at most 4096 key
    combinations. For the expression nesting limit (100), a quantifier's `(` is one level; the keyword adds none.
  - The expansion work of one formula is limited to 4,000,000 tokens. The body copies of each quantifier
    and the terms of each `count` (a term counts the copies it selects) are counted as they are built, nested
    quantifiers included, before a `count` whose result is constant is folded away (that work stays
    charged in the enclosing formula); so a formula whose final
    value is constant can still be rejected. The whole formula with every quantifier expanded must fit too,
    whatever the order of its parts. This cap is separate from the 250,000-clause estimate per transition
    (see Size below), which also counts guards, effects, `trans` and rules with their quantifiers expanded.
  Frames are taken from every copy of the body before simplification: in `count(k in m: next.m[k]) >= 0` (always
  true) every cell of `m` is written, so none of them keeps its value. `forall`, `exists` and `count` are keywords
  only before `(name in name:`; a variable named `count` still works.
- **Names in outputs.** Traces, `--json`, `trace check` input and output, and error messages use
  `m[key]` and `a(key)`. (Internally each cell is `@<declaration>.<key>`, which cannot be written in a spec
  or a trace: `@0.1` in a spec is a SPEC ERROR, and in a `--from-cex` trace an ERROR, exit 2, like other trace input errors.)
- **Formula size and memory (native frontend only; the pure-Python forge has none of this).** Two layers:
  parse-time limits give an early `SPEC ERROR`; a process-wide memory cap stops anything else with an `ERROR`.
  - The expressions of one spec may build at most 8,000,000 expression nodes, all formulas together (guards,
    effects, rules and `trans` too). Each node is counted before it is built: literals, connectives, lowered atoms
    (an `int` equality is one implication per value, `unchanged(m)` one per value of each cell), quantifier copies,
    `count` terms and their references to the copies, copies a `count` folds away, and the guard copy of
    `weak_fair a` / `strong_fair a`. So one huge formula stops part-way, and many moderate ones stop at the budget
    too (measured peak on Linux: at most 0.41 GiB). `structure` / `refine` options and a `refine` mapping file
    have budgets of their own. The budget covers parsing only; expansion of shared `count` copies, one-hot and
    frame constraints, map cells and the CNF are left to the clause limits and the memory cap. Over it: `` `forbid` takes the expressions over 8000000 expression nodes (...),
    the limit for one specification``.
  - After a property is parsed and before its `count` terms are expanded, its CNF clauses are estimated with every
    quantifier expanded, at most 4,000,000: `init`, `forbid`, `invariant`, `eventually`, `always_eventually`,
    fairness, `structure --terminal` / `--monotone`, `refine --terminal`, and each `refine` mapping right-hand
    side (an enum `case` mapping one condition at a time). Over it: `` `forbid` needs more than 4000000 CNF
    clauses with every quantifier expanded, the limit for one property``. A `count` costs its number of terms
    times the size of each copy: `count(k in m: m[k] == n) >= 7` over 14 keys of `0..54` is 3,991,417 (accepted),
    over `0..55` 4,063,489 (rejected). The estimate is an upper bound before simplification, so a formula that
    simplifies (`true or ...`) can still be rejected. Rules, `trans`, guards and effects come under the
    per-transition estimate below instead.
  - Memory cap: the native `xiryu` / `xiryu-forge` binaries (not the kernel or `xiryu-tt`) stop at
    `XIRYU_MAX_MEMORY_MB` MiB of allocated heap (default 4096; `0` = no cap) with exit 2 and
    `[xiryu] ERROR: memory limit of 4096 MiB exceeded; no verdict` (or `out of memory (system allocator refused
    N bytes)` when the system refuses first). The spec that hits it prints no verdict; in a multi-spec `check`
    the earlier specs' results stay. It catches what the estimates above do not
    (many properties each under the limit, many `init` lines, repeated `structure` / `refine` expressions, large
    specs without maps). Raise it for a legitimately large spec; lower it to fail fast.
- **Size.** A map adds `|keys|` variables, and every action that does not write a cell adds its frame.
  A spec with a map is rejected with a SPEC ERROR (no CNF is built) when the estimated clauses of one
  transition exceed 250,000 (S value exclusivity + F frames + A action exclusivity + B formula bodies, with every
  quantifier expanded; the
  count stops at the first part that crosses the limit and shows the parts counted so far; each rule and `trans` is
  checked as soon as it is parsed against S, A and the formulas of its own kind before it, and stops the parse when
  over the limit with them, B then showing those only; rules and `trans` together are compared after the last
  `trans`, so when only their sum is over the limit a later `trans` error is reported first), and one map may not need more than 523,776 value-exclusivity clauses (keys × C(values, 2)).
  The estimate is conservative, so it can be larger than the clauses actually emitted (for example, 706 actions
  `true => next.m[a]` are estimated at 250,278 clauses, while 249,572 are emitted, because a `true`
  guard emits no clause). In a spec with a map, the estimate's action-exclusivity part alone (C(n, 2) + 1 for
  n actions) allows at most 707 actions in total, counting each indexed-action instance.
- **Annotations.** A `#:` block on a `map` / `set` / `rel` line applies to every cell, and one on an indexed action
  `action a(k1 in m1, ...)` to every instance `a(k1[,k2...])`: `label`, `ref`, `src` and `x.*` keys (such as
  `x.conformance.role`) are inherited. `id` is not allowed there (as on any named declaration), so cells and
  instances never share an id; a property `id` may not be a map, set, rel or action name.
- **Commands.** `check`, `trace check`, `meta`, `structure`, `refine`, `conformance`, `trace refine` and `trace attest` support maps; a `--domain` translator that emits `map` / `set` is a SPEC ERROR (not compared with the domain's reference).
  `meta` mutates source lines: one `[guard -> true]` per indexed-action declaration, never a `map` / `set` line;
  `--check-reachability` reports each instance (`lock(carol)`).
  `structure --actions` / `--symmetry` take public names (`lock(alice)`, `m[alice]`, exactly as printed); an internal
  name such as `@a0.0` or an unknown name is an ERROR (exit 2). `--symmetry` compares Assume, Init, the union of all
  transitions and the property; it says nothing about a single action or about fairness.
  `conformance` speaks public names on the protocol (`{"op":"step","action":"lock(alice)"}`, handshake `actions` /
  `env`), in its report and in `obs.toml` (`"m[alice]" = "$..."`); an `env` name that is not a public action name
  (an internal `@a0.0`, an unknown key, a bare template name) is a protocol error (exit 2). `--export-contracts`
  writes one contract per instance (`lock(alice)`, the template's line and pre/post text, `template`, `binding`)
  and one `init` per default cell (the `map` / `set` line, `default_of`).
  `trace refine` (serial; `--concurrent` rejects `.xry` map specs with exit 2) and `trace attest` take public names: a trace
  step's `action` is `lock(alice)`, and `obs.toml` `[map]` keys and `hidden` entries are cells (`"m[alice]"`, a
  quoted TOML key) or — for 1-arg maps/sets — whole-map JSON object projections
  `m = 'object($.path, value_expr[, default = expr])'` (Phase 3; see `references/trace-refine.md`). An internal
  name (`@a0.0`), an unknown name, or a bare whole-map name without `object(...)` (or in `hidden`) is an ERROR
  (exit 2). Reports show public names; each step also
  has an `internal` field (internal names) that `trace attest` reads. `trace attest` checks a fired instance
  `lock(alice)` against the `#: src:` of its `action lock(k in m)` line.
- **`refine`.** The design, the requirement or both may declare maps, sets and indexed actions. `map.txt`
  names a cell `m[key]` on the left (one line per cell; a bare map name is a SPEC ERROR) and in right sides,
  `rank` and `case` conditions, as does `--terminal`. Counterexamples show cells `m[key]` and obligations
  such as `Step(a(key))`. An unknown map or key, or an internal name (`@0.1`), is a SPEC ERROR (exit 2).

```xry
# expect: VERIFIED (exit 0), Detail: VERIFIED UP TO 4 STEPS (BMC)
mode bmc
steps 4
map locked : alice | bob | carol -> bool = false
var busy
init not busy
action lock(k in locked): not locked[k] and not busy => next.locked[k] and next.busy
action unlock(k in locked): locked[k] => not next.locked[k] and not next.busy
forbid locked[alice] and locked[bob]
```

Without the `busy` flag two users can hold locks; the trace names cells publicly:

```xry
# expect: VIOLATION (exit 1), trace: (none) | locked[alice] | locked[bob]
mode bmc
steps 4
map locked : alice | bob | carol -> bool = false
action lock(k in locked): not locked[k] => next.locked[k]
forbid locked[alice] and locked[bob]
```

The same lock table with quantifiers instead of the `busy` flag:

```xry
# expect: VERIFIED (exit 0), Detail: VERIFIED UP TO 4 STEPS (BMC)
mode bmc
steps 4
map locked : alice | bob | carol -> bool = false
action lock(k in locked): forall(j in locked: not locked[j]) => next.locked[k]
action unlock(k in locked): locked[k] => not next.locked[k]
invariant count(j in locked: locked[j]) <= 1
```

Multi-argument relation, multi-parameter indexed action, bound-variable inequality and whole-map equality (Phase 1c):

```xry
# expect: VERIFIED (exit 0), Detail: VERIFIED UP TO 3 STEPS (BMC)
mode bmc
steps 3
set users : alice | bob = {alice}
set docs : d1 | d2 = {}
rel owns : alice | bob, d1 | d2 = false
rel mirror : alice | bob, d1 | d2 = false
action grant(u in users, d in docs): not owns[u, d] => next.owns[u, d] and next.mirror[u, d]
action move(u in users, v in users): u != v and users[u] and not users[v] => not next.users[u] and next.users[v]
action sync: true => next.mirror == owns
invariant owns == mirror and count(u in users: users[u]) == 1
```

Symbolic indexing reads (`m[x]` / `s[x]`, Phase 3; read-only, preserving exact auto-framing of `active` and `score`):

```xry
# expect: VERIFIED (exit 0), Detail: VERIFIED UP TO 3 STEPS (BMC)
mode bmc
steps 3
enum cur = alice | bob
set active : alice | bob = {alice}
map score : alice | bob -> 0..3
int last_score 0..3
init cur == alice and score[alice] == 2 and score[bob] == 1 and last_score == 0
action read_cur: active[cur] => next.last_score == score[cur]
action switch_bob: cur == alice => next.cur == bob
forbid last_score == 1
```

## Liveness: `ltl`, `ltl_complete` and fairness

| | Meaning |
| :--- | :--- |
| `eventually G` | every infinite run reaches `G` (F G) |
| `always_eventually T -> G` | whenever `T` holds, `G` holds then or later (G(T → F G)) |
| `fair P` | only runs where `P` holds infinitely often count (justice, GF P) |
| `weak_fair A` / `weak_fair E -> K` | if `A`'s guard (`E`) holds continuously from some point, `A` is taken (`K` holds) infinitely often |
| `strong_fair A` / `strong_fair E -> K` | if `A`'s guard (`E`) holds infinitely often, `A` is taken (`K` holds) infinitely often |
| `fair a(k)` / `fair some a` / `fair each a` | indexed-action justice (one instance / family OR / every instance; also `weak_fair` and `strong_fair` variants) |

- **Indexed-action fairness (Phase 1d):** bare `fair a` / `weak_fair a` / `strong_fair a` on an indexed action is a
  SPEC ERROR (no implicit expansion). Choose explicitly among:
  - `a(k1[, k2, ...])` — one instance (`fair lock(alice)`, `weak_fair move(a, b)`).
  - `some a` — family-level (`fair some a`: $\mathbf{G}\mathbf{F}(\bigvee_i T_i)$; `weak_fair some a`:
    $\mathbf{F}\mathbf{G}(\bigvee_i G_i) \to \mathbf{G}\mathbf{F}(\bigvee_i T_i)$; `strong_fair some a`:
    $\mathbf{G}\mathbf{F}(\bigvee_i G_i) \to \mathbf{G}\mathbf{F}(\bigvee_i T_i)$).
  - `each a` — per-instance (one justice or compassion per instance).
  - **Warning (`fair each` can mask violations or cause `VACUOUS`):** `fair each a` is an assumption demanding that
    *every* instance fires infinitely often regardless of its guard. If even one instance is permanently disabled
    (for example `u == v` in `action move(u in m, v in m): u != v and ...`), no fair run exists and `check` returns
    `VACUOUS` (exit 3); prefer `weak_fair each` or `strong_fair each` when some instances can be disabled. Even when a
    fair loop exists, `fair each` excludes violating loops that starve one instance and can turn a real `VIOLATION`
    into `VERIFIED`; run `xiryu meta` to verify whether removing the fairness line breaks `VERIFIED`.
  - **Unchecked / deferred:** Raw core `.xry` symbolic **writes** (`next.m[x]`, `unchanged(m[x])`, `havoc(m[x])`) remain deferred
    (declarative DSFLs with `[features] maps = true` support action-scoped symbolic writes with per-cell conditional
    framing and 1-step DRAT TV — see `references/domain-dsl.md` and `docs/declarative-dsfl.en.md`;
    symbolic **reads** `m[x]` / `s[x]` / `r[x, y]` in `.xry` and declarative DSFLs, plus whole-map
    `trace refine` `object(...)` projection, are shipped in Phase 3 — see `references/domain-dsl.md`,
    `references/trace-refine.md`, and `docs/declarative-dsfl.en.md`); declarative DSFL `type`, `map`, `set`,
    `rel`, standalone `struct`, and generalized label/signed-int `pool` key domains are shipped under
    `[features] maps = true`. Expansion of `.xry` maps and symbolic reads sits in the untrusted frontend outside
    `xiryu-kernel` certification (cross-checked against an independent unexpanded dict oracle in the test suite).

- Counterexamples are fair lassos: a stem plus a loop that repeats forever; fairness is judged on the loop.
- `mode ltl`: one lasso search with exactly `steps` transitions. Detail `NO LASSO WITHIN N STEPS (bounded LTL)`:
  a counterexample needing more than N transitions is not excluded.
- `mode ltl_complete`: additionally checks that the product graph (state × property monitor × fairness
  tracker) has no simple path of length `steps`. Both UNSAT (kernel-certified) gives
  `INFINITE-STEP VERIFIED (complete LTL, steps=N)`. If the lasso search is UNSAT but such a path exists,
  the result is `INCONCLUSIVE` (exit 3): increase `steps` or pass `--auto-steps [MAX]` (default 32). Needed `steps` grows with the reachable product
  (in `examples/poc_peterson/`, both `peterson_safety.xry` and `peterson_liveness.xry` share `peterson_model.xry` via `include`, and `peterson_liveness.xry` needs `steps 13`, compiling to 403 vars / 2412 clauses for `ltl_lasso` and 1029 vars / 3900 clauses for `ltl_completeness`).
- Before the property, both modes check that **some fair lasso with exactly N transitions exists** from `init`.
  If none does (fairness that can never hold, e.g. `fair a and not a`; fairness only satisfiable on the
  stem; every run deadlocks; or N too small for any loop), the result is `VACUOUS` (exit 3), never VERIFIED.
- Deadlocked runs are finite and are never counterexamples: give terminal states a self-loop (or an
  `idle` action) if "stuck forever" should count as a violation.
- **Caveat for `weak_fair A` / `strong_fair A`:** "enabled" means `A`'s guard holds, not that `A` can
  actually fire. If the guard can hold while the effect contradicts `trans`/`rule`, the fairness
  assumption removes runs that are fair in the usual (TLA+) sense and VERIFIED can be wrong for your
  intent. Make every fair action's guard imply that its effect is possible.

Starvation-freedom of Peterson under weak fairness of enter/exit:

```xry
# expect: VERIFIED (exit 0), Detail: INFINITE-STEP VERIFIED (complete LTL, steps=13)
mode ltl_complete
steps 13
var flag0
var flag1
int turn 0..1
enum pc0 = idle | wait | crit
enum pc1 = idle | wait | crit
init not flag0 and not flag1
init pc0==idle and pc1==idle
init turn==0
action p0_req:   pc0==idle => next.pc0==wait and next.flag0 and next.turn==1
action p0_enter: pc0==wait and (not flag1 or turn==0) => next.pc0==crit
action p0_exit:  pc0==crit => next.pc0==idle and not next.flag0
action p0_stay:  pc0==idle or pc0==crit => true
action p1_req:   pc1==idle => next.pc1==wait and next.flag1 and next.turn==0
action p1_enter: pc1==wait and (not flag0 or turn==1) => next.pc1==crit
action p1_exit:  pc1==crit => next.pc1==idle and not next.flag1
action p1_stay:  pc1==idle or pc1==crit => true
weak_fair p0_enter
weak_fair p0_exit
weak_fair p1_enter
weak_fair p1_exit
always_eventually pc0==wait -> pc0==crit
always_eventually pc1==wait -> pc1==crit
```
Without the four `weak_fair` lines the result is a VIOLATION lasso (a process waits forever).

## Verified examples

Each block is run with `"$XIRYU/xiryu-forge-rs/target/release/xiryu" check <file>`; the `# expect:` line is the observed result.

Static policy (`steps 0`):
```xry
# expect: VERIFIED (exit 0), Detail: VERIFIED UP TO 0 STEPS (BMC)
steps 0
var is_guest
var is_admin
var can_delete_db
rule not (is_guest and is_admin)
rule can_delete_db -> is_admin
forbid is_guest and can_delete_db
```

Bounded workflow with an enum (finds a 2-step bug):
```xry
# expect: VIOLATION (exit 1), trace: st==draft | st==submitted | st==paid
mode bmc
steps 3
enum st = draft | submitted | paid
var approved
init st==draft
init not approved
trans st==draft -> next.st==draft or next.st==submitted
trans st==submitted -> next.st==submitted or next.st==paid
trans st==paid -> next.st==paid
trans approved -> next.approved
trans next.approved -> st==submitted
forbid st==paid and not approved
```
The trace ends at the shallowest violating step (here Step 2, a payment without approval), even with `steps 3`.

k-induction with a helper invariant added as a second `forbid` (see interpreting-results.md):
```xry
# expect: VERIFIED (exit 0), Detail: INFINITE-STEP VERIFIED (k-Induction)
mode induction
steps 1
var armed
var fired
init not armed
init not fired
trans next.armed -> armed
trans next.fired -> armed
forbid fired
forbid armed
```
Without the helper (`forbid armed`) the same spec is INCONCLUSIVE:
```xry
# expect: INCONCLUSIVE (exit 3), trace includes: armed | armed | fired
mode induction
steps 1
var armed
var fired
init not armed
init not fired
trans next.armed -> armed
trans next.fired -> armed
forbid fired
```
Its CTI starts in `armed`, which violates `init`: the state is unreachable, so the helper is the right fix.

Contradictory constraints:
```xry
# expect: VACUOUS (exit 3)
mode bmc
steps 2
enum st = draft | paid
init st==draft
rule st==paid
forbid st==paid
```

Fairness that can never hold (would otherwise "prove" anything):
```xry
# expect: VACUOUS (exit 3)
mode ltl_complete
steps 2
var a
var b
init not a
trans not next.a
fair b and not b
eventually a
```

Complete LTL needs `steps` at least the longest simple path that avoids the goal (here s0..s4):
```xry
# expect: INCONCLUSIVE (exit 3), trace: s==s0 | s==s1 | s==s2
mode ltl_complete
steps 2
enum s = s0 | s1 | s2 | s3 | s4 | g
init s==s0
trans s==s0 -> next.s==s1 or next.s==g
trans s==s1 -> next.s==s2
trans s==s2 -> next.s==s3
trans s==s3 -> next.s==s4
trans s==s4 -> next.s==g
trans s==g -> next.s==g
eventually s==g
```
With `steps 5` the same file gives `INFINITE-STEP VERIFIED (complete LTL, steps=5)`.

LTL livelock:
```xry
# expect: VIOLATION (exit 1), trace with [LOOP START]
mode ltl
steps 4
enum status = draft | review | approved | rejected
init status==draft
trans status==draft -> next.status==draft or next.status==review
trans status==review -> next.status==review or next.status==approved or next.status==rejected
trans status==approved -> next.status==approved
trans status==rejected -> next.status==rejected
always_eventually status==review -> status==approved or status==rejected
```
Removing `next.status==review or ` from the review line gives VERIFIED with
`Detail: NO LASSO WITHIN 4 STEPS (bounded LTL)` (bounded, see interpreting-results.md).
