//! Persistent BoDD Phase A boundary for Path A (`.xry`) symbolic-write framing (Issue #399).
//!
//! Physically isolated from Path B (`xiryu-decl-semantics`): depends ONLY on `xiryu-decl-ir`.

use xiryu_decl_ir::{DeclarativeSpec, SymWriteTarget};

/// Contract for Path A disjunctive per-tuple conditional framing (`[Q2]`).
///
/// For each `SymWriteTarget` in `targets`:
/// - Compute `unique_cells = target.unique_cells()`.
/// - If `unique_cells.len() <= 1`, emit nothing for that target.
/// - Otherwise emit ONE `.xry` disjunctive formula over all row-major tuples of `target.axes`:
///   `((g_0 and unchanged(others_0)) or (g_1 and unchanged(others_1)) or ...)`
///   where:
///   - `g_k` is the ` and `-joined axis equality guards in `target.axes` order:
///     - `SymIndexVal::Enum(ev)` -> `<xry_name>==ev_<ev>`
///     - `SymIndexVal::Int(iv)` -> `<xry_name> == <iv>`
///   - `others_k` is the `, `-joined `.xry` names of all cells in `unique_cells`
///     EXCEPT `target.cells[k]`, preserving `unique_cells` first-seen order.
pub trait PathASymWriteLowerer {
    fn lower_action_sym_frames(
        &self,
        spec: &DeclarativeSpec,
        targets: &[SymWriteTarget],
    ) -> Vec<String>;
}

pub mod conformance {
    use std::collections::HashMap;

    use xiryu_decl_ir::{
        DeclarativeSpec, SymIndexAxis, SymIndexVal, SymWriteTarget, VarDecl, VarKind, VarValues,
    };

    use super::PathASymWriteLowerer;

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

    /// Oracle: `[Q2]` 3-key enum map emits exact 3-branch disjunctive `.xry` frame with 2 `unchanged` cells each.
    pub fn contract_disjunctive_frame_enum_map<L: PathASymWriteLowerer>(lowerer: &L) {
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
        let got = lowerer.lower_action_sym_frames(&spec, &[target]);
        assert_eq!(
            got,
            vec![
                "((enm_x==ev_alice and unchanged(mp_0_k1, mp_0_k2)) \
                or (enm_x==ev_bob and unchanged(mp_0_k0, mp_0_k2)) \
                or (enm_x==ev_carol and unchanged(mp_0_k0, mp_0_k1)))"
            ]
        );
    }

    /// Oracle: `[Q2]` single-cell symbolic write target needs no conditional frame.
    pub fn contract_disjunctive_frame_single_cell_noop<L: PathASymWriteLowerer>(lowerer: &L) {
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
        assert!(lowerer.lower_action_sym_frames(&spec, &[target]).is_empty());
    }

    /// Oracle: `[Q2]` 2-axis `(enum, int)` map emits 4 row-major disjunctive branches.
    pub fn contract_disjunctive_frame_multi_axis_int_enum<L: PathASymWriteLowerer>(lowerer: &L) {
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
        let got = lowerer.lower_action_sym_frames(&spec, &[target]);
        assert_eq!(
            got,
            vec![
                "((enm_x==ev_a and int_i == 0 and unchanged(mp_0_1, mp_1_0, mp_1_1)) \
                or (enm_x==ev_a and int_i == 1 and unchanged(mp_0_0, mp_1_0, mp_1_1)) \
                or (enm_x==ev_b and int_i == 0 and unchanged(mp_0_0, mp_0_1, mp_1_1)) \
                or (enm_x==ev_b and int_i == 1 and unchanged(mp_0_0, mp_0_1, mp_1_0)))"
            ]
        );
    }

    /// Oracle: `[Q2]` diagonal write `m[x, x]` frames only the distinct diagonal cells in `target.cells`.
    pub fn contract_disjunctive_frame_diagonal_repeated_axis<L: PathASymWriteLowerer>(
        lowerer: &L,
    ) {
        let spec = make_spec(vec![
            enum_decl("x", "enm_x", &["a", "b"]),
            bool_cell("m__0_0", "mp_0_0"),
            bool_cell("m__0_1", "mp_0_1"),
            bool_cell("m__1_0", "mp_1_0"),
            bool_cell("m__1_1", "mp_1_1"),
        ]);
        let target = SymWriteTarget {
            display: "m[x, x]".to_string(),
            axes: vec![SymIndexAxis {
                var: "x".to_string(),
                values: vec![
                    SymIndexVal::Enum("a".to_string()),
                    SymIndexVal::Enum("b".to_string()),
                ],
            }],
            cells: vec!["m__0_0".to_string(), "m__1_1".to_string()],
        };
        let got = lowerer.lower_action_sym_frames(&spec, &[target]);
        assert_eq!(
            got,
            vec![
                "((enm_x==ev_a and unchanged(mp_1_1)) \
                or (enm_x==ev_b and unchanged(mp_0_0)))"
            ]
        );
    }
}
