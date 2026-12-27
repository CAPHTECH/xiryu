//! Per-stage trust assumptions and evidence records (`xiryu-evidence/v1`, Issue #196).
//!
//! Keeps what was actually checked in a run separate from unverified components,
//! shared frontends (`xiryu-decl-ir`), and Lean model theorems (`XiryuDeclSoundness.lean`).

use xiryu_decl_ir::DeclarativeSpec;

use crate::cnf::{BoolAst, DeclKind, Mode, Spec};
use crate::json::Json;
use crate::verify::VerifyOutput;

pub const EVIDENCE_SCHEMA: &str = "xiryu-evidence/v1";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CodeRef {
    pub path: String,
    pub symbol: Option<String>,
    pub line: Option<usize>,
    pub role: String,
    pub decl: Option<String>,
    pub id: Option<String>,
}

fn split_src_line_col(s: &str) -> (&str, Option<usize>) {
    let bytes = s.as_bytes();
    if let Some((head, tail)) = s.rsplit_once(':') {
        if !head.is_empty() && !tail.is_empty() && tail.bytes().all(|b| b.is_ascii_digit()) {
            if let Some((head2, tail2)) = head.rsplit_once(':') {
                if !head2.is_empty() && !tail2.is_empty() && tail2.bytes().all(|b| b.is_ascii_digit()) {
                    return (head2, tail2.parse::<usize>().ok());
                }
            }
            return (head, tail.parse::<usize>().ok());
        }
    }
    let _ = bytes;
    (s, None)
}

fn code_ref_role(target_kind: &str) -> &str {
    match target_kind {
        "action" | "trans" => "action",
        "property" => "invariant",
        "assume" | "deny" => "guard",
        other => other,
    }
}

pub(crate) fn sort_and_dedup_code_refs(out: &mut Vec<CodeRef>) {
    out.sort_by(|a, b| {
        (
            a.path.as_str(),
            a.line.unwrap_or(0),
            a.symbol.as_deref().unwrap_or(""),
            a.role.as_str(),
            a.decl.as_deref().unwrap_or(""),
            a.id.as_deref().unwrap_or(""),
        )
            .cmp(&(
                b.path.as_str(),
                b.line.unwrap_or(0),
                b.symbol.as_deref().unwrap_or(""),
                b.role.as_str(),
                b.decl.as_deref().unwrap_or(""),
                b.id.as_deref().unwrap_or(""),
            ))
    });
    out.dedup();
}

pub fn extract_code_refs(anns: &crate::annotations::SpecAnnotations) -> Vec<CodeRef> {
    let mut out = Vec::new();
    for ann in anns.by_loc.values() {
        let role = code_ref_role(&ann.target_kind).to_owned();
        for raw in &ann.src {
            if raw.contains("://") {
                continue;
            }
            let (before_hash, symbol) = match raw.split_once('#') {
                Some((b, a)) => (b, (!a.is_empty()).then(|| a.to_owned())),
                None => (raw.as_str(), None),
            };
            let (path_part, line) = split_src_line_col(before_hash);
            if path_part.is_empty() {
                continue;
            }
            out.push(CodeRef {
                path: path_part.to_owned(),
                symbol,
                line,
                role: role.clone(),
                decl: ann.target_name.clone(),
                id: ann.id.clone(),
            });
        }
    }
    sort_and_dedup_code_refs(&mut out);
    out
}

pub fn scope_kind_for(status: &str, mode: Option<&str>) -> &'static str {
    match (status, mode) {
        ("VERIFIED", Some("induction" | "ltl_complete")) => "unbounded_proof",
        ("VERIFIED", Some("bmc" | "ltl")) => "bounded_check",
        ("VIOLATION", _) => "single_trace",
        _ => "no_verdict",
    }
}

pub fn is_kernel_certified(ev: &Json, status: &str) -> bool {
    if status != "VERIFIED" {
        return false;
    }
    let Some(stages) = ev.get("stages") else {
        return false;
    };
    let Some(solver) = stages.get("solver") else {
        return false;
    };
    let solver_ok = solver.get("status").and_then(Json::as_str) == Some("checked")
        && matches!(
            solver.get("evidence_kind").and_then(Json::as_str),
            Some("unsat_drat_kernel_checked" | "unsat_drat_kernel_rechecked")
        )
        && solver
            .get("drat_checked_obligations")
            .and_then(Json::as_i64)
            .is_some_and(|n| n > 0)
        && solver
            .get("rejected_obligations")
            .and_then(Json::as_i64)
            == Some(0);
    if !solver_ok {
        return false;
    }
    match ev.get("surface").and_then(Json::as_str) {
        Some("declarative_dsfl") => {
            let tv_status = stages
                .get("dsfl_translation")
                .and_then(|s| s.get("status"))
                .and_then(Json::as_str);
            return matches!(tv_status, Some("checked" | "not_applicable"));
        }
        Some(crate::verified_domain_spec::NATIVE_DOMAIN_SURFACE) => {
            let tv_status = stages
                .get("dsfl_translation")
                .and_then(|s| s.get("status"))
                .and_then(Json::as_str);
            return tv_status == Some("checked");
        }
        _ => {}
    }
    true
}

pub(crate) fn code_ref_to_json(cr: &CodeRef) -> Json {
    Json::Object(vec![
        ("path".into(), Json::Str(cr.path.clone())),
        ("symbol".into(), opt_str(cr.symbol.as_deref())),
        (
            "line".into(),
            cr.line.map_or(Json::Null, |n| Json::Int(n as i64)),
        ),
        ("role".into(), Json::Str(cr.role.clone())),
        ("decl".into(), opt_str(cr.decl.as_deref())),
        ("id".into(), opt_str(cr.id.as_deref())),
    ])
}

/// Attach backward-compatible bridge metadata (`spec_sha256`, `scope_kind`, `bound_steps`,
/// `kernel_certified`, `code_refs`) to an `xiryu-evidence/v1` JSON object.
pub fn attach_bridge_metadata(
    ev: &mut Json,
    status: &str,
    mode: Option<&str>,
    bound_steps: Option<usize>,
    spec_sha256: Option<&str>,
    code_refs: &[CodeRef],
) {
    let certified = is_kernel_certified(ev, status);
    let kind = scope_kind_for(status, mode);
    if let Json::Object(entries) = ev {
        let insert_if_missing = |entries: &mut Vec<(String, Json)>, key: &str, val: Json| {
            if !entries.iter().any(|(k, _)| k == key) {
                entries.push((key.to_owned(), val));
            }
        };
        insert_if_missing(entries, "spec_sha256", opt_str(spec_sha256));
        insert_if_missing(entries, "scope_kind", Json::Str(kind.into()));
        insert_if_missing(
            entries,
            "bound_steps",
            bound_steps.map_or(Json::Null, |n| Json::Int(n as i64)),
        );
        insert_if_missing(entries, "kernel_certified", Json::Bool(certified));
        insert_if_missing(
            entries,
            "code_refs",
            Json::Array(code_refs.iter().map(code_ref_to_json).collect()),
        );
    }
}

/// Idempotently attach Tier 1 `external_frontend` disclosure for `x.frontend.origin`
/// annotations without modifying `kernel_certified` (`Issue #421`).
pub fn apply_frontend_origins(ev: &mut Json, origins: &[String]) {
    use crate::meta_origin_impl::DefaultMetaOriginPolicy;
    use crate::meta_origin_spec::MetaOriginPolicy;
    DefaultMetaOriginPolicy.attach_origin_evidence(ev, origins);
}

/// Fail closed with `TierConflict` (exit 2) if an evidence record already carries Tier 1
/// `external_frontend` disclosure (`Issue #423`).
pub fn check_tier2_evidence_no_tier1_conflict(
    ev: &Json,
    domain_name: &str,
    source_name: &str,
) -> Result<(), crate::verified_domain_spec::VerifiedDomainError> {
    use crate::meta_origin_spec::EXTERNAL_FRONTEND_ASSUMPTION;
    use crate::verified_domain_spec::VerifiedDomainError;
    let has_ext_obj = ev
        .get("external_frontend")
        .and_then(|v| v.get("present"))
        .and_then(Json::as_bool)
        == Some(true);
    let has_ext_assumption = ev
        .get("assumptions")
        .and_then(Json::as_array)
        .is_some_and(|arr| {
            arr.iter()
                .any(|item| item.as_str() == Some(EXTERNAL_FRONTEND_ASSUMPTION))
        });
    if has_ext_obj || has_ext_assumption {
        return Err(VerifiedDomainError::TierConflict {
            domain: domain_name.to_string(),
            source_name: source_name.to_string(),
            detail: "cannot combine Tier 1 external_frontend evidence with Tier 2 native_verified_domain".to_string(),
        });
    }
    Ok(())
}

/// Idempotently attach Tier 2 `native_domain` disclosure for a verified native domain run
/// without inserting Tier 1 `external_frontend` or flipping `kernel_certified` (`Issue #423`).
pub fn apply_tier2_domain_evidence(
    ev: &mut Json,
    domain_name: &str,
    source_name: &str,
    level: crate::verified_domain_spec::Tier2Assurance,
    tv_obligations: usize,
) -> Result<(), crate::verified_domain_spec::VerifiedDomainError> {
    use crate::verified_domain_impl::DefaultVerifiedDomainEngine;
    use crate::verified_domain_spec::VerifiedDomainEngine;
    check_tier2_evidence_no_tier1_conflict(ev, domain_name, source_name)?;
    DefaultVerifiedDomainEngine.attach_tier2_evidence(ev, domain_name, level, tv_obligations);
    Ok(())
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum XryFailStage {
    PreParse,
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
        XryFailStage::PreParse => ("not_run", false, SolverStageInput::NotRun),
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

pub fn core_xry_post_solver_export_error(spec: &Spec, out: &VerifyOutput) -> Json {
    let mut doc = core_xry_success(spec, out);
    if let Json::Object(entries) = &mut doc {
        for (k, v) in entries.iter_mut() {
            if k == "assumptions" {
                if let Json::Array(arr) = v {
                    for extra in ["proof_bundle_export_failed", "no_verdict"] {
                        if !arr.iter().any(|x| x.as_str() == Some(extra)) {
                            arr.push(Json::Str(extra.to_owned()));
                        }
                    }
                }
            }
        }
    }
    doc
}

pub fn attach_proof_bundle_export(ev: &mut Json, summary: &crate::proof_bundle::BundleExportSummary) {
    if let Json::Object(entries) = ev {
        entries.push((
            "proof_bundle".into(),
            Json::Object(vec![
                ("schema".into(), Json::Str(summary.schema.into())),
                ("action".into(), Json::Str("export".into())),
                ("bundle_dir".into(), Json::Str(summary.bundle_dir.clone())),
                (
                    "manifest_sha256".into(),
                    Json::Str(summary.manifest_sha256.clone()),
                ),
                ("spec_sha256".into(), Json::Str(summary.spec_sha256.clone())),
                ("dependency_count".into(), Json::Int(summary.dep_count as i64)),
                (
                    "obligation_count".into(),
                    Json::Int(summary.obligation_count as i64),
                ),
                ("steps".into(), Json::Int(summary.steps as i64)),
            ]),
        ));
    }
}

pub fn recheck_bundle_evidence(
    bundle_label: &str,
    expected_manifest_sha256: &str,
    live_parse_status: &'static str,
    kernel_stage_ran: bool,
    summary: Option<&crate::proof_bundle::RecheckSummary>,
) -> Json {
    let shared_frontend = Json::Object(vec![
        ("present".into(), Json::Bool(false)),
        ("component".into(), Json::Null),
        ("shared_by".into(), Json::Array(Vec::new())),
        ("checked_by_tv".into(), Json::Bool(false)),
        ("assumption".into(), Json::Null),
    ]);

    let (p_json, p_assump) = match live_parse_status {
        "not_run" => (
            Json::Object(vec![
                ("subject".into(), Json::Str("xry_spec_and_includes".into())),
                ("component".into(), Json::Str("xry_parser".into())),
                ("shared_frontend".into(), Json::Bool(false)),
                ("status".into(), Json::Str("not_run".into())),
                ("evidence_kind".into(), Json::Str("none".into())),
                ("assumptions".into(), Json::Array(Vec::new())),
            ]),
            Vec::new(),
        ),
        other => parsing_stage(false, other),
    };

    let (tv_json, tv_assump) = dsfl_translation_stage(false, &DeclTvEvidence::NotRun);
    let (lean_ref, _) = lean_model_reference(None, None);
    let cnf_assump = if summary.is_some_and(|s| s.status == "VERIFIED") {
        vec![
            "cnf_encoding_not_rechecked",
            "saved_cnf_unvalidated_against_spec",
        ]
    } else {
        vec![
            "cnf_encoding_not_rechecked",
            "saved_cnf_unvalidated_against_spec",
            "no_verdict",
        ]
    };
    let cnf_json = Json::Object(vec![
        ("subject".into(), Json::Str("spec_to_dimacs_cnf".into())),
        ("status".into(), Json::Str("not_run".into())),
        ("evidence_kind".into(), Json::Str("none".into())),
        ("lean_model_reference".into(), lean_ref),
        ("assumptions".into(), str_array(&cnf_assump)),
    ]);

    let (sol_status, sol_kind, drat_checked, rejected, sol_assump): (
        &str,
        &str,
        usize,
        usize,
        Vec<&'static str>,
    ) = match summary {
        Some(res) if res.status == "VERIFIED" => (
            "checked",
            "unsat_drat_kernel_rechecked",
            res.drat_checked_obligations,
            0,
            vec![
                "xiryu_kernel_tcb",
                "saved_cnf_unvalidated_against_spec",
                "non_vacuity_not_rechecked",
                "manifest_trust_depends_on_external_sha256",
                "bounded_depth_only",
            ],
        ),
        Some(res) if res.status == "REJECTED" => (
            "failed",
            "kernel_rejected",
            res.drat_checked_obligations,
            res.rejected_obligations,
            vec!["no_verdict"],
        ),
        None if kernel_stage_ran => ("failed", "none", 0, 0, vec!["no_verdict"]),
        None => ("not_run", "none", 0, 0, vec!["no_verdict"]),
        _ => ("failed", "none", 0, 0, vec!["no_verdict"]),
    };
    let sol_json = Json::Object(vec![
        ("subject".into(), Json::Str("saved_bmc_cnf_drat_obligations".into())),
        ("status".into(), Json::Str(sol_status.into())),
        ("evidence_kind".into(), Json::Str(sol_kind.into())),
        ("solver_trusted".into(), Json::Bool(false)),
        ("drat_checked_obligations".into(), Json::Int(drat_checked as i64)),
        ("sat_witnesses_checked".into(), Json::Int(0)),
        ("semantics_replayed".into(), Json::Bool(false)),
        ("rejected_obligations".into(), Json::Int(rejected as i64)),
        ("assumptions".into(), str_array(&sol_assump)),
    ]);

    let (exp_json, exp_assump) = explicit_search_stage(None, &ExplicitOutcome::NotApplicable);

    let mut all_assumptions = Vec::new();
    for group in [&p_assump, &tv_assump, &cnf_assump, &sol_assump, &exp_assump] {
        for &item in group {
            push_unique(&mut all_assumptions, item);
        }
    }

    let pb_json = Json::Object(vec![
        (
            "schema".into(),
            Json::Str(crate::proof_bundle::PROOF_BUNDLE_SCHEMA.into()),
        ),
        ("action".into(), Json::Str("recheck".into())),
        ("bundle_dir".into(), Json::Str(bundle_label.to_owned())),
        (
            "manifest_sha256".into(),
            Json::Str(
                summary
                    .map(|s| s.manifest_sha256.clone())
                    .unwrap_or_else(|| expected_manifest_sha256.to_ascii_lowercase()),
            ),
        ),
        (
            "spec_sha256".into(),
            summary.map_or(Json::Null, |s| Json::Str(s.spec_sha256.clone())),
        ),
        (
            "spec_matched_live_input".into(),
            summary
                .and_then(|s| s.spec_matched_live_input)
                .map_or(Json::Null, Json::Bool),
        ),
        (
            "obligation_count".into(),
            summary.map_or(Json::Null, |s| Json::Int(s.obligation_count as i64)),
        ),
        (
            "obligations_checked".into(),
            Json::Int(summary.map_or(0, |s| s.obligations_checked as i64)),
        ),
        (
            "drat_checked_obligations".into(),
            Json::Int(summary.map_or(0, |s| s.drat_checked_obligations as i64)),
        ),
        (
            "rejected_obligations".into(),
            Json::Int(summary.map_or(0, |s| s.rejected_obligations as i64)),
        ),
        (
            "steps".into(),
            summary.map_or(Json::Null, |s| Json::Int(s.steps as i64)),
        ),
        ("rechecked_by_kernel_only".into(), Json::Bool(true)),
        (
            "proves".into(),
            Json::Str("saved_cnf_formulas_unsat_under_kernel_and_pinned_digests".into()),
        ),
        (
            "does_not_prove".into(),
            str_array(&[
                "spec_to_cnf_translation_soundness",
                "initial_state_non_vacuity",
                "producer_authenticity",
                "unbounded_property_satisfaction",
            ]),
        ),
    ]);

    let mut doc = Json::Object(vec![
        ("schema".into(), Json::Str(EVIDENCE_SCHEMA.into())),
        ("surface".into(), Json::Str("core_xry_proof_bundle".into())),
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
        ("proof_bundle".into(), pb_json),
        ("assumptions".into(), owned_str_array(&all_assumptions)),
    ]);
    let status = summary.map_or("ERROR", |s| s.status);
    attach_bridge_metadata(
        &mut doc,
        status,
        Some("bmc"),
        summary.map(|s| s.steps),
        summary.map(|s| s.spec_sha256.as_str()),
        &[],
    );
    doc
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

    #[test]
    fn extract_code_refs_parses_paths_lines_symbols_and_roles() {
        let spec_text = r#"mode bmc
steps 1
#: src: src/escrow.rs:10#Escrow::flag
var a
#: src: src/escrow.rs:42:5#Escrow::release, src/escrow.rs, https://example.com/spec#ignore
action pay: not a => next.a
#: src: src/guard.rs#check_pre
assume not a
#: id: prop_safe
#: src: src/escrow.rs:99#Escrow::invariant, src/escrow.rs:99#Escrow::invariant
forbid a
"#;
        let spec = parse_xry_spec(spec_text).unwrap();
        let anns = crate::annotations::read_xry_annotations(spec_text, None, Some("t.xry"), &spec).unwrap();
        let refs = extract_code_refs(&anns);
        assert_eq!(
            refs,
            vec![
                CodeRef {
                    path: "src/escrow.rs".into(),
                    symbol: None,
                    line: None,
                    role: "action".into(),
                    decl: Some("pay".into()),
                    id: None,
                },
                CodeRef {
                    path: "src/escrow.rs".into(),
                    symbol: Some("Escrow::flag".into()),
                    line: Some(10),
                    role: "var".into(),
                    decl: Some("a".into()),
                    id: None,
                },
                CodeRef {
                    path: "src/escrow.rs".into(),
                    symbol: Some("Escrow::release".into()),
                    line: Some(42),
                    role: "action".into(),
                    decl: Some("pay".into()),
                    id: None,
                },
                CodeRef {
                    path: "src/escrow.rs".into(),
                    symbol: Some("Escrow::invariant".into()),
                    line: Some(99),
                    role: "invariant".into(),
                    decl: None,
                    id: Some("prop_safe".into()),
                },
                CodeRef {
                    path: "src/guard.rs".into(),
                    symbol: Some("check_pre".into()),
                    line: None,
                    role: "guard".into(),
                    decl: None,
                    id: None,
                },
            ]
        );
    }

    #[test]
    fn scope_kind_and_kernel_certified_are_fail_closed() {
        assert_eq!(scope_kind_for("VERIFIED", Some("induction")), "unbounded_proof");
        assert_eq!(scope_kind_for("VERIFIED", Some("ltl_complete")), "unbounded_proof");
        assert_eq!(scope_kind_for("VERIFIED", Some("bmc")), "bounded_check");
        assert_eq!(scope_kind_for("VERIFIED", Some("ltl")), "bounded_check");
        assert_eq!(scope_kind_for("VIOLATION", Some("bmc")), "single_trace");
        for st in ["INCONCLUSIVE", "VACUOUS", "REJECTED", "SPEC ERROR", "ERROR", "DOMAIN MISMATCH"] {
            assert_eq!(scope_kind_for(st, Some("induction")), "no_verdict");
        }

        let Some(cfg) = solver_cfg() else { return };
        let min_xry = "mode bmc\nsteps 1\nvar a\nvar b\ninit not a and not b\naction allow_a: not a and not b => next.a\nforbid a and b\n";
        let spec = parse_xry_spec(min_xry).unwrap();
        let out = verify_spec(&cfg, &spec).unwrap();
        let mut ev = core_xry_success(&spec, &out);
        attach_bridge_metadata(&mut ev, "VERIFIED", Some("bmc"), Some(1), Some("deadbeef"), &[]);
        assert_eq!(ev.get("scope_kind").and_then(Json::as_str), Some("bounded_check"));
        assert_eq!(ev.get("bound_steps").and_then(Json::as_i64), Some(1));
        assert_eq!(ev.get("spec_sha256").and_then(Json::as_str), Some("deadbeef"));
        assert_eq!(ev.get("kernel_certified").and_then(Json::as_bool), Some(true));
        assert!(!is_kernel_certified(&ev, "VACUOUS"));
        assert!(!is_kernel_certified(&ev, "INCONCLUSIVE"));
        assert!(!is_kernel_certified(&ev, "VIOLATION"));
        assert!(!is_kernel_certified(&ev, "REJECTED"));

        let mut decl_tv_fail = decl_evidence(
            "executed",
            &DeclTvEvidence::Fail { obligations_checked: 2 },
            true,
            Some(&spec),
            None,
            Some(&out),
            false,
            false,
            &ExplicitOutcome::NotRun,
        );
        attach_bridge_metadata(&mut decl_tv_fail, "VERIFIED", Some("bmc"), Some(1), None, &[]);
        assert_eq!(decl_tv_fail.get("kernel_certified").and_then(Json::as_bool), Some(false));

        // Tier 2 native_verified_domain: checked TV + solver ok -> certified; not_applicable -> false.
        let mut t2_ok = decl_evidence(
            "executed",
            &DeclTvEvidence::Pass { obligations_checked: 2 },
            true,
            Some(&spec),
            None,
            Some(&out),
            false,
            false,
            &ExplicitOutcome::NotRun,
        );
        apply_tier2_domain_evidence(
            &mut t2_ok,
            "fixture_sm",
            "a.fsmx",
            crate::verified_domain_spec::Tier2Assurance::NativeDomainTvExplore,
            2,
        )
        .unwrap();
        attach_bridge_metadata(&mut t2_ok, "VERIFIED", Some("bmc"), Some(1), None, &[]);
        assert_eq!(
            t2_ok.get("surface").and_then(Json::as_str),
            Some(crate::verified_domain_spec::NATIVE_DOMAIN_SURFACE)
        );
        assert_eq!(t2_ok.get("kernel_certified").and_then(Json::as_bool), Some(true));
        assert!(t2_ok.get("external_frontend").is_none());
        assert_eq!(
            t2_ok.get("native_domain").and_then(|v| v.get("assurance")).and_then(Json::as_str),
            Some(crate::verified_domain_spec::NATIVE_DOMAIN_ASSURANCE_TAG_EXPLORE)
        );
        assert_eq!(
            t2_ok.get("shared_frontend").and_then(|v| v.get("present")).and_then(Json::as_bool),
            Some(false)
        );

        let mut t2_na = decl_evidence(
            "executed",
            &DeclTvEvidence::NotApplicable,
            true,
            Some(&spec),
            None,
            Some(&out),
            false,
            false,
            &ExplicitOutcome::NotRun,
        );
        apply_tier2_domain_evidence(
            &mut t2_na,
            "fixture_sm",
            "a.fsmx",
            crate::verified_domain_spec::Tier2Assurance::None,
            0,
        )
        .unwrap();
        attach_bridge_metadata(&mut t2_na, "VERIFIED", Some("bmc"), Some(1), None, &[]);
        assert_eq!(t2_na.get("kernel_certified").and_then(Json::as_bool), Some(false));

        // Reject mixing Tier 1 external_frontend with Tier 2 native_verified_domain.
        let mut t1_conflict = t2_ok.clone();
        apply_frontend_origins(&mut t1_conflict, &["gen/1.0".to_string()]);
        let err = apply_tier2_domain_evidence(
            &mut t1_conflict,
            "fixture_sm",
            "a.fsmx",
            crate::verified_domain_spec::Tier2Assurance::NativeDomainTv,
            2,
        )
        .expect_err("Tier 1 + Tier 2 must fail closed");
        assert_eq!(err.exit_code(), 2);
        assert!(err.to_string().contains("TIER CONFLICT"), "{err}");
    }
}
