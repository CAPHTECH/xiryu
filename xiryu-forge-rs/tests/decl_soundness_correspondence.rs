//! Reproducible correspondence & fault-injection tests for Issues #165 and #200.
//!
//! The bounded and finite-domain tests check Path A against explicit truth
//! tables and inject time shifts and missing domain clauses.
//!
//! Checks the real Rust declarative DSFL pipeline on the minimal Bool 1-step safety
//! fragment formalized in `xiryu-proof/XiryuDeclSoundness.lean`:
//!
//!   `xiryu-decl-ir::parse_declarative_spec`
//!     ├── Path A: `xiryu-decl-xry::emit_xry` -> `xry_parser::parse_xry_spec` -> `cnf::build_safety(_, 1, true, false)`
//!     └── Path B: `xiryu-decl-semantics::build_semantics`
//!
//! For every spec in the corpus, exhaustively checks ALL `2^(2n)` concrete state pairs
//! `(s0, s1)` to confirm three-way agreement:
//!   1. Direct minimal-fragment semantics (matching Lean's `Step1Violation`),
//!   2. Path B `SemObject` semantics (`xiryu-decl-semantics`), and
//!   3. Existence of a satisfying assignment to the auxiliary CNF variables (`2n+1..=num_vars`)
//!      of Path A's `CompiledCnf` when state variables `1..=2n` are fixed to `(s0, s1)`.
//!
//! Also runs fault-injection calibration tests (guard inversion, missing frame, dropped init,
//! negated forbid, dropped one-hot action exclusion) and asserts that every injected bug is
//! caught on a concrete state pair `(s0, s1)`.
//!
//! Note: these tests are finite empirical correspondence evidence linking the Rust
//! implementation to the Lean model; they are NOT a machine-checked refinement proof of Rust.

use std::collections::{HashMap, HashSet};
use std::path::Path;

use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
use xiryu_decl_ir::schema::load_declarative_schema_from_source;
use xiryu_decl_ir::{BoolExpr, DeclarativeSchema, DeclarativeSpec, VarKind};
use xiryu_decl_semantics::{build_semantics, SemExpr, SemObject, SemVal};
use xiryu_decl_xry::emit_xry;
use xiryu_forge_rs::cnf::{build_safety, BoolAst, CompiledCnf, Spec};
use xiryu_forge_rs::xry_parser::parse_xry_spec;

fn load_protocol_schema() -> DeclarativeSchema {
    let tdir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../xiryu-forge/declarative_templates");
    load_declarative_schema_from_source("protocol", None, Some(&tdir))
        .expect("load built-in protocol schema")
}

/// Evaluate a `xiryu_decl_ir::BoolExpr` directly on concrete Bool state pair `(s0, s1)`.
fn eval_decl_bexpr(
    e: &BoolExpr,
    idx_by_domain: &HashMap<&str, usize>,
    s0: &[bool],
    s1: &[bool],
) -> bool {
    match e {
        BoolExpr::Const(b) => *b,
        BoolExpr::BoolRef {
            name,
            positive,
            is_next,
        } => {
            let idx = idx_by_domain[name.as_str()];
            let v = if *is_next { s1[idx] } else { s0[idx] };
            if *positive { v } else { !v }
        }
        BoolExpr::Not(sub) => !eval_decl_bexpr(sub, idx_by_domain, s0, s1),
        BoolExpr::And(items) => items
            .iter()
            .all(|it| eval_decl_bexpr(it, idx_by_domain, s0, s1)),
        BoolExpr::Or(items) => items
            .iter()
            .any(|it| eval_decl_bexpr(it, idx_by_domain, s0, s1)),
        BoolExpr::Imp(a, b) => {
            !eval_decl_bexpr(a, idx_by_domain, s0, s1) || eval_decl_bexpr(b, idx_by_domain, s0, s1)
        }
        BoolExpr::Iff(a, b) => {
            eval_decl_bexpr(a, idx_by_domain, s0, s1) == eval_decl_bexpr(b, idx_by_domain, s0, s1)
        }
        other => panic!("expression outside minimal Bool fragment: {other:?}"),
    }
}

/// Direct fragment semantics for a 1-step safety violation at `(s0, s1)`
/// (exact Rust counterpart of Lean's `DeclSoundness.Step1Violation`).
fn eval_fragment_step1_violation(spec: &DeclarativeSpec, s0: &[bool], s1: &[bool]) -> bool {
    assert_eq!(spec.mode, "bmc");
    assert_eq!(spec.steps, 1);
    assert!(spec.raw_trans.is_empty());
    assert_eq!(spec.forbids.len(), 1);
    assert!(!spec.actions.is_empty());

    let n = spec.decls.len();
    assert_eq!(s0.len(), n);
    assert_eq!(s1.len(), n);

    let mut idx_by_domain: HashMap<&str, usize> = HashMap::new();
    let mut idx_by_xry: HashMap<&str, usize> = HashMap::new();
    for (i, d) in spec.decls.iter().enumerate() {
        assert!(
            matches!(d.kind, VarKind::Var | VarKind::Flag),
            "non-Bool decl {:?}",
            d.kind
        );
        idx_by_domain.insert(d.domain_name.as_str(), i);
        idx_by_xry.insert(d.xry_name.as_str(), i);
    }

    let init_ok = spec
        .inits
        .iter()
        .all(|e| eval_decl_bexpr(e, &idx_by_domain, s0, s0));
    let assume0_ok = spec
        .assumes
        .iter()
        .all(|e| eval_decl_bexpr(e, &idx_by_domain, s0, s0));
    let assume1_ok = spec
        .assumes
        .iter()
        .all(|e| eval_decl_bexpr(e, &idx_by_domain, s1, s1));
    let forbid1 = eval_decl_bexpr(&spec.forbids[0], &idx_by_domain, s1, s1);

    if !(init_ok && assume0_ok && assume1_ok && forbid1) {
        return false;
    }

    spec.actions.iter().any(|act| {
        let guard_ok = eval_decl_bexpr(&act.guard, &idx_by_domain, s0, s0);
        let eff_ok = eval_decl_bexpr(&act.effect, &idx_by_domain, s0, s1);
        let modified: HashSet<usize> = act.modified.iter().map(|m| idx_by_xry[m.as_str()]).collect();
        let frame_ok = (0..n).all(|i| modified.contains(&i) || s1[i] == s0[i]);
        guard_ok && eff_ok && frame_ok
    })
}

/// Evaluate Path B `SemExpr` directly on `(s0, s1)`.
fn eval_sem_expr(e: &SemExpr, idx_by_xry: &HashMap<&str, usize>, s0: &[bool], s1: &[bool]) -> bool {
    match e {
        SemExpr::Const(b) => *b,
        SemExpr::Cur(name, SemVal::Bool(b)) => s0[idx_by_xry[name.as_str()]] == *b,
        SemExpr::Next(name, SemVal::Bool(b)) => s1[idx_by_xry[name.as_str()]] == *b,
        SemExpr::Not(sub) => !eval_sem_expr(sub, idx_by_xry, s0, s1),
        SemExpr::And(items) => items.iter().all(|it| eval_sem_expr(it, idx_by_xry, s0, s1)),
        SemExpr::Or(items) => items.iter().any(|it| eval_sem_expr(it, idx_by_xry, s0, s1)),
        other => panic!("unexpected Path B expr in minimal Bool fragment: {other:?}"),
    }
}

fn eval_path_b_step1_violation(sem: &SemObject, s0: &[bool], s1: &[bool]) -> bool {
    let idx_by_xry: HashMap<&str, usize> = sem
        .vars
        .iter()
        .enumerate()
        .map(|(i, v)| (v.name.as_str(), i))
        .collect();
    let init_ok = eval_sem_expr(&sem.init, &idx_by_xry, s0, s0);
    let assume0_ok = eval_sem_expr(&sem.assume, &idx_by_xry, s0, s0);
    let assume1_ok = eval_sem_expr(&sem.assume, &idx_by_xry, s1, s1);
    let trans_ok = sem
        .transitions
        .iter()
        .any(|tr| eval_sem_expr(&tr.rel, &idx_by_xry, s0, s1));
    let bad1 = eval_sem_expr(&sem.bad, &idx_by_xry, s1, s1);
    init_ok && assume0_ok && assume1_ok && trans_ok && bad1
}

/// Exact DPLL solver (unit propagation + branching) for auxiliary variables `2n+1..=num_vars`
/// given fixed values for state variables `1..=2n`.
fn cnf_has_aux_extension(cnf: &CompiledCnf, n: usize, s0: &[bool], s1: &[bool]) -> bool {
    let mut assign = vec![None; cnf.num_vars + 1];
    for i in 0..n {
        assign[i + 1] = Some(s0[i]);
        assign[n + i + 1] = Some(s1[i]);
    }
    dpll_sat(&cnf.clauses, &mut assign)
}

fn dpll_sat(clauses: &[Vec<i32>], assign: &mut [Option<bool>]) -> bool {
    let mut trail: Vec<usize> = Vec::new();
    let ok = unit_propagate(clauses, assign, &mut trail);
    if !ok {
        for v in trail {
            assign[v] = None;
        }
        return false;
    }

    // Pick first unassigned variable that appears in an unsatisfied clause.
    let mut branch_var: Option<usize> = None;
    'outer: for cl in clauses {
        let mut sat = false;
        let mut first_unassigned = None;
        for &lit in cl {
            let v = lit.unsigned_abs() as usize;
            let pos = lit > 0;
            match assign[v] {
                Some(b) if b == pos => {
                    sat = true;
                    break;
                }
                Some(_) => {}
                None => {
                    if first_unassigned.is_none() {
                        first_unassigned = Some(v);
                    }
                }
            }
        }
        if !sat {
            branch_var = first_unassigned;
            break 'outer;
        }
    }

    let res = match branch_var {
        None => true,
        Some(v) => {
            assign[v] = Some(true);
            let sat_true = dpll_sat(clauses, assign);
            if sat_true {
                assign[v] = None;
                true
            } else {
                assign[v] = Some(false);
                let sat_false = dpll_sat(clauses, assign);
                assign[v] = None;
                sat_false
            }
        }
    };

    for v in trail {
        assign[v] = None;
    }
    res
}

fn unit_propagate(clauses: &[Vec<i32>], assign: &mut [Option<bool>], trail: &mut Vec<usize>) -> bool {
    loop {
        let mut propagated = false;
        for cl in clauses {
            let mut sat = false;
            let mut unassigned_count = 0usize;
            let mut last_unassigned_lit = 0i32;
            for &lit in cl {
                let v = lit.unsigned_abs() as usize;
                let pos = lit > 0;
                match assign[v] {
                    Some(b) if b == pos => {
                        sat = true;
                        break;
                    }
                    Some(_) => {}
                    None => {
                        unassigned_count += 1;
                        last_unassigned_lit = lit;
                    }
                }
            }
            if sat {
                continue;
            }
            if unassigned_count == 0 {
                return false;
            }
            if unassigned_count == 1 {
                let v = last_unassigned_lit.unsigned_abs() as usize;
                let val = last_unassigned_lit > 0;
                assign[v] = Some(val);
                trail.push(v);
                propagated = true;
            }
        }
        if !propagated {
            return true;
        }
    }
}

fn bits_to_state(bits: usize, n: usize) -> Vec<bool> {
    (0..n).map(|i| ((bits >> i) & 1) == 1).collect()
}

/// Find the first concrete state pair `(s0, s1)` where direct fragment semantics
/// disagrees with `cnf`, or `None` if all `2^(2n)` pairs agree.
fn find_cnf_mismatch(
    spec: &DeclarativeSpec,
    cnf: &CompiledCnf,
) -> Option<(Vec<bool>, Vec<bool>, bool, bool)> {
    let n = spec.decls.len();
    let total = 1usize << n;
    for b0 in 0..total {
        let s0 = bits_to_state(b0, n);
        for b1 in 0..total {
            let s1 = bits_to_state(b1, n);
            let sem_v = eval_fragment_step1_violation(spec, &s0, &s1);
            let cnf_v = cnf_has_aux_extension(cnf, n, &s0, &s1);
            if sem_v != cnf_v {
                return Some((s0, s1, sem_v, cnf_v));
            }
        }
    }
    None
}

fn compile_decl_both_paths(
    schema: &DeclarativeSchema,
    source: &str,
) -> (DeclarativeSpec, Spec, CompiledCnf, SemObject) {
    let decl_spec =
        parse_declarative_spec(schema, source, &ParseOptions::default()).expect("parse decl spec");
    let xry_text = emit_xry(&decl_spec);
    let parsed_xry = parse_xry_spec(&xry_text).expect("parse emitted xry");
    let cnf = build_safety(&parsed_xry, 1, true, false).expect("build step-1 safety CNF");
    let sem = build_semantics(&decl_spec).expect("build Path B semantics");
    (decl_spec, parsed_xry, cnf, sem)
}

#[test]
fn minimal_fragment_exhaustive_three_way_correspondence() {
    let schema = load_protocol_schema();

    let corpus: &[(&str, &str, bool)] = &[
        // (name, dsl_source, expected_has_violation)
        (
            "ex_safe_2var",
            r#"
var a
var b
init not a and not b
action flip_a: not a => next.a
action idle: true => true
forbid a and b
mode bmc
steps 1
"#,
            false,
        ),
        (
            "ex_viol_2var",
            r#"
var a
var b
init not a and b
action flip_a: not a => next.a
forbid a and b
mode bmc
steps 1
"#,
            true,
        ),
        (
            "flags_and_assume_safe",
            r#"
flags a, b, c
init not a and not b and not c
assume not (a and c)
action set_a: not c => next.a
action set_c: not a => next.c
action toggle_b: true => next.b <-> not b
forbid a and c
mode bmc
steps 1
"#,
            false,
        ),
        (
            "implication_and_iff_viol",
            r#"
var a
var b
var c
init a <-> b
init not c
assume a -> b
action step1: (a <-> b) => (next.c and (next.a <-> not a))
action noop: true => true
forbid c and (a -> not b)
mode bmc
steps 1
"#,
            true,
        ),
        (
            "compound_or_distribution",
            r#"
flags a, b, c
init not a and not b and not c
action pick: (not a or (b and c)) => (next.a or (next.b and next.c))
forbid b and c
mode bmc
steps 1
"#,
            true,
        ),
        (
            "compound_or_general_tseitin",
            r#"
flags a, b, c
init not a and not b and not c
action branch: ((a and b) or (not a and not b)) => ((next.a and next.b) or (next.b and next.c))
action stay: true => true
forbid a and b and c
mode bmc
steps 1
"#,
            // `modified` is syntactic over `next.*` in `effect`, so `c` is unframed and
            // `(next.a and next.b)` permits `next.c = true`, reaching `a and b and c`.
            true,
        ),
        (
            "and_guard_factoring_and_deep_nnf",
            r#"
flags a, b, c
init not (a or b)
init not c
action guarded: not (a and b and c) => ((a and b) -> next.c) and (not a -> next.a)
forbid a and c
mode bmc
steps 1
"#,
            true,
        ),
        (
            "tautology_and_const_folding",
            r#"
flags a, b
init not a and not b
action always_ok: (a or true) => (next.a or true) and next.b
action dead: false => next.a
forbid b and not a
mode bmc
steps 1
"#,
            true,
        ),
        (
            "four_var_multi_action_safe",
            r#"
flags a, b, c, d
init not a and not b and not c and not d
assume (a and b) -> c
action step_a: not d => next.a
action step_b: a => next.b
action step_d: not a => next.d
action sync_cd: b => next.c and next.d
forbid a and b and d
mode bmc
steps 1
"#,
            false,
        ),
        (
            "zero_frame_all_vars_modified",
            r#"
flags a, b
init not a and not b
action swap_all: not a => next.a and (next.b <-> a)
forbid a and b
mode bmc
steps 1
"#,
            false,
        ),
    ];

    for &(name, src, expected_viol) in corpus {
        let (decl_spec, _parsed_xry, cnf, sem) = compile_decl_both_paths(&schema, src);
        let n = decl_spec.decls.len();
        let total = 1usize << n;
        let mut viol_count = 0usize;

        for b0 in 0..total {
            let s0 = bits_to_state(b0, n);
            for b1 in 0..total {
                let s1 = bits_to_state(b1, n);
                let direct_v = eval_fragment_step1_violation(&decl_spec, &s0, &s1);
                let path_b_v = eval_path_b_step1_violation(&sem, &s0, &s1);
                let cnf_v = cnf_has_aux_extension(&cnf, n, &s0, &s1);

                assert_eq!(
                    direct_v, path_b_v,
                    "[{name}] direct semantics != Path B at s0={s0:?}, s1={s1:?}"
                );
                assert_eq!(
                    direct_v, cnf_v,
                    "[{name}] direct semantics != Path A CNF at s0={s0:?}, s1={s1:?}"
                );
                if direct_v {
                    viol_count += 1;
                }
            }
        }

        assert_eq!(
            viol_count > 0,
            expected_viol,
            "[{name}] expected violation={expected_viol}, got viol_count={viol_count}"
        );
    }
}

#[test]
fn fault_guard_inversion_is_caught() {
    let schema = load_protocol_schema();
    // Safe only because `unlock` requires guard `a` (which is initially false).
    let src = r#"
var a
var b
init not a and not b
action unlock: a => next.b
action idle: true => true
forbid b
mode bmc
steps 1
"#;
    let (decl_spec, mut parsed_xry, clean_cnf, _) = compile_decl_both_paths(&schema, src);
    assert!(find_cnf_mismatch(&decl_spec, &clean_cnf).is_none());

    // Inject fault: invert action 0's guard (`a` -> `not a`).
    parsed_xry.actions[0].guard = BoolAst::Not(Box::new(parsed_xry.actions[0].guard.clone()));
    let faulty_cnf = build_safety(&parsed_xry, 1, true, false).expect("build faulty CNF");

    let mismatch = find_cnf_mismatch(&decl_spec, &faulty_cnf)
        .expect("guard-inversion fault MUST be caught on a concrete state pair");
    let (s0, s1, sem_v, cnf_v) = mismatch;
    assert_eq!(s0, vec![false, false]);
    assert_eq!(s1, vec![false, true]);
    assert!(!sem_v, "clean semantics forbids reaching b=true");
    assert!(cnf_v, "guard-inverted CNF spuriously allows reaching b=true");
}

#[test]
fn fault_missing_frame_is_caught() {
    let schema = load_protocol_schema();
    // Safe ONLY because `flip_a` frames `b` (`next.b <-> b`), keeping `b=false`.
    let src = r#"
var a
var b
init not a and not b
action flip_a: not a => next.a
action idle: true => true
forbid a and b
mode bmc
steps 1
"#;
    let (decl_spec, mut parsed_xry, clean_cnf, _) = compile_decl_both_paths(&schema, src);
    assert!(find_cnf_mismatch(&decl_spec, &clean_cnf).is_none());

    // Inject fault: drop the implicit frame conjunct appended by `xry_parser`.
    let orig_eff = parsed_xry.actions[0].effect.clone();
    match orig_eff {
        BoolAst::And(parts) if parts.len() == 2 => {
            parsed_xry.actions[0].effect = parts[0].clone();
        }
        other => panic!("expected framed effect And([eff, frame]), got {other:?}"),
    }
    let faulty_cnf = build_safety(&parsed_xry, 1, true, false).expect("build faulty CNF");

    let mismatch = find_cnf_mismatch(&decl_spec, &faulty_cnf)
        .expect("missing-frame fault MUST be caught on a concrete state pair");
    let (s0, s1, sem_v, cnf_v) = mismatch;
    assert_eq!(s0, vec![false, false]);
    assert_eq!(s1, vec![true, true]);
    assert!(!sem_v, "clean framed semantics forbids b flipping to true");
    assert!(cnf_v, "unframed CNF spuriously allows b flipping to true");
}

#[test]
fn fault_drop_init_is_caught() {
    let schema = load_protocol_schema();
    let src = r#"
var a
var b
init not a and not b
action flip_a: not a => next.a
forbid a and b
mode bmc
steps 1
"#;
    let (decl_spec, mut parsed_xry, clean_cnf, _) = compile_decl_both_paths(&schema, src);
    assert!(find_cnf_mismatch(&decl_spec, &clean_cnf).is_none());

    // Inject fault: drop initial conditions.
    parsed_xry.inits.clear();
    let faulty_cnf = build_safety(&parsed_xry, 1, true, false).expect("build faulty CNF");

    let mismatch = find_cnf_mismatch(&decl_spec, &faulty_cnf)
        .expect("drop-init fault MUST be caught on a concrete state pair");
    let (s0, s1, sem_v, cnf_v) = mismatch;
    assert_eq!(s0, vec![false, true]);
    assert_eq!(s1, vec![true, true]);
    assert!(!sem_v);
    assert!(cnf_v);
}

#[test]
fn fault_negate_forbid_is_caught() {
    let schema = load_protocol_schema();
    let src = r#"
var a
var b
init not a and not b
action flip_a: not a => next.a
forbid a and b
mode bmc
steps 1
"#;
    let (decl_spec, mut parsed_xry, clean_cnf, _) = compile_decl_both_paths(&schema, src);
    assert!(find_cnf_mismatch(&decl_spec, &clean_cnf).is_none());

    // Inject fault: negate safety `forbid`.
    parsed_xry.forbids[0] = BoolAst::Not(Box::new(parsed_xry.forbids[0].clone()));
    let faulty_cnf = build_safety(&parsed_xry, 1, true, false).expect("build faulty CNF");

    let mismatch = find_cnf_mismatch(&decl_spec, &faulty_cnf)
        .expect("negate-forbid fault MUST be caught on a concrete state pair");
    let (s0, s1, sem_v, cnf_v) = mismatch;
    assert_eq!(s0, vec![false, false]);
    assert_eq!(s1, vec![true, false]);
    assert!(!sem_v);
    assert!(cnf_v);
}

#[test]
fn fault_drop_onehot_at_least_one_is_caught() {
    let schema = load_protocol_schema();
    let src = r#"
var a
var b
init not a and not b
action flip_a: not a => next.a
action flip_b: not b => next.b
forbid a and b
mode bmc
steps 1
"#;
    let (decl_spec, _parsed_xry, clean_cnf, _) = compile_decl_both_paths(&schema, src);
    assert!(find_cnf_mismatch(&decl_spec, &clean_cnf).is_none());

    // Inject fault directly into CNF: drop the at-least-one action selector clause `[5, 6]`,
    // allowing both action selectors to be false so neither transition nor frame is enforced.
    let mut faulty_cnf = clean_cnf.clone();
    let before = faulty_cnf.clauses.len();
    faulty_cnf.clauses.retain(|cl| cl != &[5, 6]);
    assert_eq!(faulty_cnf.clauses.len(), before - 1);

    let mismatch = find_cnf_mismatch(&decl_spec, &faulty_cnf)
        .expect("dropped at-least-one selector clause MUST be caught");
    let (s0, s1, sem_v, cnf_v) = mismatch;
    assert_eq!(s0, vec![false, false]);
    assert_eq!(s1, vec![true, true]);
    assert!(!sem_v);
    assert!(cnf_v);
}

// Fix every state atom and existentially quantify only the selectors and auxiliaries.
fn trace_extends(cnf: &CompiledCnf, bits: usize) -> bool {
    let mut assign = vec![None; cnf.num_vars + 1];
    for (i, slot) in assign[1..=(cnf.steps + 1) * cnf.num_atoms]
        .iter_mut()
        .enumerate()
    {
        *slot = Some(bits & (1 << i) != 0);
    }
    dpll_sat(&cnf.clauses, &mut assign)
}

#[test]
fn bounded_bool_traces_and_shifted_bad_time() {
    let schema = load_protocol_schema();
    for allow_hold in [false, true] {
        let hold = if allow_hold {
            "action hold: a => true\n"
        } else {
            ""
        };
        for (k, initial_a) in (0..=4).flat_map(|k| [(k, false), (k, true)]) {
            let init = if initial_a { "a" } else { "not a" };
            let source = format!(
                "var a\nvar b\ninit {init}\nassume not b\n\
             action up: not a => next.a\naction down: a => not next.a\n\
             action spoil: true => next.b\naction restore: b => not next.b\n\
             {hold}forbid a\nmode bmc\nsteps {k}\n"
            );
            let decl = parse_declarative_spec(&schema, &source, &ParseOptions::default()).unwrap();
            let spec = parse_xry_spec(&emit_xry(&decl)).unwrap();
            let cnf = build_safety(&spec, k, true, false).unwrap();
            assert_eq!(cnf.num_atoms, 2);
            let mut earlier = Vec::new();
            for t in 0..k {
                let mut shifted = cnf.clone();
                let end = shifted.clauses.len();
                let bad = shifted.clauses[end - 1][0];
                let clause = &mut shifted.clauses[end - 2];
                assert_eq!(clause, &[-bad, (2 * k + 1) as i32]);
                clause[1] = (2 * t + 1) as i32;
                earlier.push((t, shifted, false));
            }
            for bits in 0..1 << (2 * (k + 1)) {
                // With b false, a must toggle unless hold preserves a true bit.
                let expected = (bits & 1 != 0) == initial_a
                    && (0..=k).all(|t| bits & (2 << (2 * t)) == 0)
                    && (0..k).all(|t| {
                        let a = bits & (1 << (2 * t)) != 0;
                        let next = bits & (1 << (2 * t + 2)) != 0;
                        a != next || (allow_hold && a)
                    })
                    && bits & (1 << (2 * k)) != 0;
                assert_eq!(trace_extends(&cnf, bits), expected, "k={k} bits={bits:b}");
                for (_, shifted, detected) in &mut earlier {
                    *detected |= trace_extends(shifted, bits) != expected;
                }
            }
            for (t, _, detected) in earlier {
                // Even shifts are equivalent for a strict toggle. The hold model
                // must expose every misplaced final observation.
                assert_eq!(
                    detected,
                    allow_hold || (k - t) % 2 == 1,
                    "shift {k} to {t}, init={initial_a} hold={allow_hold}"
                );
            }
        }
    }
}

#[test]
fn finite_codes_bounds_and_missing_range_constraints() {
    let schema = load_protocol_schema();
    for (decl, labels) in [
        ("enum x = solo", vec!["solo"]),
        ("enum x = red | green | blue", vec!["red", "green", "blue"]),
        ("int x -2..-2", vec!["-2"]),
        ("int x -2..1", vec!["-2", "-1", "0", "1"]),
    ] {
        let width = labels.len();
        for chosen in 0..=width {
            // The unconditional query isolates domain validity from equality lowering.
            let property = labels
                .get(chosen)
                .map_or("true".into(), |s| format!("x == {s}"));
            let source = format!(
                "{decl}\naction idle: true => true\nforbid {property}\nmode bmc\nsteps 0\n"
            );
            let ir = parse_declarative_spec(&schema, &source, &ParseOptions::default()).unwrap();
            let mut spec = parse_xry_spec(&emit_xry(&ir)).unwrap();
            let clean = build_safety(&spec, 0, true, false).unwrap();
            assert_eq!(clean.num_atoms, width);
            for bits in 0usize..1 << width {
                let expected = bits.is_power_of_two() && (chosen == width || bits == 1 << chosen);
                assert_eq!(
                    trace_extends(&clean, bits),
                    expected,
                    "{decl} {property} {bits:b}"
                );
            }
            if chosen == width {
                // Drop the at-least-one rule alone, then the pairwise exclusions alone.
                let at_least_one = spec.rules.remove(0);
                let missing = build_safety(&spec, 0, true, false).unwrap();
                assert!(trace_extends(&missing, 0));
                if width > 1 {
                    spec.rules = vec![at_least_one];
                    let missing = build_safety(&spec, 0, true, false).unwrap();
                    assert!(trace_extends(&missing, 0b11));
                }
            }
        }
    }
}

// An idle action would copy valid bits and conceal missing constraints.
// Use havoc to exercise changes to both fields at every step.
#[test]
fn finite_blocks_at_each_time() {
    let schema = load_protocol_schema();
    let source = "enum color = red | green | blue\nint level -1..0\n\
                  action choose: havoc color, level\nforbid true\nmode bmc\nsteps 2\n";
    let ir = parse_declarative_spec(&schema, source, &ParseOptions::default()).unwrap();
    let mut spec = parse_xry_spec(&emit_xry(&ir)).unwrap();
    // The DSL lowers havoc into equality disjunctions that can also enforce
    // nonempty next-state codes. Isolate the domain clauses for mutation tests.
    let full = build_safety(&spec, 2, true, false).unwrap();
    spec.actions.clear();
    let clean = build_safety(&spec, 2, true, false).unwrap();
    assert_eq!(clean.num_atoms, 5);
    // emit_xry groups the two integer atoms before the three enum atoms.
    let valid = 0b00101_00101_00101usize;
    // A spurious cross-field exclusion can pass every single-field probe.
    // Reject a mutant forbidding level=0 and color=green together at time 1.
    let mut coupled = clean.clone();
    coupled.clauses.push(vec![-7, -9]);

    for bits in 0usize..1 << 15 {
        let legal = (0..=2).all(|t| {
            let block = bits >> (5 * t);
            (block & 0b00011).is_power_of_two() && (block & 0b11100).is_power_of_two()
        });
        for cnf in [&full, &clean] {
            assert_eq!(trace_extends(cnf, bits), legal, "bits={bits:015b}");
        }
        if legal {
            let middle = (bits >> 5) & 0b11111;
            assert_eq!(trace_extends(&coupled, bits), middle != 0b01010);
        }
    }
    for t in 0..=2 {
        for (offset, width) in [(0, 2), (2, 3)] {
            let start = t * 5 + offset;
            let others = valid & !(((1 << width) - 1) << start);
            let first = start as i32 + 1;
            let positive = (first..first + width).collect::<Vec<_>>();
            for (clause, invalid) in [(positive, 0), (vec![-first, -first - 1], 3)] {
                let mut mutant = clean.clone();
                mutant.clauses.retain(|c| c != &clause);
                assert_eq!(mutant.clauses.len() + 1, clean.clauses.len());
                assert!(
                    trace_extends(&mutant, others | (invalid << start)),
                    "missing clause {clause:?} at t={t}"
                );
            }
        }
    }
}

#[test]
fn bounded_violation_can_end_in_deadlock() {
    let schema = load_protocol_schema();
    let source = "var done\ninit not done\naction finish: not done => next.done\n\
                  forbid done\nmode bmc\nsteps 3\n";
    let ir = parse_declarative_spec(&schema, source, &ParseOptions::default()).unwrap();
    let spec = parse_xry_spec(&emit_xry(&ir)).unwrap();
    for k in 0..=3 {
        let cnf = build_safety(&spec, k, true, false).unwrap();
        let witnesses: Vec<_> = (0..1 << (k + 1))
            .filter(|&bits| trace_extends(&cnf, bits))
            .collect();
        // The only violation is false -> true. There is no legal padding step.
        assert_eq!(witnesses, if k == 1 { vec![0b10] } else { vec![] }, "k={k}");
    }
}
