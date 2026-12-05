# xiryu DSL Reference

## 1. `.xry` Specification Language (SAT / BMC / k-Induction / LTL)

One directive per line; a line starting with `#` is a comment (no trailing comments). Anything that does not
parse is a spec error with a 1-based line number: `[xiryu] SPEC ERROR: line N: <msg>` on stderr, exit 2, nothing verified.

### Directives
* `mode bmc | induction | ltl | ltl_complete` — Verification mode (default: `bmc`; any other word is a spec error).
* `steps N` — Number of transitions $N$, a non-negative integer (default: `0`). `0` is a static check of the
  initial states. `ltl` and `ltl_complete` need $N \ge 1$. `induction` accepts `0` (then the inductive step uses one transition).
* `var <name>` — Declares a boolean state variable.
* `enum <name> = v1 | v2 | ...` — Declares a finite enum (one-hot encoded with mutual exclusion).
* `int <name> lo..hi` — Declares a bounded integer (one-hot encoded; no arithmetic or `<`). `lo <= hi`; bounds
  may be negative (`int t -2..1`, compared as `t==-2`).
* An `enum` or `int` may have at most 1024 values (`hi - lo + 1 <= 1024`); a wider one is a spec error, because
  the one-hot encoding grows quadratically (n(n-1)/2 clauses per declaration and step).
* Names: letters, digits and `_`, not starting with a digit; `not`, `and`, `or`, `next`, `unchanged`, `true`, `false` are reserved (also as `enum` values).
  Each name may be declared once (a second `var`/`enum`/`int` with the same name, also of another kind, is a spec error).
  Enum values: letters, digits and `_` (may start with a digit), no duplicates, at least one value. Any spelling
  is safe: each declared variable/value is its own CNF variable (e.g. `enum a = _x | y` and `enum a_ = x | z`
  do not interfere).
* `init <expr>` — Constraint holding at Step 0.
* `rule <expr>` — **Assumption** imposed at every step $0 \dots N$ (and inside the inductive step). It is not
  checked: a wrong `rule` removes behaviours and can hide violations. Put properties to be proved in `forbid`.
  If `init` and the `rule`s are contradictory, the result is `VACUOUS` (exit 3).
* `trans <expr>` — Transition relation from Step $t$ to $t+1$ for $t = 0 \dots N-1$; `next.<var>` refers to step $t+1$.
  `next.` and `unchanged(...)` are allowed only in `trans`, `action` effects, and fairness directives.
* `action <name>: <guard> => <effect>` — Named transition rule with **automatic frame conditions**.
  At each step, exactly one declared action is taken (its `<guard>` holds at step $t$, `<effect>` holds for $t \to t+1$,
  and every declared variable not appearing under `next.` in `<effect>` automatically keeps its value via `unchanged`).
  `<name>` must be distinct from all declarations and other actions; `<guard>` cannot use `next.` or `unchanged(...)`.
  The frame is computed once per effect (a variable under `next.` in any `or` branch is free in every branch).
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
* `forbid <expr>` — Safety property: `<expr>` must never hold (`bmc`, `induction`; at least one is required there, and
  `forbid` is an error in `ltl` / `ltl_complete`).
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
  Otherwise reports `INCONCLUSIVE` (exit 3) with a simple product-path witness; increase `steps` until completeness holds.
  As in `ltl`, runs that end in a deadlock are never counterexamples, and the result holds only under the `rule` and fairness
  assumptions.

### Expressions
General boolean expressions are supported in `init`, `rule`, `trans`, `action`, `forbid`, `eventually`, `always_eventually`,
and fairness directives, via Tseitin CNF compilation. Operator precedence (highest to lowest):
1. Parentheses `( ... )`, constants `true`, `false`, `unchanged(v1, v2, ...)`, and literals
2. `not` (right-associative prefix)
3. `and` (left-associative)
4. `or` (left-associative)
5. `->` (right-associative implication)
6. `<->` (left-associative biconditional)

* Literals: `x`, `not x`, `next.x`, `not next.x` (not `next.not x`), `state==paid`, `state!=paid`,
  `next.state==paid`. Comparing two variables (`a==b`) is not supported.
* `unchanged(v1, v2, ...)` expands to `(v <-> next.v)` for each listed variable (only where `next.` is allowed).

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
* Propositional equality: `(Eq A x y)`, `(Refl A x)`, `(EqRec A x P px y eq)`
* Type errors are pretty-printed in surface S-expression syntax with clean variable names (shadowed binders
  disambiguated as `name#1`, `name#2`, ...).
