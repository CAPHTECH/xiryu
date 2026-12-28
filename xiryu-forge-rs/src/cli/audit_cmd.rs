//! Phase C host adapter for `xiryu check --audit` (Issue #452, schema `xiryu-audit/v1`).
//!
//! Parses, lowers, and validates the target spec **once** in `parse_once` (1-step DRAT TV with
//! `TvScope::IncludeTransitions` applies to declarative, Tier 2, and plugin models, not core
//! `.xry`), then reuses that loaded model in-process across `check`, `capability`, `ambiguity`,
//! and `structure`. `meta` re-parses mutated clones of the in-memory primary source and may still
//! resolve includes/schemas from disk. Validation, short-circuit disclosure, `NOT_REQUESTED`
//! handling, max exit-code aggregation, `next_action`, and JSON serialization are delegated
//! strictly to [`crate::audit_impl::DefaultAuditEngine`].

use std::fs;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use xiryu_decl_ir::{DeclarativeSchema, DeclarativeSpec};

use super::tools::{
    self, check_exit_code, domains_dir_if_present, is_declarative_domain_arg,
    is_python_domain_dir, resolve_schema_source_arg, templates_dir_if_present, CliErr,
    DEFAULT_REFERENCE_TIMEOUT_S,
};
use super::{
    ambiguity, capability, check_solver, include_base_for_path, read_utf8_file, structure_audit,
    structure_source,
};
use crate::audit_impl::DefaultAuditEngine;
use crate::audit_spec::{
    AuditEngine as _, AuditParsedModel, AuditReport, AuditRequest, AuditStageFailure,
    AuditStageName, AuditStageResult, AuditStageRunner,
};
use crate::cnf::{Mode, Spec};
use crate::decl::{sem_object_to_tv, DEFAULT_EXPLICIT_MAX_STATES};
use crate::decl_meta::{handle_decl_meta, handle_verified_domain_meta};
use crate::json::Json;
use crate::solver::SolverConfig;
use crate::tv::{validate_translation_for, BSemantics, TvScope};
use crate::verify::verify_spec;
use crate::xry_meta::handle_meta_xry;
use crate::xry_parser::parse_xry_spec;

/// Host-side options specific to `xiryu check --audit` that live outside `AuditRequest`.
#[derive(Debug, Clone, Default)]
pub(super) struct AuditCliOptions {
    pub(super) req_files: Vec<PathBuf>,
    pub(super) observe: Vec<String>,
    pub(super) input_actions: Vec<String>,
    pub(super) run_structure: bool,
    pub(super) run_meta: bool,
    pub(super) strict: bool,
    pub(super) reference_timeout: Option<f64>,
    pub(super) reference_memory: Option<i64>,
    pub(super) require_reference: bool,
    pub(super) verbose: bool,
}

enum LoadedDomain {
    CoreXry,
    Declarative {
        schema_source: String,
        schema: DeclarativeSchema,
        decl: DeclarativeSpec,
        frontend_origins: Vec<String>,
    },
    VerifiedDomain {
        domain_name: String,
        decl: DeclarativeSpec,
    },
    FrontendTier1 {
        _compiled: crate::frontend_plugin_stdio::CompiledTier1Files,
        schema_source: String,
        schema: DeclarativeSchema,
        decl: DeclarativeSpec,
        dsl_text: String,
        frontend_origins: Vec<String>,
    },
    FrontendTier2 {
        domain_name: String,
        schema_toml: String,
        schema: DeclarativeSchema,
        decl: DeclarativeSpec,
    },
}

struct LoadedAuditModel {
    cfg: SolverConfig,
    spec_label: String,
    source_text: String,
    base_dir: Option<PathBuf>,
    source_name: Option<String>,
    xry_text: String,
    spec: Spec,
    sem: BSemantics,
    tv_summary: Option<String>,
    domain: LoadedDomain,
}

impl LoadedAuditModel {
    fn decl_pair(&self) -> Option<(DeclarativeSpec, Option<DeclarativeSchema>)> {
        match &self.domain {
            LoadedDomain::CoreXry => None,
            LoadedDomain::Declarative { schema, decl, .. }
            | LoadedDomain::FrontendTier1 { schema, decl, .. }
            | LoadedDomain::FrontendTier2 { schema, decl, .. } => {
                Some((decl.clone(), Some(schema.clone())))
            }
            LoadedDomain::VerifiedDomain { decl, .. } => Some((decl.clone(), None)),
        }
    }

    fn decl_and_schema(&self) -> Option<(DeclarativeSpec, Option<&DeclarativeSchema>)> {
        match &self.domain {
            LoadedDomain::CoreXry => None,
            LoadedDomain::Declarative { schema, decl, .. }
            | LoadedDomain::FrontendTier1 { schema, decl, .. }
            | LoadedDomain::FrontendTier2 { schema, decl, .. } => Some((decl.clone(), Some(schema))),
            LoadedDomain::VerifiedDomain { decl, .. } => Some((decl.clone(), None)),
        }
    }

    fn tier2_domain_name(&self) -> Option<&str> {
        match &self.domain {
            LoadedDomain::VerifiedDomain { domain_name, .. }
            | LoadedDomain::FrontendTier2 { domain_name, .. } => Some(domain_name.as_str()),
            _ => None,
        }
    }

    fn tier1_origins(&self) -> &[String] {
        match &self.domain {
            LoadedDomain::Declarative {
                frontend_origins, ..
            }
            | LoadedDomain::FrontendTier1 {
                frontend_origins, ..
            } => frontend_origins.as_slice(),
            _ => &[],
        }
    }
}

struct HostAuditRunner<'a> {
    opts: &'a AuditCliOptions,
    registry: &'a crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
    loaded: Option<LoadedAuditModel>,
    parse_calls: u64,
}

impl<'a> HostAuditRunner<'a> {
    fn new(
        opts: &'a AuditCliOptions,
        registry: &'a crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
    ) -> Self {
        Self {
            opts,
            registry,
            loaded: None,
            parse_calls: 0,
        }
    }

    fn load_error(
        status: &str,
        exit_code: u8,
        scope: &str,
        unmodeled: &str,
        detail: String,
    ) -> AuditStageFailure {
        AuditStageFailure {
            status: status.to_owned(),
            exit_code,
            assurance: None,
            scope: scope.to_owned(),
            unmodeled: unmodeled.to_owned(),
            detail,
            report: None,
        }
    }

    fn stage_error(
        stage: AuditStageName,
        status: &str,
        exit_code: u8,
        detail: String,
    ) -> AuditStageResult {
        AuditStageResult {
            stage,
            executed: true,
            status: status.to_owned(),
            exit_code: Some(exit_code),
            assurance: None,
            scope: format!("{} failed before completing", stage.as_str()),
            unmodeled: format!("{} remains unchecked due to error", stage.as_str()),
            detail,
            report: None,
        }
    }

    fn run_check_stage(&self, model: &LoadedAuditModel, req: &AuditRequest) -> AuditStageResult {
        let mut cur_spec = model.spec.clone();
        let mut auto_steps_log: Vec<String> = Vec::new();
        let verify_res = if let Some(target_steps) = req.auto_steps {
            if !matches!(cur_spec.mode, Mode::LtlComplete | Mode::Induction) {
                return Self::stage_error(
                    AuditStageName::Check,
                    "ERROR",
                    2,
                    "--auto-steps is only supported for `mode induction` and `mode ltl_complete`"
                        .to_owned(),
                );
            }
            let start = if matches!(cur_spec.mode, Mode::LtlComplete) {
                cur_spec.steps.max(1)
            } else {
                cur_spec.steps
            };
            if (target_steps as usize) < start {
                return Self::stage_error(
                    AuditStageName::Check,
                    "ERROR",
                    2,
                    format!("--auto-steps ({target_steps}) must be >= starting steps ({start})"),
                );
            }
            let end = target_steps as usize;
            let mut last = None;
            for cur in start..=end {
                let mut stepped = cur_spec.clone();
                stepped.steps = cur;
                let mut r = match verify_spec(&model.cfg, &stepped) {
                    Ok(r) => r,
                    Err(e) => {
                        return Self::stage_error(
                            AuditStageName::Check,
                            "ERROR",
                            2,
                            e.message().to_owned(),
                        );
                    }
                };
                if r.status == "VERIFIED" && matches!(cur_spec.mode, Mode::Induction) {
                    r.detail = format!("{} at steps={cur} (--auto-steps)", r.detail);
                }
                let retry = (r.status == "INCONCLUSIVE"
                    || (r.status == "VACUOUS" && r.phase == "fair_run"))
                    && cur < end;
                if retry {
                    auto_steps_log.push(format!(
                        "[xiryu] steps={cur}: {} ({}), trying steps={}...",
                        r.status,
                        r.phase,
                        cur + 1
                    ));
                }
                cur_spec.steps = cur;
                last = Some(r);
                if !retry {
                    break;
                }
            }
            last.expect("range start..=end is non-empty")
        } else {
            match verify_spec(&model.cfg, &cur_spec) {
                Ok(r) => r,
                Err(e) => {
                    return Self::stage_error(
                        AuditStageName::Check,
                        "ERROR",
                        2,
                        e.message().to_owned(),
                    );
                }
            }
        };

        let mut status = verify_res.status.to_owned();
        let mut detail = verify_res.detail.clone();
        let mut code = check_exit_code(&status) as u8;
        let mode_str = cur_spec.mode.as_str().to_owned();
        let mut explicit_note: Option<String> = None;

        // Cross-check declarative models against Path B explicit search (matching `xiryu check --domain`).
        if !matches!(model.domain, LoadedDomain::CoreXry)
            && matches!(status.as_str(), "VERIFIED" | "VIOLATION")
        {
            let mut sem = model.sem.clone();
            sem.horizon = cur_spec.steps;
            let timeout_s = self
                .opts
                .reference_timeout
                .unwrap_or(DEFAULT_REFERENCE_TIMEOUT_S);
            let timeout_opt = timeout_s.is_finite().then_some(timeout_s);
            let cross = crate::decl::cross_check_explicit(
                &verify_res,
                &sem,
                cur_spec.steps,
                DEFAULT_EXPLICIT_MAX_STATES,
                timeout_opt,
            );
            match cross {
                Ok(crate::decl::ExplicitCheck::Completed { states, status: exp_st, .. }) => {
                    // Canonical bounded-LTL reconciliation (matches `decl.rs`): when bounded LTL
                    // returns VERIFIED within `steps` but explicit search finds an infinite fair
                    // counterexample beyond that bound, downgrade to INCONCLUSIVE (exit 3).
                    if cur_spec.mode == Mode::Ltl && exp_st == "VIOLATION" && status == "VERIFIED" {
                        status = "INCONCLUSIVE".to_owned();
                        detail = format!(
                            "NO LASSO WITHIN {} STEPS (bounded LTL), but explicit search found an infinite fair counterexample beyond this bound ({states} states); increase steps or use `mode ltl_complete`",
                            cur_spec.steps
                        );
                        code = 3;
                        explicit_note = Some(format!(
                            "bounded LTL counterexample beyond bound ({states} states explored)"
                        ));
                    } else {
                        explicit_note = Some(format!(
                            "explicit reference agreed ({exp_st}, {states} states explored)"
                        ));
                    }
                }
                Ok(crate::decl::ExplicitCheck::Truncated(reason)) => {
                    if self.opts.require_reference {
                        status = "INCONCLUSIVE".to_owned();
                        detail = format!("explicit reference truncated ({reason}) under --require-reference");
                        code = 3;
                    } else {
                        explicit_note = Some(format!("explicit reference skipped ({reason})"));
                    }
                }
                Err(crate::decl::DeclRunErr::DomainMismatch(msg)) => {
                    status = "DOMAIN MISMATCH".to_owned();
                    detail = msg;
                    code = 2;
                }
                Err(other) => {
                    status = "ERROR".to_owned();
                    detail = format!("{other:?}");
                    code = 2;
                }
            }
        }

        let assurance = match &model.domain {
            LoadedDomain::CoreXry => Some(
                if status == "VERIFIED" {
                    "xiryu-kernel DRAT proof certified"
                } else {
                    "model-level SAT/DRAT check (no proof certificate for non-VERIFIED verdict)"
                }
                .to_owned(),
            ),
            LoadedDomain::VerifiedDomain { domain_name, .. }
            | LoadedDomain::FrontendTier2 { domain_name, .. } => {
                Some(crate::verified_domain_registry::tier2_assurance_line(
                    domain_name,
                    crate::verified_domain_spec::Tier2Assurance::NativeDomainTv,
                ))
            }
            LoadedDomain::Declarative {
                frontend_origins, ..
            }
            | LoadedDomain::FrontendTier1 {
                frontend_origins, ..
            } => {
                let tv = model
                    .tv_summary
                    .as_deref()
                    .unwrap_or("1-step DRAT translation validation: PASS");
                if frontend_origins.is_empty() {
                    Some(format!("{tv}; xiryu-kernel DRAT check"))
                } else {
                    Some(format!(
                        "{tv}; {}",
                        crate::frontend_plugin_stdio::tier1_assurance_line(
                            &frontend_origins.join(", ")
                        )
                    ))
                }
            }
        };
        let base_scope = match cur_spec.mode {
            Mode::Bmc => format!("bounded model checking up to steps={}", cur_spec.steps),
            Mode::Induction => format!("k-induction at steps={}", cur_spec.steps),
            Mode::Ltl => format!("bounded LTL checking up to steps={}", cur_spec.steps),
            Mode::LtlComplete => {
                format!("complete LTL unrolling up to steps={}", cur_spec.steps)
            }
        };
        let unmodeled = if let Some(dname) = model.tier2_domain_name() {
            crate::verified_domain_registry::tier2_unmodeled_line(
                "behaviors outside the declared model and finite horizon",
                dname,
            )
        } else if !model.tier1_origins().is_empty() {
            crate::frontend_plugin_stdio::tier1_unmodeled_line(
                "behaviors outside the declared model and finite horizon",
                &model.tier1_origins().join(", "),
            )
        } else {
            "anything not modeled in the spec (environment assumptions, unmodeled implementation code, horizon limits)"
                .to_owned()
        };

        let mut rep_fields = vec![
            ("status".to_owned(), Json::Str(status.clone())),
            ("mode".to_owned(), Json::Str(mode_str)),
            ("steps".to_owned(), Json::Int(cur_spec.steps as i64)),
            ("phase".to_owned(), Json::Str(verify_res.phase.clone())),
            ("detail".to_owned(), Json::Str(detail.clone())),
            (
                "tv".to_owned(),
                model
                    .tv_summary
                    .as_deref()
                    .map_or(Json::Null, |s| Json::Str(s.to_owned())),
            ),
            (
                "explicit_check".to_owned(),
                explicit_note
                    .as_deref()
                    .map_or(Json::Null, |s| Json::Str(s.to_owned())),
            ),
        ];
        if !auto_steps_log.is_empty() {
            rep_fields.push((
                "auto_steps_log".to_owned(),
                Json::Array(auto_steps_log.into_iter().map(Json::Str).collect()),
            ));
        }

        AuditStageResult {
            stage: AuditStageName::Check,
            executed: true,
            status,
            exit_code: Some(code),
            assurance,
            scope: base_scope,
            unmodeled,
            detail,
            report: Some(Json::Object(rep_fields)),
        }
    }

    fn run_capability_stage(&self, model: &LoadedAuditModel) -> AuditStageResult {
        let Some((decl, schema)) = model.decl_and_schema() else {
            return Self::stage_error(
                AuditStageName::Capability,
                "ERROR",
                2,
                "check --audit --audit-req requires a declarative .toml domain, native verified domain, or frontend plugin"
                    .to_owned(),
            );
        };
        match capability::run_for_audit(
            &model.cfg,
            schema,
            model.spec.clone(),
            decl,
            model.sem.clone(),
            &self.opts.req_files,
            model.tier2_domain_name(),
            model.tier1_origins(),
        ) {
            Ok(out) => AuditStageResult {
                stage: AuditStageName::Capability,
                executed: true,
                status: out.status,
                exit_code: Some(out.exit_code),
                assurance: out.assurance,
                scope: out.scope,
                unmodeled: out.unmodeled,
                detail: out.detail,
                report: Some(out.report),
            },
            Err(e) => Self::stage_error(
                AuditStageName::Capability,
                if matches!(e, CliErr::Spec(_)) {
                    "SPEC ERROR"
                } else {
                    "ERROR"
                },
                2,
                tools::one_line(&match e {
                    CliErr::Msg(m) | CliErr::Spec(m) => m,
                }),
            ),
        }
    }

    fn run_ambiguity_stage(&self, model: &LoadedAuditModel) -> AuditStageResult {
        match ambiguity::run_for_audit(
            model.spec.clone(),
            model.decl_pair(),
            model.sem.clone(),
            &self.opts.observe,
            &self.opts.input_actions,
            model.tier2_domain_name(),
            model.tier1_origins(),
        ) {
            Ok(out) => AuditStageResult {
                stage: AuditStageName::Ambiguity,
                executed: true,
                status: out.status,
                exit_code: Some(out.exit_code),
                assurance: out.assurance,
                scope: out.scope,
                unmodeled: out.unmodeled,
                detail: out.detail,
                report: Some(out.report),
            },
            Err(e) => Self::stage_error(
                AuditStageName::Ambiguity,
                if matches!(e, CliErr::Spec(_)) {
                    "SPEC ERROR"
                } else {
                    "ERROR"
                },
                2,
                tools::one_line(&match e {
                    CliErr::Msg(m) | CliErr::Spec(m) => m,
                }),
            ),
        }
    }

    fn run_structure_stage(&self, model: &LoadedAuditModel) -> AuditStageResult {
        let tier1_origin =
            (!model.tier1_origins().is_empty()).then(|| model.tier1_origins().join(", "));
        match structure_audit::run_for_audit(
            model.spec_label.clone(),
            model.cfg.clone(),
            model.spec.clone(),
            model.decl_pair(),
            model.tier2_domain_name().map(str::to_owned),
            tier1_origin,
            self.opts.strict,
        ) {
            Ok(out) => {
                let detail = out
                    .lines
                    .last()
                    .cloned()
                    .unwrap_or_else(|| format!("[structure] Result: {}", out.status));
                let scope = "explicit BFS structural checks (coverage, determinism, idempotence, commutativity, scc; max_states=50000)"
                    .to_owned();
                let unmodeled = if let Some(dname) = model.tier2_domain_name() {
                    crate::verified_domain_registry::tier2_unmodeled_line(
                        "states beyond max_states=50000 or unmodeled implementation code",
                        dname,
                    )
                } else if !model.tier1_origins().is_empty() {
                    crate::frontend_plugin_stdio::tier1_unmodeled_line(
                        "states beyond max_states=50000 or unmodeled implementation code",
                        &model.tier1_origins().join(", "),
                    )
                } else {
                    "states beyond max_states=50000, custom conservation/monotonicity/symmetry properties, and unmodeled code"
                        .to_owned()
                };
                AuditStageResult {
                    stage: AuditStageName::Structure,
                    executed: true,
                    status: out.status,
                    exit_code: Some(out.exit_code),
                    assurance: Some(
                        if model.tv_summary.is_some() {
                            "1-step DRAT TV + explicit BFS structural audit"
                        } else {
                            "explicit BFS structural audit"
                        }
                        .to_owned(),
                    ),
                    scope,
                    unmodeled,
                    detail,
                    report: Some(Json::Object(vec![(
                        "lines".to_owned(),
                        Json::Array(out.lines.into_iter().map(Json::Str).collect()),
                    )])),
                }
            }
            Err((code, msg)) => Self::stage_error(
                AuditStageName::Structure,
                if code == 4 { "REJECTED" } else { "ERROR" },
                code,
                tools::one_line(&msg),
            ),
        }
    }

    fn meta_error_stage(resp: &Json, fallback: &str) -> AuditStageResult {
        let ekind = resp.get("error_kind").and_then(Json::as_str).unwrap_or("tool");
        let explicit_code = resp
            .get("exit_code")
            .and_then(Json::as_i64)
            .map(|c| c.clamp(0, 255) as u8);
        let code = if ekind == "kernel_rejected" {
            4
        } else {
            explicit_code.unwrap_or(2)
        };
        let status = match (code, ekind) {
            (4, _) => "REJECTED",
            (_, "spec") => "SPEC ERROR",
            (_, "annotation") => "ANNOTATION ERROR",
            (_, "domain_mismatch") => "DOMAIN MISMATCH",
            _ => "ERROR",
        };
        let msg = resp
            .get("message")
            .and_then(Json::as_str)
            .unwrap_or(fallback);
        Self::stage_error(AuditStageName::Meta, status, code, tools::one_line(msg))
    }

    fn classify_xry_meta_outcome(resp: &Json) -> (u8, String, String) {
        let logs = resp.get("logs").and_then(Json::as_array);
        let base_status = resp
            .get("json_report")
            .and_then(|j| j.get("base_status"))
            .and_then(Json::as_str)
            .or_else(|| {
                logs.and_then(|arr| {
                    arr.iter()
                        .filter_map(Json::as_str)
                        .find_map(|line| line.strip_prefix("[meta] Base spec: "))
                        .map(|rest| rest.split(" (").next().unwrap_or(rest).trim())
                })
            });
        let has_rejected_mutant = resp
            .get("json_report")
            .and_then(|j| j.get("weakening_mutants"))
            .and_then(Json::as_array)
            .is_some_and(|arr| {
                arr.iter().any(|m| {
                    m.get("status").and_then(Json::as_str) == Some("REJECTED")
                        || m.get("raw_status").and_then(Json::as_str) == Some("REJECTED")
                })
            })
            || resp
                .get("json_report")
                .and_then(|j| j.get("property_strengthening"))
                .and_then(Json::as_array)
                .is_some_and(|arr| {
                    arr.iter().any(|m| {
                        m.get("status").and_then(Json::as_str) == Some("REJECTED")
                            || m.get("raw_status").and_then(Json::as_str) == Some("REJECTED")
                    })
                })
            || resp
                .get("json_report")
                .and_then(|j| j.get("liveness_support"))
                .and_then(Json::as_array)
                .is_some_and(|arr| {
                    arr.iter().any(|m| {
                        m.get("status").and_then(Json::as_str) == Some("REJECTED")
                            || m.get("raw_status").and_then(Json::as_str) == Some("REJECTED")
                    })
                });
        let detail = logs
            .and_then(|arr| arr.iter().rev().filter_map(Json::as_str).next())
            .unwrap_or("")
            .to_owned();
        if base_status == Some("REJECTED") || has_rejected_mutant {
            (4, "REJECTED".to_owned(), if detail.is_empty() { "REJECTED".to_owned() } else { detail })
        } else if base_status == Some("VACUOUS") {
            (3, "VACUOUS".to_owned(), if detail.is_empty() { "VACUOUS".to_owned() } else { detail })
        } else if base_status == Some("INCONCLUSIVE") {
            (3, "INCONCLUSIVE".to_owned(), if detail.is_empty() { "INCONCLUSIVE".to_owned() } else { detail })
        } else if resp.get("ok").and_then(Json::as_bool) == Some(true) {
            (0, "PASS".to_owned(), if detail.is_empty() { "PASS".to_owned() } else { detail })
        } else {
            (1, "VIOLATION".to_owned(), if detail.is_empty() { "VIOLATION".to_owned() } else { detail })
        }
    }

    fn run_meta_stage(&self, model: &LoadedAuditModel, req: &AuditRequest) -> AuditStageResult {
        match &model.domain {
            LoadedDomain::CoreXry => {
                let pvec = vec![
                    ("spec_text".to_owned(), Json::Str(model.xry_text.clone())),
                    (
                        "base_dir".to_owned(),
                        model
                            .base_dir
                            .as_ref()
                            .map(|p| Json::Str(p.to_string_lossy().into_owned()))
                            .unwrap_or(Json::Null),
                    ),
                    (
                        "source_name".to_owned(),
                        model
                            .source_name
                            .clone()
                            .map(Json::Str)
                            .unwrap_or(Json::Null),
                    ),
                    ("include_json_report".to_owned(), Json::Bool(true)),
                ];
                let (ok, resp) = handle_meta_xry(&model.cfg, &Json::Object(pvec));
                if !ok {
                    return Self::meta_error_stage(&resp, "meta failed");
                }
                let (code, status, detail) = Self::classify_xry_meta_outcome(&resp);
                AuditStageResult {
                    stage: AuditStageName::Meta,
                    executed: true,
                    status,
                    exit_code: Some(code),
                    assurance: Some("mutation sensitivity audit over core .xry".to_owned()),
                    scope: "synthesized single-edit mutants checked against declared properties (re-parses mutated clones of in-memory primary source; includes/schemas may still be resolved from disk)"
                        .to_owned(),
                    unmodeled:
                        "higher-order mutants, missing requirements, and unmodeled implementation code"
                            .to_owned(),
                    detail,
                    report: resp.get("json_report").cloned(),
                }
            }
            LoadedDomain::Declarative { schema_source, .. }
            | LoadedDomain::FrontendTier1 { schema_source, .. } => {
                let spec_text = match &model.domain {
                    LoadedDomain::FrontendTier1 { dsl_text, .. } => dsl_text.clone(),
                    _ => model.source_text.clone(),
                };
                let mut pvec = vec![
                    ("schema_source".to_owned(), Json::Str(schema_source.clone())),
                    ("spec_text".to_owned(), Json::Str(spec_text)),
                    (
                        "base_dir".to_owned(),
                        model
                            .base_dir
                            .as_ref()
                            .map(|p| Json::Str(p.to_string_lossy().into_owned()))
                            .unwrap_or(Json::Null),
                    ),
                    (
                        "source_name".to_owned(),
                        model
                            .source_name
                            .clone()
                            .map(Json::Str)
                            .unwrap_or(Json::Null),
                    ),
                    (
                        "auto_steps".to_owned(),
                        req.auto_steps.map(Json::Int).unwrap_or(Json::Null),
                    ),
                    ("strict".to_owned(), Json::Bool(self.opts.strict)),
                    ("include_json_report".to_owned(), Json::Bool(true)),
                ];
                if let Some(td) = templates_dir_if_present() {
                    pvec.push((
                        "templates_dir".to_owned(),
                        Json::Str(td.to_string_lossy().into_owned()),
                    ));
                }
                let (ok, resp) = handle_decl_meta(&model.cfg, &Json::Object(pvec));
                if !ok {
                    return Self::meta_error_stage(&resp, "decl-meta failed");
                }
                let code = resp
                    .get("exit_code")
                    .and_then(Json::as_i64)
                    .map(|c| c.clamp(0, 255) as u8)
                    .unwrap_or(2);
                let status = match code {
                    0 => "PASS",
                    1 => "VIOLATION",
                    3 => "INCONCLUSIVE",
                    4 => "REJECTED",
                    _ => "ERROR",
                }
                .to_owned();
                let detail = resp
                    .get("logs")
                    .and_then(Json::as_array)
                    .and_then(|logs| logs.iter().rev().filter_map(Json::as_str).next())
                    .unwrap_or(status.as_str())
                    .to_owned();
                let unmodeled = if !model.tier1_origins().is_empty() {
                    crate::frontend_plugin_stdio::tier1_unmodeled_line(
                        "higher-order mutants and missing requirements",
                        &model.tier1_origins().join(", "),
                    )
                } else {
                    "higher-order mutants, missing requirements, and unmodeled implementation code"
                        .to_owned()
                };
                AuditStageResult {
                    stage: AuditStageName::Meta,
                    executed: true,
                    status,
                    exit_code: Some(code),
                    assurance: Some("1-step DRAT TV + declarative mutation sensitivity audit".to_owned()),
                    scope: "synthesized single-edit declarative mutants checked against declared properties (re-parses mutated clones of in-memory primary source; includes/schemas may still be resolved from disk)"
                        .to_owned(),
                    unmodeled,
                    detail,
                    report: resp.get("json_report").cloned(),
                }
            }
            LoadedDomain::VerifiedDomain { domain_name, .. } => {
                let (ok, resp) = handle_verified_domain_meta(
                    &model.cfg,
                    self.registry,
                    domain_name,
                    &model.source_text,
                    &model.spec_label,
                    false,
                    true,
                );
                if !ok {
                    return Self::meta_error_stage(&resp, "verified-domain meta failed");
                }
                let code = resp
                    .get("exit_code")
                    .and_then(Json::as_i64)
                    .map(|c| c.clamp(0, 255) as u8)
                    .unwrap_or(2);
                let status = match code {
                    0 => "PASS",
                    1 => "VIOLATION",
                    3 => "INCONCLUSIVE",
                    4 => "REJECTED",
                    _ => "ERROR",
                }
                .to_owned();
                let detail = resp
                    .get("logs")
                    .and_then(Json::as_array)
                    .and_then(|logs| logs.iter().rev().filter_map(Json::as_str).next())
                    .unwrap_or(status.as_str())
                    .to_owned();
                AuditStageResult {
                    stage: AuditStageName::Meta,
                    executed: true,
                    status,
                    exit_code: Some(code),
                    assurance: Some(crate::verified_domain_registry::tier2_assurance_line(
                        domain_name,
                        crate::verified_domain_spec::Tier2Assurance::NativeDomainTv,
                    )),
                    scope: "mutation sensitivity audit over verified native domain (re-parses mutated clones of in-memory primary source; includes/schemas may still be resolved from disk)".to_owned(),
                    unmodeled: crate::verified_domain_registry::tier2_unmodeled_line(
                        "higher-order mutants and missing requirements",
                        domain_name,
                    ),
                    detail,
                    report: resp.get("json_report").cloned(),
                }
            }
            LoadedDomain::FrontendTier2 {
                domain_name,
                schema_toml,
                ..
            } => {
                // Reuse the already-emitted .xry for Tier 2 plugin meta (matches cmd_meta_with_registry).
                let _ = schema_toml;
                let pvec = vec![
                    ("spec_text".to_owned(), Json::Str(model.xry_text.clone())),
                    ("base_dir".to_owned(), Json::Null),
                    (
                        "source_name".to_owned(),
                        Json::Str(format!("{} (generated .xry)", model.spec_label)),
                    ),
                    ("include_json_report".to_owned(), Json::Bool(true)),
                ];
                let (ok, resp) = handle_meta_xry(&model.cfg, &Json::Object(pvec));
                if !ok {
                    return Self::meta_error_stage(&resp, "tier2 meta failed");
                }
                let (code, status, detail) = Self::classify_xry_meta_outcome(&resp);
                AuditStageResult {
                    stage: AuditStageName::Meta,
                    executed: true,
                    status,
                    exit_code: Some(code),
                    assurance: Some(crate::verified_domain_registry::tier2_assurance_line(
                        domain_name,
                        crate::verified_domain_spec::Tier2Assurance::NativeDomainTv,
                    )),
                    scope: "mutation sensitivity audit over lowered Tier 2 plugin .xry (re-parses mutated clones of in-memory .xry; includes/schemas may still be resolved from disk)".to_owned(),
                    unmodeled: crate::verified_domain_registry::tier2_unmodeled_line(
                        "higher-order mutants and missing requirements",
                        domain_name,
                    ),
                    detail,
                    report: resp.get("json_report").cloned(),
                }
            }
        }
    }
}

impl AuditStageRunner for HostAuditRunner<'_> {
    fn parse_once(&mut self, req: &AuditRequest) -> Result<AuditParsedModel, AuditStageFailure> {
        self.parse_calls += 1;
        let spec_label = req.specs[0].clone();
        let spec_path = PathBuf::from(&spec_label);

        let text = read_utf8_file(&spec_path).map_err(|e| {
            Self::load_error(
                "ERROR",
                2,
                "reading input spec",
                "spec could not be read",
                tools::one_line(&match e {
                    CliErr::Msg(m) | CliErr::Spec(m) => m,
                }),
            )
        })?;
        let cfg = check_solver().map_err(|e| {
            Self::load_error(
                "ERROR",
                2,
                "solver setup",
                "solver/kernel unavailable",
                tools::one_line(&match e {
                    CliErr::Msg(m) | CliErr::Spec(m) => m,
                }),
            )
        })?;

        let (base_dir, source_name) = include_base_for_path(&spec_path);

        let (xry_text, spec, sem, tv_summary, domain) = if let Some(ref mp) = req.frontend_plugin {
            let manifest = crate::frontend_plugin_stdio::load_manifest(Path::new(mp)).map_err(|e| {
                Self::load_error("ERROR", 2, "frontend plugin", "plugin failed to load", e.to_string())
            })?;
            match manifest {
                crate::frontend_plugin_stdio::PluginManifest::Tier1 { .. } => {
                    let compiled = crate::frontend_plugin_stdio::compile_tier1_manifest(
                        &manifest,
                        &text,
                        &spec_label,
                    )
                    .map_err(|e| {
                        let code = e.exit_code();
                        let status = if code == 4 { "REJECTED" } else { "ERROR" };
                        Self::load_error(status, code, "frontend plugin tier1", "compilation failed", e.to_string())
                    })?;
                    let schema_source = compiled.schema_path.to_string_lossy().into_owned();
                    let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
                        &schema_source,
                        domains_dir_if_present().as_deref(),
                        templates_dir_if_present().as_deref(),
                    )
                    .map_err(|e| {
                        Self::load_error("ERROR", 2, "schema load", "invalid schema", e.message)
                    })?;
                    let popts = xiryu_decl_ir::parser::ParseOptions {
                        base_dir: base_dir.as_deref(),
                        source_name: source_name.as_deref(),
                        needs_steps: true,
                        ..Default::default()
                    };
                    let decl = xiryu_decl_ir::parser::parse_declarative_spec(
                        &schema,
                        &compiled.result.dsl_text,
                        &popts,
                    )
                    .map_err(|e| {
                        Self::load_error("SPEC ERROR", 2, "parse", "unparsed spec", e.message)
                    })?;
                    let xry = xiryu_decl_xry::emit_xry_checked(&decl).map_err(|e| {
                        Self::load_error("SPEC ERROR", 2, "lowering", "lowering failed", e.message)
                    })?;
                    let spec = parse_xry_spec(&xry).map_err(|m| {
                        Self::load_error("SPEC ERROR", 2, "xry parse", "lowered .xry invalid", m)
                    })?;
                    let sem_obj = xiryu_decl_semantics::build_semantics(&decl).map_err(|e| {
                        Self::load_error("SPEC ERROR", 2, "semantics", "semantics failed", e.message)
                    })?;
                    let (sem, _) = sem_object_to_tv(&sem_obj).map_err(|m| {
                        Self::load_error("ERROR", 2, "semantics", "tv conversion failed", m)
                    })?;
                    let tv = validate_translation_for(&cfg, &sem, &spec, TvScope::IncludeTransitions)
                        .map_err(|e| {
                            Self::load_error("ERROR", 2, "1-step DRAT TV", "TV failed", e.message().to_owned())
                        })?;
                    if tv.status != "PASS" {
                        let code = if tv.has_rejected() { 4 } else { 2 };
                        let status = if tv.has_rejected() { "REJECTED" } else { "DOMAIN MISMATCH" };
                        return Err(Self::load_error(status, code, "1-step DRAT TV", "TV did not pass", tv.reason));
                    }
                    let mut origins = tools::extract_dsl_frontend_origins(
                        &compiled.result.dsl_text,
                        &schema,
                        base_dir.as_deref(),
                        source_name.as_deref(),
                    )
                    .unwrap_or_default();
                    origins.push(compiled.result.origin.clone());
                    origins.sort();
                    origins.dedup();
                    let tv_sum = tv.summary();
                    let dsl_text = compiled.result.dsl_text.clone();
                    (
                        xry,
                        spec,
                        sem,
                        Some(tv_sum),
                        LoadedDomain::FrontendTier1 {
                            _compiled: compiled,
                            schema_source,
                            schema,
                            decl,
                            dsl_text,
                            frontend_origins: origins,
                        },
                    )
                }
                crate::frontend_plugin_stdio::PluginManifest::Tier2 { .. } => {
                    let loaded = crate::frontend_plugin_stdio::compile_tier2_manifest(
                        &manifest,
                        &text,
                        &spec_label,
                        TvScope::IncludeTransitions,
                        &cfg,
                    )
                    .map_err(|e| {
                        let code = e.exit_code();
                        let status = if code == 4 { "REJECTED" } else { "ERROR" };
                        Self::load_error(status, code, "frontend plugin tier2", "compilation/TV failed", e.to_string())
                    })?;
                    let schema = crate::frontend_plugin_stdio::load_schema_from_toml(&loaded.schema_toml)
                        .map_err(|e| {
                            Self::load_error("ERROR", 2, "schema load", "invalid tier2 schema", e.to_string())
                        })?;
                    (
                        loaded.xry_text,
                        loaded.spec,
                        loaded.sem,
                        Some("1-step DRAT TV: PASS".to_owned()),
                        LoadedDomain::FrontendTier2 {
                            domain_name: loaded.domain_name,
                            schema_toml: loaded.schema_toml,
                            schema,
                            decl: loaded.decl,
                        },
                    )
                }
            }
        } else if let Some(vdom) = crate::verified_domain_registry::resolve_verified_domain(
            self.registry,
            req.domain.as_deref(),
            Some(spec_path.as_path()),
        ) {
            let loaded = crate::verified_domain_registry::load_verified_domain_model(
                self.registry,
                crate::verified_domain_spec::VerifiedDomainCommand::Check,
                vdom.name(),
                &text,
                &spec_label,
                &cfg,
            )
            .map_err(|e| {
                let (status, code) = match e {
                    crate::verified_domain_spec::VerifiedDomainError::KernelRejected { .. } => {
                        ("REJECTED", 4)
                    }
                    crate::verified_domain_spec::VerifiedDomainError::DomainMismatch { .. } => {
                        ("DOMAIN MISMATCH", 2)
                    }
                    _ => ("ERROR", 2),
                };
                Self::load_error(status, code, "verified domain", "domain load/TV failed", e.to_string())
            })?;
            let xry_text = xiryu_decl_xry::emit_xry_checked(&loaded.bundle.decl).map_err(|e| {
                Self::load_error("SPEC ERROR", 2, "lowering", "lowering failed", e.message)
            })?;
            (
                xry_text,
                loaded.spec,
                loaded.sem,
                Some("1-step DRAT TV: PASS".to_owned()),
                LoadedDomain::VerifiedDomain {
                    domain_name: loaded.domain_name,
                    decl: loaded.bundle.decl,
                },
            )
        } else if let Some(ref dom) = req.domain {
            if !is_declarative_domain_arg(dom) {
                return Err(Self::load_error(
                    "ERROR",
                    2,
                    "domain resolution",
                    "unknown domain",
                    format!("unknown declarative domain {:?}", dom),
                ));
            }
            let schema_source = resolve_schema_source_arg(dom);
            let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
                &schema_source,
                domains_dir_if_present().as_deref(),
                templates_dir_if_present().as_deref(),
            )
            .map_err(|e| {
                Self::load_error("ERROR", 2, "schema load", "invalid schema", e.message)
            })?;
            let popts = xiryu_decl_ir::parser::ParseOptions {
                base_dir: base_dir.as_deref(),
                source_name: source_name.as_deref(),
                needs_steps: true,
                ..Default::default()
            };
            let decl = xiryu_decl_ir::parser::parse_declarative_spec(&schema, &text, &popts)
                .map_err(|e| {
                    Self::load_error("SPEC ERROR", 2, "parse", "unparsed spec", e.message)
                })?;
            let xry = xiryu_decl_xry::emit_xry_checked(&decl).map_err(|e| {
                Self::load_error("SPEC ERROR", 2, "lowering", "lowering failed", e.message)
            })?;
            let spec = parse_xry_spec(&xry).map_err(|m| {
                Self::load_error("SPEC ERROR", 2, "xry parse", "lowered .xry invalid", m)
            })?;
            let sem_obj = xiryu_decl_semantics::build_semantics(&decl).map_err(|e| {
                Self::load_error("SPEC ERROR", 2, "semantics", "semantics failed", e.message)
            })?;
            let (sem, _) = sem_object_to_tv(&sem_obj).map_err(|m| {
                Self::load_error("ERROR", 2, "semantics", "tv conversion failed", m)
            })?;
            let tv =
                validate_translation_for(&cfg, &sem, &spec, TvScope::IncludeTransitions).map_err(
                    |e| {
                        Self::load_error("ERROR", 2, "1-step DRAT TV", "TV failed", e.message().to_owned())
                    },
                )?;
            if tv.status != "PASS" {
                let code = if tv.has_rejected() { 4 } else { 2 };
                let status = if tv.has_rejected() {
                    "REJECTED"
                } else {
                    "DOMAIN MISMATCH"
                };
                return Err(Self::load_error(
                    status,
                    code,
                    "1-step DRAT TV",
                    "TV did not pass",
                    tv.reason,
                ));
            }
            let origins = tools::extract_dsl_frontend_origins(
                &text,
                &schema,
                base_dir.as_deref(),
                source_name.as_deref(),
            )
            .unwrap_or_default();
            let tv_sum = tv.summary();
            (
                xry,
                spec,
                sem,
                Some(tv_sum),
                LoadedDomain::Declarative {
                    schema_source,
                    schema,
                    decl,
                    frontend_origins: origins,
                },
            )
        } else {
            let (sbase, sname) = structure_source(&spec_path);
            let spec = super::parse_xry_source(&super::check_json::Source {
                text: &text,
                base_dir: sbase.as_deref(),
                name: sname.as_deref(),
            })
            .map_err(|e| {
                let status = if matches!(e, CliErr::Spec(_)) {
                    "SPEC ERROR"
                } else {
                    "ERROR"
                };
                Self::load_error(
                    status,
                    2,
                    "parse",
                    "unparsed spec",
                    tools::one_line(&match e {
                        CliErr::Msg(m) | CliErr::Spec(m) => m,
                    }),
                )
            })?;
            let (sem, _) = ambiguity::spec_to_bsemantics(&spec).map_err(|e| {
                Self::load_error(
                    "ERROR",
                    2,
                    "semantics",
                    "semantics failed",
                    tools::one_line(&match e {
                        CliErr::Msg(m) | CliErr::Spec(m) => m,
                    }),
                )
            })?;
            (text.clone(), spec, sem, None, LoadedDomain::CoreXry)
        };

        self.loaded = Some(LoadedAuditModel {
            cfg,
            spec_label: spec_label.clone(),
            source_text: text,
            base_dir,
            source_name,
            xry_text,
            spec,
            sem,
            tv_summary,
            domain,
        });

        Ok(AuditParsedModel {
            spec_label,
            domain: req.domain.clone(),
            frontend_plugin: req.frontend_plugin.clone(),
            parse_id: self.parse_calls,
        })
    }

    fn run_stage(
        &mut self,
        stage: AuditStageName,
        _model: &AuditParsedModel,
        req: &AuditRequest,
    ) -> AuditStageResult {
        let Some(ref loaded) = self.loaded else {
            return Self::stage_error(
                stage,
                "ERROR",
                2,
                "internal error: audit stage called before parse_once succeeded".to_owned(),
            );
        };
        match stage {
            AuditStageName::Check => self.run_check_stage(loaded, req),
            AuditStageName::Capability => self.run_capability_stage(loaded),
            AuditStageName::Ambiguity => self.run_ambiguity_stage(loaded),
            AuditStageName::Structure => self.run_structure_stage(loaded),
            AuditStageName::Meta => self.run_meta_stage(loaded, req),
        }
    }
}

fn print_human_audit_report(report: &AuditReport) {
    println!("[audit] Spec: {}", tools::printable_str(&report.spec));
    if let Some(ref d) = report.domain {
        println!("[audit] Domain: {}", tools::printable_str(d));
    }
    if let Some(ref p) = report.frontend_plugin {
        println!("[audit] Frontend plugin: {}", tools::printable_str(p));
    }
    for stage in &report.stages {
        if stage.executed {
            let code_s = stage
                .exit_code
                .map_or_else(|| "?".to_owned(), |c| c.to_string());
            println!(
                "[audit] {}: {} (exit {})",
                stage.stage.as_str(),
                stage.status,
                code_s
            );
            if let Some(ref a) = stage.assurance {
                println!("  Assurance: {a}");
            }
            if !stage.scope.is_empty() {
                println!("  Scope: {}", stage.scope);
            }
            if !stage.unmodeled.is_empty() {
                println!("  Unmodeled: {}", stage.unmodeled);
            }
            if !stage.detail.is_empty() {
                println!("  Detail: {}", tools::one_line(&stage.detail));
            }
        } else {
            println!(
                "[audit] {}: {} (not executed — {})",
                stage.stage.as_str(),
                stage.status,
                tools::one_line(&stage.detail)
            );
        }
    }
    println!("[audit] Scope: {}", report.scope);
    println!("[audit] Unmodeled: {}", report.unmodeled);
    println!("[audit] Next action: {}", report.next_action.as_str());
    println!("[xiryu] Result: {}", report.status);
}

#[allow(clippy::too_many_arguments)]
pub(super) fn cmd_check_audit(
    specs: &[PathBuf],
    domain: Option<&str>,
    frontend_plugin: Option<&Path>,
    proof_bundle: bool,
    recheck_bundle: bool,
    manifest_sha256: bool,
    kernel_override: bool,
    emit_xry: bool,
    auto_steps: Option<i64>,
    full_trace: bool,
    no_cache: bool,
    json_stdout: bool,
    json_out: Option<&str>,
    evidence: bool,
    opts: AuditCliOptions,
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> ExitCode {
    if !opts.observe.is_empty() && opts.input_actions.is_empty() {
        return CliErr::msg("check --audit --audit-observe requires --audit-input-actions A,...")
            .print_and_exit();
    }
    if !opts.input_actions.is_empty() && opts.observe.is_empty() {
        return CliErr::msg("--audit-input-actions requires --audit-observe").print_and_exit();
    }
    if opts.strict && !opts.run_structure && !opts.run_meta {
        return CliErr::msg("--audit-strict requires --audit-structure or --audit-meta")
            .print_and_exit();
    }
    if evidence {
        return CliErr::msg(
            "check --audit does not support --evidence; xiryu-audit/v1 already includes per-stage assurance, scope, and unmodeled",
        )
        .print_and_exit();
    }
    if full_trace {
        return CliErr::msg("check --audit does not support --full-trace").print_and_exit();
    }
    if opts.verbose {
        return CliErr::msg("check --audit does not support --verbose").print_and_exit();
    }
    if let Some(t) = opts.reference_timeout {
        if t.is_nan() || t < 0.0 {
            return CliErr::msg("--reference-timeout must be a non-negative number (not NaN)")
                .print_and_exit();
        }
    }

    // Resolve registered native Tier 2 domains (e.g. `sql_migration`) BEFORE `is_python_domain_dir`.
    let matched_vdom = if frontend_plugin.is_none() {
        crate::verified_domain_registry::resolve_verified_domain(
            registry,
            domain,
            specs.first().map(PathBuf::as_path),
        )
    } else {
        None
    };
    let is_core_xry = domain.is_none() && frontend_plugin.is_none() && matched_vdom.is_none();
    if is_core_xry
        && (opts.reference_timeout.is_some()
            || opts.reference_memory.is_some()
            || opts.require_reference
            || no_cache)
    {
        return CliErr::msg(
            "--reference-timeout / --reference-memory / --require-reference / --no-cache require --domain",
        )
        .print_and_exit();
    }
    if opts.strict && opts.run_meta && !opts.run_structure && (is_core_xry || matched_vdom.is_some()) {
        return CliErr::msg(
            "check --audit --audit-strict with --audit-meta is only supported for declarative .toml domains (pass --audit-structure for strict structural checks)",
        )
        .print_and_exit();
    }
    if opts.strict && opts.run_meta && !opts.run_structure {
        if let Some(mp) = frontend_plugin {
            if let Ok(crate::frontend_plugin_stdio::PluginManifest::Tier2 { .. }) =
                crate::frontend_plugin_stdio::load_manifest(mp)
            {
                return CliErr::msg(
                    "check --audit --audit-strict with --audit-meta is not supported for Tier 2 frontend plugins (pass --audit-structure for strict structural checks)",
                )
                .print_and_exit();
            }
        }
    }
    if opts.reference_memory.is_some() {
        eprintln!(
            "[domain] Note: --reference-memory is ignored for in-process declarative explicit search"
        );
    }

    // Refuse overwriting any input file (`specs`, `--domain` schema, `--frontend-plugin`, `--audit-req`).
    if let Some(out_path) = json_out {
        let given: Vec<_> = specs.iter().map(|s| s.to_string_lossy()).collect();
        let mut inputs: Vec<&str> = given.iter().map(|s| &**s).collect();
        let schema_file = domain.map(super::options::domain_file);
        if let Some(ref sf) = schema_file {
            if !sf.is_empty() {
                inputs.push(sf.as_str());
            }
        }
        let plugin_file = frontend_plugin.map(|p| p.to_string_lossy());
        if let Some(ref pf) = plugin_file {
            inputs.push(pf.as_ref());
        }
        let req_strs: Vec<_> = opts.req_files.iter().map(|p| p.to_string_lossy()).collect();
        inputs.extend(req_strs.iter().map(|s| &**s));
        if let Err(m) = super::options::keep_inputs(&[("--json-out", Some(out_path))], &inputs) {
            return CliErr::msg(m).print_and_exit();
        }
    }

    let is_python_dsfl = matched_vdom.is_none() && domain.is_some_and(is_python_domain_dir);
    let req = AuditRequest {
        specs: specs
            .iter()
            .map(|p| p.to_string_lossy().into_owned())
            .collect(),
        domain: domain.map(str::to_owned),
        frontend_plugin: frontend_plugin.map(|p| p.to_string_lossy().into_owned()),
        is_python_dsfl,
        proof_bundle,
        recheck_bundle,
        manifest_sha256,
        kernel_override,
        emit_xry,
        auto_steps,
        full_trace,
        no_cache,
        json: json_stdout,
        json_out: json_out.map(str::to_owned),
        evidence,
        run_capability: !opts.req_files.is_empty(),
        run_ambiguity: !opts.observe.is_empty(),
        run_structure: opts.run_structure,
        run_meta: opts.run_meta,
    };

    let mut runner = HostAuditRunner::new(&opts, registry);
    let report = match DefaultAuditEngine.run_audit(&req, &mut runner) {
        Ok(r) => r,
        Err(e) => {
            eprintln!("[xiryu] ERROR: {e}");
            return ExitCode::from(e.exit_code());
        }
    };

    let encoded = report.to_json().to_json_string();
    if let Some(path_str) = json_out {
        let out_path = Path::new(path_str);
        if let Some(parent) = out_path.parent().filter(|p| !p.as_os_str().is_empty()) {
            if let Err(e) = fs::create_dir_all(parent) {
                return CliErr::msg(format!("cannot write {}: {e}", out_path.display()))
                    .print_and_exit();
            }
        }
        if let Err(e) = fs::write(out_path, format!("{encoded}\n").as_bytes()) {
            return CliErr::msg(format!("cannot write {}: {e}", out_path.display()))
                .print_and_exit();
        }
    }
    if json_stdout {
        if let Err(code) = super::trace_cmd::write_stdout(&format!("{encoded}\n")) {
            return code;
        }
    } else {
        print_human_audit_report(&report);
    }

    ExitCode::from(report.exit_code)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classify_xry_meta_outcome_uses_structured_status_not_filename_substring() {
        let misleading = Json::Object(vec![
            ("ok".to_owned(), Json::Bool(true)),
            (
                "logs".to_owned(),
                Json::Array(vec![
                    Json::Str("[meta] Base spec: VERIFIED".to_owned()),
                    Json::Str("[meta] Spec: /tmp/REJECTED.xry".to_owned()),
                    Json::Str("[meta] Summary: all caught".to_owned()),
                ]),
            ),
            (
                "json_report".to_owned(),
                Json::Object(vec![
                    ("base_status".to_owned(), Json::Str("VERIFIED".to_owned())),
                    ("weakening_mutants".to_owned(), Json::Array(vec![])),
                ]),
            ),
        ]);
        let (code, status, _) = HostAuditRunner::classify_xry_meta_outcome(&misleading);
        assert_eq!((code, status.as_str()), (0, "PASS"));

        let rejected = Json::Object(vec![
            ("ok".to_owned(), Json::Bool(false)),
            (
                "logs".to_owned(),
                Json::Array(vec![Json::Str("[meta] Base spec: VERIFIED".to_owned())]),
            ),
            (
                "json_report".to_owned(),
                Json::Object(vec![
                    ("base_status".to_owned(), Json::Str("VERIFIED".to_owned())),
                    (
                        "weakening_mutants".to_owned(),
                        Json::Array(vec![Json::Object(vec![
                            ("label".to_owned(), Json::Str("m1".to_owned())),
                            ("status".to_owned(), Json::Str("UNDECIDED".to_owned())),
                            ("raw_status".to_owned(), Json::Str("REJECTED".to_owned())),
                        ])]),
                    ),
                ]),
            ),
        ]);
        let (rcode, rstatus, _) = HostAuditRunner::classify_xry_meta_outcome(&rejected);
        assert_eq!((rcode, rstatus.as_str()), (4, "REJECTED"));
    }
}
