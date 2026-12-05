# xiryu-tt Quick Reference for AI Agents

## Top-Level Form
```lisp
(def <name> <Type> <Term>)
```

## Primitives
- `(Type 0)` : Universe 0 (`Nat : (Type 0)`)
- `(Pi x A B)` : Dependent function type (`forall x : A, B`)
- `(Lam x A body)` : Lambda abstraction
- `(App f a)` : Application
- `Nat`, `Zero`, `(Succ n)` : Peano natural numbers
- `(NatRec P base step n)` : Induction/recursion on `n : Nat`
  - `P : (Pi k Nat (Type u))`
  - `base : (App P Zero)`
  - `step : (Pi k Nat (Pi ih (App P k) (App P (Succ k))))`
- `(Eq A x y)` : Equality type `x = y` at type `A`
- `(Refl A x)` : Reflexivity proof of `(Eq A x x)`
- `(EqRec A x P px y eq)` : Substitution along `eq : (Eq A x y)`
  - `P : (Pi z A (Type u))`
  - `px : (App P x)`
  - Returns `(App P y)`
