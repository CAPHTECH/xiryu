//! End-to-end tests for the `xiryu-tt` dependent type checker binary.
//! Contract under test: exit 0 + "QED [name]" per def + "VERIFIED (ALL THEOREMS QED)";
//! exit 1 + "REJECTED [name]: ..." / "Parse error" / "Expected ..." on stderr; exit 2 usage/IO,
//! no definitions to check (#74), or internal error (fresh-name counter overflow, unit-tested in
//! src/bin/xiryu-tt.rs), no verdict.
//! Every negative case has a near-miss positive twin so a red test means "rejected for the
//! intended reason", not "the prelude is broken".

mod common;
use common::*;
use std::path::PathBuf;
use std::time::Duration;

const T: Duration = Duration::from_secs(10);

const ADD: &str = "
(def add (Pi x Nat (Pi y Nat Nat))
  (Lam x Nat (Lam y Nat (NatRec (Lam _ Nat Nat) y (Lam _ Nat (Lam ih Nat (Succ ih))) x))))
";

fn tt_src(src: &str) -> Outcome {
    tt_src_timeout(src, T)
}

fn tt_src_timeout(src: &str, t: Duration) -> Outcome {
    let d = scratch_dir("tt");
    let p = write(&d, "p.xrytt", src);
    run_with_timeout(TT, &[&p], t)
}

fn assert_qed(o: &Outcome, names: &[&str]) {
    assert_eq!(o.code, Some(0), "expected acceptance, got {:?}", o);
    for n in names {
        assert!(o.stdout.contains(&format!("QED [{}]", n)), "{:?}", o);
    }
    assert!(o.stdout.trim_end().ends_with("VERIFIED (ALL THEOREMS QED)"), "{:?}", o);
}

/// Clean rejection: exit 1 (not a panic/abort), never the VERIFIED banner, expected reason.
fn assert_rejected(o: &Outcome, reason: &str) {
    assert_eq!(o.code, Some(1), "expected clean rejection (exit 1), got {:?}", o);
    assert!(!o.stdout.contains("VERIFIED"), "{:?}", o);
    assert!(o.stderr.contains(reason), "expected reason {:?} in stderr {:?}", reason, o.stderr);
}

fn with_add(s: &str) -> String {
    format!("{}\n{}", ADD, s)
}

// ------------------------------------------------------------------ shipped proof

#[test]
fn shipped_add_zero_proof_is_accepted() {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../examples/poc_theorem/add_zero.xrytt");
    let o = run_with_timeout(TT, &[&p], T);
    assert_qed(&o, &["add", "add_zero_left", "add_zero_right"]);
}

// ------------------------------------------------------------------ wrong proofs / false theorems

#[test]
fn wrong_proof_term_for_add_zero_right_is_rejected() {
    // n + 0 = n is not definitional (recursion is on the first argument); Refl must fail.
    let o = tt_src(&with_add(
        "(def add_zero_right (Pi n Nat (Eq Nat (App (App add n) Zero) n)) (Lam n Nat (Refl Nat n)))",
    ));
    assert_rejected(&o, "Type mismatch");
    // twin: 0 + n = n is definitional
    let o = tt_src(&with_add(
        "(def add_zero_left (Pi n Nat (Eq Nat (App (App add Zero) n) n)) (Lam n Nat (Refl Nat n)))",
    ));
    assert_qed(&o, &["add_zero_left"]);
}

#[test]
fn false_equation_add_1_0_eq_0_is_rejected() {
    let one = "(Succ Zero)";
    let o = tt_src(&with_add(&format!(
        "(def bad (Eq Nat (App (App add {one}) Zero) Zero) (Refl Nat Zero))"
    )));
    assert_rejected(&o, "Type mismatch");
    let o = tt_src(&with_add(&format!(
        "(def bad (Eq Nat (App (App add {one}) Zero) Zero) (Refl Nat (App (App add {one}) Zero)))"
    )));
    assert_rejected(&o, "Type mismatch");
    // twin: 1 + 0 = 1 by computation
    let o = tt_src(&with_add(&format!(
        "(def ok (Eq Nat (App (App add {one}) Zero) {one}) (Refl Nat {one}))"
    )));
    assert_qed(&o, &["ok"]);
    // 2 + 2 = 5 must fail, 2 + 2 = 4 must pass
    let two = "(Succ (Succ Zero))";
    let four = "(Succ (Succ (Succ (Succ Zero))))";
    let five = "(Succ (Succ (Succ (Succ (Succ Zero)))))";
    let o = tt_src(&with_add(&format!(
        "(def bad (Eq Nat (App (App add {two}) {two}) {five}) (Refl Nat {five}))"
    )));
    assert_rejected(&o, "Type mismatch");
    let o = tt_src(&with_add(&format!(
        "(def ok (Eq Nat (App (App add {two}) {two}) {four}) (Refl Nat {four}))"
    )));
    assert_qed(&o, &["ok"]);
}

#[test]
fn proof_of_type_mismatched_statement_is_rejected() {
    // A Nat is not a proof of an equation; Refl at the wrong type is not a proof either.
    assert_rejected(&tt_src("(def bad (Eq Nat Zero Zero) Zero)"), "Type mismatch");
    assert_rejected(&tt_src("(def bad (Eq Nat Zero Zero) (Refl (Type 0) Nat))"), "Type mismatch");
    assert_qed(&tt_src("(def ok (Eq Nat Zero Zero) (Refl Nat Zero))"), &["ok"]);
}

/// Check the complete verdict on Refl terms through depth three, including both endpoints.
#[test]
fn reflexivity_cannot_prove_zero_equals_one() {
    for n in 0..=2 {
        let proof = format!("(Refl Nat {n})");
        assert_qed(&tt_src(&format!("(def good (Eq Nat {n} {n}) {proof})")), &["good"]);
        assert_rejected(&tt_src(&format!("(def bad (Eq Nat 0 1) {proof})")), "Type mismatch");
    }
}

#[test]
fn app_argument_type_mismatch_is_rejected() {
    assert_rejected(&tt_src(&with_add("(def bad Nat (App (App add Zero) (Refl Nat Zero)))")), "Type mismatch");
    assert_rejected(&tt_src(&with_add("(def bad Nat (App (App add Nat) Zero))")), "Type mismatch");
    assert_rejected(&tt_src("(def bad Nat (App Zero Zero))"), "Expected Pi type in App");
    assert_qed(&tt_src(&with_add("(def ok Nat (App (App add Zero) (Succ Zero)))")), &["ok"]);
}

#[test]
fn natrec_motive_and_step_misuse_is_rejected() {
    // motive returns a value, not a type
    let o = tt_src("(def bad Nat (NatRec (Lam k Nat Zero) Zero (Lam k Nat (Lam ih Nat ih)) Zero))");
    assert_rejected(&o, "NatRec motive must return Type");
    // motive over the wrong domain
    let o = tt_src("(def bad Nat (NatRec (Lam k (Type 0) Nat) Zero (Lam k Nat (Lam ih Nat ih)) Zero))");
    assert_rejected(&o, "NatRec motive must have type Nat -> Type u");
    // motive is not a function
    let o = tt_src("(def bad Nat (NatRec Nat Zero (Lam k Nat (Lam ih Nat ih)) Zero))");
    assert_rejected(&o, "NatRec motive must have type Nat -> Type u");
    // false theorem forall n, n = 0 by an induction whose step just reuses ih
    let bad_step = "(def allzero (Pi n Nat (Eq Nat n Zero))
      (Lam n Nat (NatRec (Lam k Nat (Eq Nat k Zero)) (Refl Nat Zero)
                         (Lam k Nat (Lam ih (Eq Nat k Zero) ih)) n)))";
    assert_rejected(&tt_src(bad_step), "Type mismatch");
    // base of the wrong type
    let bad_base = "(def b (Pi n Nat (Eq Nat n n))
      (Lam n Nat (NatRec (Lam k Nat (Eq Nat k k)) (Refl Nat (Succ Zero))
                         (Lam k Nat (Lam ih (Eq Nat k k) (Refl Nat (Succ k)))) n)))";
    assert_rejected(&tt_src(bad_base), "Type mismatch");
    // scrutinee not a Nat
    let bad_n = "(def b Nat (NatRec (Lam _ Nat Nat) Zero (Lam k Nat (Lam ih Nat ih)) Nat))";
    assert_rejected(&tt_src(bad_n), "Type mismatch");
    // twin of bad_base with the right base
    let ok = "(def b (Pi n Nat (Eq Nat n n))
      (Lam n Nat (NatRec (Lam k Nat (Eq Nat k k)) (Refl Nat Zero)
                         (Lam k Nat (Lam ih (Eq Nat k k) (Refl Nat (Succ k)))) n)))";
    assert_qed(&tt_src(ok), &["b"]);
}

#[test]
fn eqrec_misuse_is_rejected() {
    // transport along a proof of 0 = 0 claimed to be a proof of 0 = 1
    let o = tt_src("(def bad (Eq Nat Zero (Succ Zero))
      (EqRec Nat Zero (Lam z Nat (Eq Nat Zero z)) (Refl Nat Zero) (Succ Zero) (Refl Nat Zero)))");
    assert_rejected(&o, "Type mismatch");
    // motive with the wrong domain
    let o = tt_src("(def bad (Eq Nat Zero Zero)
      (EqRec Nat Zero (Lam z (Type 0) (Eq Nat Zero Zero)) (Refl Nat Zero) Zero (Refl Nat Zero)))");
    assert_rejected(&o, "EqRec motive must have type A -> Type u");
    // motive returning a value
    let o = tt_src("(def bad Nat (EqRec Nat Zero (Lam z Nat z) Zero Zero (Refl Nat Zero)))");
    assert_rejected(&o, "EqRec motive must return Type");
    // px at the wrong index
    let o = tt_src("(def bad (Eq Nat Zero Zero)
      (EqRec Nat Zero (Lam z Nat (Eq Nat z Zero)) (Refl Nat (Succ Zero)) Zero (Refl Nat Zero)))");
    assert_rejected(&o, "Type mismatch");
    // twin: correct transport
    let o = tt_src("(def ok (Eq Nat Zero Zero)
      (EqRec Nat Zero (Lam z Nat (Eq Nat z Zero)) (Refl Nat Zero) Zero (Refl Nat Zero)))");
    assert_qed(&o, &["ok"]);
}

#[test]
fn universes_are_predicative_and_non_cumulative() {
    // The code intends Type u : Type (u+1) (infer Type u = Type (u+1)), Pi at max(u1,u2).
    assert_rejected(&tt_src("(def t (Type 0) (Type 0))"), "Type mismatch");
    assert_rejected(&tt_src("(def t (Type 3) (Type 3))"), "Type mismatch");
    assert_qed(&tt_src("(def t (Type 1) (Type 0))"), &["t"]);
    // impredicative quantification is not allowed: (Pi A (Type 1) A) lives in Type 2
    assert_rejected(&tt_src("(def t (Type 1) (Pi A (Type 1) A))"), "Type mismatch");
    assert_qed(&tt_src("(def t (Type 2) (Pi A (Type 1) A))"), &["t"]);
    // no cumulativity: Nat : Type 0 only
    assert_rejected(&tt_src("(def t (Type 1) Nat)"), "Type mismatch");
}

#[test]
fn universe_level_overflow_is_rejected() {
    // usize::MAX + 1 wrapped to Type 0 in release builds (cyclic universes); panicked in debug.
    let o = tt_src("(def t (Type 0) (Type 18446744073709551615))");
    assert_rejected(&o, "");
    let o = tt_src("(def t (Type 18446744073709551615) Nat)");
    assert_rejected(&o, "");
}

#[test]
fn unbound_variables_are_rejected() {
    assert_rejected(&tt_src("(def bad Nat y)"), "Unbound var: y");
    assert_rejected(&tt_src("(def bad (Pi n Nat (Eq Nat n m)) (Lam n Nat (Refl Nat n)))"), "Unbound var: m");
    // self reference / forward reference
    assert_rejected(&tt_src("(def loop Nat loop)"), "Unbound var: loop");
    assert_rejected(&tt_src(&format!("(def z Nat (App (App add Zero) Zero))\n{}", ADD)), "Unbound var: add");
    // a lambda-bound name does not leak out of its scope
    assert_rejected(&tt_src("(def bad Nat (App (Lam q Nat q) q))"), "Unbound var: q");
}

#[test]
fn malformed_syntax_is_rejected() {
    let cases: &[(&str, &str)] = &[
        ("(def a Nat Zero", "Expected ')' after def"),
        ("(def a Nat (Succ Zero)", "Expected ')' after def"),
        ("(def a Nat Zero))", "Expected (def name type term)"),
        ("(def a Nat (Foo Zero))", "Unknown form: Foo"),
        ("(def a (Type x) Nat)", "Bad level"),
        ("(def a (Type) Nat)", "Bad level"),
        ("(def a Nat)", ""),
        ("(def a Nat (App (Lam x Nat x)))", ""),
        ("(def a Nat (Succ Zero Zero))", "Parse error"),
        ("Nat", "Expected (def name type term)"),
        ("(theorem a Nat Zero)", "Expected (def name type term)"),
        ("(def", "Expected (def name type term)"),
        ("(def a", "Parse error"),
        // parentheses are not identifiers
        ("(def f (Pi x Nat Nat) (Lam ) Nat )))", "Parse error"),
        ("(def ) Nat Zero)", "Expected (def name type term)"),
    ];
    for (src, reason) in cases {
        let o = tt_src(src);
        assert_eq!(o.code, Some(1), "source {:?} -> {:?}", src, o);
        assert!(!o.stdout.contains("VERIFIED"), "source {:?} -> {:?}", src, o);
        assert!(o.stderr.contains(reason), "source {:?}: expected {:?} in {:?}", src, reason, o.stderr);
    }
    // a comment is not syntax
    assert_qed(&tt_src("; (def bad Nat y)\n(def a Nat Zero) ; trailing"), &["a"]);
}

#[test]
fn usage_and_missing_file_exit_2() {
    let o = run_with_timeout(TT, &[], T);
    assert_eq!(o.code, Some(2), "{:?}", o);
    let o = run_with_timeout(TT, &[std::path::Path::new("/nonexistent/x.xrytt")], T);
    assert_eq!(o.code, Some(2), "{:?}", o);
}

/// #74: a proof with no `(def ...)` checked nothing, so it must not read as VERIFIED: exit 2 (no
/// verdict), one `ERROR:` line on stderr, and no QED/VERIFIED on stdout. Covers an empty file,
/// whitespace-only, comment-only, and an empty stdin (`/dev/stdin`). The near-miss twin (one def
/// after the same comment) is still VERIFIED.
#[test]
fn proof_without_definitions_has_no_verdict() {
    const MSG: &str = "ERROR: no definitions to check (no verdict)\n";
    let assert_no_verdict = |o: &Outcome, what: &str| {
        assert_eq!(o.code, Some(2), "{what}: {:?}", o);
        assert_eq!(o.stdout, "", "{what}: {:?}", o);
        assert_eq!(o.stderr, MSG, "{what}: {:?}", o);
    };
    for (what, src) in [
        ("empty", ""),
        ("whitespace-only", "  \n\t\n\r\n"),
        ("comment-only", "; nothing here\n;; (def a Nat Zero)\n"),
    ] {
        assert_no_verdict(&tt_src(src), what);
    }
    #[cfg(unix)]
    {
        let o = run_with_stdin(TT, &[std::path::Path::new("/dev/stdin")], b"", T);
        assert_no_verdict(&o, "empty stdin");
        let o = run_with_stdin(TT, &[std::path::Path::new("/dev/stdin")], b"(def a Nat Zero)\n", T);
        assert_qed(&o, &["a"]);
    }
    assert_qed(&tt_src("; nothing here\n(def a Nat Zero)\n"), &["a"]);
}

// R3-1: `--protocol` answers one exact line; a proof file of that name is `./--protocol`.
#[test]
fn protocol_handshake_is_one_exact_line() {
    let o = run_with_timeout(TT, &[std::path::Path::new("--protocol")], T);
    assert_eq!(o.code, Some(0), "{:?}", o);
    assert_eq!(o.stdout, "xiryu-tt protocol 2\n");
    assert!(o.stderr.is_empty(), "{:?}", o);
    let d = scratch_dir("ttproto");
    write(&d, "--protocol", "(def a Nat Zero)\n");
    let o = run_with_timeout(TT, &[&d.join("--protocol")], T);
    assert_qed(&o, &["a"]);
}

// ------------------------------------------------------------------ soundness regressions (scoping)

/// Name capture via context shadowing: inside (Lam A _ (Lam x A (Lam A _ x))) the type of x is the
/// *outer* A, but a name-keyed context re-read it as the inner A, inhabiting forall A, A -> forall B, B.
#[test]
fn shadowed_binder_cannot_coerce_types() {
    let coerce_ty = "(Pi A (Type 0) (Pi x A (Pi A (Type 0) A)))";
    let coerce = "(Lam A (Type 0) (Lam x A (Lam A (Type 0) x)))";
    assert_rejected(&tt_src(&format!("(def coerce {coerce_ty} {coerce})")), "Type mismatch");
    let o = tt_src(&format!(
        "(def bad (Eq Nat Zero (Succ Zero)) (App (App (App {coerce} Nat) Zero) (Eq Nat Zero (Succ Zero))))"
    ));
    assert_rejected(&o, "Type mismatch");
    // twin: shadowing itself is legal and the honest type is accepted
    let o = tt_src(&format!("(def k (Pi A (Type 0) (Pi x A (Pi B (Type 0) A))) {coerce})"));
    assert_qed(&o, &["k"]);
    let o = tt_src("(def sh (Pi x Nat (Pi x Nat Nat)) (Lam x Nat (Lam x Nat x)))");
    assert_qed(&o, &["sh"]);
}

/// The inner domain uses the outer binder, but the inner body uses the new one.
#[test]
fn nested_shadowing_preserves_domain_and_body() {
    for n in ["x", "y"] {
        let id = format!("(Lam {n} (Type 0) (Lam {n} {n} {n}))");
        assert_qed(&tt_src(&format!("(def id (Pi A (Type 0) (Pi a A A)) {id})")), &["id"]);
        // Both arguments have type Nat. Distinguish them by the value of the result.
        let app = format!("(App (App (Lam {n} Nat (Lam {n} Nat (Succ {n}))) 0) 1)");
        assert_qed(&tt_src(&format!("(def good (Eq Nat {app} 2) (Refl Nat 2))")), &["good"]);
        assert_rejected(&tt_src(&format!("(def bad (Eq Nat {app} 1) (Refl Nat 1))")), "Type mismatch");
    }
}

/// A lambda-bound variable that has the same name as a global def must not be delta-unfolded.
#[test]
fn local_binder_named_like_a_def_is_not_unfolded() {
    let o = tt_src("(def z Nat Zero)
      (def allzero (Pi z Nat (Eq Nat z Zero))
        (Lam z Nat (App (Lam p (Eq Nat z Zero) p) (Refl Nat z))))
      (def bad (Eq Nat (Succ Zero) Zero) (App allzero (Succ Zero)))");
    assert_rejected(&o, "allzero");
    // twin: referring to the global z where it is not shadowed is fine
    let o = tt_src("(def z Nat Zero) (def zz (Eq Nat z Zero) (Refl Nat Zero))");
    assert_qed(&o, &["z", "zz"]);
}

/// Same defect class, every binder position: a bound variable named like an earlier global def
/// must shadow it (never be delta-unfolded). Each source below contains the ill-typed check
/// `(Refl Nat z) : (Eq Nat z Zero)` for a *bound* z : Nat; it type-checked before the fix only
/// because z was unfolded to the global `z := Zero`. Includes the skill-audit repro verbatim.
#[test]
fn binders_named_like_defs_shadow_them_in_every_position() {
    let pre = "(def z Nat Zero)\n";
    let bad_arg = "(App (Lam p (Eq Nat z Zero) Nat) (Refl Nat z))";
    let cases: Vec<(&str, String, &str)> = vec![
        ("skill-audit repro (Lam)", "(def all_zero (Pi z Nat (Eq Nat z Zero))
  (Lam z Nat (App (Lam h (Eq Nat z Zero) h) (Refl Nat z))))
(def one_eq_zero (Eq Nat (Succ Zero) Zero) (App all_zero (Succ Zero)))".to_string(), "all_zero"),
        ("Lam", "(def l (Pi n Nat Nat) (Lam z Nat (App (Lam p (Eq Nat z Zero) z) (Refl Nat z))))".to_string(), "l"),
        ("Pi", format!("(def T (Type 0) (Pi z Nat {bad_arg}))"), "T"),
        ("NatRec motive", format!(
            "(def m Nat (NatRec (Lam z Nat {bad_arg}) Zero (Lam k Nat (Lam ih Nat (Succ ih))) Zero))"), "m"),
        ("EqRec motive", "(def e (Eq Nat Zero Zero) (EqRec Nat Zero
            (Lam z Nat (App (Lam p (Eq Nat z Zero) (Eq Nat Zero Zero)) (Refl Nat z)))
            (Refl Nat Zero) Zero (Refl Nat Zero)))".to_string(), "e"),
        ("NatRec step binder", "(def s Nat (NatRec (Lam _ Nat Nat) Zero
            (Lam z Nat (Lam ih Nat (App (Lam p (Eq Nat z Zero) ih) (Refl Nat z)))) Zero))".to_string(), "s"),
    ];
    for (pos, src, name) in &cases {
        let o = tt_src(&format!("{pre}{src}"));
        assert_eq!(o.code, Some(1), "[{pos}] must be rejected: {:?}", o);
        assert!(o.stderr.contains(&format!("REJECTED [{name}]")), "[{pos}] {:?}", o);
        assert!(!o.stdout.contains("VERIFIED"), "[{pos}] {:?}", o);
    }
    // twins: shadowing a def name with well-typed bodies is fine in every position
    let ok = "(def z Nat Zero)
      (def l (Pi z Nat Nat) (Lam z Nat (Succ z)))
      (def T (Type 1) (Pi z (Type 0) z))
      (def m Nat (NatRec (Lam z Nat Nat) z (Lam z Nat (Lam ih Nat (Succ ih))) (Succ z)))
      (def e (Eq Nat Zero Zero) (EqRec Nat Zero (Lam z Nat (Eq Nat z z)) (Refl Nat Zero) Zero (Refl Nat Zero)))
      (def g (Eq Nat (App l z) (Succ Zero)) (Refl Nat (Succ Zero)))";
    assert_qed(&tt_src(ok), &["z", "l", "T", "m", "e", "g"]);
}

/// Redefining a name changes the meaning of earlier theorem statements.
#[test]
fn redefinition_is_rejected() {
    let o = tt_src("(def x Nat Zero)
      (def thm (Eq Nat x Zero) (Refl Nat x))
      (def x Nat (Succ Zero))
      (def bad (Eq Nat (Succ Zero) Zero) thm)");
    assert_rejected(&o, "REJECTED [x]");
    assert!(!o.stdout.contains("QED [bad]"));
}

/// Generated names must not collide with user names (fresh-name capture).
#[test]
fn user_names_cannot_collide_with_generated_names() {
    // binders that look like the old generated-name formats (x_1, _eq_1, _k, _ih) stay distinct
    let o = tt_src("(def f (Pi _k Nat (Pi _ih Nat (Pi x_1 Nat (Pi _eq_1 Nat Nat))))
                     (Lam _k Nat (Lam _ih Nat (Lam x_1 Nat (Lam _eq_1 Nat _k)))))");
    assert_qed(&o, &["f"]);
    let o = tt_src("(def f (Pi _k Nat (Pi _ih Nat (Pi x_1 Nat (Pi _eq_1 Nat Nat))))
                     (Lam _k Nat (Lam _ih Nat (Lam x_1 Nat (Lam _eq_1 Nat Zero)))))
                   (def bad (Eq Nat (App (App (App (App f (Succ Zero)) Zero) Zero) Zero) (Succ Zero))
                     (Refl Nat (Succ Zero)))");
    assert_rejected(&o, "Type mismatch");
    // A global def named _k used inside a NatRec motive was captured by the internal step-type
    // binder `_k`, making a false induction step trivially provable: (if n=0 then 0 else 2) = n.
    let o = tt_src("(def _k Nat (Succ Zero))
      (def bad (Pi n Nat (Eq Nat (NatRec (Lam _ Nat Nat) Zero (Lam a Nat (Lam b Nat (Succ _k))) n) n))
        (Lam n Nat (NatRec (Lam m Nat (Eq Nat (NatRec (Lam _ Nat Nat) Zero (Lam a Nat (Lam b Nat (Succ _k))) m) m))
           (Refl Nat Zero)
           (Lam k Nat (Lam ih (Eq Nat (NatRec (Lam _ Nat Nat) Zero (Lam a Nat (Lam b Nat (Succ k))) k) k)
              (Refl Nat (Succ k))))
           n)))
      (def two_eq_one (Eq Nat (Succ (Succ Zero)) (Succ Zero)) (App bad (Succ Zero)))");
    assert_rejected(&o, "REJECTED [bad]");
    assert!(!o.stdout.contains("QED [two_eq_one]"));
}

// ------------------------------------------------------------------ termination

/// Self-application built from the capture bug. Must be rejected quickly (no hang, no crash).
#[test]
fn looping_term_does_not_hang() {
    let c = "(Lam A (Type 0) (Lam x A (Lam A (Type 0) x)))";
    let fnat = "(Pi y Nat Nat)";
    let delta = format!("(Lam x Nat (App (App (App (App {c} Nat) x) {fnat}) x))");
    let big = format!("(App (App (App {c} {fnat}) {delta}) Nat)");
    let omega = format!("(App {delta} {big})");
    let o = tt_src_timeout(&format!("(def loop (Eq Nat {omega} Zero) (Refl Nat Zero))"), Duration::from_secs(10));
    assert!(!o.timed_out, "hang: {:?}", o);
    assert_rejected(&o, "Expected Pi type in App");
}

/// Very deep nesting: must not be accepted and must not hang (a stack overflow abort is a
/// rejection by the exit-code contract, but is recorded as a limitation).
#[test]
fn deeply_nested_invalid_input_is_not_accepted() {
    let depth = 200_000;
    let mut s = String::from("(def deep (Eq Nat Zero Zero) ");
    for _ in 0..depth {
        s.push_str("(Succ ");
    }
    s.push_str("Zero");
    for _ in 0..depth {
        s.push(')');
    }
    s.push(')');
    let o = tt_src_timeout(&s, Duration::from_secs(20));
    assert!(!o.timed_out, "hang");
    assert!(!o.accepted() && !o.stdout.contains("VERIFIED"), "{:?}", o.code);
}

/// Expensive normalisation of an invalid equation: never accepted; a harness timeout is
/// counted as non-acceptance (xiryu-tt has no fuel limit).
#[test]
fn expensive_invalid_equation_is_not_accepted() {
    let src = format!(
        "{ADD}
        (def double (Pi n Nat Nat) (Lam n Nat (NatRec (Lam _ Nat Nat) Zero (Lam _ Nat (Lam ih Nat (Succ (Succ ih)))) n)))
        (def pow2 (Pi n Nat Nat) (Lam n Nat (NatRec (Lam _ Nat Nat) (Succ Zero) (Lam _ Nat (Lam ih Nat (App double ih))) n)))
        (def n20 Nat (App (App add (Succ (Succ (Succ (Succ (Succ (Succ (Succ (Succ (Succ (Succ Zero))))))))))) (Succ (Succ (Succ (Succ (Succ (Succ (Succ (Succ (Succ (Succ Zero))))))))))))
        (def bad (Eq Nat (App pow2 n20) (Succ (App pow2 n20))) (Refl Nat (App pow2 n20)))"
    );
    let o = tt_src_timeout(&src, Duration::from_secs(15));
    eprintln!("expensive case: code={:?} timed_out={}", o.code, o.timed_out);
    assert!(!o.accepted() && !o.stdout.contains("VERIFIED (ALL"), "{:?}", o);
}

// ------------------------------------------------------------------ shorthands & readable errors

#[test]
fn surface_shorthands_work_and_invalid_forms_reject() {
    let proof = "
    (def add (-> Nat Nat Nat)
      (Lam ((x Nat) (y Nat))
        (NatRec (Lam _ Nat Nat) y (Lam ((_ Nat) (ih Nat)) (Succ ih)) x)))
    (def two_plus_two (Eq Nat (App add 2 2) 4) (Refl Nat 4))
    (def zero_eq (Eq Nat 0 Zero) (Refl Nat 0))
    (def multi_pi (Pi ((x Nat) (y Nat)) (Eq Nat (App add x y) (App add x y)))
      (Lam ((x Nat) (y Nat)) (Refl Nat (App add x y))))
    ";
    assert_qed(&tt_src(proof), &["add", "two_plus_two", "zero_eq", "multi_pi"]);

    // Numeric literal upper bound (1024 allowed, 1025 rejected)
    assert_qed(&tt_src("(def big Nat 1024)"), &["big"]);
    assert_rejected(&tt_src("(def too_big Nat 1025)"), "Natural number literal too large");

    // Malformed shorthands must be rejected cleanly
    assert_rejected(&tt_src("(def bad Nat (App add))"), "Parse error");
    assert_rejected(&tt_src("(def bad (Type 0) (-> Nat))"), "Parse error");
    assert_rejected(&tt_src("(def bad (Type 0) (Lam () Nat))"), "Expected at least one");
    assert_rejected(&tt_src("(def 0 Nat Zero)"), "Expected (def name type term)");
    assert_rejected(&tt_src("(def bad (-> Nat Nat) (Lam 0 Nat Zero))"), "Expected var");
}

#[test]
fn error_messages_use_surface_syntax_and_clean_names() {
    // 1. Unshadowed binder name `m` must not appear as `m;109` or Rust Debug syntax.
    let o = tt_src(&with_add(
        "(def bad (Pi m Nat (Eq Nat (App add m Zero) m)) (Lam m Nat (Refl Nat m)))",
    ));
    assert_rejected(&o, "Type mismatch");
    assert!(o.stderr.contains("(Eq Nat (App add m 0) m)"), "stderr: {}", o.stderr);
    assert!(o.stderr.contains("(Eq Nat m m)"), "stderr: {}", o.stderr);
    assert!(!o.stderr.contains("m;"), "internal suffix leaked: {}", o.stderr);
    assert!(!o.stderr.contains("Eq("), "Rust debug leaked: {}", o.stderr);
    assert!(!o.stderr.contains("Var("), "Rust debug leaked: {}", o.stderr);
    assert!(!o.stderr.contains("App("), "Rust debug leaked: {}", o.stderr);

    // 2. Shadowed binder `A` in `Pi` is disambiguated cleanly as `A#1` vs `A#2` (not `A;1`).
    let o = tt_src(
        "(def coerce (Pi A (Type 0) (Pi x A (Pi A (Type 0) A)))
           (Lam A (Type 0) (Lam x A (Lam A (Type 0) x))))",
    );
    assert_rejected(&o, "Type mismatch");
    assert!(o.stderr.contains("A#1"), "expected disambiguated A#1 in {}", o.stderr);
    assert!(o.stderr.contains("A#2"), "expected disambiguated A#2 in {}", o.stderr);
    assert!(!o.stderr.contains(";"), "internal suffix leaked: {}", o.stderr);
}

#[test]
fn arrow_binder_does_not_capture_user_underscore() {
    // `(-> A B)` is non-dependent: a user `_` inside B refers to the global def, not to
    // the arrow's binder. Before the fix the arrow bound the surface name `_`.
    assert_qed(
        &tt_src("(def _ Nat 1)\n(def g (-> Nat (Eq Nat _ 1)) (Lam x Nat (Refl Nat 1)))"),
        &["_", "g"],
    );
    // Read as written, this says (Nat -> 0 = 0) -> 1 = 0, which is false: must be rejected.
    assert_rejected(
        &tt_src(
            "(def _ Nat 0)\n(def oops (-> (-> Nat (Eq Nat _ 0)) (Eq Nat 1 0))\n  (Lam h (Pi n Nat (Eq Nat n 0)) (App h 1)))",
        ),
        "Type mismatch",
    );
}

#[test]
fn decimal_display_normalization_hints_and_motive_diagnostics() {
    // 1. Numeric literals display as decimal and (App add 2 2) shows normalized value 4.
    let o = tt_src(&with_add(
        "(def two_plus_two (Eq Nat (App add 2 2) 5) (Refl Nat 5))",
    ));
    assert_rejected(&o, "Type mismatch");
    assert!(o.stdout.contains("QED [add]"), "earlier QED missing: {}", o.stdout);
    assert!(o.stderr.contains("(Eq Nat (App add 2 2) 5)"), "stderr: {}", o.stderr);
    assert!(o.stderr.contains("(normalizes to: (Eq Nat 4 5))"), "stderr: {}", o.stderr);
    assert!(!o.stderr.contains("(Succ "), "Succ leaked: {}", o.stderr);

    // 2. When already normal, `(normalizes to: ...)` is omitted.
    let o2 = tt_src("(def bad (Eq Nat 2 3) (Refl Nat 3))");
    assert_rejected(&o2, "Type mismatch");
    assert!(o2.stderr.contains("(Eq Nat 2 3)"), "stderr: {}", o2.stderr);
    assert!(!o2.stderr.contains("normalizes to:"), "unexpected hint: {}", o2.stderr);

    // 3. Dependent 2-argument EqRec motive gives the 1-argument motive hint.
    let o3 = tt_src(
        "(def bad (Eq Nat 0 0)
           (EqRec Nat 0 (Lam ((y Nat) (e (Eq Nat 0 y))) (Eq Nat y 0)) (Refl Nat 0) 0 (Refl Nat 0)))",
    );
    assert_rejected(&o3, "EqRec motive must return Type");
    assert!(o3.stderr.contains("1-argument motive"), "stderr: {}", o3.stderr);
}

#[test]
fn reduction_hint_cannot_turn_a_rejection_into_a_crash_or_hang() {
    // The "(normalizes to: ...)" hint is display-only. A long computed numeral (stack depth)
    // and a term that doubles at every beta step (size) must still give a quick, clean
    // REJECTED instead of a stack overflow, OOM or hang.
    let numeral = "(def add (Pi x Nat (Pi y Nat Nat)) (Lam x Nat (Lam y Nat (NatRec (Lam _ Nat Nat) y (Lam _ Nat (Lam ih Nat (Succ ih))) x))))\n(def a2 Nat (App add 1024 1024))\n(def a3 Nat (App add a2 1024))\n(def bad (Eq Nat a3 0) (Refl Nat 0))";
    let o = tt_src_timeout(numeral, Duration::from_secs(20));
    assert_rejected(&o, "Type mismatch");
    let doubling = "(def f0 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) x))\n(def f1 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f0 (Pi _ x x))))\n(def f2 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f1 (Pi _ x x))))\n(def f3 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f2 (Pi _ x x))))\n(def f4 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f3 (Pi _ x x))))\n(def f5 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f4 (Pi _ x x))))\n(def f6 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f5 (Pi _ x x))))\n(def f7 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f6 (Pi _ x x))))\n(def f8 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f7 (Pi _ x x))))\n(def f9 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f8 (Pi _ x x))))\n(def f10 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f9 (Pi _ x x))))\n(def f11 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f10 (Pi _ x x))))\n(def f12 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f11 (Pi _ x x))))\n(def f13 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f12 (Pi _ x x))))\n(def f14 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f13 (Pi _ x x))))\n(def f15 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f14 (Pi _ x x))))\n(def f16 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f15 (Pi _ x x))))\n(def f17 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f16 (Pi _ x x))))\n(def f18 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f17 (Pi _ x x))))\n(def f19 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f18 (Pi _ x x))))\n(def f20 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f19 (Pi _ x x))))\n(def f21 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f20 (Pi _ x x))))\n(def f22 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f21 (Pi _ x x))))\n(def f23 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f22 (Pi _ x x))))\n(def f24 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f23 (Pi _ x x))))\n(def f25 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f24 (Pi _ x x))))\n(def f26 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f25 (Pi _ x x))))\n(def f27 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f26 (Pi _ x x))))\n(def f28 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f27 (Pi _ x x))))\n(def f29 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f28 (Pi _ x x))))\n(def f30 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f29 (Pi _ x x))))\n(def f31 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f30 (Pi _ x x))))\n(def f32 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f31 (Pi _ x x))))\n(def f33 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f32 (Pi _ x x))))\n(def f34 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f33 (Pi _ x x))))\n(def f35 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f34 (Pi _ x x))))\n(def f36 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f35 (Pi _ x x))))\n(def f37 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f36 (Pi _ x x))))\n(def f38 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f37 (Pi _ x x))))\n(def f39 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f38 (Pi _ x x))))\n(def f40 (Pi _ (Type 0) (Type 0)) (Lam x (Type 0) (App f39 (Pi _ x x))))\n(def bad (Eq (Type 0) (Pi _ Nat Nat) (App f40 Nat)) (Refl (Type 0) Nat))";
    let o = tt_src_timeout(doubling, Duration::from_secs(20));
    assert_rejected(&o, "Type mismatch");
    assert!(o.stderr.len() < 20_000, "hint not bounded: {} bytes", o.stderr.len());
}
