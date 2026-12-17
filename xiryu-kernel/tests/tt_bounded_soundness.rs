//! Exhaustive bounded soundness tests for `xiryu-tt` over depth <= 3 ASTs and finite variable set {x, y}.
//! Complements the Lean consistency proof (`xiryu-proof/XiryuTTSoundness.lean` Part 3) and the Kani
//! bounded harnesses (`xiryu-kernel/src/bin/xiryu-tt.rs::kani_proofs`) by exercising the real compiled
//! `xiryu-tt` binary end to end across all 4 bounded soundness properties from Issue #37:
//!   1. `Type u : Type u` rejection and universe successor/overflow exactness
//!   2. Rejection of candidate proofs of `Eq Nat 0 1` and `Pi (A : Type 0), A` up to depth 3
//!   3. Unbound variable rejection at every AST position through depth 3 (empty & nonempty contexts)
//!   4. Same-name shadowing without variable capture across all 2- and 3-binder combinations over {x, y}

mod common;
use common::*;
use std::time::Duration;

const T: Duration = Duration::from_secs(10);

fn run_tt(src: &str) -> Outcome {
    let d = scratch_dir("tt_bound");
    let p = write(&d, "p.xrytt", src);
    let o = run_with_timeout(TT, &[&p], T);
    let _ = std::fs::remove_dir_all(&d);
    assert!(!o.timed_out, "timed out on:\n{}", src);
    o
}

fn assert_accepted(src: &str) {
    let o = run_tt(src);
    assert_eq!(o.code, Some(0), "expected accept on:\n{}\ngot: {:?}", src, o);
    assert!(
        o.stdout.trim_end().ends_with("VERIFIED (ALL THEOREMS QED)"),
        "missing VERIFIED banner on:\n{}\ngot: {:?}",
        src,
        o
    );
}

fn assert_rejected_clean(src: &str, expected_substr: &str) {
    let o = run_tt(src);
    assert_eq!(o.code, Some(1), "expected clean rejection (exit 1) on:\n{}\ngot: {:?}", src, o);
    assert!(!o.stdout.contains("VERIFIED"), "VERIFIED appeared on rejection:\n{}\ngot: {:?}", src, o);
    if !expected_substr.is_empty() {
        assert!(
            o.stderr.contains(expected_substr),
            "expected {:?} in stderr on:\n{}\ngot stderr: {:?}",
            expected_substr,
            src,
            o.stderr
        );
    }
}

/// Property 1: Exhaustive universe pair grid + depth 2-3 attempts to derive `Type u : Type u`.
#[test]
fn bounded_universes_reject_type_in_type_and_overflow() {
    let levels = [0usize, 1, 2, 3, usize::MAX - 2, usize::MAX - 1, usize::MAX];
    for &u in &levels {
        for &v in &levels {
            let src = format!("(def t (Type {v}) (Type {u}))");
            // Top-level `(def t (Type v) (Type u))` checks `expect_type(Type v)` (needs v < MAX)
            // and `check(Type u, Type v)` (needs v == u + 1).
            let should_accept = v < usize::MAX && u.checked_add(1) == Some(v);
            if should_accept {
                assert_accepted(&src);
            } else {
                assert_rejected_clean(&src, "");
            }
        }
    }

    // Depth 2-3 attempts to inhabit `Type u` with `Type u` via beta-redex or impredicative Pi.
    for u in 0..=2usize {
        let up1 = u + 1;
        let up2 = u + 2;
        assert_rejected_clean(
            &format!("(def bad (Type {u}) (App (Lam x (Type {up1}) x) (Type {u})))"),
            "Type mismatch",
        );
        assert_accepted(&format!(
            "(def ok (Type {up1}) (App (Lam x (Type {up1}) x) (Type {u})))"
        ));
        assert_rejected_clean(
            &format!("(def bad (Type {u}) (Pi A (Type {u}) A))"),
            "Type mismatch",
        );
        assert_accepted(&format!("(def ok (Type {up1}) (Pi A (Type {u}) A))"));
        assert_rejected_clean(
            &format!("(def bad (Type {up1}) (Pi A (Type {up1}) (Pi x A A)))"),
            "Type mismatch",
        );
        assert_accepted(&format!(
            "(def ok (Type {up2}) (Pi A (Type {up1}) (Pi x A A)))"
        ));
    }
}

/// Property 2: Exhaustive depth <= 2 and systematic depth 3 closed candidate proofs of
/// `Eq Nat 0 1` and `Pi (A : Type 0), A` are all rejected.
#[test]
fn bounded_eq_zero_one_and_empty_pi_uninhabited_through_depth_3() {
    // Positive controls first: genuine equalities and polymorphic identity are accepted.
    assert_accepted("(def ok (Eq Nat 0 0) (Refl Nat 0))");
    assert_accepted("(def ok (Eq Nat 1 1) (Refl Nat 1))");
    assert_accepted("(def ok (Eq Nat 2 2) (Refl Nat 2))");
    assert_accepted("(def ok (Pi A (Type 0) (Pi a A A)) (Lam A (Type 0) (Lam a A a)))");

    let leaves = ["Nat", "Zero", "(Type 0)", "(Type 1)"];
    let mut candidates: Vec<String> = Vec::new();

    // Depth 0
    for l in &leaves {
        candidates.push((*l).to_string());
    }

    // Depth 1: Succ, Refl, Eq, App, Lam, Pi over leaves (with binder x)
    for a in &leaves {
        candidates.push(format!("(Succ {a})"));
        for b in &leaves {
            candidates.push(format!("(Refl {a} {b})"));
            candidates.push(format!("(App {a} {b})"));
            candidates.push(format!("(Lam x {a} {b})"));
            candidates.push(format!("(Pi x {a} {b})"));
        }
        candidates.push(format!("(Lam x {a} x)"));
        candidates.push(format!("(Pi x {a} x)"));
    }
    for a in ["Nat", "(Type 0)"] {
        for x in ["Zero", "(Succ Zero)"] {
            for y in ["Zero", "(Succ Zero)"] {
                candidates.push(format!("(Eq {a} {x} {y})"));
            }
        }
    }

    // Depth 2-3: numerals, Refl at 1/2 (Refl Nat Zero already covered at depth 1), beta-redexes, NatRec & EqRec attempts
    let nats = ["Zero", "(Succ Zero)", "(Succ (Succ Zero))"];
    for n in &nats {
        if *n != "Zero" {
            candidates.push(format!("(Refl Nat {n})"));
        }
        candidates.push(format!("(App (Lam x Nat (Refl Nat x)) {n})"));
        candidates.push(format!("(App (Lam x Nat (Refl Nat Zero)) {n})"));
        candidates.push(format!(
            "(NatRec (Lam k Nat (Eq Nat Zero k)) (Refl Nat Zero) (Lam k Nat (Lam ih (Eq Nat Zero k) ih)) {n})"
        ));
        candidates.push(format!(
            "(NatRec (Lam k Nat (Eq Nat Zero (Succ Zero))) (Refl Nat Zero) (Lam k Nat (Lam ih (Eq Nat Zero (Succ Zero)) ih)) {n})"
        ));
    }
    for x in ["Zero", "(Succ Zero)"] {
        for y in ["Zero", "(Succ Zero)"] {
            for e in ["(Refl Nat Zero)", "(Refl Nat (Succ Zero))", "Zero"] {
                candidates.push(format!(
                    "(EqRec Nat {x} (Lam z Nat (Eq Nat Zero z)) (Refl Nat Zero) {y} {e})"
                ));
                candidates.push(format!(
                    "(EqRec Nat {x} (Lam z Nat (Eq Nat z (Succ Zero))) (Refl Nat (Succ Zero)) {y} {e})"
                ));
            }
        }
    }
    // Depth 3 nested lambda / application tricks
    candidates.push("(App (Lam A (Type 0) (Lam x A x)) Nat)".to_string());
    candidates.push("(Lam A (Type 0) (Lam x A x))".to_string());
    candidates.push("(Lam A (Type 0) (Refl A Zero))".to_string());
    candidates.push("(Lam A (Type 0) (EqRec (Type 0) Nat (Lam z (Type 0) z) Zero A (Refl (Type 0) Nat)))".to_string());

    let unique_count = candidates.iter().collect::<std::collections::HashSet<_>>().len();
    assert_eq!(unique_count, candidates.len(), "duplicate candidate proofs in bounded set");
    assert_eq!(candidates.len(), 130, "expected 130 distinct bounded candidate proofs");

    for cand in &candidates {
        let eq01 = format!("(def bad (Eq Nat 0 1) {cand})");
        assert_rejected_clean(&eq01, "");
    }
    for cand in &candidates {
        let empty_pi = format!("(def bad (Pi A (Type 0) A) {cand})");
        assert_rejected_clean(&empty_pi, "");
    }
}

/// Property 3: Unbound variables in {x, y} are rejected at every AST position through depth 3
/// in both empty and nonempty contexts.
#[test]
fn bounded_unbound_variables_rejected_at_every_depth_3_position() {
    let contexts: &[(&str, &str)] = &[
        ("", "x"),
        ("", "y"),
        ("(def x Nat 0)\n", "y"),
        ("(def y Nat 0)\n", "x"),
    ];

    // Positive controls: bound variables in nonempty contexts succeed through depth 3.
    assert_accepted("(def x Nat 0)\n(def ok Nat x)");
    assert_accepted("(def x Nat 0)\n(def ok Nat (Succ (Succ (Succ x))))");
    assert_accepted("(def y Nat 0)\n(def ok Nat (Succ (Succ (Succ y))))");

    for &(pre, free) in contexts {
        let other = if free == "x" { "y" } else { "x" };
        let cases = [
            // Bare var & Succ^1..3 (depths 0..3)
            format!("{pre}(def bad Nat {free})"),
            format!("{pre}(def bad Nat (Succ {free}))"),
            format!("{pre}(def bad Nat (Succ (Succ {free})))"),
            format!("{pre}(def bad Nat (Succ (Succ (Succ {free}))))"),
            // Lam / Pi domain & uncaptured body (depth 1..3)
            format!("{pre}(def bad (Pi {other} Nat Nat) (Lam {other} {free} Zero))"),
            format!("{pre}(def bad (Pi {other} Nat Nat) (Lam {other} Nat {free}))"),
            format!("{pre}(def bad (Pi {other} Nat Nat) (Lam {other} Nat (Succ {free})))"),
            format!("{pre}(def bad (Type 0) (Pi {other} {free} Nat))"),
            format!("{pre}(def bad (Type 0) (Pi {other} Nat {free}))"),
            format!("{pre}(def bad (Type 0) (Pi {other} Nat (Eq Nat {other} {free})))"),
            // App fun & arg
            format!("{pre}(def bad Nat (App {free} Zero))"),
            format!("{pre}(def bad Nat (App (Lam {other} Nat {other}) {free}))"),
            format!("{pre}(def bad Nat (App (Lam {other} Nat {other}) (Succ {free})))"),
            // Eq (all 3 positions) & Refl (both positions)
            format!("{pre}(def bad (Type 0) (Eq {free} Zero Zero))"),
            format!("{pre}(def bad (Type 0) (Eq Nat {free} Zero))"),
            format!("{pre}(def bad (Type 0) (Eq Nat Zero {free}))"),
            format!("{pre}(def bad (Eq Nat 0 0) (Refl {free} Zero))"),
            format!("{pre}(def bad (Eq Nat 0 0) (Refl Nat {free}))"),
            // NatRec (all 4 positions)
            format!("{pre}(def bad Nat (NatRec {free} Zero (Lam k Nat (Lam ih Nat ih)) Zero))"),
            format!("{pre}(def bad Nat (NatRec (Lam _ Nat Nat) {free} (Lam k Nat (Lam ih Nat ih)) Zero))"),
            format!("{pre}(def bad Nat (NatRec (Lam _ Nat Nat) Zero {free} Zero))"),
            format!("{pre}(def bad Nat (NatRec (Lam _ Nat Nat) Zero (Lam k Nat (Lam ih Nat ih)) {free}))"),
            // EqRec (all 6 positions)
            format!("{pre}(def bad (Eq Nat 0 0) (EqRec {free} 0 (Lam z Nat (Eq Nat 0 z)) (Refl Nat 0) 0 (Refl Nat 0)))"),
            format!("{pre}(def bad (Eq Nat 0 0) (EqRec Nat {free} (Lam z Nat (Eq Nat 0 z)) (Refl Nat 0) 0 (Refl Nat 0)))"),
            format!("{pre}(def bad (Eq Nat 0 0) (EqRec Nat 0 {free} (Refl Nat 0) 0 (Refl Nat 0)))"),
            format!("{pre}(def bad (Eq Nat 0 0) (EqRec Nat 0 (Lam z Nat (Eq Nat 0 z)) {free} 0 (Refl Nat 0)))"),
            format!("{pre}(def bad (Eq Nat 0 0) (EqRec Nat 0 (Lam z Nat (Eq Nat 0 z)) (Refl Nat 0) {free} (Refl Nat 0)))"),
            format!("{pre}(def bad (Eq Nat 0 0) (EqRec Nat 0 (Lam z Nat (Eq Nat 0 z)) (Refl Nat 0) 0 {free}))"),
        ];
        for src in &cases {
            assert_rejected_clean(src, &format!("Unbound var: {free}"));
        }
    }
}

/// Property 4: Exhaustive 2-binder (all 16 combinations of (n1, n2, d, b) in {x, y}^4) and
/// 3-binder (all 8 combinations of (n1, n2, n3) in {x, y}^3) shadowing tests verifying
/// domain resolution in outer scope, body resolution in inner scope, and zero variable capture.
#[test]
fn bounded_shadowing_no_capture_all_combinations_through_depth_3() {
    let names = ["x", "y"];

    // All 16 combinations of (n1, n2, d, b) in {x, y}^4 in Lam and Pi:
    // Outer binder `n1 : Type 0` binds a type; inner binder `n2 : D` has domain `d` (if d == n1,
    // an element of type `n1`) or `Nat` (when d != n1, so d would be unbound!).
    for &n1 in &names {
        for &n2 in &names {
            for &d in &names {
                for &b in &names {
                    let lam = format!("(Lam {n1} (Type 0) (Lam {n2} {d} {b}))");
                    let pi = format!("(Pi {n1} (Type 0) (Pi {n2} {d} {b}))");
                    if d != n1 {
                        // `d` is unbound in the outer scope; inner binder `n2` must NOT capture `d`.
                        assert_rejected_clean(
                            &format!("(def bad (Type 1) {pi})"),
                            &format!("Unbound var: {d}"),
                        );
                        assert_rejected_clean(
                            &format!("(def bad (Pi A (Type 0) (Pi a A A)) {lam})"),
                            &format!("Unbound var: {d}"),
                        );
                    } else if b == n2 {
                        // `d == n1` and `b == n2`: inner binder binds `b` with type `n1` (even when n1 == n2!).
                        assert_accepted(&format!(
                            "(def ok (Pi A (Type 0) (Pi a A A)) {lam})"
                        ));
                        // Must NOT confuse `b` with outer `n1 : Type 0`!
                        assert_rejected_clean(
                            &format!("(def bad (Pi A (Type 0) (Pi a A (Type 0))) {lam})"),
                            "Type mismatch",
                        );
                    } else if b == n1 {
                        // `d == n1`, `n2 != n1`, `b == n1`: `b` refers to outer `n1 : Type 0`.
                        assert_accepted(&format!(
                            "(def ok (Pi A (Type 0) (Pi a A (Type 0))) {lam})"
                        ));
                        assert_accepted(&format!("(def ok (Type 1) {pi})"));
                        assert_rejected_clean(
                            &format!("(def bad (Pi A (Type 0) (Pi a A A)) {lam})"),
                            "Type mismatch",
                        );
                    } else {
                        // `b` is neither `n1` nor `n2` -> unbound!
                        assert_rejected_clean(
                            &format!("(def bad (Pi A (Type 0) (Pi a A A)) {lam})"),
                            &format!("Unbound var: {b}"),
                        );
                        assert_rejected_clean(
                            &format!("(def bad (Type 1) {pi})"),
                            &format!("Unbound var: {b}"),
                        );
                    }
                }
            }
        }
    }

    // All 8 combinations of 3 nested binders (n1, n2, n3) in {x, y}^3:
    // Term: (Lam n1 (Type 0) (Lam n2 n1 (Lam n3 (Type 0) n2)))
    // Must NEVER inhabit the unsound coercion type (Pi A (Type 0) (Pi a A (Pi B (Type 0) B))).
    for &n1 in &names {
        for &n2 in &names {
            for &n3 in &names {
                let term = format!("(Lam {n1} (Type 0) (Lam {n2} {n1} (Lam {n3} (Type 0) {n2})))");
                assert_rejected_clean(
                    &format!("(def coerce (Pi A (Type 0) (Pi a A (Pi B (Type 0) B))) {term})"),
                    "Type mismatch",
                );
                if n3 == n2 {
                    // Innermost binder `n3 : Type 0` shadows `n2 : n1`, so body `n2` has type `Type 0`.
                    assert_accepted(&format!(
                        "(def ok (Pi A (Type 0) (Pi a A (Pi B (Type 0) (Type 0)))) {term})"
                    ));
                    assert_rejected_clean(
                        &format!("(def bad (Pi A (Type 0) (Pi a A (Pi B (Type 0) A))) {term})"),
                        "Type mismatch",
                    );
                } else {
                    // `n3 != n2`: body `n2` still refers to the middle binder `n2 : n1` (outer A), NOT `n3`.
                    assert_accepted(&format!(
                        "(def ok (Pi A (Type 0) (Pi a A (Pi B (Type 0) A))) {term})"
                    ));
                }
            }
        }
    }

    // Global-def shadowing in both variable names: local binders shadow earlier global defs.
    for &g in &names {
        assert_accepted(&format!(
            "(def {g} Nat 0)\n(def ok (Eq Nat (App (App (Lam {g} Nat (Lam {g} Nat (Succ {g}))) 0) 1) 2) (Refl Nat 2))"
        ));
        assert_rejected_clean(
            &format!(
                "(def {g} Nat 0)\n(def bad (Eq Nat (App (App (Lam {g} Nat (Lam {g} Nat (Succ {g}))) 0) 1) 1) (Refl Nat 1))"
            ),
            "Type mismatch",
        );
    }
}
