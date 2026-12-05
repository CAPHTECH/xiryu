# xiryu DSL Reference

## 1. `.xry` Specification Language (SAT / BMC / k-Induction / LTL)

One directive per line; a line starting with `#` is a comment (no trailing comments). Anything that does not
parse is a spec error: `[xiryu] SPEC ERROR: <msg>` on stderr, exit 2, nothing verified.

### Directives
* `mode bmc | induction | ltl` — Verification mode (default: `bmc`; any other word is a spec error).
* `steps N` — Number of transitions $N$, a non-negative integer (default: `0`). `0` is a static check of the
  initial states. `ltl` needs $N \ge 1$. `induction` accepts `0` (then the inductive step uses one transition).
* `var <name>` — Declares a boolean state variable.
* `enum <name> = v1 | v2 | ...` — Declares a finite enum (one-hot encoded with mutual exclusion).
* `int <name> lo..hi` — Declares a bounded integer (one-hot encoded; no arithmetic or `<`). `lo <= hi`; bounds
  may be negative (`int t -2..1`, compared as `t==-2`).
* An `enum` or `int` may have at most 1024 values (`hi - lo + 1 <= 1024`); a wider one is a spec error, because
  the one-hot encoding grows quadratically (n(n-1)/2 clauses per declaration and step).
* Names: letters, digits and `_`, not starting with a digit; `not`, `and`, `or`, `next` are reserved. Each name
  may be declared once (a second `var`/`enum`/`int` with the same name, also of another kind, is a spec error).
  Enum values: letters, digits and `_` (may start with a digit), no duplicates, at least one value. Any spelling
  is safe: each declared variable/value is its own CNF variable (e.g. `enum a = _x | y` and `enum a_ = x | z`
  do not interfere).
* `init <expr>` — Constraint holding at Step 0.
* `rule <expr>` — **Assumption** imposed at every step $0 \dots N$ (and inside the inductive step). It is not
  checked: a wrong `rule` removes behaviours and can hide violations. Put properties to be proved in `forbid`.
  If `init` and the `rule`s are contradictory, the result is `VACUOUS` (exit 3).
* `trans <expr>` — Transition relation from Step $t$ to $t+1$ for $t = 0 \dots N-1$; `next.<var>` refers to step $t+1$.
  `next.` is allowed **only** in `trans`.
* `forbid <lit1> and <lit2> ...` — Safety property: this conjunction must never hold (`bmc`, `induction`; at least
  one is required there, and `forbid` is an error in `ltl`).
* `eventually <lit1> or <lit2> ...` — LTL liveness $\mathbf{F}(p)$ (`ltl` only).
* `always_eventually <trig> -> <g1> or <g2> ...` — LTL liveness $\mathbf{G}(a \to \mathbf{F}\ b)$ (`ltl` only;
  trigger is a conjunction, goal a disjunction).

### What a verdict covers
* `bmc`: every depth $0 \dots N$ is checked, so `VERIFIED UP TO N STEPS (BMC)` means no `forbid` state is reachable
  from `init` within $N$ transitions; a `VIOLATION` trace ends at the shallowest violating step.
* `induction`: base cases as in `bmc`, then the inductive step with $k = N+1$. Proof: `INFINITE-STEP VERIFIED`.
  Base-case failure: `VIOLATION`. Inductive-step failure: `INCONCLUSIVE` with a counterexample to induction.
* `ltl`: bounded. `NO LASSO WITHIN N STEPS (bounded LTL)` means no lasso-shaped counterexample with at most $N$
  transitions exists; there is no fairness, and runs that end in a deadlock are not counterexamples. A
  `VIOLATION` lasso always has exactly $N$ transitions (one query at the requested bound; not necessarily the
  shortest lasso): Step $N$ equals the `[LOOP START]` Step $l$, and Steps $l \dots N-1$ repeat forever.

### Expressions (`init` / `rule` / `trans`)
Each expression is exactly one clause; only these shapes exist (no other parentheses or nesting):
* `L` (a single literal)
* `A or B`
* `A and B -> C or D` (`and` only on the left, `or` only on the right)
* `not (A and B)`
* Literals: `x`, `not x`, `next.x`, `not next.x` (not `next.not x`), `state==paid`, `state!=paid`,
  `next.state==paid`. Comparing two variables (`a==b`) is not supported.

---

## 2. `.xrytt` Dependent Type Language (`xiryu-tt`)

S-expression syntax with top-level `(def <name> <type> <term>)` declarations:
* Universes: `(Type 0)`, `(Type 1)`, ...
* Dependent functions: `(Pi x A B)`, `(Lam x A body)`, `(App f a)`
* Natural numbers: `Nat`, `Zero`, `(Succ n)`, `(NatRec P base step n)`
* Propositional equality: `(Eq A x y)`, `(Refl A x)`, `(EqRec A x P px y eq)`
