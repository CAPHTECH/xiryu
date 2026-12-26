//! Implementation-independent conformance tests for [`SymWritePlanner`] (Issue #399).
//!
//! Every assertion cites an approved requirement from `[Q1]`–`[Q5]`.

use std::collections::HashMap;

use crate::ast::{
    BoolExpr, DeclErrorKind, IntExpr, SymIndexAxis, SymIndexVal, SymLookup, SymWriteTarget,
    MAX_SYM_WRITE_FRAME_TERMS,
};
use crate::sym_write_spec::{
    SymWriteClauseKind, SymWriteOrigin, SymWritePlanner, SymWriteRecord, SymWriteValidationInput,
};

fn enum_axis(var: &str, vals: &[&str]) -> SymIndexAxis {
    SymIndexAxis {
        var: var.to_string(),
        values: vals.iter().map(|v| SymIndexVal::Enum((*v).to_string())).collect(),
    }
}

fn int_axis(var: &str, lo: i64, hi: i64) -> SymIndexAxis {
    SymIndexAxis {
        var: var.to_string(),
        values: (lo..=hi).map(SymIndexVal::Int).collect(),
    }
}

fn target(display: &str, axes: Vec<SymIndexAxis>, cells: &[&str]) -> SymWriteTarget {
    SymWriteTarget {
        display: display.to_string(),
        axes,
        cells: cells.iter().map(|c| (*c).to_string()).collect(),
    }
}

fn lookup(display: &str, axes: Vec<SymIndexAxis>, cells: &[&str], is_next: bool) -> SymLookup {
    SymLookup {
        display: display.to_string(),
        axes,
        cells: cells.iter().map(|c| (*c).to_string()).collect(),
        is_next,
    }
}

fn xry_map(pairs: &[(&str, &str)]) -> HashMap<String, String> {
    pairs
        .iter()
        .map(|(k, v)| ((*k).to_string(), (*v).to_string()))
        .collect()
}

/// Oracle: `[Q2]`/`[Q3]` single scalar symbolic write produces one target and sorted modified xry names.
pub fn contract_plan_single_scalar_map<P: SymWritePlanner>(planner: &P) {
    let t = target("m[x]", vec![enum_axis("x", &["alice", "bob"])], &["m__k0", "m__k1"]);
    let input = SymWriteValidationInput {
        action_label: "w".to_string(),
        concrete_modified_cells: Vec::new(),
        writes: vec![SymWriteRecord {
            target: t.clone(),
            origin: SymWriteOrigin::DoOrArrowExpr,
        }],
        domain_to_xry: xry_map(&[("m__k1", "mp_0_k1"), ("m__k0", "mp_0_k0")]),
    };
    let plan = planner.validate_and_plan(&input).expect("single scalar map must succeed");
    assert_eq!(plan.sym_writes, vec![t]);
    assert_eq!(plan.extra_modified_xry, vec!["mp_0_k0", "mp_0_k1"]);
}

/// Oracle: `[Q3](c)` identical `(axes, cells)` writes inside `do`/`=>` deduplicate to a single target.
pub fn contract_plan_dedups_same_target_in_expr<P: SymWritePlanner>(planner: &P) {
    let t1 = target("m[x]", vec![enum_axis("x", &["a", "b"])], &["m__k0", "m__k1"]);
    let t2 = target("m[x]", vec![enum_axis("x", &["a", "b"])], &["m__k0", "m__k1"]);
    let input = SymWriteValidationInput {
        action_label: "range".to_string(),
        concrete_modified_cells: Vec::new(),
        writes: vec![
            SymWriteRecord {
                target: t1.clone(),
                origin: SymWriteOrigin::DoOrArrowExpr,
            },
            SymWriteRecord {
                target: t2,
                origin: SymWriteOrigin::DoOrArrowExpr,
            },
        ],
        domain_to_xry: xry_map(&[("m__k0", "mp_0_k0"), ("m__k1", "mp_0_k1")]),
    };
    let plan = planner.validate_and_plan(&input).expect("same target in expr must deduplicate");
    assert_eq!(plan.sym_writes, vec![t1]);
    assert_eq!(plan.extra_modified_xry, vec!["mp_0_k0", "mp_0_k1"]);
}

/// Oracle: `[Q3](d)` writes with completely disjoint cell sets (e.g., distinct record/pool fields) are allowed.
pub fn contract_plan_allows_disjoint_slices<P: SymWritePlanner>(planner: &P) {
    let t_role = target("acct[x].role", vec![enum_axis("x", &["a", "b"])], &["r0", "r1"]);
    let t_rev = target("acct[y].revoked", vec![enum_axis("y", &["a", "b"])], &["v0", "v1"]);
    let input = SymWriteValidationInput {
        action_label: "grant".to_string(),
        concrete_modified_cells: vec!["flag".to_string()],
        writes: vec![
            SymWriteRecord {
                target: t_role.clone(),
                origin: SymWriteOrigin::DoOrArrowExpr,
            },
            SymWriteRecord {
                target: t_rev.clone(),
                origin: SymWriteOrigin::StructuredClause,
            },
        ],
        domain_to_xry: xry_map(&[
            ("r0", "mp_0_k0_f0"),
            ("r1", "mp_0_k1_f0"),
            ("v0", "mp_0_k0_f1"),
            ("v1", "mp_0_k1_f1"),
        ]),
    };
    let plan = planner.validate_and_plan(&input).expect("disjoint fields must be allowed");
    assert_eq!(plan.sym_writes, vec![t_role, t_rev]);
    assert_eq!(
        plan.extra_modified_xry,
        vec!["mp_0_k0_f0", "mp_0_k0_f1", "mp_0_k1_f0", "mp_0_k1_f1"]
    );
}

/// Oracle: `[Q3](a)` overlap between a symbolic write and a concrete modified cell is rejected as `Spec`.
pub fn contract_plan_rejects_concrete_overlap<P: SymWritePlanner>(planner: &P) {
    let t = target("m[x]", vec![enum_axis("x", &["a", "b"])], &["m__k0", "m__k1"]);
    let input = SymWriteValidationInput {
        action_label: "clash".to_string(),
        concrete_modified_cells: vec!["m__k0".to_string()],
        writes: vec![SymWriteRecord {
            target: t,
            origin: SymWriteOrigin::DoOrArrowExpr,
        }],
        domain_to_xry: xry_map(&[("m__k0", "mp_0_k0"), ("m__k1", "mp_0_k1")]),
    };
    let err = planner
        .validate_and_plan(&input)
        .expect_err("concrete+symbolic overlap must fail");
    assert_eq!(err.kind, DeclErrorKind::Spec);
}

/// Oracle: `[Q3](b)` two symbolic writes with overlapping cells and distinct `(axes, cells)` are rejected as `Spec`.
pub fn contract_plan_rejects_distinct_sym_overlap<P: SymWritePlanner>(planner: &P) {
    let tx = target("m[x]", vec![enum_axis("x", &["a", "b"])], &["m__k0", "m__k1"]);
    let ty = target("m[y]", vec![enum_axis("y", &["a", "b"])], &["m__k0", "m__k1"]);
    let input = SymWriteValidationInput {
        action_label: "alias".to_string(),
        concrete_modified_cells: Vec::new(),
        writes: vec![
            SymWriteRecord {
                target: tx,
                origin: SymWriteOrigin::DoOrArrowExpr,
            },
            SymWriteRecord {
                target: ty,
                origin: SymWriteOrigin::DoOrArrowExpr,
            },
        ],
        domain_to_xry: xry_map(&[("m__k0", "mp_0_k0"), ("m__k1", "mp_0_k1")]),
    };
    let err = planner
        .validate_and_plan(&input)
        .expect_err("distinct symbolic index writes on same map must fail");
    assert_eq!(err.kind, DeclErrorKind::Spec);
}

/// Oracle: `[Q3]` overlapping writes involving `StructuredClause` or `HavocClause` are rejected as `Spec`
/// even when `(axes, cells)` are identical.
pub fn contract_plan_rejects_structured_and_havoc_overlap<P: SymWritePlanner>(planner: &P) {
    let make_t = || target("m[x]", vec![enum_axis("x", &["a", "b"])], &["m__k0", "m__k1"]);
    let pairs = [
        (SymWriteOrigin::StructuredClause, SymWriteOrigin::StructuredClause),
        (SymWriteOrigin::HavocClause, SymWriteOrigin::StructuredClause),
        (SymWriteOrigin::StructuredClause, SymWriteOrigin::DoOrArrowExpr),
        (SymWriteOrigin::HavocClause, SymWriteOrigin::DoOrArrowExpr),
        (SymWriteOrigin::HavocClause, SymWriteOrigin::HavocClause),
    ];
    for (o1, o2) in pairs {
        let input = SymWriteValidationInput {
            action_label: "dup".to_string(),
            concrete_modified_cells: Vec::new(),
            writes: vec![
                SymWriteRecord {
                    target: make_t(),
                    origin: o1,
                },
                SymWriteRecord {
                    target: make_t(),
                    origin: o2,
                },
            ],
            domain_to_xry: xry_map(&[("m__k0", "mp_0_k0"), ("m__k1", "mp_0_k1")]),
        };
        let err = planner
            .validate_and_plan(&input)
            .expect_err(&format!("overlap ({o1:?}, {o2:?}) must fail"));
        assert_eq!(err.kind, DeclErrorKind::Spec, "origin pair ({o1:?}, {o2:?})");
    }
}

/// Oracle: `[Q5]` total frame term count `cells.len() * (unique_cells - 1)` is bounded by
/// `MAX_SYM_WRITE_FRAME_TERMS` (4096): 64 cells -> 64 * 63 = 4032 passes; 65 cells -> 65 * 64 = 4160 fails with `Limit`.
pub fn contract_plan_enforces_frame_term_budget<P: SymWritePlanner>(planner: &P) {
    assert_eq!(MAX_SYM_WRITE_FRAME_TERMS, 4096);

    let make_input = |n: i64| {
        let cells: Vec<String> = (0..n).map(|i| format!("c{i}")).collect();
        let mut dmap = HashMap::new();
        for (i, c) in cells.iter().enumerate() {
            dmap.insert(c.clone(), format!("mp_0_k{i}"));
        }
        SymWriteValidationInput {
            action_label: "budget".to_string(),
            concrete_modified_cells: Vec::new(),
            writes: vec![SymWriteRecord {
                target: SymWriteTarget {
                    display: "m[i]".to_string(),
                    axes: vec![int_axis("i", 0, n - 1)],
                    cells,
                },
                origin: SymWriteOrigin::DoOrArrowExpr,
            }],
            domain_to_xry: dmap,
        }
    };

    let ok_plan = planner
        .validate_and_plan(&make_input(64))
        .expect("64 * 63 = 4032 <= 4096 must pass");
    assert_eq!(ok_plan.sym_writes[0].frame_term_count(), 4032);

    let err = planner
        .validate_and_plan(&make_input(65))
        .expect_err("65 * 64 = 4160 > 4096 must fail with Limit");
    assert_eq!(err.kind, DeclErrorKind::Limit);
}

/// Oracle: `[Q1]` `set`/`insert` emit positive `SymBoolRef { is_next: true }`;
/// `clear`/`remove` emit negated `SymBoolRef { is_next: true }`; all have empty guards.
pub fn contract_compile_set_clear_insert_remove<P: SymWritePlanner>(planner: &P) {
    let axes = vec![enum_axis("x", &["a", "b"])];
    let pre = lookup("m[x]", axes.clone(), &["m0", "m1"], false);
    let expected_next = lookup("m[x]", axes.clone(), &["m0", "m1"], true);
    let expected_target = target("m[x]", axes, &["m0", "m1"]);

    for kind in [SymWriteClauseKind::Set, SymWriteClauseKind::Insert] {
        let out = planner
            .compile_structured_clause(kind, pre.clone(), None)
            .expect(&format!("{kind:?} must succeed"));
        assert!(out.guard_parts.is_empty(), "{kind:?} guard must be empty");
        assert_eq!(
            out.eff_parts,
            vec![BoolExpr::SymBoolRef {
                lookup: expected_next.clone()
            }]
        );
        assert_eq!(out.target, expected_target);
    }

    for kind in [SymWriteClauseKind::Clear, SymWriteClauseKind::Remove] {
        let out = planner
            .compile_structured_clause(kind, pre.clone(), None)
            .expect(&format!("{kind:?} must succeed"));
        assert!(out.guard_parts.is_empty(), "{kind:?} guard must be empty");
        assert_eq!(
            out.eff_parts,
            vec![BoolExpr::Not(Box::new(BoolExpr::SymBoolRef {
                lookup: expected_next.clone()
            }))]
        );
        assert_eq!(out.target, expected_target);
    }
}

/// Oracle: `[Q1]`/`[Q4]` `inc`/`dec` emit pre-state bounds guards and +/- 1 next-state effects;
/// `reset` sets to `0` if in range else `lo`; missing bounds returns `DeclErrorKind::Spec`.
pub fn contract_compile_inc_dec_reset_with_bounds<P: SymWritePlanner>(planner: &P) {
    let axes = vec![enum_axis("x", &["a", "b"])];
    let pre = lookup("c[x]", axes.clone(), &["c0", "c1"], false);
    let next = lookup("c[x]", axes, &["c0", "c1"], true);

    let inc = planner
        .compile_structured_clause(SymWriteClauseKind::Inc, pre.clone(), Some((0, 3)))
        .expect("inc with bounds must succeed");
    assert_eq!(
        inc.guard_parts,
        vec![BoolExpr::IntCmp {
            op: "<".to_string(),
            lhs: IntExpr::SymLookup(pre.clone()),
            rhs: IntExpr::Const(3),
        }]
    );
    assert_eq!(
        inc.eff_parts,
        vec![BoolExpr::IntCmp {
            op: "==".to_string(),
            lhs: IntExpr::SymLookup(next.clone()),
            rhs: IntExpr::Bin {
                op: '+',
                lhs: Box::new(IntExpr::SymLookup(pre.clone())),
                rhs: Box::new(IntExpr::Const(1)),
            },
        }]
    );

    let dec = planner
        .compile_structured_clause(SymWriteClauseKind::Dec, pre.clone(), Some((-1, 3)))
        .expect("dec with bounds must succeed");
    assert_eq!(
        dec.guard_parts,
        vec![BoolExpr::IntCmp {
            op: ">".to_string(),
            lhs: IntExpr::SymLookup(pre.clone()),
            rhs: IntExpr::Const(-1),
        }]
    );
    assert_eq!(
        dec.eff_parts,
        vec![BoolExpr::IntCmp {
            op: "==".to_string(),
            lhs: IntExpr::SymLookup(next.clone()),
            rhs: IntExpr::Bin {
                op: '-',
                lhs: Box::new(IntExpr::SymLookup(pre.clone())),
                rhs: Box::new(IntExpr::Const(1)),
            },
        }]
    );

    let rst_zero = planner
        .compile_structured_clause(SymWriteClauseKind::Reset, pre.clone(), Some((-1, 3)))
        .expect("reset containing 0 must succeed");
    assert!(rst_zero.guard_parts.is_empty());
    assert_eq!(
        rst_zero.eff_parts,
        vec![BoolExpr::IntCmp {
            op: "==".to_string(),
            lhs: IntExpr::SymLookup(next.clone()),
            rhs: IntExpr::Const(0),
        }]
    );

    let rst_lo = planner
        .compile_structured_clause(SymWriteClauseKind::Reset, pre.clone(), Some((2, 5)))
        .expect("reset above 0 must use lo");
    assert!(rst_lo.guard_parts.is_empty());
    assert_eq!(
        rst_lo.eff_parts,
        vec![BoolExpr::IntCmp {
            op: "==".to_string(),
            lhs: IntExpr::SymLookup(next),
            rhs: IntExpr::Const(2),
        }]
    );

    for kind in [
        SymWriteClauseKind::Inc,
        SymWriteClauseKind::Dec,
        SymWriteClauseKind::Reset,
    ] {
        let err = planner
            .compile_structured_clause(kind, pre.clone(), None)
            .expect_err(&format!("{kind:?} without bounds must fail"));
        assert_eq!(err.kind, DeclErrorKind::Spec);
    }
}

/// Oracle: `[Q1]` `havoc <sym_target>` leaves selected cell unconstrained and emits only the target for framing.
pub fn contract_compile_havoc_produces_empty_guard_and_effect<P: SymWritePlanner>(planner: &P) {
    let axes = vec![enum_axis("x", &["a", "b"])];
    let pre = lookup("m[x]", axes.clone(), &["m0", "m1"], false);
    let out = planner
        .compile_structured_clause(SymWriteClauseKind::Havoc, pre, None)
        .expect("havoc must succeed");
    assert!(out.guard_parts.is_empty());
    assert!(out.eff_parts.is_empty());
    assert_eq!(out.target, target("m[x]", axes, &["m0", "m1"]));
}
