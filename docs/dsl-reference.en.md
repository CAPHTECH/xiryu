# xiryu DSL Reference

## 1. `.xry` Specification Language (SAT / BMC / k-Induction / LTL)

One directive per line; `#` starts a comment (both full-line comments and trailing `# ...` comments are allowed on all `.xry` lines, including `include` and `action` lines — on `include` lines, a trailing `#` comment must be preceded by whitespace such as `include path.xry # comment`, whereas an unseparated `#` inside a path like `include foo#bar.xry` raises `SPEC ERROR` — though control characters and Unicode line separators remain forbidden everywhere). Anything that does not
parse is a spec error with a 1-based line number: `[xiryu] SPEC ERROR: <file>:<line>: <msg>` (or `line N: <msg>`
when reading from stdin / in-memory text) on stderr, exit 2, nothing verified. An error about the whole spec rather
than one line (for example `mode bmc` with no `forbid` / `invariant`) is `[xiryu] SPEC ERROR: <msg>`, without the
file name.

On systems with `/dev/stdin`, pipe a `.xry` spec to `xiryu check /dev/stdin`. The CLI does not treat `check -` as a request to read stdin.

### Directives
* `include <relative_path>` — Includes another `.xry` file resolved relative to the including file's directory
  (useful for sharing one model across separate safety and liveness property files). Cycles are rejected as spec
  errors, repeated diamond includes are deduplicated, and `include` cannot be used when the spec path is not an ordinary
  file (`/dev/stdin`, `/dev/fd/N`, `/proc/.../fd/N`, even if redirected from a file). `mode` and `steps` may each
  appear once in the whole include tree (a second one, in any file, is a spec error). Error locations name the file as
  given on the command line by its base name, and included files by their path relative to the includer
  (e.g. `main.xry:3:` or `lib/decl.xry:2:`). Trailing `#` comments on `include` lines must be preceded by whitespace (`include path.xry # comment`; an unseparated `#` inside a path like `include foo#bar.xry` or an empty `include # comment` raises `SPEC ERROR`). `meta` mutates lines of included files too.
  No command writes its output over an included file, even when the specification has errors (exit 2).
  You can also run multiple specs in one command: `xiryu check spec1.xry spec2.xry ...`.
* `mode bmc | induction | ltl | ltl_complete` — Verification mode (default: `bmc`; any other word is a spec error).
* `steps N` — Number of transitions $N$, a non-negative integer (default: `0`). `0` is a static check of the
  initial states. `ltl` and `ltl_complete` need $N \ge 1$. `induction` accepts `0` (then the inductive step uses one transition).
* `var <name>` — Declares a boolean state variable.
* `enum <name> = v1 | v2 | ...` — Declares a finite enum (one-hot encoded with mutual exclusion).
* `int <name> lo..hi` — Declares a bounded integer (one-hot encoded; `lo <= hi`, bounds may be negative, e.g.
  `int t -2..1`). Supports bounded integer arithmetic (`+`, `-`) and comparisons (`==`, `!=`, `<`, `<=`, `>`, `>=`),
  including `next.<var>` expressions such as `next.fails == fails + 1` or `x + y != 2`. Each atomic integer
  comparison over multiple variables evaluates combinations bounded by `MAX_INT_CMP_PRODUCT` (4096); a larger one is a spec
  error (`v == <expr of one other variable>` and `!=` use a direct encoding without that cap). There is no wrap-around: a
  comparison whose arithmetic leaves the declared range of the variable it constrains is simply false, so
  `next.c == c + 1` with `c == hi` makes that step impossible (in `ltl` a run that cannot step further is a deadlock,
  never a counterexample). Both bounds must have at most 4300 decimal digits (including leading zeros) and fit in signed
  64 bits (`-9223372036854775808..9223372036854775807`); an endpoint exceeding 4300 digits or falling outside signed
  64 bits is a `SPEC ERROR` across both the native binary and `xiryu-forge/delegate.py`. Any direct comparison (`==`, `!=`, `<`, `<=`, `>`, `>=`) between a bare `int` variable (`n` or `next.n`, including parenthesized forms such as `(n) < 5` or `(-1) == n`) and an out-of-range integer constant literal (including negative constants like `-1`) raises `SPEC ERROR` **symmetrically** whether the variable is on the LHS or RHS, whereas multi-term arithmetic (`n + 1 == 5`, `n == 4 + 1`, `n + m < 0`) and two-variable comparisons (`n == m`, `n < m`) remain valid (evaluating to false when outside the declared range).
* `map <name> : <k1>[, <k2>, ...] -> <values> [= <default>]` / `rel <name> : <k1>[, <k2>, ...] [= true|false]` / `set <name> : <keys> [= {k1, k2}]` — A finite map (a `set` is a
  1-key map to `bool`; `rel` is sugar for `map ... -> bool` with 1 or more comma-separated key domains), expanded into one ordinary variable (cell) per key tuple. Each key axis is a signed range `lo..hi` (both ends
  within signed 64 bits, 1..1024 keys; a reversed range is a spec error) or labels `a | b | c`; values are `bool`,
  labels or `lo..hi`. A cell is read as `m[k]` / `m[k1, k2]` / `next.m[k1, k2]` with constant keys or bound parameters (integer keys are compared as numbers,
  so `m[007]` is `m[7]`; label keys as written, so labels `007` and `7` differ) and then behaves exactly like a
  `var` / `enum` / `int`. **Symbolic indexing reads (Phase 3, read-only):** `m[x]` (and multi-argument `m[k1, x]`, `m[x, k2]`, `m[x, y]`, or `set` membership `s[x]`) is supported in all read positions (`init`, `rule`/`assume`, `trans`, action guards, action effects such as `next.out == m[x]` / `next.m[a] == m[x]` / `m[x] -> next.ok`, `forbid`, `invariant`, `eventually`, `always_eventually`, fairness, and quantifier bodies) for `bool`, `enum`, and `int` value maps (including arithmetic such as `m[x] + 1 <= n[y]`). For a label-key axis, `x` must be a declared `enum` variable whose declared values match that axis's label list in the same order; for a signed-int key axis `k_lo..k_hi`, `x` must be a declared `int` variable whose range `x_lo..x_hi` is contained in `k_lo..k_hi` (`x_lo >= k_lo` and `x_hi <= k_hi`). Each atomic formula containing symbolic reads is lowered over `dom(x_1) x ... x dom(x_r)` only (`<= 4096` combinations per atomic expression, plus `NodeBudget` and `ClauseBudget`), and symbolic reads never add map cells to an action's written set (`next.out == m[x]` leaves all cells of `m` auto-framed). Symbolic writes (`next.m[x]`, `unchanged(m[x])`, `havoc(m[x])`), primed indices (`m[next.x]`), arithmetic/compound indices (`m[x + 1]`, `m[-x]`), `bool` index variables, mismatched `enum` domains, and out-of-range `int` indices are rejected as `SPEC ERROR` (exit 2); symbolic indexing is also disallowed on `refine` mapping left-hand sides and in `structure --conserve` / `refine` rank expressions. Whole-map comparisons `m == n` / `m != n` (including `next.m == m`, `next.m != m`, `next.m == next.n`) are allowed whenever both maps have identical key domains and value domains, expanding to a per-cell conjunction (and adding every cell of any `next.`-prefixed map to the action's written set). `= <default>` constrains every cell at step 0 in addition to the `init` lines (a
  contradiction is `VACUOUS`); a set literal makes the listed keys true and the others false. `unchanged(m)` /
  `havoc(m)` cover every cell. Unknown, out-of-range, wrong-arity or ambiguous keys (a label that is also a declared name) are spec
  errors. Outputs name cells `m[key]` or `m[k1,k2]`.
* `action <name>(k1 in m1[, k2 in m2, ...]): <guard> => <effect>` — An indexed action: one action per key tuple across the 1-key maps/sets `m1, ...` (at most 1024 instances per declaration, 4096 total), shown as
  `name(key)` or `name(k1,k2)`; inside it `m[k]` / `r[k1, k2]` (for any map whose corresponding axis has the exact same keys) is that cell, bound variables over the same key domain can be compared with `u == v` / `u != v`, and the automatic
  frame works per instance. Naming an indexed action bare in `fair` / `weak_fair` / `strong_fair` is a spec
  error; use one of the three explicit forms instead: `<kw> a(k1[, k2, ...])` (one instance), `<kw> some a` (family disjunction over instances), or `<kw> each a` (one constraint per instance — note `fair each a` is an assumption that requires every instance to fire infinitely often, so any disabled instance such as `u == v` yields `VACUOUS` and an active `fair each` can exclude single-instance violating loops; use `weak_fair each` / `strong_fair each` when some instances may be disabled, and audit with `xiryu meta`). A spec with a map is rejected before any CNF is built when the estimated clauses of one transition exceed
  250,000 (the message shows the estimate's parts; the estimate is conservative and can exceed the clauses actually
  emitted). Each rule is checked as soon as it is parsed, against S, A and the rules before it, and each `trans`
  against S, A and the `trans` lines before it; a formula over the limit together with those stops the parse before
  later lines are read (for a rule, B then shows the rules only). Rules and `trans` lines together are compared
  with the limit only after the last `trans` is parsed, adding the parts in the order S, A, `trans` lines, rules,
  then per action instance F, guard and effect; so when only their sum is over the limit, an error on a later
  `trans` line is reported first. `check`, `trace check`, `meta`, `structure`, `refine` and `conformance` support
  maps (`meta` mutates source lines: one `[guard -> true]` per indexed-action declaration, never a `map` / `set` line;
  `--check-reachability` reports each instance `name(key)`; `structure --actions` / `--symmetry` name instances and
  cells publicly, e.g. `lock(alice)`, `m[alice]`; `conformance` uses public names on the stdio protocol, in
  `obs.toml` and its report, and exports one contract per instance with the template's line). Serial `trace refine`
  and `trace attest` support maps (`trace refine --concurrent` stops with exit 2): trace actions are public instance
  names (`lock(alice)`), `obs.toml` `[map]` keys and `hidden` entries are cells (`"m[alice]"`); an internal, unknown
  or whole-map name is an error (exit 2; projecting a whole map is Phase 3). Reports use public names, plus a
  per-step `internal` field with internal names that `trace attest` reads; a fired instance is checked against the
  `#: src:` of its indexed-action line.
  `refine` accepts maps in the design, the requirement or both: `map.txt` and `--terminal` name cells `m[key]`
  (left sides, right sides, `rank`, `case` conditions), outputs show `m[key]` and `Step(a(key))`, and an unknown
  map or key or an internal name (`@0.1`) is a spec error.
* `forall(k in m: body)` / `exists(k in m: body)` / `count(k in m: body) <op> c` — Quantifiers over the keys of
  map/set `m` (issue #119 Phase 1b), allowed in every formula and nestable. The body is re-read once per key with
  `m[k]` naming that key's cell (and `n[k]` for a map with the same keys); the copies are joined by `and`, by `or`,
  or counted against the integer constant `c` (`<op>` is `== != < <= > >=`; the expansion is DSFL's, limited to
  50,000 terms). Spec errors: a binder that is a declared name, a key label of `m`, an enum value, a reserved word
  or already bound; `m` not a 1-key map or set; a bound variable used other than as a map key (`m[k]`) or in `u == v` / `u != v` against another bound variable with the same key domain (no `next.u`, no ordered `<` / `<=`, no `u == constant`); `count(...)` not written as `count(...) <op> <integer>`; `havoc(...)` inside a
  quantifier; quantifiers nested more than 16 deep; nested quantifiers over more than 4096 key combinations; more
  than 4,000,000 tokens of expansion work in one formula (each quantifier's body copies and each `count`'s terms,
  nested ones included, counted as they are built and before a constant `count` result is folded, and that work stays charged in the enclosing formula, so a formula
  whose final value is constant can still be rejected; the fully expanded formula must fit too, in any order of
  its parts). Frames are collected from every copy before simplification, so `count(k in m: next.m[k]) >= 0` frees
  every cell of `m`. The words are keywords only before `(name in name:`, so a `var count` still works. The
  250,000-clause estimate above is a separate limit; it counts the expanded formulas. For the expression nesting
  limit (100), a quantifier's `(` is one level and the keyword adds none.
* The native frontend (`xiryu-forge-rs`) bounds memory in two layers (Issue #136).
  The same parser limits apply when `trace refine`, `trace attest` and `conformance` load an `.xry` spec. Parse-time limits stop an oversized formula early with a `SPEC ERROR` (exit 2) naming the keyword
  and the line; a process-wide memory cap stops everything else with an `ERROR` (exit 2) and no verdict.
  * The expressions of one specification may build at most 8,000,000 expression nodes, all formulas together.
    Every node is counted where it is built, before it is built: literals and connectives, lowered atoms (an `int`
    equality such as `n == p` is one implication per value, `unchanged(m)` one per value of each cell), each
    quantifier copy, each `count` term with its references to the copies, copies that a `count` folds away
    (`count(...) >= 0`), and the copy of an action's guard that `weak_fair a` / `strong_fair a` makes. This covers
    every formula, including guards, effects, rules and `trans`. One huge formula and many moderate ones stop
    alike: no node is built past the budget. On Linux, specs stopped at the budget peaked at 0.14 to 0.41 GiB.
    The expressions of `structure` and `refine` options and of a `refine` mapping file have budgets of their
    own. ``s.xry:6: `forbid` takes the expressions over 8000000 expression nodes (formulas before it
    included; quantifier copies, `count` terms and lowered comparisons counted as built), the limit for one
    specification; ...``. This budget covers parsing. Separate estimates below cover expansion.
  * The declarations of all maps and sets together may have at most 250,000 cells, including Boolean cells
    without defaults. The parser counts keys and estimates one-hot clauses before copying values into cells.
    Without maps or sets, one-hot clauses and automatic action frames together may contribute at most
    8,000,000 estimated clauses per transition. A Boolean frame costs two clauses and an enum or integer frame
    costs one per value. A spec with maps or sets still has the stricter 250,000-clause transition limit above.
  * After a property is parsed, and before its `count` terms are expanded (they refer to the copies rather than
    clone them), its CNF clauses are estimated with every quantifier expanded; the estimate may be at most
    4,000,000. This applies to each `init`, `forbid`, `invariant`, `eventually`, `always_eventually`, `fair`,
    `weak_fair` and `strong_fair` line, each `structure --terminal` / `--monotone` expression, each
    `refine --terminal` expression, and each right-hand side of a `refine` mapping (an enum `case` mapping is
    estimated one condition at a time): ``s.xry:5: `forbid` needs more than 4000000 CNF clauses with every
    quantifier expanded, the limit for one property``. Rules, `trans`, guards and effects are estimated per
    transition instead (250,000, above). The estimate grows with the number of `count` terms times the size of
    each copy: `count(k in m: m[k] == n) >= 7` over 14 keys of `0..54` is 3,991,417 (accepted), over `0..55`
    4,063,489 (rejected). It is an upper bound computed before simplification, not the clauses emitted, so a
    formula that simplifies (`true or ...`) can still be rejected. Since Issue #137 P4b `trace check` is native
    and reads the spec with the same limits, so a property over this estimate is a `SPEC ERROR` (exit 2) there too
    (the Python `trace check` evaluated it, e.g. `forbid` over 21 variables joined by `<->`).
  * The combined property estimate may be at most 16,000,000 clauses per specification. Each `init` counts once,
    including one literal per cell with a default. Other properties count at each state from 0 through the
    declared `steps` inclusive. This is a parse-time estimate. It does not predict later increases by
    `--auto-steps`. For example, three properties costing 3,991,417 each at `steps 1` exceed the limit on
    the third line. Reducing the bound changes the scope of verification.
  * Each group of Boolean option expressions (`structure --terminal`, `structure --monotone`, or
    `refine --terminal`) and each refinement mapping has a separate 8,000,000-clause budget. Boolean mapping
    expressions and enum case conditions count twice because both the predicate and the replay recipe
    retain them. The parser reports the first expression over budget before expanding its shared copies.
  * The memory cap: the native `xiryu` and `xiryu-forge` binaries (not the kernel, not `xiryu-tt`) count the bytes
    they have allocated, and an allocation over `XIRYU_MAX_MEMORY_MB` MiB (default 4096; `0` turns the cap off)
    ends the run at once with exit 2 and `[xiryu] ERROR: memory limit of 4096 MiB exceeded; no verdict`; one the
    system refuses below the cap ends it with
    `[xiryu] ERROR: out of memory (system allocator refused N bytes); no verdict`. The result of a command is
    written only once its whole output is built, so the spec that hits the cap prints no verdict; in a multi-spec
    `check`, the results of the specs before it stay on stdout (as for a per-spec SPEC ERROR) and that spec shows
    only its `=== spec ===` header, with no `Summary`. On that exit, nothing is allocated and no destructor runs:
    the solver processes it started directly (CaDiCaL, `xiryu-kernel`, `xiryu-tt`, including their `--protocol`
    probes) are killed, but not processes they start (such as the program behind a wrapper script set as
    `XIRYU_CADICAL`), nor one caught between its start and its registration, nor one started while 1,024
    solvers are already registered; its `xiryu-rs-<pid>-*`
    temporary directories are left behind (the Python bridge sweeps those of its worker), and the stderr line is
    one best-effort write that a full, unread pipe can drop. It is the backstop for
    whatever the parse-time limits do not estimate, such as many properties that each fit the clause limit, many
    `init` lines, repeated `structure` / `refine` expressions, and large specs without maps. The count is of
    requested heap bytes, so the resident size is somewhat larger. The Python bridge reports a `xiryu-forge`
    worker stopped this way as an `ERROR` (exit 2), no verdict. An invalid value is an `ERROR` (exit 2).
* An `enum` or `int` may have at most 1024 values (`hi - lo + 1 <= 1024`); a wider one is a spec error, because
  the one-hot encoding grows quadratically (n(n-1)/2 clauses per declaration and step).
* Names: letters, digits and `_`, not starting with a digit; `not`, `and`, `or`, `next`, `unchanged`, `havoc`, `true`, `false` are reserved (also as `enum` values).
  Each name may be declared once (a second `var`/`enum`/`int` with the same name, also of another kind, is a spec error).
  Enum values: letters, digits and `_` (may start with a digit), no duplicates, at least one value. Any spelling
  is safe: each declared variable/value is its own CNF variable (e.g. `enum a = _x | y` and `enum a_ = x | z`
  do not interfere).
* `init <expr>` — Constraint holding at Step 0.
* `rule <expr>` / `assume <expr>` — **Assumption** imposed at every step $0 \dots N$ (and inside the inductive step). `assume <expr>` is a first-class alias of `rule <expr>` across all 4 modes, `include`s, `refine`, `domain_tv`, and `meta` (`xry_meta.rs` deletes `assume` lines identically to `rule` lines). Neither is
  checked: a wrong `rule`/`assume` removes behaviours and can hide violations. Put properties to be proved in `forbid` or `invariant`.
  If `init` and the `rule`/`assume` lines are contradictory, the result is `VACUOUS` (exit 3).
* `trans <expr>` — Transition relation from Step $t$ to $t+1$ for $t = 0 \dots N-1$; `next.<var>` refers to step $t+1$.
  `next.` and `unchanged(...)` are allowed only in `trans`, `action` effects, and fairness directives (`havoc(...)` is allowed only in `action` effects).
* `action <name>: <guard> => <effect>` — Named transition rule with **automatic frame conditions**.
  At each step, exactly one declared action is taken (its `<guard>` holds at step $t$, `<effect>` holds for $t \to t+1$,
  and every declared variable not appearing under `next.`, `unchanged(...)`, or `havoc(...)` in `<effect>` automatically keeps its value via `unchanged`).
  `<name>` must be distinct from all declarations and other actions; `<guard>` cannot use `next.`, `unchanged(...)`, or `havoc(...)`.
  Inside `<effect>`, `havoc(v1[, v2, ...])` (requiring `>= 1` declared `var`/`enum`/`int` name without `next.`) evaluates to `true` while exempting each `v_i` from automatic `unchanged` framing so its next state varies freely within its declared domain (one-hot invariants still hold for `enum`/`int`). `havoc(...)` is strictly allowed **only in positive top-level conjunction position** of `<effect>` (`havoc(x)` or `<effect> and havoc(x)`, including parenthesized top-level conjuncts); any negated or nested form — including double negation `not not havoc(x)` as well as `not havoc(x)`, `a or havoc(x)`, `havoc(x) -> b`, `havoc(x) <-> b`, or `havoc(x) == ...` — raises `SPEC ERROR`, as does combining `unchanged(v)` and `havoc(v)` in the same `action`.
  The frame is computed once per effect (a variable under `next.` in any `or` branch, or in a top-level `havoc(...)` conjunct, is free in every branch).
  There is no implicit stutter: a state in which no action can be taken is a deadlock (add `action idle: true => true`
  if doing nothing is allowed). `trans` lines apply in addition to the action at every step.
* `fair <expr | action>` — Justice ($\mathbf{G}\mathbf{F}\, P$): requires $P$ (or the named `action` being taken)
  to hold infinitely often along any counterexample loop (`ltl` / `ltl_complete` only).
* `weak_fair <action | enabled -> taken>` — Weak fairness ($\mathbf{F}\mathbf{G}\,\mathit{enabled} \to \mathbf{G}\mathbf{F}\,\mathit{taken}$,
  encoded as $\mathbf{G}\mathbf{F}(\neg\mathit{enabled} \lor \mathit{taken})$). When given an `action` name, uses that
  action's `<guard>` as `<enabled>` and that action being taken as `<taken>` (`ltl` / `ltl_complete` only).
* `strong_fair <action | enabled -> taken>` — Strong fairness ($\mathbf{G}\mathbf{F}\,\mathit{enabled} \to \mathbf{G}\mathbf{F}\,\mathit{taken}$).
  When given an `action` name, uses that action's `<guard>` as `<enabled>` and that action being taken as `<taken>` (`ltl` / `ltl_complete` only).
  Caveat for both: "enabled" is the guard, not "the action can fire". If the guard can hold while the effect contradicts
  `trans`/`rule`, the constraint excludes runs that are fair in the usual (TLA+ `ENABLED`) sense; make the guard imply that
  the effect is possible.
* Fair-run check (`ltl` / `ltl_complete`): after the `init`/`rule` vacuity check, the runner asks whether a fair lasso with
  exactly $N$ transitions exists from `init`, ignoring the property. If not (kernel-certified UNSAT), the result is `VACUOUS`
  (exit 3): the fairness constraints cannot hold on any loop, every run deadlocks, or $N$ is too small for a fair loop.
* `forbid <expr>` — Safety property: `<expr>` must never hold (`bmc`, `induction`; at least one `forbid` or `invariant` is required there, and
  `forbid` is an error in `ltl` / `ltl_complete`).
* `invariant <expr>` — Positive safety property in `bmc` and `induction`, desugaring directly to `forbid not (<expr>)` (may be used alone or alongside `forbid`, including for k-induction helper invariants; rejected in `ltl` / `ltl_complete` with `SPEC ERROR`).
* `eventually <expr>` — LTL liveness $\mathbf{F}(\mathit{goal})$ (`ltl` / `ltl_complete` only).
* `always_eventually <trig> -> <goal>` — LTL liveness $\mathbf{G}(\mathit{trig} \to \mathbf{F}\,\mathit{goal})$ (`ltl` / `ltl_complete` only).

### What a verdict covers
* `bmc`: every depth $0 \dots N$ is checked, so `VERIFIED UP TO N STEPS (BMC)` means no `forbid` state is reachable
  from `init` within $N$ transitions; a `VIOLATION` trace ends at the shallowest violating step.
* `induction`: base cases as in `bmc`, then the inductive step with $k = N+1$. Proof: `INFINITE-STEP VERIFIED`.
  Base-case failure: `VIOLATION`. Inductive-step failure: `INCONCLUSIVE` with a counterexample to induction.
* `ltl`: bounded. `NO LASSO WITHIN N STEPS (bounded LTL)` means no fair lasso-shaped counterexample with at most $N$
  transitions exists; runs that end in a deadlock are not counterexamples. A `VIOLATION` lasso always has
  exactly $N$ transitions (one query at the requested bound; not necessarily the shortest lasso): Step $N$ equals the
  `[LOOP START]` Step $l$, and Steps $l \dots N-1$ repeat forever while satisfying all `fair`/`weak_fair`/`strong_fair` constraints.
* `ltl_complete`: **unbounded** fair LTL verification via bounded lasso search plus DRAT-certified simple-path
  completeness over the product graph (system state $\times$ liveness monitor $\times$ fairness obligation tracker).
  If a fair lasso exists within $N$ steps, reports `VIOLATION`. If no fair lasso exists within $N$ steps and no simple
  product path of length $N$ exists (both UNSAT and kernel-certified), reports `INFINITE-STEP VERIFIED (complete LTL, steps=N)`.
  Otherwise reports `INCONCLUSIVE` (exit 3) with a simple product-path witness; increase `steps` or pass
  `--auto-steps [MAX]` (default `MAX=32`) to `xiryu-forge/delegate.py check` to retry increasing bounds automatically on `INCONCLUSIVE` / `VACUOUS (fair_run)`.
  (`--auto-steps` also works for `induction`; its VERIFIED Detail then ends with `at steps=K (--auto-steps)`.)
  As in `ltl`, runs that end in a deadlock are never counterexamples, and the result holds only under the `rule` and fairness
  assumptions.
* `meta --depth N`: in `induction` mode, if a mutant returns `INCONCLUSIVE` at the spec's `steps`, `meta` can check
  BMC base cases up to depth `N` so deeper counterexamples are caught (`PASS (caught)`) rather than left `UNDECIDED`.
* **`meta` pragmas (`# meta:allow-stronger`, `# meta:allow-redundant`)**:
  - Place `# meta:allow-stronger` in the preceding contiguous `#` comment block (no blank line between the pragma and target) or as a trailing `#` comment before any `#:` to allow stronger/redundant property checks under `--check-properties`.
  - Place `# meta:allow-redundant` in the preceding contiguous `#` comment block or trailing `#` comment before any `#:` to exempt `action` `[guard -> false]` liveness-support obligations (`--check-liveness-support` under `ltl`/`ltl_complete`); standard weakening mutants (`rule`/`assume`/`trans`/`fair*`/`action [guard -> true]`) do not honor `# meta:allow-redundant`, and `meta:allow-redundant:all` is `.dsl` `meta --domain`-only.
  - Text at or after `#:` on any comment or code line is ignored when scanning for `meta:allow-stronger` / `meta:allow-redundant` (historical `meta` builds prior to `#:` annotation support lacked `#:` exclusion; interleaved `#:` lines inside a contiguous `#` block neither activate nor clear pending `# meta:allow-*` flags).

### Structured Annotations (`#:` Doc & Traceability Comments)

The annotation reader (`xiryu-forge-rs/src/annotations.rs`; `trace refine` and `trace attest` use `xiryu-forge/annotation_reader.py` for `.xry`) binds structured `#:` metadata to the declarations and actions in the parsed spec. The annotations do not change the formulas sent to the solver.

* **Placement & Block Rules**: A `#:` block immediately precedes an annotatable directive (`var`, `enum`, `int`, `map`, `set`, `rel`, `init`, `rule`, `assume`, `trans`, `action`, `forbid`, `invariant`, `eventually`, `always_eventually`, `fair`, `weak_fair`, `strong_fair`). Blank lines break attachment and raise `AnnotationError(file, line, msg)`. Non-annotatable lines (`mode`, `steps`, `include`) and EOF cannot follow a `#:` block, and trailing inline `#:` comments on code lines are rejected (`#` normal comments — e.g. `# Note: #: is doc syntax` — are allowed and may sit adjacent to `#:` inside a contiguous block, though `#:` on `#` lines does not terminate/start an annotation unless the comment line itself begins with `#:`). Each included file is parsed independently (diamond/repeated `include`s deduplicated), so `#:` blocks never bleed across file boundaries or `include` directives.
* **Keys & Values**: Line 1 may be free-text `doc_label` (or start directly with a key). Supported keys: `label:`, `id:` (only on unnamed directives `init`/`rule`/`assume`/`trans`/`forbid`/`invariant`/`eventually`/`always_eventually`/`fair`/`weak_fair`/`strong_fair`; unique across the spec, unquoted identifier, cannot match `^(F|E|AE)[0-9]+$` or collide with reserved words or declared symbols), `values:` (`enum` only: `<val>=<desc>, ...` covering the exact `enum` value set with no duplicates/extras/missing entries), `ref:`, `src:` (URLs with `://` preserved verbatim; otherwise splits first `#` anchor then trailing `:line[:col]` suffix, rejects empty paths such as `#L42` or `:42`, folds `.`/`..` on absolute paths while keeping them absolute, resolves relative paths from the declaring file's directory into POSIX relative paths from `base_dir` — allowing `../` outside `base_dir` and preserving relative text when `base_dir=None` — and deduplicates after normalization), `x.<tool>.<key>:` (3+ dot-separated segments stored in `.ext` under full key `"x.tool.key"`), plus reserved keys (`role:`, `api:`, `params:`, rejected cleanly with `AnnotationError`). Multiple keys may appear on one line (`id: REQ_1  ref: R-1`); list items support `"quoted \"strings\""` with `\"` and `\\` escapes; continuation lines require an explicit `<key>:`. Empty `#:` lines, empty values, duplicate single-value keys (`label`/`id`), unknown escapes, unclosed quotes, and keys invalid for the target kind raise `AnnotationError`.
* **Maps and indexed actions (Issue #119)**: a block on a `map` / `set` / `rel` line is inherited by every cell (`SpecAnnotations.by_var`, keyed by the cell's internal name), and a block on an indexed-action template `action a(k1 in m1, ...)` by every instance (`by_action`); `label`, `ref`, `src` and `x.*` keys (for example `x.conformance.role`) are inherited. `id` stays a named-target error and `values` an `enum`-only key, so no two cells or instances can share an id. `by_loc` keeps the block once, under the map or template name. A map, set, rel or indexed-action name is still not a valid `id`.
* **Property Indexing (`by_property`)**: `SpecAnnotations.by_property[(prop_group, prop_index)]` uses 0-based compiler order per group (`forbid` including `invariant`, `eventually`, `always_eventually`), across the deduplicated `include` traversal.

### Expressions
General boolean and bounded-integer expressions are supported in `init`, `rule`, `assume`, `trans`, `action`, `forbid`, `invariant`, `eventually`,
`always_eventually`, and fairness directives, via Tseitin CNF compilation. Operator precedence (highest to lowest):
1. Parentheses `( ... )`, constants `true`, `false`, `unchanged(v1, v2, ...)`, `havoc(v1, v2, ...)`, boolean/enum literals and `==`/`!=` comparisons, integer arithmetic/comparisons
2. `not` (right-associative prefix)
3. `and` (left-associative)
4. `or` (left-associative)
5. `->` (right-associative implication)
6. `<->` (left-associative biconditional)

Within integer comparisons (`==`, `!=`, `<`, `<=`, `>`, `>=`), binary `+` and `-` associate left-to-right on bounded integer terms (`int` vars, `next.<var>`, integer constants). Unary minus is also accepted (`n == -m`, `1 - -m`).
* **Nesting limit:** one expression may be nested at most **100** levels deep; deeper expressions are a `SPEC ERROR` (exit `2`, `Expression nesting depth D exceeds the limit of 100 ...`), the same in `xiryu-forge/delegate.py` and the native `xiryu`. The depth is measured on the tokens after map cells `m[k]` are resolved (a map error outside quantifier bodies is reported first, while the keys inside a `forall` / `exists` / `count` body are resolved per copy after this check, so there the depth error comes first; a cell counts as one name) and before the expression is parsed, so it is reported before any syntax error. The depth of a parenthesized group, and of the whole expression, is 1 + its `->` and `<->` tokens + the largest value, over the parts that its own `and` / `or` / `->` / `<->` separate, of that part's `not` / `+` / `-` tokens plus its deepest group. A `-` that is the sign of a number (`n >= -1`, `(-3)`, `x + -1`: directly before digits, at the start or after `(`, `,`, a comparison, `+`, `-`, `and`, `or`, `not`, `->` or `<->`) does not count. An unmatched `)` is ignored and an unclosed `(` counts up to the end of the expression (the parser then reports it). So `a -> b -> c` has depth 3, `not not x` 3, `((x))` 3, while `and` / `or` chains add nothing (`a and b and ... and z` has depth 1, `not a and not b` 2). To stay under the limit, rewrite the formula with less nesting: `a -> b -> ... -> z` is equivalent to `a and b and ... -> z` (depth 2 at any length), and a top-level `and` in `init`, `rule`, `assume` or `trans` can be split into several lines of the same keyword, which are conjoined. This does not hold for `forbid` / `invariant` lines: each is a separate property, so `forbid a and b` is not `forbid a` plus `forbid b`.
* Boolean & enum literals and variable equality: `x`, `not x`, `next.x`, `not next.x` (not `next.not x`), `state==paid`, `state!=paid`,
  `next.state==paid`, plus `var ==/!= var` (`a == b`, `next.a != b`, `a == next.b`, lowering to `<->` / `not (<->)`) and `enum ==/!= enum` (`e1 == e2`, `next.e1 != e2`, requiring both `enum` declarations to have the exact same `values` tuple; cross-kind comparisons, mismatched enum value tuples, or an RHS identifier matching both an enum value of the LHS and a declared `enum` variable raise `SPEC ERROR`). `next.` on either side of `==`/`!=` is tracked for automatic `action` framing.
* `unchanged(v1, v2, ...)` expands to `(v <-> next.v)` for each listed variable (only where `next.` is allowed).
* `havoc(v1, v2, ...)` evaluates to `true` and marks each listed variable as modified so `action` auto-framing leaves `next.v_i` unconstrained within its declared domain. It is strictly allowed **only** in positive top-level conjunction position of an `action` `<effect>` (`havoc(x)` or `<effect> and havoc(x)`, without `next.`); negated or nested forms (`not havoc(x)`, `not not havoc(x)`, `... or havoc(x)`, `havoc(x) -> ...`, etc.) or combining `unchanged(v)` and `havoc(v)` on the same variable raise `SPEC ERROR`.

### Mathematical Structural Content Auditor (`xiryu structure`)

`xiryu structure <spec> [--domain D] [--checks LIST] [--terminal EXPR] [--conserve INT_EXPR] [--monotone EXPR] [--symmetry V1:W1,...] [--actions ACT1,ACT2,...] [--max-states N] [--strict]` audits mathematical structural properties. The native `xiryu structure` handles `.xry` and declarative `.dsl` specs directly, with 1-step DRAT translation validation for declarative domains. A Python DSFL with `--domain` exits 2: audit the `.xry` that `check --domain NAME --emit-xry` writes after its [acceptance gate](domain-dsl.en.md).
* **Soundness Gates & Exit Codes**: For declarative domains, the translator must pass 1-step validation before the audit starts. A failed validation or a refused validation proof exits 2 with no audit result. The audit runs a mandatory DRAT-certified vacuity check `Init(s0) ∧ Assume(s0)` first (`exit 3`, `[structure] Result: VACUOUS (init + assume/rule is unsatisfiable)`). Every UNSAT claim across all checks is certified by `xiryu-kernel` (`exit 4`, `[structure] Result: REJECTED` on a refused audit proof), and every SAT witness is validated against every CNF clause (`exit 2` on invalid model) and concretely replayed. Returns `0` (`PASS`), `1` (`FAIL` when any `--conserve`/`--monotone`/`--symmetry` obligation fails, or under `--strict` when any structural defect, action-cap skip, or incomplete BFS result occurs. Truncation fails `scc` and named-action `coverage`. A universal DRAT proof of commutativity still passes), `2` (`SPEC ERROR`/`ERROR`/`DOMAIN MISMATCH`), `3` (`VACUOUS`), or `4` (`REJECTED`).
* **6 Mathematical Structural Pillars** (`--checks coverage,determinism,idempotence,commutativity,scc` by default, or `--checks none` to run only algebraic obligations):
  1. `coverage`: 1-state DRAT guard partition check (`COVERED (1-state DRAT-certified)` vs `HOLE` annotated `[reachable]` / `[unreachable from init]` / `[reachability unknown (BFS truncated)]`) + explicit BFS reachable deadlock check over expanded states (`REACHABLE DEADLOCK`, catching guards that hold syntactically with `0` valid post-states while never mislabeling unexpanded BFS frontier nodes at `--max-states`) excluding repeatable `--terminal EXPR` predicates.
  2. `determinism` (filtered by `--actions`): 3-state DRAT intra-action determinism (`DETERMINISTIC` vs `NON-DETERMINISTIC`) + pairwise inter-action analysis (`DISJOINT (DRAT-certified)`, `CONFLUENT OVERLAP`, or `CONFLICT`).
  3. `idempotence` (filtered by `--actions`): 3-state DRAT semilattice idempotence distinguishing `IDEMPOTENT (stutter: {action}({action}(s)) == {action}(s), DRAT-certified)` (formatted with each action's actual name/label), `IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)`, `IDEMPOTENT (mixed stutter/dedup-guarded: stutters when re-enabled, otherwise disabled, DRAT-certified)`, and `NON-IDEMPOTENT`.
  4. `commutativity` (filtered by `--actions`; auto-skipped with `SKIPPED` if `> 16` actions without `--actions`): 5-state diamond post-state agreement (always DRAT-certified) + enablement symmetry, reporting:
     * `COMMUTES (diamond + universal enablement, DRAT-certified)` — both actions have DRAT-certified functional post-state maps and 2-step enablement symmetry holds universally across all states satisfying static `assume`/`rule` constraints;
     * `COMMUTES (diamond + universal enablement; vacuously empty 2-step composition, DRAT-certified)` — both 2-step compositions `a;b` and `b;a` are DRAT-UNSAT;
     * `COMMUTES (DRAT diamond + reachable enablement)` — deterministic relational (non-functional) actions with no symbolic guard asymmetry whose full 2-step composition symmetry $R_a \circ R_b = R_b \circ R_a$ is verified across all reachable states when BFS completes without truncation;
     * `DIAMOND-SAFE (order-dependent enablement: ...)` — 5-state diamond never diverges when both orders run, but one order is enabled while the reverse order is blocked at a concrete witness `s0 [reachable|unreachable from init|reachability unknown (BFS truncated)]`;
     * `DIAMOND-SAFE (enablement unverified: BFS truncated at --max-states=N)` — `--max-states` truncated BFS on actions without universal DRAT enablement;
     * `NON-COMMUTATIVE (divergent state: ...)` or `NON-COMMUTATIVE (non-deterministic action: ...)`.
     * **Note on `universal enablement` & unreachable states:** symbolic enablement checks quantify over **all** states satisfying static `assume`/`rule` constraints (checked `invariant`/`forbid` properties live in `spec.forbids` and do **not** restrict `structure`'s state space), including `[unreachable from init]` states. Consequently, an order-dependent enablement witness in an unreachable state yields `DIAMOND-SAFE (order-dependent enablement: ... [unreachable from init] ...)` (and exits `1` under `--strict`, even when reachable BFS completes without truncation) unless that unreachable state is excluded by a static `assume`/`rule` constraint.
  5. `scc`: Bounded explicit BFS (`--max-states N`, default `50000`, honestly reporting `TRUNCATED` if exceeded) + iterative (non-recursive) Tarjan SCC decomposition and `TRAP SCC` detection (with `--terminal`, any bottom SCC containing no terminal state: `1-state non-terminal deadlock`, `1-state absorbing self-loop`, or `K-state absorbing livelock cycle`; when `--terminal` is omitted, non-deadlock bottom SCCs that contain **no** initial state are flagged as absorbing non-initial traps).
  6. Algebraic 1-step inductive DRAT obligations (repeatable; violations always exit `1` even without `--strict`): `--conserve INT_EXPR` ($\Phi(s') == \Phi(s)$, `CONSERVED` vs `VIOLATION (conserve)`), `--monotone EXPR` (integer $\Phi(s') \ge \Phi(s)$ `MONOTONE (>=)` or boolean latch $\Phi(s) \to \Phi(s')$ `MONOTONE (latch: true -> true)`), and `--symmetry V1:W1,...` (1-step DRAT equivariance across `Assume`, `Init`, `Trans`, and `bmc`/`induction` `Property` under pairwise-disjoint variable or `pool[i]:pool[j]` slot involution, `SYMMETRIC` vs `ASYMMETRIC`).

---

## 2. `.xrytt` Dependent Type Language (`xiryu-tt`)

S-expression syntax with top-level `(def <name> <type> <term>)` declarations:
* Universes: `(Type 0)`, `(Type 1)`, ...
* Dependent functions: `(Pi x A B)`, `(Lam x A body)`, `(App f a)`
* Surface shorthands (desugared at parse time into the core forms above):
  * Multi-argument application: `(App f a1 a2 ...)` $\equiv$ `(App (App f a1) a2) ...`
  * Non-dependent arrow: `(-> A1 A2 ... R)` $\equiv$ `(Pi _ A1 (Pi _ A2 ... R))`
  * Multi-binder `Pi` and `Lam`: `(Pi ((x A) (y B)) body)` and `(Lam ((x A) (y B)) body)`
  * Natural number literals `0`..`1024`: `0` $\equiv$ `Zero`, `2` $\equiv$ `(Succ (Succ Zero))`
* Natural numbers: `Nat`, `Zero`, `(Succ n)`, `(NatRec P base step n)`
* Propositional equality: `(Eq A x y)`, `(Refl A x)`, `(EqRec A x P px y eq)` (uses the non-dependent 1-argument motive `P : (Pi z A (Type u))`, not a 2-argument path-indexed motive; passing a 2-argument motive produces a `1-argument motive` hint)
* Type errors are pretty-printed in surface S-expression syntax with clean variable names (shadowed binders
  disambiguated as `name#1`, `name#2`, ...), decimal `Nat` display (`0`, `4`, `5` instead of `(Succ ...)`),
  and `(normalizes to: ...)` hints on `Type mismatch`. When a later `def` fails in `xiryu prove`, earlier
  `QED [name]` lines are still displayed before the `REJECTED` line.
* **Unbounded Universal Inductive Proofs (`examples/tt_universal/universal_invariants.xrytt`):** Pairs bounded SAT state-transition checking (`.dsl` / `.xry`) with genuine unbounded $\forall n \in \mathbb{N}$ dependent-type proofs via `NatRec` and `EqRec` (`add_assoc`, `add_comm`, `ledger_transfer_conservation`, `pred_nat`/`sub_nat`, `sub_add_cancel`, `ledger_debit_credit_conservation`, `le_refl`, `lt_irrefl`, `epoch_step_strict`, `max_nat_idempotent`, `max_nat_comm`, `max_nat_assoc`, `le_max_left`, `le_max_right`) verified directly by `xiryu-tt` with zero upper bounds or clamping.
* **Boolean, Bounded-`Nat` & Declarative Macro Proof Bridge (`xiryu-forge-rs/src/tt_bridge.rs`):** `xiryu prove (--equiv | --implies) "<lhs>" "<rhs>" [--nat-var NAME=LO..HI ...] [--domain D] [--name NAME] [-o OUT.xrytt]` expands optional declarative `.toml` `[exprs.*]` and propositional `[properties.*]` (`forbid`/`assume`/`init`) macros — treating free boolean identifiers in expanded macros as independent propositional boolean atoms (and also expanding `type = "int"` macro parameters such as `no_single_point_of_failure(replicas)` when `--nat-var` is active) — and synthesizes a nested-`NatRec` proof certified by `xiryu-tt` (exit `0` `VERIFIED`, exit `1` `REJECTED` with `Counterexample: ...`, exit `2` `ERROR`; see `examples/poc_tt_bridge/macro_laws.xrytt`).
  * **Pure propositional mode** (no `--nat-var`): embeds up to 6 free boolean parameters (`MAX_BOOL_PARAMS = 6`) in `Nat` (`0`/`1` via `b2n`, α-renaming prelude-colliding binders) and proves `(Eq Nat lhs_tt rhs_tt)` (`--equiv`) or `(Eq Nat (App band lhs_tt rhs_tt) lhs_tt)` (`--implies`).
  * **Bounded-`Nat` arithmetic mode** (repeatable `--nat-var NAME=LO..HI`): enforces `0 <= LO <= HI <= 16`, total case-split product $2^b \cdot \prod (hi_i - lo_i + 1) \le 256$, non-negative integer literals `0..64`, `+` and `*` (up to unary Peano value `1024`), `Nat` comparisons `==`, `!=`, `<`, `<=`, `>`, `>=`, and strict two-sorted (`Bool` vs `Nat`) type checking. Subtraction `-` and negative integer literals on `Nat` are rejected with `exit 2` to prevent `Nat` truncation-at-`0` mismatches (`rewrite 'a - b <= c' as 'a <= b + c'`). Synthesizes universal `Nat` theorems **under explicit `LO <= x <= HI` range premises** `(Pi (...) (Eq Nat (App bimp B_all (App biff/bimp lhs_tt rhs_tt)) (Succ Zero)))` — where `B_all` checks `le_nat x_i hi_i` and, when `lo_i > 0`, `le_nat lo_i x_i`, and prints `Assumed Nat bounds (theorem premise): ...` on stdout — proving the formula for `x_i in lo_i..hi_i` without clamping `Nat` (unrolling `0..hi_i` via `NatRec` and discharging out-of-range values where `B_all` reduces to `Zero` definitionally via `(Refl Nat (Succ Zero))`).
  * **Boolean `==`/`!=` & nesting rules:** Use `<->` (or `not (... <-> ...)`) for boolean equivalence/XOR over unconstrained boolean variables: boolean `==` and `!=` are accepted only when both operands are statically known to be `Bool` (compound boolean formulas, `true`/`false`, variables directly constrained by top-level boolean connectives, `type = "flag"` / `type = "expr"` macro parameters, or `flag:`-prefixed `type = "state_or_flag"` macro arguments), while untyped `x == y`, `==`/`!=` on unprefixed `state_or_flag` arguments without `flag:`, chained comparisons (`a == b == c`), `state`/`enum` comparisons, inline `#` comments or control/newline characters in CLI `<lhs>`/`<rhs>`, and formulas exceeding true nesting depth `64` (flat associative `and`/`or`/`<->` chains do not count toward the 64-level cap) exit `2`.
