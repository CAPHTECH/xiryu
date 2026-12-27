//! Persistent BoDD Phase A boundary for Path B (`SemObject`) named sequence lowering (Issue #422).
//!
//! Physically isolated from Path A (`xiryu-decl-xry`): depends ONLY on `xiryu-decl-ir`.

use xiryu_decl_ir::sequence_spec::SequenceDef;
use xiryu_decl_ir::{DeclError, DeclarativeSpec};

use crate::{SemExpr, SemObject, SemTransition, SemVar};

/// Contract for Path B independent `SemObject` lowering of named `sequence` blocks (`[Q2]`–`[Q9]`).
///
/// Independently from Path A's `.xry` emission:
/// - Builds a `SemVar` of kind `"enum"` for each sequence's PC (`seq_<len>_<name>_pc`), with
///   `label = "<name>.pc"`, `values = ["ev_at_<l1>", ..., "ev_done"]`, and
///   `value_labels = ["at_<l1>", ..., "done"]`.
/// - Constrains each sequence's initial PC to `Cur(pc_xry_name, Str("ev_at_<l1>"))`.
/// - Explicitly frames EVERY unmodified base variable AND EVERY OTHER sequence PC inside each
///   step transition's `rel`, and explicitly frames EVERY sequence PC inside each normal
///   `spec.actions` transition's `rel`.
/// - Resolves `fair` / `weak_fair` / `strong_fair` action references against BOTH base actions
///   and sequence step actions in `ltl` / `ltl_complete` modes (`[Q9]`).
/// - Fails closed with `DeclErrorKind::Spec` on empty sequences, duplicate sequence names,
///   duplicate step labels, colliding PC declarations in `spec.decls`, invalid `<name>.pc`
///   references, or `next.` writes to any sequence PC (`[Q4]`, `[Q7]`, `[Q8]`).
/// - Lowering MUST be strictly invariant to `SequenceOriginMeta` (`[Q10]`).
pub trait PathBSequenceLowerer {
    /// Build the `SemVar` for one sequence's step-name enum PC (`[Q2]`).
    fn lower_sequence_pc_var(&self, seq: &SequenceDef) -> Result<SemVar, DeclError>;

    /// Build the initial `SemExpr` constraining the PC to `ev_at_<label1>` (`[Q6]`).
    fn lower_sequence_init(&self, seq: &SequenceDef) -> Result<SemExpr, DeclError>;

    /// Build one `SemTransition` per step of `seq` in declaration order, explicitly framing all
    /// unmodified base variables in `spec.decls` and every other sequence PC in `all_sequences`
    /// (`[Q3]`, `[Q5]`, `[Q11]`).
    fn lower_sequence_transitions(
        &self,
        spec: &DeclarativeSpec,
        seq: &SequenceDef,
        all_sequences: &[SequenceDef],
    ) -> Result<Vec<SemTransition>, DeclError>;

    /// Build a complete `SemObject` combining `spec` and `sequences` (`[Q4]`–`[Q9]`).
    fn build_semantics_with_sequences(
        &self,
        spec: &DeclarativeSpec,
        sequences: &[SequenceDef],
    ) -> Result<SemObject, DeclError>;
}

pub mod conformance {
    use std::collections::HashMap;

    use xiryu_decl_ir::sequence_spec::{SequenceDef, SequenceOriginMeta, SequenceStepDef};
    use xiryu_decl_ir::{
        ActionDef, BoolExpr, DeclErrorKind, DeclarativeSpec, FairItem, VarDecl, VarKind, VarValues,
    };

    use super::PathBSequenceLowerer;
    use crate::{SemExpr, SemVal};

    fn make_spec(mode: &str, decls: Vec<VarDecl>) -> DeclarativeSpec {
        let mut decl_idx_by_domain = HashMap::new();
        for (i, d) in decls.iter().enumerate() {
            decl_idx_by_domain.insert(d.domain_name.clone(), i);
        }
        DeclarativeSpec {
            schema_name: "seq_test".to_string(),
            mode: mode.to_string(),
            steps: 2,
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

    fn bool_var(domain: &str, xry: &str) -> VarDecl {
        VarDecl {
            domain_name: domain.to_string(),
            xry_name: xry.to_string(),
            kind: VarKind::Var,
            values: VarValues::Empty,
            xry_values: VarValues::Empty,
            is_internal: false,
            is_container_internal: false,
            display_name: None,
        }
    }

    fn set_flag_step(label: &str, flag_domain: &str, flag_xry: &str) -> SequenceStepDef {
        SequenceStepDef {
            label: label.to_string(),
            guard: BoolExpr::Const(true),
            effect: BoolExpr::BoolRef {
                name: flag_domain.to_string(),
                positive: true,
                is_next: true,
            },
            modified: vec![flag_xry.to_string()],
            sym_writes: Vec::new(),
            origin: SequenceOriginMeta::default(),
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
            SemExpr::Action(_) => panic!("unexpected Action node in transition relation"),
            SemExpr::Not(sub) => !eval_sem_expr(sub, cur_env, next_env),
            SemExpr::And(items) => items.iter().all(|it| eval_sem_expr(it, cur_env, next_env)),
            SemExpr::Or(items) => items.iter().any(|it| eval_sem_expr(it, cur_env, next_env)),
        }
    }

    /// Oracle: `[Q2]`/`[Q6]` Path B builds step-name enum `SemVar` and initial `Cur` constraint.
    pub fn contract_pc_var_and_init<L: PathBSequenceLowerer>(lowerer: &L) {
        let seq = SequenceDef {
            name: "tx".to_string(),
            steps: vec![
                set_flag_step("prepare", "p", "var_p"),
                set_flag_step("commit", "c", "var_c"),
            ],
            origin: SequenceOriginMeta::default(),
        };
        let var = lowerer.lower_sequence_pc_var(&seq).expect("pc var");
        assert_eq!(var.name, "seq_2_tx_pc");
        assert_eq!(var.kind, "enum");
        assert_eq!(var.label, "tx.pc");
        assert_eq!(
            var.values,
            vec![
                SemVal::Str("ev_at_prepare".to_string()),
                SemVal::Str("ev_at_commit".to_string()),
                SemVal::Str("ev_done".to_string()),
            ]
        );
        assert_eq!(var.value_labels, vec!["at_prepare", "at_commit", "done"]);

        let init = lowerer.lower_sequence_init(&seq).expect("pc init");
        assert_eq!(
            init,
            SemExpr::Cur(
                "seq_2_tx_pc".to_string(),
                SemVal::Str("ev_at_prepare".to_string())
            )
        );
    }

    /// Oracle: `[Q5]` exhaustive truth-table check over a 2-sequence interleaving step confirms
    /// step advances own PC, sets modified var, and frames both unmodified var and other sequence PC.
    pub fn contract_step_transition_truth_table_and_framing<L: PathBSequenceLowerer>(lowerer: &L) {
        let spec = make_spec("bmc", vec![bool_var("p", "var_p"), bool_var("q", "var_q")]);
        let s1 = SequenceDef {
            name: "s1".to_string(),
            steps: vec![set_flag_step("a", "p", "var_p")],
            origin: SequenceOriginMeta::default(),
        };
        let s2 = SequenceDef {
            name: "s2".to_string(),
            steps: vec![set_flag_step("b", "q", "var_q")],
            origin: SequenceOriginMeta::default(),
        };
        let trs = lowerer
            .lower_sequence_transitions(&spec, &s1, &[s1.clone(), s2])
            .expect("lower transitions");
        assert_eq!(trs.len(), 1);
        assert_eq!(trs[0].name, "sq_2_s1__a");
        assert_eq!(trs[0].label, "s1.a");

        let s1_vals = ["ev_at_a", "ev_done"];
        let s2_vals = ["ev_at_b", "ev_done"];
        for &pc1 in &s1_vals {
            for &npc1 in &s1_vals {
                for &pc2 in &s2_vals {
                    for &npc2 in &s2_vals {
                        for p in [false, true] {
                            for np in [false, true] {
                                for q in [false, true] {
                                    for nq in [false, true] {
                                        let mut cur = HashMap::new();
                                        let mut nxt = HashMap::new();
                                        cur.insert("seq_2_s1_pc", SemVal::Str(pc1.to_string()));
                                        nxt.insert("seq_2_s1_pc", SemVal::Str(npc1.to_string()));
                                        cur.insert("seq_2_s2_pc", SemVal::Str(pc2.to_string()));
                                        nxt.insert("seq_2_s2_pc", SemVal::Str(npc2.to_string()));
                                        cur.insert("var_p", SemVal::Bool(p));
                                        nxt.insert("var_p", SemVal::Bool(np));
                                        cur.insert("var_q", SemVal::Bool(q));
                                        nxt.insert("var_q", SemVal::Bool(nq));

                                        let expected = pc1 == "ev_at_a"
                                            && npc1 == "ev_done"
                                            && np
                                            && pc2 == npc2
                                            && q == nq;
                                        let actual = eval_sem_expr(&trs[0].rel, &cur, &nxt);
                                        assert_eq!(
                                            actual, expected,
                                            "mismatch pc1={pc1}->{npc1} pc2={pc2}->{npc2} p={p}->{np} q={q}->{nq}"
                                        );
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    /// Oracle: `[Q5]`/`[Q9]` normal actions frame all sequence PCs unchanged, and `ltl` fairness
    /// resolves sequence step action names.
    pub fn contract_build_semantics_frames_pc_in_normal_action_and_ltl<L: PathBSequenceLowerer>(
        lowerer: &L,
    ) {
        let mut spec = make_spec("ltl", vec![bool_var("p", "var_p"), bool_var("ext", "var_ext")]);
        spec.actions.push(ActionDef {
            xry_name: "act_tick".to_string(),
            label: "tick".to_string(),
            guard: BoolExpr::Const(true),
            effect: BoolExpr::BoolRef {
                name: "ext".to_string(),
                positive: true,
                is_next: true,
            },
            modified: vec!["var_ext".to_string()],
            sym_writes: Vec::new(),
            is_stutter: false,
        });
        spec.eventuallies.push(BoolExpr::EnumEq {
            var: "s.pc".to_string(),
            value: "done".to_string(),
            positive: true,
            is_next: false,
        });
        spec.fairs.push(FairItem::Action("sq_1_s__go".to_string()));
        let seq = SequenceDef {
            name: "s".to_string(),
            steps: vec![set_flag_step("go", "p", "var_p")],
            origin: SequenceOriginMeta::default(),
        };

        let sem = lowerer
            .build_semantics_with_sequences(&spec, &[seq])
            .expect("build semantics");
        assert_eq!(sem.mode, "ltl");
        assert_eq!(sem.transitions.len(), 2);
        assert_eq!(sem.justices, vec![SemExpr::Action("sq_1_s__go".to_string())]);
        assert_eq!(
            sem.eventuallies,
            vec![SemExpr::Cur(
                "seq_1_s_pc".to_string(),
                SemVal::Str("ev_done".to_string())
            )]
        );

        // Normal action `act_tick` MUST reject a transition that flips `seq_1_s_pc`.
        let mut cur = HashMap::new();
        let mut nxt = HashMap::new();
        cur.insert("seq_1_s_pc", SemVal::Str("ev_at_go".to_string()));
        nxt.insert("seq_1_s_pc", SemVal::Str("ev_done".to_string()));
        cur.insert("var_p", SemVal::Bool(false));
        nxt.insert("var_p", SemVal::Bool(false));
        cur.insert("var_ext", SemVal::Bool(false));
        nxt.insert("var_ext", SemVal::Bool(true));
        assert!(
            !eval_sem_expr(&sem.transitions[0].rel, &cur, &nxt),
            "normal action must frame sequence PC unchanged"
        );
        nxt.insert("seq_1_s_pc", SemVal::Str("ev_at_go".to_string()));
        assert!(
            eval_sem_expr(&sem.transitions[0].rel, &cur, &nxt),
            "normal action must allow transition preserving sequence PC"
        );
    }

    /// Oracle: `[Q4]`/`[Q7]`/`[Q8]`/`[Q10]` metadata invariance and fail-closed `Spec` errors.
    pub fn contract_build_semantics_metadata_invariance_and_fail_closed<L: PathBSequenceLowerer>(
        lowerer: &L,
    ) {
        let spec = make_spec("bmc", vec![bool_var("p", "var_p")]);
        let plain = SequenceDef {
            name: "s".to_string(),
            steps: vec![set_flag_step("a", "p", "var_p")],
            origin: SequenceOriginMeta::default(),
        };
        let mut with_meta = plain.clone();
        with_meta.origin.group_id = Some("sequence:s".to_string());
        with_meta.origin.synthetic_role = Some("synthetic".to_string());
        assert_eq!(
            lowerer
                .build_semantics_with_sequences(&spec, &[plain.clone()])
                .expect("plain"),
            lowerer
                .build_semantics_with_sequences(&spec, &[with_meta])
                .expect("with meta")
        );

        let empty = SequenceDef {
            name: "empty".to_string(),
            steps: Vec::new(),
            origin: SequenceOriginMeta::default(),
        };
        assert_eq!(
            lowerer
                .build_semantics_with_sequences(&spec, &[empty])
                .expect_err("empty sequence")
                .kind,
            DeclErrorKind::Spec
        );
        assert_eq!(
            lowerer
                .build_semantics_with_sequences(&spec, &[plain.clone(), plain])
                .expect_err("duplicate sequence")
                .kind,
            DeclErrorKind::Spec
        );

        let bad_next = SequenceDef {
            name: "s".to_string(),
            steps: vec![SequenceStepDef {
                label: "a".to_string(),
                guard: BoolExpr::Const(true),
                effect: BoolExpr::EnumEq {
                    var: "s.pc".to_string(),
                    value: "done".to_string(),
                    positive: true,
                    is_next: true,
                },
                modified: Vec::new(),
                sym_writes: Vec::new(),
                origin: SequenceOriginMeta::default(),
            }],
            origin: SequenceOriginMeta::default(),
        };
        assert_eq!(
            lowerer
                .build_semantics_with_sequences(&spec, &[bad_next])
                .expect_err("next.s.pc write")
                .kind,
            DeclErrorKind::Spec
        );
    }
}
