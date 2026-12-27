//! Persistent BoDD Phase A boundary for Path A (`.xry`) named sequence lowering (Issue #422).
//!
//! Physically isolated from Path B (`xiryu-decl-semantics`): depends ONLY on `xiryu-decl-ir`.

use xiryu_decl_ir::sequence_spec::SequenceDef;
use xiryu_decl_ir::{DeclError, DeclarativeSpec};

/// Contract for Path A independent `.xry` lowering of named `sequence` blocks (`[Q2]`–`[Q9]`).
///
/// Path A encodes each sequence's PC as a step-name `enum` (`seq_<len>_<name>_pc`), emits an
/// explicit `init` constraining it to `ev_at_<label1>`, and emits one `.xry` `action` line per
/// step using length-prefixed names (`sq_<len>_<name>__<label>`).
///
/// Fail-closed invariants:
/// - Empty sequence, duplicate sequence name, duplicate step label within a sequence, or a
///   colliding PC declaration already present in `spec.decls` MUST return `Err(DeclErrorKind::Spec)`.
/// - Any `next.` write to a sequence PC (in `spec` or in a step's `effect`/`modified`) MUST return
///   `Err(DeclErrorKind::Spec)`.
/// - When `!sequences.is_empty()`, `emit_xry_with_sequences` MUST NOT emit `trans false` even when
///   `spec.actions` and `spec.raw_trans` are empty (`[Q5]`).
/// - Normal `spec.actions` MUST NOT reference or modify any sequence PC in their effect, so `.xry`
///   frames all sequence PCs unchanged during normal actions (`[Q5]`).
/// - Lowering MUST be strictly invariant to `SequenceOriginMeta` (`[Q10]`).
pub trait PathASequenceLowerer {
    /// Emit `enum <pc_xry_name> = ev_at_<l1> | ... | ev_done` (`[Q2]`).
    fn lower_sequence_pc_decl(&self, seq: &SequenceDef) -> Result<String, DeclError>;

    /// Emit `init <pc_xry_name>==ev_at_<l1>` (`[Q6]`).
    fn lower_sequence_init(&self, seq: &SequenceDef) -> Result<String, DeclError>;

    /// Emit one `action <step_xry>: <guard> => <effect>` line per step in declaration order
    /// (`[Q3]`, `[Q5]`, `[Q11]`).
    ///
    /// Preconditions:
    /// - `spec.decls` holds all non-sequence variables referenced by `seq`'s guards/effects.
    /// - `spec.decls` does NOT already contain `seq.pc_domain_name()` or `seq.pc_xry_name()`.
    ///
    /// Postconditions:
    /// - Guard enforces `<pc_xry>==ev_at_<label>` (conjoined with lowered `step.guard` when not
    ///   `BoolExpr::Const(true)`).
    /// - Effect enforces `next.<pc_xry>==ev_<post_pc>` (conjoined with lowered `step.effect` when
    ///   not `BoolExpr::Const(true)`, plus Path A `sym_writes` conditional framing, container-internal
    ///   `unchanged(...)`, and havoc tautologies for `step.modified` vars lacking `next.<v>`).
    fn lower_sequence_actions(
        &self,
        spec: &DeclarativeSpec,
        seq: &SequenceDef,
    ) -> Result<Vec<String>, DeclError>;

    /// Emit a complete parseable `.xry` specification combining `spec` and `sequences`
    /// (`[Q4]`–`[Q9]`).
    ///
    /// Line order:
    /// 1. `mode` / `steps`
    /// 2. base `decls` + sequence PC `enum` decls (in sequence declaration order)
    /// 3. base `inits` + sequence PC `init` lines
    /// 4. `rule` (assumes) and `trans` (raw_trans)
    /// 5. base `action` lines + sequence step `action` lines (in sequence order, step order)
    /// 6. `forbid`, `eventually`, `always_eventually`, `fair`, `weak_fair`, `strong_fair`
    ///
    /// Output MUST end with `\n`.
    fn emit_xry_with_sequences(
        &self,
        spec: &DeclarativeSpec,
        sequences: &[SequenceDef],
    ) -> Result<String, DeclError>;
}

pub mod conformance {
    use std::collections::HashMap;

    use xiryu_decl_ir::sequence_spec::{SequenceDef, SequenceOriginMeta, SequenceStepDef};
    use xiryu_decl_ir::{
        ActionDef, BoolExpr, DeclErrorKind, DeclarativeSpec, FairItem, VarDecl, VarKind, VarValues,
    };

    use super::PathASequenceLowerer;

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

    /// Oracle: `[Q2]`/`[Q6]` Path A emits exact step-name enum PC declaration and initial constraint.
    pub fn contract_pc_decl_and_init<L: PathASequenceLowerer>(lowerer: &L) {
        let seq = SequenceDef {
            name: "tx".to_string(),
            steps: vec![
                set_flag_step("prepare", "p", "var_p"),
                set_flag_step("commit", "c", "var_c"),
            ],
            origin: SequenceOriginMeta::default(),
        };
        assert_eq!(
            lowerer.lower_sequence_pc_decl(&seq).expect("pc decl"),
            "enum seq_2_tx_pc = ev_at_prepare | ev_at_commit | ev_done"
        );
        assert_eq!(
            lowerer.lower_sequence_init(&seq).expect("pc init"),
            "init seq_2_tx_pc==ev_at_prepare"
        );
    }

    /// Oracle: `[Q3]`/`[Q5]` Path A lowers step actions with PC pre/post guards and step-name stability.
    pub fn contract_sequence_actions_pc_transitions<L: PathASequenceLowerer>(lowerer: &L) {
        let spec = make_spec("bmc", vec![bool_var("p", "var_p"), bool_var("c", "var_c")]);
        let seq = SequenceDef {
            name: "tx".to_string(),
            steps: vec![
                set_flag_step("prepare", "p", "var_p"),
                SequenceStepDef {
                    label: "commit".to_string(),
                    guard: BoolExpr::BoolRef {
                        name: "p".to_string(),
                        positive: true,
                        is_next: false,
                    },
                    effect: BoolExpr::BoolRef {
                        name: "c".to_string(),
                        positive: true,
                        is_next: true,
                    },
                    modified: vec!["var_c".to_string()],
                    sym_writes: Vec::new(),
                    origin: SequenceOriginMeta::default(),
                },
            ],
            origin: SequenceOriginMeta::default(),
        };
        let lines = lowerer
            .lower_sequence_actions(&spec, &seq)
            .expect("lower step actions");
        assert_eq!(lines.len(), 2);
        assert!(
            lines[0].starts_with("action sq_2_tx__prepare:"),
            "unexpected line[0]: {}",
            lines[0]
        );
        assert!(lines[0].contains("seq_2_tx_pc==ev_at_prepare"), "{}", lines[0]);
        assert!(lines[0].contains("next.seq_2_tx_pc==ev_at_commit"), "{}", lines[0]);
        assert!(lines[0].contains("next.var_p"), "{}", lines[0]);

        assert!(
            lines[1].starts_with("action sq_2_tx__commit:"),
            "unexpected line[1]: {}",
            lines[1]
        );
        assert!(lines[1].contains("seq_2_tx_pc==ev_at_commit"), "{}", lines[1]);
        assert!(lines[1].contains("var_p"), "{}", lines[1]);
        assert!(lines[1].contains("next.seq_2_tx_pc==ev_done"), "{}", lines[1]);
        assert!(lines[1].contains("next.var_c"), "{}", lines[1]);
    }

    /// Oracle: `[Q5]`/`[Q9]` full `.xry` emission with no base actions MUST NOT emit `trans false`,
    /// resolves `<name>.pc` in properties/fairness, and ends with newline.
    pub fn contract_emit_xry_with_sequences_no_trans_false_and_pc_ref<L: PathASequenceLowerer>(
        lowerer: &L,
    ) {
        let mut spec = make_spec("ltl", vec![bool_var("p", "var_p")]);
        spec.inits.push(BoolExpr::BoolRef {
            name: "p".to_string(),
            positive: false,
            is_next: false,
        });
        spec.eventuallies.push(BoolExpr::EnumEq {
            var: "tx.pc".to_string(),
            value: "done".to_string(),
            positive: true,
            is_next: false,
        });
        spec.fairs.push(FairItem::Action("sq_2_tx__prepare".to_string()));
        let seq = SequenceDef {
            name: "tx".to_string(),
            steps: vec![set_flag_step("prepare", "p", "var_p")],
            origin: SequenceOriginMeta::default(),
        };
        let xry = lowerer
            .emit_xry_with_sequences(&spec, &[seq])
            .expect("emit xry with sequences");
        assert!(xry.ends_with('\n'));
        assert!(!xry.contains("\ntrans false\n"), "must not emit trans false:\n{xry}");
        assert!(xry.contains("enum seq_2_tx_pc = ev_at_prepare | ev_done"), "{xry}");
        assert!(xry.contains("init seq_2_tx_pc==ev_at_prepare"), "{xry}");
        assert!(xry.contains("action sq_2_tx__prepare:"), "{xry}");
        assert!(xry.contains("eventually seq_2_tx_pc==ev_done"), "{xry}");
        assert!(xry.contains("fair sq_2_tx__prepare"), "{xry}");
    }

    /// Oracle: `[Q5]`/`[Q10]` `SequenceOriginMeta` does not alter emitted `.xry`, and normal actions
    /// interleave alongside sequence steps.
    pub fn contract_emit_xry_metadata_invariance_and_interleaving<L: PathASequenceLowerer>(
        lowerer: &L,
    ) {
        let mut spec = make_spec("bmc", vec![bool_var("p", "var_p"), bool_var("ext", "var_ext")]);
        spec.actions.push(ActionDef {
            xry_name: "act_toggle".to_string(),
            label: "toggle".to_string(),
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
        let seq_plain = SequenceDef {
            name: "s".to_string(),
            steps: vec![set_flag_step("go", "p", "var_p")],
            origin: SequenceOriginMeta::default(),
        };
        let mut seq_meta = seq_plain.clone();
        seq_meta.origin = SequenceOriginMeta {
            source_file: Some("flow.dsl".to_string()),
            source_line: Some(7),
            group_id: Some("sequence:s".to_string()),
            synthetic_role: Some("synthetic".to_string()),
            frontend_origin: Some("gen_v1".to_string()),
        };

        let a = lowerer
            .emit_xry_with_sequences(&spec, &[seq_plain])
            .expect("plain emit");
        let b = lowerer
            .emit_xry_with_sequences(&spec, &[seq_meta])
            .expect("meta emit");
        assert_eq!(a, b, "metadata must not alter Path A .xry semantics");
        assert!(a.contains("action act_toggle:"), "{a}");
        assert!(a.contains("action sq_1_s__go:"), "{a}");
    }

    /// Oracle: `[Q4]`/`[Q7]`/`[Q8]` empty sequence, duplicate sequence, duplicate step, colliding PC
    /// decl, and `next.` write to PC fail closed with `DeclErrorKind::Spec`.
    pub fn contract_emit_xry_fail_closed<L: PathASequenceLowerer>(lowerer: &L) {
        let empty = SequenceDef {
            name: "empty".to_string(),
            steps: Vec::new(),
            origin: SequenceOriginMeta::default(),
        };
        assert_eq!(
            lowerer.lower_sequence_pc_decl(&empty).expect_err("empty pc decl").kind,
            DeclErrorKind::Spec
        );
        assert_eq!(
            lowerer.lower_sequence_init(&empty).expect_err("empty init").kind,
            DeclErrorKind::Spec
        );

        let spec = make_spec("bmc", vec![bool_var("p", "var_p")]);
        let seq_ok = SequenceDef {
            name: "s".to_string(),
            steps: vec![set_flag_step("a", "p", "var_p")],
            origin: SequenceOriginMeta::default(),
        };
        assert_eq!(
            lowerer
                .emit_xry_with_sequences(&spec, &[seq_ok.clone(), seq_ok.clone()])
                .expect_err("dup seq")
                .kind,
            DeclErrorKind::Spec
        );

        let dup_step = SequenceDef {
            name: "s".to_string(),
            steps: vec![
                set_flag_step("a", "p", "var_p"),
                set_flag_step("a", "p", "var_p"),
            ],
            origin: SequenceOriginMeta::default(),
        };
        assert_eq!(
            lowerer
                .emit_xry_with_sequences(&spec, &[dup_step])
                .expect_err("dup step")
                .kind,
            DeclErrorKind::Spec
        );

        let colliding_spec = make_spec(
            "bmc",
            vec![
                bool_var("p", "var_p"),
                VarDecl {
                    domain_name: "s.pc".to_string(),
                    xry_name: "seq_1_s_pc".to_string(),
                    kind: VarKind::Enum,
                    values: VarValues::Strings(vec!["at_a".to_string(), "done".to_string()]),
                    xry_values: VarValues::Strings(vec![
                        "ev_at_a".to_string(),
                        "ev_done".to_string(),
                    ]),
                    is_internal: false,
                    is_container_internal: false,
                    display_name: Some("s.pc".to_string()),
                },
            ],
        );
        assert_eq!(
            lowerer
                .emit_xry_with_sequences(&colliding_spec, &[seq_ok])
                .expect_err("colliding PC decl")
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
                .emit_xry_with_sequences(&spec, &[bad_next])
                .expect_err("next.s.pc write")
                .kind,
            DeclErrorKind::Spec
        );
    }
}
