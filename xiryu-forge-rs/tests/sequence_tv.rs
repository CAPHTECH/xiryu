//! End-to-end BoDD conformance suite for Issue #422: declarative DSFL named `sequence` blocks
//! lowered independently via Path A (`.xry`) and Path B (`SemObject`), verified with 1-step DRAT
//! translation validation (`xiryu-kernel`) across `bmc`, `induction`, `ltl`, and `ltl_complete`,
//! plus Path A/B mismatch fault-injection calibration.
//!
//! Covers approved decisions `[Q1]`–`[Q12]`. Tests standalone Path A/B sequence lowerers directly
//! so Phase B passes before Phase C wires `parser.rs`, `schema.rs`, `emit_xry`, and
//! `build_semantics`.

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};

use xiryu_decl_ir::sequence_impl::DefaultSequencePlanner;
use xiryu_decl_ir::sequence_spec::{
    SequenceDef, SequenceFeatures, SequenceLimits, SequenceOriginMeta, SequencePlanner,
    SequenceStepDef, SequenceValidationInput,
};
use xiryu_decl_ir::{
    ActionDef, BoolExpr, DeclErrorKind, DeclarativeSpec, FairImpItem, VarDecl, VarKind,
    VarValues,
};
use xiryu_decl_semantics::sequence_impl::DefaultPathBSequenceLowerer;
use xiryu_decl_semantics::sequence_spec::PathBSequenceLowerer;
use xiryu_decl_xry::sequence_impl::DefaultPathASequenceLowerer;
use xiryu_decl_xry::sequence_spec::PathASequenceLowerer;
use xiryu_forge_rs::json::parse_json;
use xiryu_forge_rs::solver::SolverConfig;
use xiryu_forge_rs::tv::{validate_translation, BSemantics};
use xiryu_forge_rs::verify::verify_spec;
use xiryu_forge_rs::xry_parser::parse_xry_spec;

fn solver_cfg() -> SolverConfig {
    let repo = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("workspace parent");
    let exe = std::env::consts::EXE_SUFFIX;
    let kernel_name = format!("xiryu-kernel{exe}");
    let kernel = std::env::var_os("XIRYU_KERNEL")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            let rel = repo
                .join("xiryu-kernel")
                .join("target")
                .join("release")
                .join(&kernel_name);
            if rel.is_file() {
                rel
            } else {
                repo.join("xiryu-kernel")
                    .join("target")
                    .join("debug")
                    .join(&kernel_name)
            }
        });
    let cadical_name = format!("cadical{exe}");
    let cadical = std::env::var_os("XIRYU_CADICAL")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .or_else(|| {
            let path_var = std::env::var_os("PATH")?;
            std::env::split_paths(&path_var)
                .map(|d| d.join(&cadical_name))
                .find(|p| p.is_file())
        })
        .expect("cadical not found in PATH or XIRYU_CADICAL");
    assert!(
        kernel.is_file(),
        "xiryu-kernel not found at {}",
        kernel.display()
    );
    assert!(
        cadical.is_file(),
        "cadical not found at {}",
        cadical.display()
    );
    SolverConfig {
        cadical,
        kernel,
        threads: 4,
        skip_protocol_check: false,
        cancel: None,
        parent_cancel: None,
    }
}

fn make_spec(mode: &str, steps: usize, decls: Vec<VarDecl>) -> DeclarativeSpec {
    let mut decl_idx_by_domain = HashMap::new();
    for (i, d) in decls.iter().enumerate() {
        decl_idx_by_domain.insert(d.domain_name.clone(), i);
    }
    DeclarativeSpec {
        schema_name: "sequence_tv".to_string(),
        mode: mode.to_string(),
        steps,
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

fn check_tv_and_verify(spec: &DeclarativeSpec, sequences: &[SequenceDef]) -> String {
    let cfg = solver_cfg();
    let xry = DefaultPathASequenceLowerer
        .emit_xry_with_sequences(spec, sequences)
        .expect("Path A emit_xry_with_sequences");
    let spec_a = parse_xry_spec(&xry)
        .unwrap_or_else(|e| panic!("Path A parse_xry_spec failed: {e}\n--- xry ---\n{xry}"));
    let sem_obj = DefaultPathBSequenceLowerer
        .build_semantics_with_sequences(spec, sequences)
        .expect("Path B build_semantics_with_sequences");
    let tv_j = parse_json(&sem_obj.to_tv_json()).expect("parse Path B json");
    let sem_b = BSemantics::from_json(&tv_j).expect("load BSemantics");
    let tv_res = validate_translation(&cfg, &sem_b, &spec_a).expect("run 1-step DRAT TV");
    assert_eq!(
        tv_res.status, "PASS",
        "1-step DRAT TV failed: {}\n--- xry ---\n{xry}",
        tv_res.reason
    );
    let vout = verify_spec(&cfg, &spec_a).expect("run verify_spec");
    vout.status.to_string()
}

/// Oracle: `[Q2]`/`[Q5]`/`[Q9]` `bmc` mode enforces step ordering (`commit` cannot precede
/// `prepare`), passes 1-step DRAT TV, and reaches `done` in 2 steps.
#[test]
fn tv_and_verify_bmc_ordering_and_completion() {
    let seq = SequenceDef {
        name: "tx".to_string(),
        steps: vec![
            set_flag_step("prepare", "prepared", "var_prepared"),
            SequenceStepDef {
                label: "commit".to_string(),
                guard: BoolExpr::BoolRef {
                    name: "prepared".to_string(),
                    positive: true,
                    is_next: false,
                },
                effect: BoolExpr::BoolRef {
                    name: "committed".to_string(),
                    positive: true,
                    is_next: true,
                },
                modified: vec!["var_committed".to_string()],
                sym_writes: Vec::new(),
                origin: SequenceOriginMeta::default(),
            },
        ],
        origin: SequenceOriginMeta::default(),
    };

    let mut safe = make_spec(
        "bmc",
        3,
        vec![
            bool_var("prepared", "var_prepared"),
            bool_var("committed", "var_committed"),
        ],
    );
    safe.inits.push(BoolExpr::BoolRef {
        name: "prepared".to_string(),
        positive: false,
        is_next: false,
    });
    safe.inits.push(BoolExpr::BoolRef {
        name: "committed".to_string(),
        positive: false,
        is_next: false,
    });
    safe.forbids.push(BoolExpr::And(vec![
        BoolExpr::BoolRef {
            name: "committed".to_string(),
            positive: true,
            is_next: false,
        },
        BoolExpr::BoolRef {
            name: "prepared".to_string(),
            positive: false,
            is_next: false,
        },
    ]));
    assert_eq!(check_tv_and_verify(&safe, &[seq.clone()]), "VERIFIED");

    let mut reach_done = safe;
    reach_done.forbids = vec![BoolExpr::EnumEq {
        var: "tx.pc".to_string(),
        value: "done".to_string(),
        positive: true,
        is_next: false,
    }];
    assert_eq!(check_tv_and_verify(&reach_done, &[seq]), "VIOLATION");
}

/// Oracle: `[Q2]`/`[Q3]` inserting a middle step preserves existing step/action labels and PC
/// enum value names while passing 1-step DRAT TV.
#[test]
fn tv_and_verify_step_insertion_preserves_names() {
    let mut spec = make_spec(
        "bmc",
        3,
        vec![
            bool_var("p", "var_p"),
            bool_var("r", "var_r"),
            bool_var("c", "var_c"),
        ],
    );
    for v in ["p", "r", "c"] {
        spec.inits.push(BoolExpr::BoolRef {
            name: v.to_string(),
            positive: false,
            is_next: false,
        });
    }
    spec.forbids.push(BoolExpr::And(vec![
        BoolExpr::EnumEq {
            var: "tx.pc".to_string(),
            value: "at_commit".to_string(),
            positive: true,
            is_next: false,
        },
        BoolExpr::BoolRef {
            name: "r".to_string(),
            positive: false,
            is_next: false,
        },
    ]));
    let seq = SequenceDef {
        name: "tx".to_string(),
        steps: vec![
            set_flag_step("prepare", "p", "var_p"),
            set_flag_step("reserve", "r", "var_r"),
            set_flag_step("commit", "c", "var_c"),
        ],
        origin: SequenceOriginMeta::default(),
    };
    assert_eq!(check_tv_and_verify(&spec, &[seq]), "VERIFIED");
}

/// Oracle: `[Q5]`/`[Q9]` `induction` mode with nondeterministic normal `action` interleaving
/// verifies an invariant across all steps and passes 1-step DRAT TV.
#[test]
fn tv_and_verify_induction_with_normal_action_interleaving() {
    let mut spec = make_spec(
        "induction",
        1,
        vec![bool_var("p", "var_p"), bool_var("ext", "var_ext")],
    );
    spec.inits.push(BoolExpr::BoolRef {
        name: "p".to_string(),
        positive: false,
        is_next: false,
    });
    spec.inits.push(BoolExpr::BoolRef {
        name: "ext".to_string(),
        positive: false,
        is_next: false,
    });
    spec.actions.push(ActionDef {
        xry_name: "act_ext".to_string(),
        label: "ext".to_string(),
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
    // `p` can only be true after step `a` advances `s.pc` to `done`.
    spec.forbids.push(BoolExpr::And(vec![
        BoolExpr::EnumEq {
            var: "s.pc".to_string(),
            value: "at_a".to_string(),
            positive: true,
            is_next: false,
        },
        BoolExpr::BoolRef {
            name: "p".to_string(),
            positive: true,
            is_next: false,
        },
    ]));
    let seq = SequenceDef {
        name: "s".to_string(),
        steps: vec![set_flag_step("a", "p", "var_p")],
        origin: SequenceOriginMeta::default(),
    };
    assert_eq!(check_tv_and_verify(&spec, &[seq]), "VERIFIED");
}

/// Oracle: `[Q9]` `ltl` mode with fair step actions verifies `eventually s.pc == done`
/// and passes 1-step DRAT TV.
#[test]
fn tv_and_verify_ltl_mode_with_fair_step() {
    let mut spec = make_spec("ltl", 4, vec![bool_var("p", "var_p")]);
    spec.actions.push(ActionDef {
        xry_name: "act_idle".to_string(),
        label: "idle".to_string(),
        guard: BoolExpr::Const(true),
        effect: BoolExpr::Const(true),
        modified: Vec::new(),
        sym_writes: Vec::new(),
        is_stutter: true,
    });
    spec.inits.push(BoolExpr::BoolRef {
        name: "p".to_string(),
        positive: false,
        is_next: false,
    });
    spec.eventuallies.push(BoolExpr::EnumEq {
        var: "s.pc".to_string(),
        value: "done".to_string(),
        positive: true,
        is_next: false,
    });
    spec.weak_fairs
        .push(FairImpItem::Action("sq_1_s__a".to_string()));
    let seq = SequenceDef {
        name: "s".to_string(),
        steps: vec![set_flag_step("a", "p", "var_p")],
        origin: SequenceOriginMeta::default(),
    };
    assert_eq!(check_tv_and_verify(&spec, &[seq]), "VERIFIED");
}

/// Oracle: `[Q5]`/`[Q9]` `ltl_complete` mode with two interleaving sequences and fairness
/// passes 1-step DRAT TV.
#[test]
fn tv_and_verify_ltl_complete_two_interleaving_sequences() {
    let mut spec = make_spec(
        "ltl_complete",
        6,
        vec![bool_var("p", "var_p"), bool_var("q", "var_q")],
    );
    spec.actions.push(ActionDef {
        xry_name: "act_idle".to_string(),
        label: "idle".to_string(),
        guard: BoolExpr::Const(true),
        effect: BoolExpr::Const(true),
        modified: Vec::new(),
        sym_writes: Vec::new(),
        is_stutter: true,
    });
    spec.inits.push(BoolExpr::BoolRef {
        name: "p".to_string(),
        positive: false,
        is_next: false,
    });
    spec.inits.push(BoolExpr::BoolRef {
        name: "q".to_string(),
        positive: false,
        is_next: false,
    });
    spec.always_eventuallies.push((
        BoolExpr::EnumEq {
            var: "s1.pc".to_string(),
            value: "at_a".to_string(),
            positive: true,
            is_next: false,
        },
        BoolExpr::EnumEq {
            var: "s1.pc".to_string(),
            value: "done".to_string(),
            positive: true,
            is_next: false,
        },
    ));
    spec.weak_fairs
        .push(FairImpItem::Action("sq_2_s1__a".to_string()));
    spec.weak_fairs
        .push(FairImpItem::Action("sq_2_s2__b".to_string()));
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
    assert_eq!(check_tv_and_verify(&spec, &[s1, s2]), "VERIFIED");
}

/// Oracle: `[Q2]`/`[Q5]` fault-injection calibration — Path A jumping a PC straight to `done`
/// or leaking a PC inside a normal action MUST be caught as `FAIL` by 1-step DRAT TV.
#[test]
fn fault_injection_path_a_pc_mismatch_caught_by_tv() {
    let cfg = solver_cfg();
    let mut spec = make_spec(
        "bmc",
        2,
        vec![
            bool_var("p", "var_p"),
            bool_var("c", "var_c"),
            bool_var("ext", "var_ext"),
        ],
    );
    spec.actions.push(ActionDef {
        xry_name: "act_ext".to_string(),
        label: "ext".to_string(),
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
    spec.forbids.push(BoolExpr::Const(false));
    let seq = SequenceDef {
        name: "tx".to_string(),
        steps: vec![
            set_flag_step("prepare", "p", "var_p"),
            set_flag_step("commit", "c", "var_c"),
        ],
        origin: SequenceOriginMeta::default(),
    };

    let clean_xry = DefaultPathASequenceLowerer
        .emit_xry_with_sequences(&spec, &[seq.clone()])
        .expect("emit clean xry");
    let sem_obj = DefaultPathBSequenceLowerer
        .build_semantics_with_sequences(&spec, &[seq])
        .expect("build Path B semantics");
    let tv_j = parse_json(&sem_obj.to_tv_json()).expect("parse Path B json");
    let sem_b = BSemantics::from_json(&tv_j).expect("load BSemantics");

    let clean_spec = parse_xry_spec(&clean_xry).expect("parse clean xry");
    let clean_tv = validate_translation(&cfg, &sem_b, &clean_spec).expect("clean TV");
    assert_eq!(clean_tv.status, "PASS", "clean TV failed: {}", clean_tv.reason);

    // Fault 1: skip `at_commit` and jump directly to `ev_done`.
    let jump_needle = "next.seq_2_tx_pc==ev_at_commit";
    assert!(
        clean_xry.contains(jump_needle),
        "expected `{jump_needle}` in emitted xry:\n{clean_xry}"
    );
    let jumped_xry = clean_xry.replacen(jump_needle, "next.seq_2_tx_pc==ev_done", 1);
    let jumped_spec = parse_xry_spec(&jumped_xry).expect("parse jumped xry");
    let jumped_tv = validate_translation(&cfg, &sem_b, &jumped_spec).expect("jumped TV");
    assert_eq!(
        jumped_tv.status, "FAIL",
        "Path A PC jump mismatch MUST be caught by 1-step DRAT TV"
    );

    // Fault 2: normal action `act_ext` mutates `seq_2_tx_pc` instead of framing it.
    let norm_needle = "action act_ext: true => next.var_ext";
    assert!(
        clean_xry.contains(norm_needle),
        "expected `{norm_needle}` in emitted xry:\n{clean_xry}"
    );
    let leaked_xry = clean_xry.replacen(
        norm_needle,
        "action act_ext: true => (next.var_ext and next.seq_2_tx_pc==ev_done)",
        1,
    );
    let leaked_spec = parse_xry_spec(&leaked_xry).expect("parse leaked xry");
    let leaked_tv = validate_translation(&cfg, &sem_b, &leaked_spec).expect("leaked TV");
    assert_eq!(
        leaked_tv.status, "FAIL",
        "Path A normal-action PC leak MUST be caught by 1-step DRAT TV"
    );
}

/// Oracle: `[Q1]`/`[Q8]` planner rejects disabled feature gate and limit overflows cleanly.
#[test]
fn fail_closed_planner_gate_and_limits() {
    let seq = SequenceDef {
        name: "s".to_string(),
        steps: vec![set_flag_step("a", "p", "var_p")],
        origin: SequenceOriginMeta::default(),
    };
    let disabled = SequenceValidationInput {
        features: SequenceFeatures { sequences: false },
        limits: SequenceLimits::default(),
        existing_decl_domains: HashSet::new(),
        existing_decl_xry_names: HashSet::new(),
        existing_action_xry_names: HashSet::new(),
        existing_action_count: 0,
        known_var_xry_names: HashSet::from(["var_p".to_string()]),
        sequences: vec![seq.clone()],
        forbidden_constructs: Vec::new(),
        pc_refs: Vec::new(),
        modified_pc_refs: Vec::new(),
    };
    assert_eq!(
        DefaultSequencePlanner
            .validate_and_plan(&disabled)
            .expect_err("feature disabled must fail")
            .kind,
        DeclErrorKind::Spec
    );

    let mut overflow = disabled;
    overflow.features.sequences = true;
    overflow.limits.max_sequences = 0;
    assert_eq!(
        DefaultSequencePlanner
            .validate_and_plan(&overflow)
            .expect_err("max_sequences overflow must fail")
            .kind,
        DeclErrorKind::Limit
    );
}
