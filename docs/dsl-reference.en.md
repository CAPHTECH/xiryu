# xiryu DSL Reference

## 1. `.xry` Specification Language (SAT / BMC / k-Induction / LTL)

### Directives
* `mode bmc | induction | ltl` — Verification mode (default: `bmc`).
* `steps N` — Transition depth $N$ (`0` for static policies, `>= 1` for `induction` and `ltl`).
* `var <name>` — Declares a boolean state variable.
* `enum <name> = v1 | v2 | ...` — Declares a finite enum (one-hot encoded with mutual exclusion).
* `int <name> lo..hi` — Declares a bounded integer (one-hot encoded).
* `init <expr>` — Constraint holding at Step 0.
* `rule <expr>` — Invariant holding at all steps $0 \dots N$.
* `trans <expr>` — Transition relation from Step $t$ to $t+1$ (use `next.<var>`).
* `forbid <lit1> and <lit2> ...` — Safety property: state that must never be reached (`bmc`, `induction`).
* `eventually <lit1> or <lit2> ...` — LTL liveness $\mathbf{F}(p)$ (`ltl`).
* `always_eventually <trig> -> <g1> or <g2> ...` — LTL liveness $\mathbf{G}(a \to \mathbf{F}\ b)$ (`ltl`).

### Expressions
* `not (A and B)`
* `A and B -> C or D`
* `A or B`
* Literals: `x`, `not x`, `next.x`, `not next.x`, `state==paid`, `state!=paid`, `next.state==paid`

---

## 2. `.xrytt` Dependent Type Language (`xiryu-tt`)

S-expression syntax with top-level `(def <name> <type> <term>)` declarations:
* Universes: `(Type 0)`, `(Type 1)`, ...
* Dependent functions: `(Pi x A B)`, `(Lam x A body)`, `(App f a)`
* Natural numbers: `Nat`, `Zero`, `(Succ n)`, `(NatRec P base step n)`
* Propositional equality: `(Eq A x y)`, `(Refl A x)`, `(EqRec A x P px y eq)`
