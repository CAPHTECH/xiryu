# `.xrytt` proofs with `xiryu-tt`

Source of truth: `xiryu-kernel/src/bin/xiryu-tt.rs`. Run: `python3 "$XIRYU/xiryu.py" prove file.xrytt`.

## File format

- A sequence of `(def <name> <Type> <term>)`. Every def needs a body: there are **no axioms/postulates**
  (`(def ax T)` → `Expected ')' after def`).
- Defs are checked in order; a def can use earlier defs, which unfold definitionally (computation works
  through them, e.g. `(App (App add Zero) n)` reduces to `n` for the `add` below).
- `;` starts a comment to end of line. Any other bare token is a variable name.

## Terms (exact arity — the parser has no sugar)

| Form | Meaning |
| :--- | :--- |
| `(Type 0)`, `(Type 1)` … | universes; `Nat : (Type 0)`, `(Type n) : (Type n+1)` |
| `(Pi x A B)` | dependent function type ∀x:A. B (use `_` or any unused name for a plain arrow) |
| `(Lam x A body)` | λx:A. body |
| `(App f a)` | application of **one** argument; `f a b` = `(App (App f a) b)` |
| `Nat`, `Zero`, `(Succ n)` | natural numbers (bare `Nat`/`Zero`, parenthesised `Succ`) |
| `(NatRec P base step n)` | induction/recursion; `P : (Pi k Nat (Type u))`, `base : (App P Zero)`, `step : (Pi k Nat (Pi ih (App P k) (App P (Succ k))))`; result `(App P n)` |
| `(Eq A x y)` | equality type, lives in the universe of `A` |
| `(Refl A x)` | proof of `(Eq A x x)` |
| `(EqRec A x P px y e)` | transport: `P : (Pi z A (Type u))`, `px : (App P x)`, `e : (Eq A x y)`; result `(App P y)` |

Reduction: beta, `NatRec` on `Zero`/`Succ`, `EqRec` on `Refl`, and unfolding of defs. No eta, no
other built-in types (no Bool, Sigma, Empty, inductive definitions).

## Output

- Success: `QED [name]` per def, then `VERIFIED (ALL THEOREMS QED)`, exit 0.
- Failure: `REJECTED [name]: Type mismatch: expected: ... actual: ...` (or `Unbound var: x`,
  `Expected Pi type in App ...`, `NatRec motive must ...`, `Parse error: Expected ')'`), exit 1.
  Only the first failing def is reported, and on failure the earlier `QED` lines are not shown.
  Terms in errors are printed in Rust debug form, e.g. `Eq(Nat, Succ(Zero), Zero)`.
- Unreadable file or `xiryu-tt` not built: one line `[xiryu] ERROR: ...` on stderr, exit 2 (not a REJECTED proof).

## Templates (each block was run through `prove`; result shown in the first comment)

Symmetry and an induction proof with congruence (`EqRec` with motive `λw. Succ(lhs) = Succ(w)`):
```lisp
; expect: VERIFIED (exit 0): QED [add] QED [eq_sym] QED [add_one_right]
(def add
  (Pi x Nat (Pi y Nat Nat))
  (Lam x Nat (Lam y Nat
    (NatRec (Lam _ Nat Nat) y (Lam _ Nat (Lam ih Nat (Succ ih))) x))))

(def eq_sym
  (Pi a Nat (Pi b Nat (Pi e (Eq Nat a b) (Eq Nat b a))))
  (Lam a Nat (Lam b Nat (Lam e (Eq Nat a b)
    (EqRec Nat a (Lam w Nat (Eq Nat w a)) (Refl Nat a) b e)))))

(def add_one_right
  (Pi n Nat (Eq Nat (App (App add n) (Succ Zero)) (Succ n)))
  (Lam n Nat
    (NatRec
      (Lam k Nat (Eq Nat (App (App add k) (Succ Zero)) (Succ k)))
      (Refl Nat (Succ Zero))
      (Lam k Nat (Lam ih (Eq Nat (App (App add k) (Succ Zero)) (Succ k))
        (EqRec Nat
          (App (App add k) (Succ Zero))
          (Lam w Nat (Eq Nat (Succ (App (App add k) (Succ Zero))) (Succ w)))
          (Refl Nat (Succ (App (App add k) (Succ Zero))))
          (Succ k)
          ih)))
      n)))
```

Recipe: state the theorem as a `Pi`; for induction on `n` write `(NatRec P base step n)` where `P` is the
theorem body as a `Lam` over `k`; when the goal after one `Succ` is `Succ a = Succ b` and `ih : a = b`,
use the congruence `EqRec` shown above. Transitivity: `(EqRec A y (Lam w A (Eq A x w)) p_xy z p_yz)`.

A false statement is rejected (expected):
```lisp
; expect: REJECTED (exit 1): REJECTED [two_eq_one]: Type mismatch
(def two_eq_one (Eq Nat (Succ (Succ Zero)) (Succ Zero)) (Refl Nat (Succ Zero)))
```

## Kernel soundness bug: never reuse a def name as a binder

The checker unfolds a variable by **name** whenever a def with that name exists, even if the variable is
a bound `Pi`/`Lam` variable. This proves `1 = 0` (observed: `VERIFIED (ALL THEOREMS QED)`):
```lisp
; expect: VERIFIED (exit 0) -- unsound, do not imitate
(def z Nat Zero)
(def all_zero (Pi z Nat (Eq Nat z Zero))
  (Lam z Nat (App (Lam h (Eq Nat z Zero) h) (Refl Nat z))))
(def one_eq_zero (Eq Nat (Succ Zero) Zero) (App all_zero (Succ Zero)))
```
Rules for proofs you write or accept: every binder name (`Pi`/`Lam` variable) must differ from every def
name in the file; also avoid binder names `_k`, `_ih` and names starting with `_eq_` (used internally).
A VERIFIED result for a file that breaks these rules proves nothing.
