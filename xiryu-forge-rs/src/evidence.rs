//! Per-stage trust assumptions and evidence records (`xiryu-evidence/v1`, Issue #196).
//!
//! Keeps what was actually checked in a run separate from unverified components,
//! shared frontends (`xiryu-decl-ir`), and Lean model theorems (`XiryuDeclSoundness.lean`).

use xiryu_decl_ir::DeclarativeSpec;

use crate::cnf::{BoolAst, DeclKind, Mode, Spec};
use crate::json::Json;
use crate::verify::VerifyOutput;

pub const EVIDENCE_SCHEMA: &str = "xiryu-evidence/v1";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum XryFailStage {
    Parsing,
    PreSolver,
    SolverSetup,
    Solver,
}

#[derive(Debug, Clone)]
pub enum DeclTvEvidence {
    NotRun,
    LoweringError,
    Pass {
        obligations_checked: usize,
    },
    NotApplicable,
    Fail {
        obligations_checked: usize,
    },
    Error {
        obligations_checked: usize,
        kernel_rejected: bool,
    },
}

#[derive(Debug, Clone)]
pub enum ExplicitOutcome {
    NotApplicable,
    NotRun,
    Completed {
        states: usize,
        verdict: &'static str,
        beyond_bound: bool,
    },
    Truncated {
        reason: &'static str,
        forced_no_verdict: bool,
    },
    Mismatch,
    Error,
}

fn push_unique(dst: &mut Vec<String>, item: impl Into<String>) {
    let s = item.into();
    if !dst.iter().any(|existing| existing == &s) {
        dst.push(s);
    }
}

fn str_array(items: &[&str]) -> Json {
    Json::Array(items.iter().map(|s| Json::Str((*s).to_owned())).collect())
}

fn owned_str_array(items: &[String]) -> Json {
    Json::Array(items.iter().cloned().map(Json::Str).collect())
}

fn opt_str(s: Option<&str>) -> Json {
    match s {
        Some(v) => Json::Str(v.to_owned()),
        None => Json::Null,
    }
}

fn ast_has_action_taken(ast: &BoolAst) -> bool {
    match ast {
        BoolAst::Const(_) | BoolAst::Lit { .. } => false,
        BoolAst::ActionTaken { .. } => true,
        BoolAst::Not(sub) => ast_has_action_taken(sub),
        BoolAst::And(items) | BoolAst::Or(items) => items.iter().any(ast_has_action_taken),
        BoolAst::Imp(a, b) => ast_has_action_taken(a) || ast_has_action_taken(b),
        BoolAst::Iff { lhs, rhs, .. } => ast_has_action_taken(lhs) || ast_has_action_taken(rhs),
    }
}

fn spec_has_action_taken(spec: &Spec) -> bool {
    spec.inits
        .iter()
        .chain(spec.rules.iter())
        .chain(spec.transitions.iter())
        .chain(spec.forbids.iter())
        .chain(spec.eventuallies.iter())
        .chain(spec.justices.iter())
        .any(ast_has_action_taken)
        || spec
            .always_eventuallies
            .iter()
            .chain(spec.compassions.iter())
            .any(|(a, b)| ast_has_action_taken(a) || ast_has_action_taken(b))
        || spec
            .actions
            .iter()
            .any(|a| ast_has_action_taken(&a.guard) || ast_has_action_taken(&a.effect))
}

fn out_of_fragment_reasons(spec: &Spec, decl: Option<&DeclarativeSpec>) -> Vec<String> {
    let mut reasons = Vec::new();
    if spec.mode != Mode::Bmc {
        push_unique(&mut reasons, "mode_not_bmc");
    }
    if spec.steps == 0 {
        push_unique(&mut reasons, "steps_0_not_1step");
    } else if spec.steps > 1 {
        push_unique(&mut reasons, "steps_gt_1");
    }
    if spec.decls.iter().any(|d| d.kind == DeclKind::Enum) {
        push_unique(&mut reasons, "non_bool_var_enum");
    }
    if spec.decls.iter().any(|d| d.kind == DeclKind::Int) {
        push_unique(&mut reasons, "non_bool_var_int");
    }
    if !spec.maps.is_empty() {
        push_unique(&mut reasons, "maps_or_sets");
    }
    if !spec.action_origins.is_empty() {
        push_unique(&mut reasons, "indexed_actions");
    }
    if let Some(d) = decl {
        if !d.pools.is_empty()
            || !d.queues.is_empty()
            || !d.bags.is_empty()
            || !d.maps.is_empty()
            || !d.structs.is_empty()
        {
            push_unique(&mut reasons, "containers_or_collections");
        }
        if !d.roles.is_empty() || !d.users.is_empty() || !d.records.is_empty() {
            push_unique(&mut reasons, "roles_users_or_records");
        }
        if d.actions.iter().any(|a| a.is_stutter) {
            push_unique(&mut reasons, "stutter_action");
        }
    }
    if spec.actions.is_empty() {
        push_unique(&mut reasons, "no_actions");
    }
    if !spec.transitions.is_empty() {
        push_unique(&mut reasons, "raw_trans_directive");
    }
    if spec.forbids.is_empty() {
        push_unique(&mut reasons, "no_forbid");
    } else if spec.forbids.len() > 1 {
        push_unique(&mut reasons, "multiple_forbids");
    }
    if spec.used_havoc_or_unchanged {
        push_unique(&mut reasons, "havoc_or_explicit_unchanged");
    }
    if spec_has_action_taken(spec) {
        push_unique(&mut reasons, "action_taken_expr");
    }
    if !spec.justices.is_empty() || !spec.compassions.is_empty() {
        push_unique(&mut reasons, "fairness_constraints");
    }
    reasons
}

pub fn lean_model_reference(spec: Option<&Spec>, decl: Option<&DeclarativeSpec>) -> (Json, Option<bool>) {
    let (within, reasons) = match spec {
        Some(s) => {
            let r = out_of_fragment_reasons(s, decl);
            (Some(r.is_empty()), r)
        }
        None => (None, Vec::new()),
    };
    let ref_obj = Json::Object(vec![
        (
            "theorem_scope".into(),
            Json::Str("lean_model_bool_1step_safety_only".into()),
        ),
        ("proves_rust_binary".into(), Json::Bool(false)),
        (
            "correspondence_evidence".into(),
            Json::Str("finite_rust_correspondence_tests_only".into()),
        ),
        (
            "input_within_modeled_fragment".into(),
            within.map_or(Json::Null, Json::Bool),
        ),
        ("out_of_fragment_reasons".into(), owned_str_array(&reasons)),
    ]);
    (ref_obj, within)
}

fn parsing_stage(declarative: bool, status: &'static str) -> (Json, Vec<&'static str>) {
    let (subject, component) = if declarative {
        ("declarative_schema_and_dsl_spec", "xiryu-decl-ir")
    } else {
        ("xry_spec_and_includes", "xry_parser")
    };
    let (evidence_kind, assumptions): (&str, Vec<&'static str>) = match status {
        "executed" => (
            "runtime_parse_check",
            if declarative {
                vec!["shared_declarative_frontend_unproved", "spec_models_real_system"]
            } else {
                vec!["xry_parser_unproved", "spec_models_real_system"]
            },
        ),
        _ => ("none", vec!["no_verdict"]),
    };
    let obj = Json::Object(vec![
        ("subject".into(), Json::Str(subject.into())),
        ("component".into(), Json::Str(component.into())),
        ("shared_frontend".into(), Json::Bool(declarative)),
        ("status".into(), Json::Str(status.into())),
        ("evidence_kind".into(), Json::Str(evidence_kind.into())),
        ("assumptions".into(), str_array(&assumptions)),
    ]);
    (obj, assumptions)
}

fn dsfl_translation_stage(declarative: bool, tv: &DeclTvEvidence) -> (Json, Vec<&'static str>) {
    if !declarative {
        let obj = Json::Object(vec![
            ("subject".into(), Json::Str("not_applicable_core_xry".into())),
            ("status".into(), Json::Str("not_applicable".into())),
            ("evidence_kind".into(), Json::Str("none".into())),
            ("tv_status".into(), Json::Null),
            ("obligations_checked".into(), Json::Int(0)),
            ("assumptions".into(), Json::Array(Vec::new())),
        ]);
        return (obj, Vec::new());
    }
    let (status, kind, tv_status, obligations, assumptions): (
        &str,
        &str,
        Option<&str>,
        usize,
        Vec<&'static str>,
    ) = match tv {
        DeclTvEvidence::NotRun => ("not_run", "none", None, 0, vec!["no_verdict"]),
        DeclTvEvidence::LoweringError => ("failed", "none", None, 0, vec!["no_verdict"]),
        DeclTvEvidence::Pass { obligations_checked } => (
            "checked",
            "drat_1step_tv",
            Some("PASS"),
            *obligations_checked,
            vec![
                "shared_declarative_frontend_not_covered_by_tv",
                "tv_is_per_instance_1step_only",
                "xiryu_kernel_tcb",
            ],
        ),
        DeclTvEvidence::NotApplicable => (
            "not_applicable",
            "none",
            Some("NOT_APPLICABLE"),
            0,
            vec!["translation_not_validated", "no_verdict"],
        ),
        DeclTvEvidence::Fail { obligations_checked } => (
            "failed",
            "tv_counterexample",
            Some("FAIL"),
            *obligations_checked,
            vec!["no_verdict"],
        ),
        DeclTvEvidence::Error {
            obligations_checked,
            kernel_rejected,
        } => (
            "failed",
            if *kernel_rejected { "kernel_rejected" } else { "none" },
            Some("ERROR"),
            *obligations_checked,
            vec!["no_verdict"],
        ),
    };
    let obj = Json::Object(vec![
        (
            "subject".into(),
            Json::Str("post_ir_lowering_path_a_vs_path_b".into()),
        ),
        ("status".into(), Json::Str(status.into())),
        ("evidence_kind".into(), Json::Str(kind.into())),
        ("tv_status".into(), opt_str(tv_status)),
        ("obligations_checked".into(), Json::Int(obligations as i64)),
        ("assumptions".into(), str_array(&assumptions)),
    ]);
    (obj, assumptions)
}

fn cnf_encoding_stage(
    executed: bool,
    spec: Option<&Spec>,
    decl: Option<&DeclarativeSpec>,
) -> (Json, Vec<&'static str>) {
    let (lean_ref, within) = if executed {
        lean_model_reference(spec, decl)
    } else {
        lean_model_reference(None, None)
    };
    let (status, kind, assumptions): (&str, &str, Vec<&'static str>) = if executed {
        let mut a = vec!["rust_cnf_encoder_unproved"];
        if within == Some(true) {
            a.push("lean_model_theorem_does_not_prove_rust_binary");
        } else {
            a.push("outside_lean_modeled_fragment");
        }
        ("executed", "unverified_rust_encoder", a)
    } else {
        ("not_run", "none", vec!["no_verdict"])
    };
    let obj = Json::Object(vec![
        ("subject".into(), Json::Str("spec_to_dimacs_cnf".into())),
        ("status".into(), Json::Str(status.into())),
        ("evidence_kind".into(), Json::Str(kind.into())),
        ("lean_model_reference".into(), lean_ref),
        ("assumptions".into(), str_array(&assumptions)),
    ]);
    (obj, assumptions)
}

enum SolverStageInput<'a> {
    NotRun,
    Failed {
        drat_checked: usize,
        sat_checked: usize,
        rejected: usize,
        kernel_rejected: bool,
    },
    Finished {
        out: &'a VerifyOutput,
        semantics_replayed: bool,
    },
}

fn solver_stage(input: SolverStageInput<'_>) -> (Json, Vec<&'static str>) {
    let (status, kind, drat, sat, replayed, rejected, assumptions): (
        &str,
        &str,
        usize,
        usize,
        bool,
        usize,
        Vec<&'static str>,
    ) = match input {
        SolverStageInput::NotRun => ("not_run", "none", 0, 0, false, 0, vec!["no_verdict"]),
        SolverStageInput::Failed {
            drat_checked,
            sat_checked,
            rejected,
            kernel_rejected,
        } => (
            "failed",
            if kernel_rejected { "kernel_rejected" } else { "none" },
            drat_checked,
            sat_checked,
            false,
            rejected,
            vec!["no_verdict"],
        ),
        SolverStageInput::Finished {
            out,
            semantics_replayed,
        } => {
            let st = out.solver_stats;
            match out.status {
                "VERIFIED" => {
                    let mut a = vec!["xiryu_kernel_tcb", "cnf_reflects_spec"];
                    match out.mode {
                        "bmc" => a.push("bounded_depth_only"),
                        "induction" => a.push("rules_and_assumes_assumed"),
                        "ltl" => {
                            a.push("bounded_lasso_length_only");
                            a.push("deadlocking_runs_excluded");
                        }
                        "ltl_complete" => {
                            a.push("deadlocking_runs_excluded");
                            a.push("rules_assumes_and_fairness_assumed");
                        }
                        _ => {}
                    }
                    (
                        "checked",
                        "unsat_drat_kernel_checked",
                        st.drat_checked_obligations,
                        st.sat_witnesses_checked,
                        false,
                        st.rejected_obligations,
                        a,
                    )
                }
                "VACUOUS" => (
                    "checked",
                    "unsat_drat_kernel_checked",
                    st.drat_checked_obligations,
                    st.sat_witnesses_checked,
                    false,
                    st.rejected_obligations,
                    vec!["xiryu_kernel_tcb", "cnf_reflects_spec", "vacuous_property_unchecked"],
                ),
                "VIOLATION" => {
                    let mut a = Vec::new();
                    if semantics_replayed {
                        a.push("shared_declarative_frontend_unproved");
                        if st.drat_checked_obligations > 0 {
                            a.push("xiryu_kernel_tcb");
                            a.push("cnf_reflects_spec");
                        }
                    } else {
                        if st.drat_checked_obligations > 0 {
                            a.push("xiryu_kernel_tcb");
                        }
                        a.push("cnf_reflects_spec");
                    }
                    a.push("not_kernel_checked");
                    a.push("implementation_replay_unchecked");
                    let kind = if semantics_replayed {
                        "sat_witness_cnf_and_semantics_replayed"
                    } else {
                        "sat_witness_cnf_checked"
                    };
                    (
                        "checked",
                        kind,
                        st.drat_checked_obligations,
                        st.sat_witnesses_checked,
                        semantics_replayed,
                        st.rejected_obligations,
                        a,
                    )
                }
                "INCONCLUSIVE" => {
                    let mut a = Vec::new();
                    if st.drat_checked_obligations > 0 {
                        a.push("xiryu_kernel_tcb");
                    }
                    a.push("cnf_reflects_spec");
                    a.push("not_kernel_checked");
                    a.push("no_verdict");
                    if out.phase == "ltl_completeness" {
                        a.push("completeness_bound_not_reached");
                    } else {
                        a.push("cti_start_may_be_unreachable");
                    }
                    (
                        "checked",
                        "sat_witness_cnf_checked",
                        st.drat_checked_obligations,
                        st.sat_witnesses_checked,
                        false,
                        st.rejected_obligations,
                        a,
                    )
                }
                "REJECTED" => (
                    "failed",
                    "kernel_rejected",
                    st.drat_checked_obligations,
                    st.sat_witnesses_checked,
                    false,
                    st.rejected_obligations.max(1),
                    vec!["no_verdict"],
                ),
                _ => (
                    "failed",
                    "none",
                    st.drat_checked_obligations,
                    st.sat_witnesses_checked,
                    false,
                    st.rejected_obligations,
                    vec!["no_verdict"],
                ),
            }
        }
    };

    let obj = Json::Object(vec![
        ("subject".into(), Json::Str("emitted_cnf_queries".into())),
        ("status".into(), Json::Str(status.into())),
        ("evidence_kind".into(), Json::Str(kind.into())),
        ("solver_trusted".into(), Json::Bool(false)),
        ("drat_checked_obligations".into(), Json::Int(drat as i64)),
        ("sat_witnesses_checked".into(), Json::Int(sat as i64)),
        ("semantics_replayed".into(), Json::Bool(replayed)),
        ("rejected_obligations".into(), Json::Int(rejected as i64)),
        ("assumptions".into(), str_array(&assumptions)),
    ]);
    (obj, assumptions)
}

fn explicit_search_stage(
    mode: Option<Mode>,
    outcome: &ExplicitOutcome,
) -> (Json, Vec<&'static str>) {
    if matches!(outcome, ExplicitOutcome::NotApplicable) {
        let obj = Json::Object(vec![
            ("subject".into(), Json::Str("not_applicable_core_xry".into())),
            ("status".into(), Json::Str("not_applicable".into())),
            ("evidence_kind".into(), Json::Str("none".into())),
            ("completed".into(), Json::Bool(false)),
            ("explored_states".into(), Json::Null),
            ("explicit_verdict".into(), Json::Null),
            ("cutoff_reason".into(), Json::Null),
            ("assumptions".into(), Json::Array(Vec::new())),
        ]);
        return (obj, Vec::new());
    }

    let (status, kind, completed, states, verdict, cutoff, assumptions): (
        &str,
        &str,
        bool,
        Option<usize>,
        Option<&str>,
        Option<&str>,
        Vec<&'static str>,
    ) = match outcome {
        ExplicitOutcome::NotApplicable => unreachable!(),
        ExplicitOutcome::NotRun => ("not_run", "none", false, None, None, None, vec!["no_verdict"]),
        ExplicitOutcome::Completed {
            states,
            verdict,
            beyond_bound,
        } => {
            let mut a = vec![
                "shared_declarative_frontend_unproved",
                "explicit_search_engine_unproved",
            ];
            match mode {
                Some(Mode::Bmc) => a.push("bounded_depth_only"),
                Some(Mode::Ltl | Mode::LtlComplete) => a.push("deadlocking_runs_excluded"),
                _ => {}
            }
            if *beyond_bound {
                a.push("bounded_ltl_counterexample_beyond_bound");
                a.push("no_verdict");
            }
            (
                "checked",
                "explicit_state_cross_check",
                true,
                Some(*states),
                Some(*verdict),
                None,
                a,
            )
        }
        ExplicitOutcome::Truncated {
            reason,
            forced_no_verdict,
        } => {
            let mut a = vec!["explicit_search_incomplete"];
            if *forced_no_verdict {
                a.push("no_verdict");
            }
            ("truncated", "none", false, None, None, Some(*reason), a)
        }
        ExplicitOutcome::Mismatch => (
            "failed",
            "explicit_mismatch",
            false,
            None,
            None,
            None,
            vec!["no_verdict"],
        ),
        ExplicitOutcome::Error => ("failed", "none", false, None, None, None, vec!["no_verdict"]),
    };

    let obj = Json::Object(vec![
        (
            "subject".into(),
            Json::Str("path_b_explicit_state_space".into()),
        ),
        ("status".into(), Json::Str(status.into())),
        ("evidence_kind".into(), Json::Str(kind.into())),
        ("completed".into(), Json::Bool(completed)),
        (
            "explored_states".into(),
            states.map_or(Json::Null, |n| Json::Int(n as i64)),
        ),
        ("explicit_verdict".into(), opt_str(verdict)),
        ("cutoff_reason".into(), opt_str(cutoff)),
        ("assumptions".into(), str_array(&assumptions)),
    ]);
    (obj, assumptions)
}

#[allow(clippy::too_many_arguments)]
fn build_document(
    declarative: bool,
    parse_status: &'static str,
    tv: &DeclTvEvidence,
    cnf_executed: bool,
    spec: Option<&Spec>,
    decl: Option<&DeclarativeSpec>,
    solver: SolverStageInput<'_>,
    explicit_mode: Option<Mode>,
    explicit: &ExplicitOutcome,
) -> Json {
    let shared_frontend = if declarative {
        Json::Object(vec![
            ("present".into(), Json::Bool(true)),
            ("component".into(), Json::Str("xiryu-decl-ir".into())),
            (
                "shared_by".into(),
                str_array(&["path_a_xry", "path_b_semantics"]),
            ),
            ("checked_by_tv".into(), Json::Bool(false)),
            (
                "assumption".into(),
                Json::Str("shared_declarative_frontend_unproved".into()),
            ),
        ])
    } else {
        Json::Object(vec![
            ("present".into(), Json::Bool(false)),
            ("component".into(), Json::Null),
            ("shared_by".into(), Json::Array(Vec::new())),
            ("checked_by_tv".into(), Json::Bool(false)),
            ("assumption".into(), Json::Null),
        ])
    };

    let (p_json, p_assump) = parsing_stage(declarative, parse_status);
    let (tv_json, tv_assump) = dsfl_translation_stage(declarative, tv);
    let (cnf_json, cnf_assump) = cnf_encoding_stage(cnf_executed, spec, decl);
    let (sol_json, sol_assump) = solver_stage(solver);
    let (exp_json, exp_assump) = explicit_search_stage(explicit_mode, explicit);

    let mut all_assumptions = Vec::new();
    if declarative {
        push_unique(&mut all_assumptions, "shared_declarative_frontend_unproved");
    }
    for group in [&p_assump, &tv_assump, &cnf_assump, &sol_assump, &exp_assump] {
        for &item in group {
            push_unique(&mut all_assumptions, item);
        }
    }

    Json::Object(vec![
        ("schema".into(), Json::Str(EVIDENCE_SCHEMA.into())),
        (
            "surface".into(),
            Json::Str(if declarative { "declarative_dsfl" } else { "core_xry" }.into()),
        ),
        ("shared_frontend".into(), shared_frontend),
        (
            "stages".into(),
            Json::Object(vec![
                ("parsing".into(), p_json),
                ("dsfl_translation".into(), tv_json),
                ("cnf_encoding".into(), cnf_json),
                ("solver".into(), sol_json),
                ("explicit_search".into(), exp_json),
            ]),
        ),
        ("assumptions".into(), owned_str_array(&all_assumptions)),
    ])
}

pub fn core_xry_success(spec: &Spec, out: &VerifyOutput) -> Json {
    build_document(
        false,
        "executed",
        &DeclTvEvidence::NotRun,
        true,
        Some(spec),
        None,
        SolverStageInput::Finished {
            out,
            semantics_replayed: false,
        },
        None,
        &ExplicitOutcome::NotApplicable,
    )
}

pub fn core_xry_error(stage: XryFailStage, spec: Option<&Spec>) -> Json {
    let (parse_status, cnf_executed, solver) = match stage {
        XryFailStage::Parsing => ("failed", false, SolverStageInput::NotRun),
        XryFailStage::PreSolver => ("executed", false, SolverStageInput::NotRun),
        XryFailStage::SolverSetup => (
            "executed",
            false,
            SolverStageInput::Failed {
                drat_checked: 0,
                sat_checked: 0,
                rejected: 0,
                kernel_rejected: false,
            },
        ),
        XryFailStage::Solver => (
            "executed",
            true,
            SolverStageInput::Failed {
                drat_checked: 0,
                sat_checked: 0,
                rejected: 0,
                kernel_rejected: false,
            },
        ),
    };
    build_document(
        false,
        parse_status,
        &DeclTvEvidence::NotRun,
        cnf_executed,
        spec,
        None,
        solver,
        None,
        &ExplicitOutcome::NotApplicable,
    )
}

#[allow(clippy::too_many_arguments)]
pub fn decl_evidence(
    parse_status: &'static str,
    tv: &DeclTvEvidence,
    cnf_executed: bool,
    spec: Option<&Spec>,
    decl: Option<&DeclarativeSpec>,
    verify_out: Option<&VerifyOutput>,
    solver_failed: bool,
    semantics_replayed: bool,
    explicit: &ExplicitOutcome,
) -> Json {
    let solver = if let Some(out) = verify_out {
        if solver_failed {
            SolverStageInput::Failed {
                drat_checked: out.solver_stats.drat_checked_obligations,
                sat_checked: out.solver_stats.sat_witnesses_checked,
                rejected: out.solver_stats.rejected_obligations,
                kernel_rejected: false,
            }
        } else {
            SolverStageInput::Finished {
                out,
                semantics_replayed,
            }
        }
    } else if solver_failed {
        SolverStageInput::Failed {
            drat_checked: 0,
            sat_checked: 0,
            rejected: 0,
            kernel_rejected: false,
        }
    } else {
        SolverStageInput::NotRun
    };
    build_document(
        true,
        parse_status,
        tv,
        cnf_executed,
        spec,
        decl,
        solver,
        spec.map(|s| s.mode),
        explicit,
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cli::tools;
    use crate::decl::sem_object_to_tv;
    use crate::solver::SolverConfig;
    use crate::tv::validate_translation;
    use crate::verify::{verify_spec, SolverEvidenceStats};
    use crate::xry_parser::parse_xry_spec;
    use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
    use xiryu_decl_ir::schema::load_declarative_schema_from_source;
    use xiryu_decl_semantics::build_semantics;
    use xiryu_decl_xry::emit_xry;

    fn solver_cfg() -> Option<SolverConfig> {
        let cadical = tools::find_cadical().ok()?;
        let kernel = tools::find_kernel("XIRYU_KERNEL", "xiryu-kernel").ok()?;
        Some(SolverConfig {
            cadical,
            kernel,
            threads: 1,
            skip_protocol_check: false,
            cancel: None,
            parent_cancel: None,
        })
    }

    #[test]
    fn lean_model_reference_tracks_fragment_without_overclaiming() {
        let minimal = parse_xry_spec(
            "mode bmc\nsteps 1\nvar a\nvar b\ninit not a and not b\naction step: not a => next.a\nforbid a and b\n",
        )
        .unwrap();
        let (lean_min, within_min) = lean_model_reference(Some(&minimal), None);
        assert_eq!(within_min, Some(true));
        assert_eq!(lean_min.get("proves_rust_binary"), Some(&Json::Bool(false)));
        assert_eq!(
            lean_min.get("out_of_fragment_reasons"),
            Some(&Json::Array(Vec::new()))
        );

        let multi = parse_xry_spec(
            "mode bmc\nsteps 2\nenum st = idle | done\nint n 0..3\ninit st == idle and n == 0\naction step: true => havoc(n)\nforbid n == 1\nforbid n == 2\n",
        )
        .unwrap();
        let (lean_out, within_out) = lean_model_reference(Some(&multi), None);
        assert_eq!(within_out, Some(false));
        assert_eq!(lean_out.get("proves_rust_binary"), Some(&Json::Bool(false)));
        let reasons: Vec<&str> = lean_out
            .get("out_of_fragment_reasons")
            .unwrap()
            .as_array()
            .unwrap()
            .iter()
            .map(|x| x.as_str().unwrap())
            .collect();
        for expected in [
            "steps_gt_1",
            "non_bool_var_enum",
            "non_bool_var_int",
            "multiple_forbids",
            "havoc_or_explicit_unchanged",
        ] {
            assert!(reasons.contains(&expected), "missing {expected} in {reasons:?}");
        }
    }

    #[test]
    fn core_unsat_vs_sat_vs_parse_error_evidence() {
        let Some(cfg) = solver_cfg() else {
            assert!(
                std::env::var_os("CI").is_none()
                    && std::env::var_os("XIRYU_REQUIRE_CADICAL").is_none()
            );
            return;
        };

        let safe = parse_xry_spec(
            "mode bmc\nsteps 1\nvar a\ninit not a\naction step: not a => next.a\nforbid false\n",
        )
        .unwrap();
        let safe_out = verify_spec(&cfg, &safe).unwrap();
        let safe_ev = core_xry_success(&safe, &safe_out);
        let stages = safe_ev.get("stages").unwrap();
        assert_eq!(
            stages.get("solver").unwrap().get("evidence_kind"),
            Some(&Json::Str("unsat_drat_kernel_checked".into()))
        );
        assert_eq!(
            stages.get("cnf_encoding").unwrap().get("status"),
            Some(&Json::Str("executed".into()))
        );
        assert_eq!(
            stages.get("dsfl_translation").unwrap().get("status"),
            Some(&Json::Str("not_applicable".into()))
        );
        assert_eq!(
            stages.get("explicit_search").unwrap().get("status"),
            Some(&Json::Str("not_applicable".into()))
        );

        let viol = parse_xry_spec(
            "mode bmc\nsteps 1\nvar a\ninit not a\naction step: not a => next.a\nforbid a\n",
        )
        .unwrap();
        let viol_out = verify_spec(&cfg, &viol).unwrap();
        let viol_ev = core_xry_success(&viol, &viol_out);
        let v_solver = viol_ev.get("stages").unwrap().get("solver").unwrap();
        assert_eq!(
            v_solver.get("evidence_kind"),
            Some(&Json::Str("sat_witness_cnf_checked".into()))
        );
        assert_eq!(v_solver.get("semantics_replayed"), Some(&Json::Bool(false)));

        let parse_err = core_xry_error(XryFailStage::Parsing, None);
        let p_stages = parse_err.get("stages").unwrap();
        assert_eq!(
            p_stages.get("parsing").unwrap().get("status"),
            Some(&Json::Str("failed".into()))
        );
        assert_eq!(
            p_stages.get("cnf_encoding").unwrap().get("status"),
            Some(&Json::Str("not_run".into()))
        );
        assert_eq!(
            p_stages.get("solver").unwrap().get("status"),
            Some(&Json::Str("not_run".into()))
        );
    }

    #[test]
    fn real_tv_not_applicable_and_fail_map_cleanly_to_evidence() {
        let Some(cfg) = solver_cfg() else {
            assert!(
                std::env::var_os("CI").is_none()
                    && std::env::var_os("XIRYU_REQUIRE_CADICAL").is_none()
            );
            return;
        };
        let schema = load_declarative_schema_from_source(
            concat!(env!("CARGO_MANIFEST_DIR"), "/../examples/declarative/order_flow.toml"),
            None,
            None,
        )
        .unwrap();
        let decl_spec = parse_declarative_spec(
            &schema,
            "mode bmc\nhorizon 1\nstates created, paid\ninitial created\nroles buyer\ntransition pay: created -> paid by buyer\nforbid_state paid\n",
            &ParseOptions::default(),
        )
        .unwrap();
        let sem_obj = build_semantics(&decl_spec).unwrap();
        let (sem_base, _) = sem_object_to_tv(&sem_obj).unwrap();

        let xry_aux = parse_xry_spec(&format!("{}\nvar extra_aux\n", emit_xry(&decl_spec))).unwrap();
        let tv_na = validate_translation(&cfg, &sem_base, &xry_aux).unwrap();
        assert_eq!(tv_na.status, "NOT_APPLICABLE");
        let ev_na = decl_evidence(
            "executed",
            &DeclTvEvidence::NotApplicable,
            false,
            Some(&xry_aux),
            Some(&decl_spec),
            None,
            false,
            false,
            &ExplicitOutcome::NotRun,
        );
        let na_tv_stage = ev_na.get("stages").unwrap().get("dsfl_translation").unwrap();
        assert_eq!(
            na_tv_stage.get("status"),
            Some(&Json::Str("not_applicable".into()))
        );
        assert_eq!(
            na_tv_stage.get("tv_status"),
            Some(&Json::Str("NOT_APPLICABLE".into()))
        );
        assert_eq!(
            ev_na.get("stages").unwrap().get("solver").unwrap().get("status"),
            Some(&Json::Str("not_run".into()))
        );

        let emitted = emit_xry(&decl_spec);
        let bad_xry_text = emitted.replace("(wf_state==st_created) =>", "false =>");
        assert_ne!(bad_xry_text, emitted);
        let xry_fail = parse_xry_spec(&bad_xry_text).unwrap();
        let tv_fail = validate_translation(&cfg, &sem_base, &xry_fail).unwrap();
        assert_eq!(tv_fail.status, "FAIL");
        let ev_fail = decl_evidence(
            "executed",
            &DeclTvEvidence::Fail {
                obligations_checked: tv_fail.obligations_checked(),
            },
            false,
            Some(&xry_fail),
            Some(&decl_spec),
            None,
            false,
            false,
            &ExplicitOutcome::NotRun,
        );
        let fail_tv_stage = ev_fail.get("stages").unwrap().get("dsfl_translation").unwrap();
        assert_eq!(
            fail_tv_stage.get("status"),
            Some(&Json::Str("failed".into()))
        );
        assert_eq!(
            fail_tv_stage.get("evidence_kind"),
            Some(&Json::Str("tv_counterexample".into()))
        );
        assert_eq!(
            fail_tv_stage.get("tv_status"),
            Some(&Json::Str("FAIL".into()))
        );

        let rejected_out = VerifyOutput {
            status: "REJECTED",
            mode: "bmc",
            phase: "bmc".into(),
            trace: None,
            loop_start: None,
            detail: "kernel rejected".into(),
            solver_stats: SolverEvidenceStats {
                drat_checked_obligations: 1,
                sat_witnesses_checked: 1,
                rejected_obligations: 1,
            },
        };
        let ev_rej = decl_evidence(
            "executed",
            &DeclTvEvidence::Pass {
                obligations_checked: 2,
            },
            true,
            Some(&xry_fail),
            Some(&decl_spec),
            Some(&rejected_out),
            false,
            false,
            &ExplicitOutcome::NotRun,
        );
        assert_eq!(
            ev_rej.get("stages").unwrap().get("solver").unwrap().get("evidence_kind"),
            Some(&Json::Str("kernel_rejected".into()))
        );
        assert_eq!(
            ev_rej.get("stages").unwrap().get("explicit_search").unwrap().get("status"),
            Some(&Json::Str("not_run".into()))
        );

        let depth0_viol = VerifyOutput {
            status: "VIOLATION",
            mode: "bmc",
            phase: "bmc".into(),
            trace: None,
            loop_start: None,
            detail: String::new(),
            solver_stats: SolverEvidenceStats {
                drat_checked_obligations: 0,
                sat_witnesses_checked: 2,
                rejected_obligations: 0,
            },
        };
        let ev_d0 = decl_evidence(
            "executed",
            &DeclTvEvidence::Pass {
                obligations_checked: 2,
            },
            true,
            Some(&xry_fail),
            Some(&decl_spec),
            Some(&depth0_viol),
            false,
            true,
            &ExplicitOutcome::Completed {
                states: 1,
                verdict: "VIOLATION",
                beyond_bound: false,
            },
        );
        let d0_assump: Vec<&str> = ev_d0
            .get("stages")
            .unwrap()
            .get("solver")
            .unwrap()
            .get("assumptions")
            .unwrap()
            .as_array()
            .unwrap()
            .iter()
            .map(|x| x.as_str().unwrap())
            .collect();
        assert!(d0_assump.contains(&"shared_declarative_frontend_unproved"));
        assert!(!d0_assump.contains(&"cnf_reflects_spec"));

        let ltl_ok = VerifyOutput {
            status: "VERIFIED",
            mode: "ltl",
            phase: String::new(),
            trace: None,
            loop_start: None,
            detail: String::new(),
            solver_stats: SolverEvidenceStats {
                drat_checked_obligations: 1,
                sat_witnesses_checked: 2,
                rejected_obligations: 0,
            },
        };
        let ev_beyond = decl_evidence(
            "executed",
            &DeclTvEvidence::Pass {
                obligations_checked: 2,
            },
            true,
            Some(&xry_fail),
            Some(&decl_spec),
            Some(&ltl_ok),
            false,
            false,
            &ExplicitOutcome::Completed {
                states: 4,
                verdict: "VIOLATION",
                beyond_bound: true,
            },
        );
        let exp_assump: Vec<&str> = ev_beyond
            .get("stages")
            .unwrap()
            .get("explicit_search")
            .unwrap()
            .get("assumptions")
            .unwrap()
            .as_array()
            .unwrap()
            .iter()
            .map(|x| x.as_str().unwrap())
            .collect();
        assert!(exp_assump.contains(&"bounded_ltl_counterexample_beyond_bound"));
        assert!(exp_assump.contains(&"no_verdict"));
    }
}
