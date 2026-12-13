// Keep each program literal so tt_difftest.py --extract-rust-tests can run the same inputs.
pub const REFL: &[(&str, &str)] = &[
    (
        "(def good (Eq Nat 0 0) (Refl Nat 0))",
        "(def bad (Eq Nat 0 1) (Refl Nat 0))",
    ),
    (
        "(def good (Eq Nat 1 1) (Refl Nat 1))",
        "(def bad (Eq Nat 0 1) (Refl Nat 1))",
    ),
    (
        "(def good (Eq Nat 2 2) (Refl Nat 2))",
        "(def bad (Eq Nat 0 1) (Refl Nat 2))",
    ),
];

// Both arguments have type Nat. Distinguish them by the value of the result.
pub const SHADOW: &[(&str, &str, &str)] = &[
    (
        "(def id (Pi A (Type 0) (Pi a A A)) (Lam x (Type 0) (Lam x x x)))",
        "(def good (Eq Nat (App (App (Lam x Nat (Lam x Nat (Succ x))) 0) 1) 2) (Refl Nat 2))",
        "(def bad (Eq Nat (App (App (Lam x Nat (Lam x Nat (Succ x))) 0) 1) 1) (Refl Nat 1))",
    ),
    (
        "(def id (Pi A (Type 0) (Pi a A A)) (Lam y (Type 0) (Lam y y y)))",
        "(def good (Eq Nat (App (App (Lam y Nat (Lam y Nat (Succ y))) 0) 1) 2) (Refl Nat 2))",
        "(def bad (Eq Nat (App (App (Lam y Nat (Lam y Nat (Succ y))) 0) 1) 1) (Refl Nat 1))",
    ),
];
