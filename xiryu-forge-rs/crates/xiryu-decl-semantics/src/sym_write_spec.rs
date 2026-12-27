//! Persistent BoDD Phase A boundary for Path B (`SemExpr`) symbolic-write framing (Issue #399).
//!
//! Physically isolated from Path A (`xiryu-decl-xry`): depends ONLY on `xiryu-decl-ir`.

use xiryu_decl_ir::{DeclError, DeclarativeSpec, SymWriteTarget};

use crate::SemExpr;

/// Contract for Path B conjunctive per-cell conditional framing (`[Q2]`, `[Q5]`).
///
/// Independently from Path A's disjunctive-over-tuples encoding:
/// - Enforce total `frame_term_count()` across `targets` `<= MAX_SYM_WRITE_FRAME_TERMS`
///   (checked/saturating arithmetic); otherwise return `Err(DeclErrorKind::Limit)`.
/// - For each `SymWriteTarget`:
///   - If `unique_cells.len() <= 1`, emit nothing for that target.
///   - Otherwise, emit a conjunctive formula over each distinct cell `c` in `unique_cells`
///     enforcing: whenever NONE of the index tuples `k` with `target.cells[k] == c` holds in
///     the current state, `unchanged(c)` holds.
///     Equivalently:
///     `⋀_{c in unique_cells} (⋁_{k: target.cells[k] == c} (⋀_i Cur(axis_i, val_{k,i})) ∨ unchanged(c))`
///   - The top-level formula for a multi-cell target must NOT be a single disjunctive
///     `SemExpr::Or(_)`.
pub trait PathBSymWriteLowerer {
    fn lower_action_sym_frames(
        &self,
        spec: &DeclarativeSpec,
        targets: &[SymWriteTarget],
    ) -> Result<Vec<SemExpr>, DeclError>;
}

pub mod conformance {
    use std::collections::HashMap;

    use xiryu_decl_ir::{
        DeclErrorKind, DeclarativeSpec, SymIndexAxis, SymIndexVal, SymWriteTarget, VarDecl,
        VarKind, VarValues,
    };

    use super::PathBSymWriteLowerer;
    use crate::{SemExpr, SemVal};

    fn make_spec(decls: Vec<VarDecl>) -> DeclarativeSpec {
        let mut decl_idx_by_domain = HashMap::new();
        for (i, d) in decls.iter().enumerate() {
            decl_idx_by_domain.insert(d.domain_name.clone(), i);
        }
        DeclarativeSpec {
            schema_name: "test".to_string(),
            mode: "bmc".to_string(),
            steps: 1,
            decls,
            decl_idx_by_domain,
            pools: HashMap::new(),
            queues: HashMap::new(),
            bags: HashMap::new(),
            maps: HashMap::new(),
            structs: HashMap::new(),
            states: Vec::new(),
            initial_state: None,
            roles: Vec::new(),
            users: Vec::new(),
            records: Vec::new(),
            inits: Vec::new(),
            assumes: Vec::new(),
            raw_trans: Vec::new(),
            actions: Vec::new(),
            sequences: Vec::new(),
            forbids: Vec::new(),
            eventuallies: Vec::new(),
            always_eventuallies: Vec::new(),
            fairs: Vec::new(),
            weak_fairs: Vec::new(),
            strong_fairs: Vec::new(),
            used_macros: Vec::new(),
            used_expr_macros: Vec::new(),
            used_effect_macros: Vec::new(),
            used_step_macros: Vec::new(),
        }
    }

    fn enum_decl(domain: &str, xry: &str, vals: &[&str]) -> VarDecl {
        VarDecl {
            domain_name: domain.to_string(),
            xry_name: xry.to_string(),
            kind: VarKind::Enum,
            values: VarValues::Strings(vals.iter().map(|s| (*s).to_string()).collect()),
            xry_values: VarValues::Strings(vals.iter().map(|s| format!("ev_{s}")).collect()),
            is_internal: false,
            is_container_internal: false,
            display_name: None,
        }
    }

    fn int_decl(domain: &str, xry: &str, lo: i64, hi: i64) -> VarDecl {
        VarDecl {
            domain_name: domain.to_string(),
            xry_name: xry.to_string(),
            kind: VarKind::Int,
            values: VarValues::Ints((lo..=hi).collect()),
            xry_values: VarValues::Ints((lo..=hi).collect()),
            is_internal: false,
            is_container_internal: false,
            display_name: None,
        }
    }

    fn bool_cell(domain: &str, xry: &str) -> VarDecl {
        VarDecl {
            domain_name: domain.to_string(),
            xry_name: xry.to_string(),
            kind: VarKind::Var,
            values: VarValues::Empty,
            xry_values: VarValues::Empty,
            is_internal: true,
            is_container_internal: false,
            display_name: None,
        }
    }

    fn eval_sem_expr(
        e: &SemExpr,
        cur_env: &HashMap<&str, SemVal>,
        next_env: &HashMap<&str, SemVal>,
    ) -> bool {
        match e {
            SemExpr::Const(b) => *b,
            SemExpr::Cur(k, v) => cur_env.get(k.as_str()) == Some(v),
            SemExpr::Next(k, v) => next_env.get(k.as_str()) == Some(v),
            SemExpr::Action(_) => panic!("unexpected Action node in frame expression"),
            SemExpr::Not(sub) => !eval_sem_expr(sub, cur_env, next_env),
            SemExpr::And(items) => items.iter().all(|it| eval_sem_expr(it, cur_env, next_env)),
            SemExpr::Or(items) => items.iter().any(|it| eval_sem_expr(it, cur_env, next_env)),
        }
    }

    /// Oracle: `[Q2]` exhaustive truth-table check for 3-key enum map;
    /// holds iff every non-selected cell satisfies `next == pre` and the selected cell is unconstrained.
    pub fn contract_conjunctive_frame_enum_map<L: PathBSymWriteLowerer>(lowerer: &L) {
        let spec = make_spec(vec![
            enum_decl("x", "enm_x", &["alice", "bob", "carol"]),
            bool_cell("m__k0", "mp_0_k0"),
            bool_cell("m__k1", "mp_0_k1"),
            bool_cell("m__k2", "mp_0_k2"),
        ]);
        let target = SymWriteTarget {
            display: "m[x]".to_string(),
            axes: vec![SymIndexAxis {
                var: "x".to_string(),
                values: vec![
                    SymIndexVal::Enum("alice".to_string()),
                    SymIndexVal::Enum("bob".to_string()),
                    SymIndexVal::Enum("carol".to_string()),
                ],
            }],
            cells: vec!["m__k0".to_string(), "m__k1".to_string(), "m__k2".to_string()],
        };
        let frames = lowerer
            .lower_action_sym_frames(&spec, &[target])
            .expect("3-key enum map frame must succeed");
        assert_eq!(frames.len(), 1);
        assert!(
            !matches!(frames[0], SemExpr::Or(_)),
            "Path B frame must be conjunctive over cells, not a top-level Or"
        );
        let cell_names = ["mp_0_k0", "mp_0_k1", "mp_0_k2"];
        let evs = ["ev_alice", "ev_bob", "ev_carol"];
        for (sel, ev) in evs.iter().enumerate() {
            for pre in 0u8..8 {
                for post in 0u8..8 {
                    let mut cur = HashMap::new();
                    let mut nxt = HashMap::new();
                    cur.insert("enm_x", SemVal::Str((*ev).to_string()));
                    for (ci, cn) in cell_names.iter().enumerate() {
                        cur.insert(*cn, SemVal::Bool((pre >> ci) & 1 != 0));
                        nxt.insert(*cn, SemVal::Bool((post >> ci) & 1 != 0));
                    }
                    let expected = (0..3)
                        .all(|ci| ci == sel || ((pre >> ci) & 1) == ((post >> ci) & 1));
                    let actual = eval_sem_expr(&frames[0], &cur, &nxt);
                    assert_eq!(
                        actual, expected,
                        "mismatch for sel={sel}, pre={pre:#05b}, post={post:#05b}"
                    );
                }
            }
        }
    }

    /// Oracle: `[Q2]` single-cell target emits no frame expressions.
    pub fn contract_conjunctive_frame_single_cell_noop<L: PathBSymWriteLowerer>(lowerer: &L) {
        let spec = make_spec(vec![
            enum_decl("x", "enm_x", &["only"]),
            bool_cell("m__k0", "mp_0_k0"),
        ]);
        let target = SymWriteTarget {
            display: "m[x]".to_string(),
            axes: vec![SymIndexAxis {
                var: "x".to_string(),
                values: vec![SymIndexVal::Enum("only".to_string())],
            }],
            cells: vec!["m__k0".to_string()],
        };
        let frames = lowerer
            .lower_action_sym_frames(&spec, &[target])
            .expect("single-cell noop must succeed");
        assert!(frames.is_empty());
    }

    /// Oracle: `[Q2]` exhaustive truth-table check over 2x2 `(enum, int)` axes.
    pub fn contract_conjunctive_frame_multi_axis_int_enum<L: PathBSymWriteLowerer>(lowerer: &L) {
        let spec = make_spec(vec![
            enum_decl("x", "enm_x", &["a", "b"]),
            int_decl("i", "int_i", 0, 1),
            bool_cell("m__0_0", "mp_0_0"),
            bool_cell("m__0_1", "mp_0_1"),
            bool_cell("m__1_0", "mp_1_0"),
            bool_cell("m__1_1", "mp_1_1"),
        ]);
        let target = SymWriteTarget {
            display: "m[x, i]".to_string(),
            axes: vec![
                SymIndexAxis {
                    var: "x".to_string(),
                    values: vec![
                        SymIndexVal::Enum("a".to_string()),
                        SymIndexVal::Enum("b".to_string()),
                    ],
                },
                SymIndexAxis {
                    var: "i".to_string(),
                    values: vec![SymIndexVal::Int(0), SymIndexVal::Int(1)],
                },
            ],
            cells: vec![
                "m__0_0".to_string(),
                "m__0_1".to_string(),
                "m__1_0".to_string(),
                "m__1_1".to_string(),
            ],
        };
        let frames = lowerer
            .lower_action_sym_frames(&spec, &[target])
            .expect("2x2 frame must succeed");
        assert_eq!(frames.len(), 1);
        assert!(
            !matches!(frames[0], SemExpr::Or(_)),
            "Path B frame must be conjunctive over cells, not a top-level Or"
        );
        let cell_names = ["mp_0_0", "mp_0_1", "mp_1_0", "mp_1_1"];
        let pairs = [("ev_a", 0i64), ("ev_a", 1), ("ev_b", 0), ("ev_b", 1)];
        for (sel, (ev, iv)) in pairs.iter().enumerate() {
            for pre in 0u8..16 {
                for post in 0u8..16 {
                    let mut cur = HashMap::new();
                    let mut nxt = HashMap::new();
                    cur.insert("enm_x", SemVal::Str((*ev).to_string()));
                    cur.insert("int_i", SemVal::Int(*iv));
                    for (ci, cn) in cell_names.iter().enumerate() {
                        cur.insert(*cn, SemVal::Bool((pre >> ci) & 1 != 0));
                        nxt.insert(*cn, SemVal::Bool((post >> ci) & 1 != 0));
                    }
                    let expected = (0..4)
                        .all(|ci| ci == sel || ((pre >> ci) & 1) == ((post >> ci) & 1));
                    let actual = eval_sem_expr(&frames[0], &cur, &nxt);
                    assert_eq!(
                        actual, expected,
                        "mismatch for sel={sel}, pre={pre:#06b}, post={post:#06b}"
                    );
                }
            }
        }
    }

    /// Oracle: `[Q5]` 65-cell target (65 * 64 = 4160 > MAX_SYM_WRITE_FRAME_TERMS) returns `DeclErrorKind::Limit`.
    pub fn contract_conjunctive_frame_budget_limit<L: PathBSymWriteLowerer>(lowerer: &L) {
        let mut decls = vec![int_decl("i", "int_i", 0, 64)];
        let mut cells = Vec::with_capacity(65);
        for k in 0..65 {
            let dn = format!("m__k{k}");
            decls.push(bool_cell(&dn, &format!("mp_0_k{k}")));
            cells.push(dn);
        }
        let spec = make_spec(decls);
        let target = SymWriteTarget {
            display: "m[i]".to_string(),
            axes: vec![SymIndexAxis {
                var: "i".to_string(),
                values: (0..65).map(SymIndexVal::Int).collect(),
            }],
            cells,
        };
        let err = lowerer
            .lower_action_sym_frames(&spec, &[target])
            .expect_err("65*64=4160 must exceed MAX_SYM_WRITE_FRAME_TERMS");
        assert_eq!(err.kind, DeclErrorKind::Limit);
    }
}
