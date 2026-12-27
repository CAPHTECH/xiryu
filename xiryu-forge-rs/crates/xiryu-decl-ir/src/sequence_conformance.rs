//! Implementation-independent conformance tests for [`SequencePlanner`] (Issue #422).
//!
//! Every assertion cites an approved decision from `[Q1]`–`[Q12]`.

use std::collections::HashSet;

use crate::ast::{
    BoolExpr, DeclErrorKind, SymIndexAxis, SymIndexVal, SymWriteTarget, VarKind, VarValues,
};
use crate::sequence_spec::{
    SequenceDef, SequenceFeatures, SequenceForbiddenConstruct, SequenceLimits, SequenceOriginMeta,
    SequencePcRef, SequencePcRefSite, SequencePlanner, SequenceStepDef, SequenceValidationInput,
    DEFAULT_MAX_SEQUENCES, DEFAULT_MAX_SEQUENCE_STEPS,
};

fn step(label: &str) -> SequenceStepDef {
    SequenceStepDef {
        label: label.to_string(),
        guard: BoolExpr::Const(true),
        effect: BoolExpr::Const(true),
        modified: Vec::new(),
        sym_writes: Vec::new(),
        origin: SequenceOriginMeta::default(),
    }
}

fn seq(name: &str, labels: &[&str]) -> SequenceDef {
    SequenceDef {
        name: name.to_string(),
        steps: labels.iter().map(|l| step(l)).collect(),
        origin: SequenceOriginMeta::default(),
    }
}

fn base_input(sequences: Vec<SequenceDef>) -> SequenceValidationInput {
    SequenceValidationInput {
        features: SequenceFeatures { sequences: true },
        limits: SequenceLimits::default(),
        existing_decl_domains: HashSet::new(),
        existing_decl_xry_names: HashSet::new(),
        existing_action_xry_names: HashSet::new(),
        existing_action_count: 0,
        known_var_xry_names: HashSet::new(),
        sequences,
        forbidden_constructs: Vec::new(),
        pc_refs: Vec::new(),
        modified_pc_refs: Vec::new(),
    }
}

/// Oracle: `[Q2]`/`[Q3]`/`[Q6]`/`[Q10]` single named sequence produces a step-name enum PC
/// (`at_prepare`, `at_commit`, `done`), length-prefixed `.xry` names, `<name>.<label>` labels,
/// and `#421`-compatible default `group_id`.
pub fn contract_plan_single_sequence_enum_pc<P: SequencePlanner>(planner: &P) {
    let mut s = seq("checkout", &["prepare", "commit"]);
    s.origin.source_file = Some("checkout.dsl".to_string());
    s.origin.source_line = Some(12);
    let plan = planner
        .validate_and_plan(&base_input(vec![s]))
        .expect("valid single sequence must succeed");

    assert_eq!(plan.pc_plans.len(), 1);
    let pc = &plan.pc_plans[0];
    assert_eq!(pc.sequence_name, "checkout");
    assert_eq!(pc.initial_value, "at_prepare");
    assert_eq!(pc.group_id, "sequence:checkout");
    assert_eq!(pc.pc_var_decl.domain_name, "checkout.pc");
    assert_eq!(pc.pc_var_decl.xry_name, "seq_8_checkout_pc");
    assert_eq!(pc.pc_var_decl.kind, VarKind::Enum);
    assert_eq!(
        pc.pc_var_decl.display_name.as_deref(),
        Some("checkout.pc")
    );
    assert_eq!(
        pc.pc_var_decl.values,
        VarValues::Strings(vec![
            "at_prepare".to_string(),
            "at_commit".to_string(),
            "done".to_string(),
        ])
    );
    assert_eq!(
        pc.pc_var_decl.xry_values,
        VarValues::Strings(vec![
            "ev_at_prepare".to_string(),
            "ev_at_commit".to_string(),
            "ev_done".to_string(),
        ])
    );

    assert_eq!(plan.step_actions.len(), 2);
    assert_eq!(plan.step_actions[0].action_label, "checkout.prepare");
    assert_eq!(
        plan.step_actions[0].action_xry_name,
        "sq_8_checkout__prepare"
    );
    assert_eq!(plan.step_actions[0].pre_pc_value, "at_prepare");
    assert_eq!(plan.step_actions[0].post_pc_value, "at_commit");
    assert_eq!(plan.step_actions[0].group_id, "sequence:checkout");

    assert_eq!(plan.step_actions[1].action_label, "checkout.commit");
    assert_eq!(
        plan.step_actions[1].action_xry_name,
        "sq_8_checkout__commit"
    );
    assert_eq!(plan.step_actions[1].pre_pc_value, "at_commit");
    assert_eq!(plan.step_actions[1].post_pc_value, "done");
}

/// Oracle: `[Q2]`/`[Q3]` inserting a step in the middle preserves all existing step PC value names
/// (`at_prepare`, `at_commit`, `done`) and step action names (`checkout.prepare`, `checkout.commit`).
pub fn contract_plan_insert_step_preserves_names<P: SequencePlanner>(planner: &P) {
    let before = planner
        .validate_and_plan(&base_input(vec![seq("checkout", &["prepare", "commit"])]))
        .expect("before plan");
    let after = planner
        .validate_and_plan(&base_input(vec![seq(
            "checkout",
            &["prepare", "reserve", "commit"],
        )]))
        .expect("after plan");

    let before_prep = &before.step_actions[0];
    let after_prep = &after.step_actions[0];
    assert_eq!(before_prep.action_label, after_prep.action_label);
    assert_eq!(before_prep.action_xry_name, after_prep.action_xry_name);
    assert_eq!(before_prep.pre_pc_value, after_prep.pre_pc_value);
    assert_eq!(after_prep.post_pc_value, "at_reserve");

    let before_commit = &before.step_actions[1];
    let after_commit = &after.step_actions[2];
    assert_eq!(before_commit.action_label, after_commit.action_label);
    assert_eq!(before_commit.action_xry_name, after_commit.action_xry_name);
    assert_eq!(before_commit.pre_pc_value, after_commit.pre_pc_value);
    assert_eq!(before_commit.post_pc_value, after_commit.post_pc_value);
}

/// Oracle: `[Q3]` length-prefixed names prevent collisions between `("a_b", "c")` and `("a", "b_c")`.
pub fn contract_plan_length_prefixed_names_no_collision<P: SequencePlanner>(planner: &P) {
    let plan = planner
        .validate_and_plan(&base_input(vec![seq("a_b", &["c"]), seq("a", &["b_c"])]))
        .expect("distinct length-prefixed sequences must succeed");
    assert_ne!(
        plan.pc_plans[0].pc_var_decl.xry_name,
        plan.pc_plans[1].pc_var_decl.xry_name
    );
    assert_ne!(
        plan.step_actions[0].action_xry_name,
        plan.step_actions[1].action_xry_name
    );
}

/// Oracle: `[Q1]` `features.sequences == false` allows empty inputs and rejects any sequence use as `Spec`.
pub fn contract_plan_feature_gate_fail_closed<P: SequencePlanner>(planner: &P) {
    let mut empty = base_input(Vec::new());
    empty.features.sequences = false;
    let plan = planner
        .validate_and_plan(&empty)
        .expect("empty sequences allowed when feature disabled");
    assert!(plan.pc_plans.is_empty());
    assert!(plan.step_actions.is_empty());

    let mut disabled = base_input(vec![seq("s", &["a"])]);
    disabled.features.sequences = false;
    let err = planner
        .validate_and_plan(&disabled)
        .expect_err("sequence with features.sequences=false must fail");
    assert_eq!(err.kind, DeclErrorKind::Spec);
}

/// Oracle: `[Q8]` empty sequence, duplicate sequence names, duplicate step labels, and invalid
/// identifiers fail closed with `DeclErrorKind::Spec`.
pub fn contract_plan_rejects_structural_spec_errors<P: SequencePlanner>(planner: &P) {
    let empty_seq = SequenceDef {
        name: "empty".to_string(),
        steps: Vec::new(),
        origin: SequenceOriginMeta::default(),
    };
    assert_eq!(
        planner
            .validate_and_plan(&base_input(vec![empty_seq]))
            .expect_err("empty sequence must fail")
            .kind,
        DeclErrorKind::Spec
    );

    assert_eq!(
        planner
            .validate_and_plan(&base_input(vec![seq("dup", &["a"]), seq("dup", &["b"])]))
            .expect_err("duplicate sequence name must fail")
            .kind,
        DeclErrorKind::Spec
    );

    assert_eq!(
        planner
            .validate_and_plan(&base_input(vec![seq("s", &["x", "x"])]))
            .expect_err("duplicate step name must fail")
            .kind,
        DeclErrorKind::Spec
    );

    assert_eq!(
        planner
            .validate_and_plan(&base_input(vec![seq("bad-name", &["a"])]))
            .expect_err("invalid sequence ident must fail")
            .kind,
        DeclErrorKind::Spec
    );

    assert_eq!(
        planner
            .validate_and_plan(&base_input(vec![seq("s", &["1bad"])]))
            .expect_err("invalid step ident must fail")
            .kind,
        DeclErrorKind::Spec
    );
}

/// Oracle: `[Q8]` nested sequences, dynamic loops, and conflicting step clauses fail closed with `Spec`.
pub fn contract_plan_rejects_forbidden_constructs<P: SequencePlanner>(planner: &P) {
    let cases = [
        SequenceForbiddenConstruct::NestedSequence {
            parent: "outer".to_string(),
            detail: "inner sequence".to_string(),
        },
        SequenceForbiddenConstruct::DynamicLoop {
            sequence: "outer".to_string(),
            step: Some("s1".to_string()),
            keyword: "while".to_string(),
        },
        SequenceForbiddenConstruct::ConflictingClause {
            sequence: "outer".to_string(),
            step: "s1".to_string(),
            detail: "set flag and clear flag".to_string(),
        },
    ];
    for fc in cases {
        let mut inp = base_input(vec![seq("outer", &["s1"])]);
        inp.forbidden_constructs.push(fc);
        let err = planner
            .validate_and_plan(&inp)
            .expect_err("forbidden construct must fail");
        assert_eq!(err.kind, DeclErrorKind::Spec);
    }
}

/// Oracle: `[Q1]`/`[Q8]` sequence count, step count, PC enum width, and total transitions enforce `Limit`.
pub fn contract_plan_enforces_limits<P: SequencePlanner>(planner: &P) {
    assert_eq!(DEFAULT_MAX_SEQUENCES, 8);
    assert_eq!(DEFAULT_MAX_SEQUENCE_STEPS, 32);

    // max_sequences exceeded
    let mut inp = base_input(vec![seq("s1", &["a"]), seq("s2", &["a"])]);
    inp.limits.max_sequences = 1;
    assert_eq!(
        planner
            .validate_and_plan(&inp)
            .expect_err("max_sequences overflow must fail")
            .kind,
        DeclErrorKind::Limit
    );

    // max_sequence_steps exceeded
    let mut inp = base_input(vec![seq("s1", &["a", "b", "c"])]);
    inp.limits.max_sequence_steps = 2;
    assert_eq!(
        planner
            .validate_and_plan(&inp)
            .expect_err("max_sequence_steps overflow must fail")
            .kind,
        DeclErrorKind::Limit
    );

    // max_enum_values exceeded by steps.len() + 1 (including `done`)
    let mut inp = base_input(vec![seq("s1", &["a", "b"])]);
    inp.limits.max_enum_values = 2;
    assert_eq!(
        planner
            .validate_and_plan(&inp)
            .expect_err("PC enum width including done must enforce max_enum_values")
            .kind,
        DeclErrorKind::Limit
    );

    // max_total_transitions exceeded
    let mut inp = base_input(vec![seq("s1", &["a", "b"])]);
    inp.existing_action_count = 3;
    inp.limits.max_total_transitions = Some(4);
    assert_eq!(
        planner
            .validate_and_plan(&inp)
            .expect_err("total transitions overflow must fail")
            .kind,
        DeclErrorKind::Limit
    );
}

/// Oracle: `[Q4]`/`[Q7]`/`[Q8]` collisions with existing decls/actions, PC modifications, and
/// invalid/next `.pc` references fail closed with `Spec`.
pub fn contract_plan_rejects_collisions_and_invalid_pc_refs<P: SequencePlanner>(planner: &P) {
    // Domain name collision
    let mut inp = base_input(vec![seq("s", &["a"])]);
    inp.existing_decl_domains.insert("s.pc".to_string());
    assert_eq!(
        planner
            .validate_and_plan(&inp)
            .expect_err("PC domain collision must fail")
            .kind,
        DeclErrorKind::Spec
    );

    // xry var collision
    let mut inp = base_input(vec![seq("s", &["a"])]);
    inp.existing_decl_xry_names.insert("seq_1_s_pc".to_string());
    assert_eq!(
        planner
            .validate_and_plan(&inp)
            .expect_err("PC xry collision must fail")
            .kind,
        DeclErrorKind::Spec
    );

    // xry action collision
    let mut inp = base_input(vec![seq("s", &["a"])]);
    inp.existing_action_xry_names
        .insert("sq_1_s__a".to_string());
    assert_eq!(
        planner
            .validate_and_plan(&inp)
            .expect_err("step action xry collision must fail")
            .kind,
        DeclErrorKind::Spec
    );

    // Direct PC in modified list
    let mut inp = base_input(vec![seq("s", &["a"])]);
    inp.modified_pc_refs.push("s.pc".to_string());
    assert_eq!(
        planner
            .validate_and_plan(&inp)
            .expect_err("modifying PC must fail")
            .kind,
        DeclErrorKind::Spec
    );

    // Unknown sequence name in pc_ref
    let mut inp = base_input(vec![seq("s", &["a"])]);
    inp.pc_refs.push((
        SequencePcRefSite::Property,
        SequencePcRef {
            sequence_name: "ghost".to_string(),
            value: "done".to_string(),
            is_next: false,
        },
    ));
    assert_eq!(
        planner
            .validate_and_plan(&inp)
            .expect_err("unknown sequence pc ref must fail")
            .kind,
        DeclErrorKind::Spec
    );

    // Unknown PC value
    let mut inp = base_input(vec![seq("s", &["a"])]);
    inp.pc_refs.push((
        SequencePcRefSite::Property,
        SequencePcRef {
            sequence_name: "s".to_string(),
            value: "at_missing".to_string(),
            is_next: false,
        },
    ));
    assert_eq!(
        planner
            .validate_and_plan(&inp)
            .expect_err("unknown PC value must fail")
            .kind,
        DeclErrorKind::Spec
    );

    // `next.` write to PC
    let mut inp = base_input(vec![seq("s", &["a"])]);
    inp.pc_refs.push((
        SequencePcRefSite::ActionEffect,
        SequencePcRef {
            sequence_name: "s".to_string(),
            value: "done".to_string(),
            is_next: true,
        },
    ));
    assert_eq!(
        planner
            .validate_and_plan(&inp)
            .expect_err("next.s.pc must fail")
            .kind,
        DeclErrorKind::Spec
    );
}

/// Oracle: `[Q8]`/`[Q11]` duplicate `modified` var, unknown `modified` var, and concrete+symbolic
/// overlap inside a step fail closed with `Spec`.
pub fn contract_plan_rejects_step_modified_conflicts<P: SequencePlanner>(planner: &P) {
    let mut s_dup = seq("s", &["a"]);
    s_dup.steps[0].modified = vec!["var_x".to_string(), "var_x".to_string()];
    let mut inp = base_input(vec![s_dup]);
    inp.known_var_xry_names.insert("var_x".to_string());
    assert_eq!(
        planner
            .validate_and_plan(&inp)
            .expect_err("duplicate modified var must fail")
            .kind,
        DeclErrorKind::Spec
    );

    let mut s_unk = seq("s", &["a"]);
    s_unk.steps[0].modified = vec!["var_missing".to_string()];
    assert_eq!(
        planner
            .validate_and_plan(&base_input(vec![s_unk]))
            .expect_err("unknown modified var must fail")
            .kind,
        DeclErrorKind::Spec
    );

    let mut s_overlap = seq("s", &["a"]);
    s_overlap.steps[0].modified = vec!["mp_0_k0".to_string()];
    s_overlap.steps[0].sym_writes.push(SymWriteTarget {
        display: "m[x]".to_string(),
        axes: vec![SymIndexAxis {
            var: "x".to_string(),
            values: vec![
                SymIndexVal::Enum("a".to_string()),
                SymIndexVal::Enum("b".to_string()),
            ],
        }],
        cells: vec!["mp_0_k0".to_string(), "mp_0_k1".to_string()],
    });
    let mut inp = base_input(vec![s_overlap]);
    inp.known_var_xry_names.insert("mp_0_k0".to_string());
    inp.known_var_xry_names.insert("mp_0_k1".to_string());
    assert_eq!(
        planner
            .validate_and_plan(&inp)
            .expect_err("concrete+sym write overlap in step must fail")
            .kind,
        DeclErrorKind::Spec
    );
}

/// Oracle: `[Q7]` `collect_and_validate_pc_refs` accepts valid pre-state `.pc` reads and rejects
/// unknown sequence names, invalid values, and `is_next: true`.
pub fn contract_collect_and_validate_pc_refs<P: SequencePlanner>(planner: &P) {
    let seqs = vec![seq("s1", &["open", "close"]), seq("s2", &["run"])];

    let valid_expr = BoolExpr::And(vec![
        BoolExpr::EnumEq {
            var: "s1.pc".to_string(),
            value: "done".to_string(),
            positive: true,
            is_next: false,
        },
        BoolExpr::EnumEq {
            var: "s2.pc".to_string(),
            value: "at_run".to_string(),
            positive: true,
            is_next: false,
        },
    ]);
    let refs = planner
        .collect_and_validate_pc_refs(&seqs, SequencePcRefSite::Property, &valid_expr)
        .expect("valid pre-state pc refs must pass");
    assert_eq!(
        refs,
        vec![
            SequencePcRef {
                sequence_name: "s1".to_string(),
                value: "done".to_string(),
                is_next: false,
            },
            SequencePcRef {
                sequence_name: "s2".to_string(),
                value: "at_run".to_string(),
                is_next: false,
            },
        ]
    );

    let bad_next = BoolExpr::EnumEq {
        var: "s1.pc".to_string(),
        value: "at_close".to_string(),
        positive: true,
        is_next: true,
    };
    assert_eq!(
        planner
            .collect_and_validate_pc_refs(&seqs, SequencePcRefSite::StepEffect, &bad_next)
            .expect_err("next.s1.pc must fail")
            .kind,
        DeclErrorKind::Spec
    );

    let bad_val = BoolExpr::EnumEq {
        var: "s1.pc".to_string(),
        value: "at_unknown".to_string(),
        positive: true,
        is_next: false,
    };
    assert_eq!(
        planner
            .collect_and_validate_pc_refs(&seqs, SequencePcRefSite::Property, &bad_val)
            .expect_err("unknown pc value must fail")
            .kind,
        DeclErrorKind::Spec
    );

    let bad_seq = BoolExpr::EnumEq {
        var: "nope.pc".to_string(),
        value: "done".to_string(),
        positive: true,
        is_next: false,
    };
    assert_eq!(
        planner
            .collect_and_validate_pc_refs(&seqs, SequencePcRefSite::Property, &bad_seq)
            .expect_err("unknown sequence name must fail")
            .kind,
        DeclErrorKind::Spec
    );
}
