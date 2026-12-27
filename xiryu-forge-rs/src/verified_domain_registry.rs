//! Host registry and command-loading helpers for Rust native Tier 2 `VerifiedDomain` plugins
//! (Issue #423).
//!
//! Zero external dependencies. Bridges the frozen Phase A/B boundary (`verified_domain_spec` /
//! `verified_domain_impl`) into the unified CLI commands (`check`, `meta`, `refine`, `diff`,
//! `structure`, `capability`, `ambiguity`, `conformance`) and fails closed on `prove --domain`,
//! `DOMAIN MISMATCH`, `TIER CONFLICT`, and `KernelRejected`.
//!
//! Note: `sql_migration` (`.sqlm`) is registered in [`default_verified_domain_registry`] (Issue #425).

use std::collections::BTreeMap;
use std::path::Path;
use std::process::ExitCode;

use crate::cnf::{Mode, Val};
use crate::decl::{self, ExplicitCheck, DEFAULT_EXPLICIT_MAX_STATES};
use crate::evidence::{self, DeclTvEvidence, ExplicitOutcome};
use crate::json::Json;
use crate::meta_origin_impl::DefaultMetaOriginPolicy;
use crate::meta_origin_spec::{
    MetaOriginPolicy, MetaOutcomeKind, MetaRole, MetaTargetCategory, MetaTargetRecord,
};
use crate::solver::SolverConfig;
use crate::verified_domain_impl::{DefaultVerifiedDomainEngine, DefaultVerifiedDomainRegistry};
use crate::verified_domain_spec::{
    LoweredDomainBundle, Tier2Assurance, ValidatedDomainModel, VerifiedDomain,
    VerifiedDomainCommand, VerifiedDomainEngine, VerifiedDomainError, VerifiedDomainRegistry,
};
use crate::verify::{verify_spec, VerifyOutput};

/// Build the default host registry of native Tier 2 verified domains.
///
/// Registers built-in `sql_migration` (`.sqlm`, Issue #425).
pub fn default_verified_domain_registry() -> DefaultVerifiedDomainRegistry {
    let mut reg = DefaultVerifiedDomainRegistry::default();
    let _ = reg.register(Box::new(
        crate::sql_migration_domain_impl::SqlMigrationDomain::new(),
    ));
    reg
}

/// Resolve a Tier 2 native verified domain either by explicit `--domain <name>` or, when
/// `--domain` is omitted, by case-insensitive longest-suffix match on `spec_path`.
pub fn resolve_verified_domain<'a>(
    registry: &'a DefaultVerifiedDomainRegistry,
    domain_arg: Option<&str>,
    spec_path: Option<&Path>,
) -> Option<&'a dyn VerifiedDomain> {
    if let Some(name) = domain_arg {
        return registry.lookup_by_name(name);
    }
    spec_path.and_then(|p| registry.lookup_by_extension(&p.to_string_lossy()))
}

/// Wrapper caching pre-validated Path A bundle and Path B semantics so
/// `compile_and_validate_domain` does not lower twice and every `DomainMismatch` returned by
/// the frozen `DefaultVerifiedDomainEngine` is guaranteed to come from `validate_translation_for`.
struct PreLoweredDomain<'a> {
    inner: &'a dyn VerifiedDomain,
    bundle: Option<LoweredDomainBundle>,
    sem: Option<crate::tv::BSemantics>,
}

impl VerifiedDomain for PreLoweredDomain<'_> {
    fn name(&self) -> &'static str {
        self.inner.name()
    }

    fn description(&self) -> &'static str {
        self.inner.description()
    }

    fn extensions(&self) -> &'static [&'static str] {
        self.inner.extensions()
    }

    fn supports_command(&self, cmd: VerifiedDomainCommand) -> bool {
        self.inner.supports_command(cmd)
    }

    fn lower_to_decl(
        &self,
        source: &str,
        source_name: &str,
    ) -> Result<LoweredDomainBundle, VerifiedDomainError> {
        match &self.bundle {
            Some(b) => Ok(b.clone()),
            None => self.inner.lower_to_decl(source, source_name),
        }
    }

    fn build_reference_semantics(
        &self,
        source: &str,
        source_name: &str,
    ) -> Result<crate::tv::BSemantics, VerifiedDomainError> {
        match &self.sem {
            Some(s) => Ok(s.clone()),
            None => self.inner.build_reference_semantics(source, source_name),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Tier2LoadErrorStage {
    /// Failed before `validate_translation_for` ran (emitted `.xry` parse rejection or Path B rejection).
    PreTv { parse_status: &'static str },
    /// `validate_translation_for` ran and returned `"FAIL"`.
    TvFail { obligations_checked: usize },
    /// `validate_translation_for` ran and returned `"NOT_APPLICABLE"`.
    TvNotApplicable,
    /// `validate_translation_for` reported a kernel rejection.
    KernelRejected { obligations_checked: usize },
    /// `validate_translation_for` / solver / tool error.
    SolverOrTool { obligations_checked: usize },
    /// Unknown domain or unsupported command.
    NotRun,
    /// Parse / schema / spec / annotation / limit / tier-conflict error before TV.
    ParseOrSpec,
}

fn load_verified_domain_model_staged(
    registry: &DefaultVerifiedDomainRegistry,
    cmd: VerifiedDomainCommand,
    domain_name: &str,
    source: &str,
    source_name: &str,
    cfg: &SolverConfig,
) -> Result<ValidatedDomainModel, (VerifiedDomainError, Tier2LoadErrorStage)> {
    let engine = DefaultVerifiedDomainEngine;
    if !cmd.is_supported_by_tier2() {
        return engine
            .load_for_command(registry, cmd, domain_name, source, source_name, cfg)
            .map_err(|e| (e, Tier2LoadErrorStage::NotRun));
    }
    let Some(domain) = registry.lookup_by_name(domain_name) else {
        return Err((
            VerifiedDomainError::UnknownDomain {
                name: domain_name.to_string(),
            },
            Tier2LoadErrorStage::NotRun,
        ));
    };
    if !domain.supports_command(cmd) {
        return Err((
            VerifiedDomainError::UnsupportedCommand {
                domain: domain.name().to_string(),
                command: cmd,
                reason: format!(
                    "domain {:?} does not support `{}`",
                    domain.name(),
                    cmd.as_str()
                ),
            },
            Tier2LoadErrorStage::NotRun,
        ));
    }
    let Some(scope) = cmd.default_tv_scope() else {
        return Err((
            VerifiedDomainError::UnsupportedCommand {
                domain: domain.name().to_string(),
                command: cmd,
                reason: "command has no default TV scope".to_string(),
            },
            Tier2LoadErrorStage::NotRun,
        ));
    };

    let bundle = domain
        .lower_to_decl(source, source_name)
        .map_err(|e| (e, Tier2LoadErrorStage::ParseOrSpec))?;
    engine
        .validate_bundle_tier(domain.name(), &bundle)
        .map_err(|e| (e, Tier2LoadErrorStage::ParseOrSpec))?;
    // Pre-validate sequences without touching frozen `verified_domain_impl.rs`.
    let xry_text = xiryu_decl_xry::emit_xry_checked(&bundle.decl).map_err(|e| {
        (
            VerifiedDomainError::Spec {
                domain: domain.name().to_string(),
                detail: e.message,
            },
            Tier2LoadErrorStage::ParseOrSpec,
        )
    })?;
    crate::xry_parser::parse_xry_spec(&xry_text).map_err(|detail| {
        (
            VerifiedDomainError::DomainMismatch {
                domain: domain.name().to_string(),
                source_name: source_name.to_string(),
                detail: format!("emitted .xry rejected by parser: {detail}"),
            },
            Tier2LoadErrorStage::PreTv {
                parse_status: "failed",
            },
        )
    })?;
    let sem = domain
        .build_reference_semantics(source, source_name)
        .map_err(|err| {
            (
                VerifiedDomainError::DomainMismatch {
                    domain: domain.name().to_string(),
                    source_name: source_name.to_string(),
                    detail: format!("Path B rejected source accepted by Path A: {err}"),
                },
                Tier2LoadErrorStage::PreTv {
                    parse_status: "executed",
                },
            )
        })?;
    let pre = PreLoweredDomain {
        inner: domain,
        bundle: Some(bundle),
        sem: Some(sem),
    };
    engine
        .compile_and_validate_domain_with_tv_count(&pre, source, source_name, scope, cfg)
        .map_err(|(err, obligations_checked)| {
            let stage = match &err {
                VerifiedDomainError::DomainMismatch { .. } => Tier2LoadErrorStage::TvFail {
                    obligations_checked,
                },
                VerifiedDomainError::TvNotApplicable { .. } => Tier2LoadErrorStage::TvNotApplicable,
                VerifiedDomainError::KernelRejected { .. } => Tier2LoadErrorStage::KernelRejected {
                    obligations_checked,
                },
                VerifiedDomainError::Solver { .. } | VerifiedDomainError::Tool { .. } => {
                    Tier2LoadErrorStage::SolverOrTool {
                        obligations_checked,
                    }
                }
                _ => Tier2LoadErrorStage::ParseOrSpec,
            };
            (err, stage)
        })
}

/// Load and direct-TV-validate a Tier 2 domain source for `cmd`.
///
/// Validates `bundle.decl` sequences with `xiryu_decl_xry::emit_xry_checked` before delegating
/// to the frozen `DefaultVerifiedDomainEngine` (which calls `emit_xry`), so invalid `SequenceDef`
/// entries fail closed with `VerifiedDomainError::Spec` (exit 2) rather than panicking.
pub fn load_verified_domain_model(
    registry: &DefaultVerifiedDomainRegistry,
    cmd: VerifiedDomainCommand,
    domain_name: &str,
    source: &str,
    source_name: &str,
    cfg: &SolverConfig,
) -> Result<ValidatedDomainModel, VerifiedDomainError> {
    load_verified_domain_model_staged(registry, cmd, domain_name, source, source_name, cfg)
        .map_err(|(err, _)| err)
}

/// Reject `xiryu prove --domain <native>` cleanly with exit 2 without invoking `xiryu-tt`.
pub fn reject_prove_for_verified_domain(
    registry: &DefaultVerifiedDomainRegistry,
    domain_name: &str,
) -> Result<(), VerifiedDomainError> {
    let dummy_cfg = SolverConfig {
        cadical: std::path::PathBuf::new(),
        kernel: std::path::PathBuf::new(),
        threads: 1,
        skip_protocol_check: true,
        cancel: None,
        parent_cancel: None,
    };
    DefaultVerifiedDomainEngine
        .load_for_command(
            registry,
            VerifiedDomainCommand::Prove,
            domain_name,
            "",
            "<prove>",
            &dummy_cfg,
        )
        .map(|_| ())
}

/// Print a `VerifiedDomainError` using the repository output contract and return its exit code
/// (`4` for `KernelRejected`, `2` for all other variants).
pub fn print_verified_domain_error(err: &VerifiedDomainError) -> ExitCode {
    let msg = err.to_string();
    match err {
        VerifiedDomainError::KernelRejected { .. } => eprintln!("[xiryu] {msg}"),
        VerifiedDomainError::DomainMismatch { .. }
        | VerifiedDomainError::TvNotApplicable { .. }
        | VerifiedDomainError::TierConflict { .. } => eprintln!("[xiryu] ERROR: {msg}"),
        _ => eprintln!("[xiryu] ERROR: {msg}"),
    }
    ExitCode::from(err.exit_code())
}

pub fn tier2_assurance_line(domain_name: &str, level: Tier2Assurance) -> String {
    DefaultVerifiedDomainEngine.apply_tier2_to_assurance("", domain_name, level)
}

pub fn tier2_unmodeled_line(base_unmodeled: &str, domain_name: &str) -> String {
    DefaultVerifiedDomainEngine.apply_tier2_to_unmodeled(base_unmodeled, domain_name)
}

/// Print Tier 2 `[xiryu] Assurance:` and `[xiryu] Scope: ...; unmodeled:` disclosure lines.
pub fn print_tier2_disclosure(
    domain_name: &str,
    level: Tier2Assurance,
    base_scope: &str,
    base_unmodeled: &str,
) {
    println!(
        "[xiryu] Assurance: {}",
        tier2_assurance_line(domain_name, level)
    );
    println!(
        "[xiryu] Scope: {base_scope}; unmodeled: {}",
        tier2_unmodeled_line(base_unmodeled, domain_name)
    );
}

fn error_kind_for(err: &VerifiedDomainError) -> &'static str {
    match err {
        VerifiedDomainError::Schema { .. } => "schema",
        VerifiedDomainError::Spec { .. } => "spec",
        VerifiedDomainError::Annotation { .. } => "annotation",
        VerifiedDomainError::DomainMismatch { .. }
        | VerifiedDomainError::TvNotApplicable { .. } => "domain_mismatch",
        VerifiedDomainError::TierConflict { .. } => "tier_conflict",
        VerifiedDomainError::KernelRejected { .. } => "kernel_rejected",
        _ => "tool",
    }
}

pub(crate) fn format_translator_trace_rows<'a>(
    decls: &'a [crate::cnf::Decl],
    out: &VerifyOutput,
    mut map_field: impl FnMut(&'a crate::cnf::Decl, &Val) -> (String, Json),
) -> Json {
    let Some(trace) = out.trace.as_ref() else {
        return Json::Array(Vec::new());
    };
    let rows = trace
        .iter()
        .map(|row| {
            let mut fields = Vec::new();
            let mut nested = Vec::new();
            for (d, val) in decls.iter().zip(row.iter()) {
                let (label, jval) = map_field(d, val);
                if crate::cli::agent::names_a_step_field(&label) {
                    nested.push((label, jval));
                } else {
                    fields.push((label, jval));
                }
            }
            if !nested.is_empty() {
                fields.push((
                    crate::cli::agent::WITNESS_VARIABLES.to_string(),
                    Json::Object(nested),
                ));
            }
            Json::Object(fields)
        })
        .collect();
    Json::Array(rows)
}

fn format_domain_translator_trace(model: &ValidatedDomainModel, out: &VerifyOutput) -> Json {
    let mut var_labels: BTreeMap<&str, (&str, BTreeMap<&str, &str>)> = BTreeMap::new();
    for v in &model.bundle.domain_names.vars {
        let vals: BTreeMap<&str, &str> = v
            .value_labels
            .iter()
            .map(|(k, d)| (k.as_str(), d.as_str()))
            .collect();
        var_labels.insert(v.xry_name.as_str(), (v.display_name.as_str(), vals));
    }
    format_translator_trace_rows(&model.spec.decls, out, |d, val| {
        let (label, vmap) = var_labels
            .get(d.name.as_str())
            .map(|(l, m)| (*l, Some(m)))
            .unwrap_or((d.name.as_str(), None));
        let jval = match val {
            Val::Bool(b) => Json::Bool(*b),
            Val::Int(n) => Json::Int(*n),
            Val::Enum(s) => {
                let shown = vmap
                    .and_then(|m| m.get(s.as_str()).copied())
                    .unwrap_or(s.as_str());
                Json::Str(shown.to_string())
            }
        };
        (label.to_string(), jval)
    })
}

pub(crate) enum VerifyAutoStepsError {
    /// Failed argument validation before calling `verify_spec` (e.g. negative `--auto-steps`,
    /// unsupported mode such as BMC/LTL, or `target < start`).
    InvalidArgs(String),
    /// Failed inside `verify_spec` (after solver execution began).
    Solver(String),
}

fn verify_with_optional_auto_steps(
    cfg: &SolverConfig,
    model: &ValidatedDomainModel,
    auto_steps: Option<i64>,
) -> Result<(VerifyOutput, usize, Vec<String>), VerifyAutoStepsError> {
    let mut logs = Vec::new();
    let Some(target) = auto_steps else {
        let out = verify_spec(cfg, &model.spec)
            .map_err(|e| VerifyAutoStepsError::Solver(e.message().to_string()))?;
        return Ok((out, model.spec.steps, logs));
    };
    if target < 0 {
        return Err(VerifyAutoStepsError::InvalidArgs(
            "--auto-steps must be a non-negative integer".to_string(),
        ));
    }
    if !matches!(model.spec.mode, Mode::Induction | Mode::LtlComplete) {
        return Err(VerifyAutoStepsError::InvalidArgs(
            "--auto-steps is only supported for `mode induction` and `mode ltl_complete`"
                .to_string(),
        ));
    }
    let start = if matches!(model.spec.mode, Mode::LtlComplete) {
        model.spec.steps.max(1)
    } else {
        model.spec.steps
    };
    let end = target as usize;
    if end < start {
        return Err(VerifyAutoStepsError::InvalidArgs(format!(
            "--auto-steps ({target}) must be >= starting steps ({start})"
        )));
    }
    for cur in start..=end {
        let mut spec = model.spec.clone();
        spec.steps = cur;
        let mut out = verify_spec(cfg, &spec)
            .map_err(|e| VerifyAutoStepsError::Solver(e.message().to_string()))?;
        if out.status == "VERIFIED" && matches!(spec.mode, Mode::Induction) {
            out.detail = format!("{} at steps={cur} (--auto-steps)", out.detail);
        }
        let retry = (out.status == "INCONCLUSIVE"
            || (out.status == "VACUOUS" && out.phase == "fair_run"))
            && cur < end;
        if retry {
            logs.push(format!(
                "[xiryu] steps={cur}: {} ({}), trying steps={}...",
                out.status,
                out.phase,
                cur + 1
            ));
            continue;
        }
        return Ok((out, cur, logs));
    }
    Err(VerifyAutoStepsError::InvalidArgs(
        "internal error: empty auto-steps range".to_string(),
    ))
}

pub(crate) struct Tier2ExplicitVerdict {
    pub(crate) status: &'static str,
    pub(crate) phase: String,
    pub(crate) detail: String,
    pub(crate) assurance: Tier2Assurance,
    pub(crate) explicit_outcome: ExplicitOutcome,
}

/// Evaluate explicit-state cross-checking for both native `VerifiedDomain` and Tier 2 external
/// plugins, matching `decl.rs` on bounded-LTL beyond-bound downgrades and `--require-reference`
/// budget exhaustion (`INCONCLUSIVE`, exit 3).
#[allow(clippy::too_many_arguments)]
pub(crate) fn evaluate_tier2_explicit_check(
    pipe_res: &VerifyOutput,
    mode: Mode,
    sem: &crate::tv::BSemantics,
    final_steps: usize,
    max_states: usize,
    timeout_s: Option<f64>,
    require_reference: bool,
    tv_obligations: usize,
    steps_kw: &str,
) -> Result<Tier2ExplicitVerdict, String> {
    let (status, phase, detail, explicit_outcome, assurance) =
        if matches!(pipe_res.status, "VERIFIED" | "VIOLATION" | "VACUOUS") {
            let mut sem_at_steps = sem.clone();
            sem_at_steps.horizon = final_steps;
            match decl::cross_check_explicit(
                pipe_res,
                &sem_at_steps,
                final_steps,
                max_states,
                timeout_s,
            ) {
                Ok(ExplicitCheck::Completed {
                    states,
                    status: exp_status,
                    ..
                }) => {
                    let is_beyond_bound = matches!(mode, Mode::Ltl)
                        && exp_status == "VIOLATION"
                        && pipe_res.status == "VERIFIED";
                    let explicit_outcome = ExplicitOutcome::Completed {
                        states,
                        verdict: exp_status,
                        beyond_bound: is_beyond_bound,
                    };
                    if is_beyond_bound {
                        (
                            "INCONCLUSIVE",
                            "bounded_ltl_beyond_bound".to_string(),
                            format!(
                                "NO LASSO WITHIN {final_steps} STEPS (bounded LTL), but explicit search found an infinite fair counterexample beyond this bound ({states} states); increase `{steps_kw}` or use `mode ltl_complete`; 1-step TV passed ({tv_obligations} obligations checked)"
                            ),
                            explicit_outcome,
                            Tier2Assurance::None,
                        )
                    } else {
                        (
                            pipe_res.status,
                            pipe_res.phase.clone(),
                            pipe_res.detail.clone(),
                            explicit_outcome,
                            Tier2Assurance::NativeDomainTvExplore,
                        )
                    }
                }
                Ok(ExplicitCheck::Truncated(reason)) => {
                    if require_reference {
                        (
                            "INCONCLUSIVE",
                            "explicit_budget".to_string(),
                            format!(
                                "explicit-state search truncated ({reason}) under --require-reference; pipeline said {}; 1-step TV passed ({tv_obligations} obligations checked)",
                                pipe_res.status
                            ),
                            ExplicitOutcome::Truncated {
                                reason,
                                forced_no_verdict: true,
                            },
                            Tier2Assurance::None,
                        )
                    } else {
                        (
                            pipe_res.status,
                            pipe_res.phase.clone(),
                            pipe_res.detail.clone(),
                            ExplicitOutcome::Truncated {
                                reason,
                                forced_no_verdict: false,
                            },
                            Tier2Assurance::NativeDomainTv,
                        )
                    }
                }
                Err(e) => return Err(format!("{e:?}")),
            }
        } else if pipe_res.status == "REJECTED" {
            (
                pipe_res.status,
                pipe_res.phase.clone(),
                pipe_res.detail.clone(),
                ExplicitOutcome::NotRun,
                Tier2Assurance::None,
            )
        } else {
            (
                pipe_res.status,
                pipe_res.phase.clone(),
                pipe_res.detail.clone(),
                ExplicitOutcome::NotRun,
                Tier2Assurance::NativeDomainTv,
            )
        };
    Ok(Tier2ExplicitVerdict {
        status,
        phase,
        detail,
        assurance,
        explicit_outcome,
    })
}

/// Return `(decl, spec, xry_text)` updated to `final_steps` when `--auto-steps` raised the
/// verification horizon, mirroring `decl.rs` so `--emit-xry` and `decl_evidence(...)` agree.
pub(crate) fn tier2_at_final_steps<'a>(
    decl: &'a xiryu_decl_ir::DeclarativeSpec,
    spec: &'a crate::cnf::Spec,
    xry_text: &'a str,
    final_steps: usize,
) -> (
    std::borrow::Cow<'a, xiryu_decl_ir::DeclarativeSpec>,
    std::borrow::Cow<'a, crate::cnf::Spec>,
    std::borrow::Cow<'a, str>,
) {
    use std::borrow::Cow;
    if final_steps == spec.steps && final_steps == decl.steps {
        return (
            Cow::Borrowed(decl),
            Cow::Borrowed(spec),
            Cow::Borrowed(xry_text),
        );
    }
    let mut final_decl = decl.clone();
    final_decl.steps = final_steps;
    let mut final_spec = spec.clone();
    final_spec.steps = final_steps;
    let final_xry_text = xiryu_decl_xry::emit_xry_checked(&final_decl)
        .unwrap_or_else(|_| rewrite_xry_steps_line(xry_text, final_steps));
    (
        Cow::Owned(final_decl),
        Cow::Owned(final_spec),
        Cow::Owned(final_xry_text),
    )
}

fn rewrite_xry_steps_line(xry_text: &str, final_steps: usize) -> String {
    let mut replaced = false;
    let mut out = String::with_capacity(xry_text.len() + 16);
    for (idx, line) in xry_text.split('\n').enumerate() {
        if idx > 0 {
            out.push('\n');
        }
        if !replaced && line.starts_with("steps ") {
            out.push_str(&format!("steps {final_steps}"));
            replaced = true;
        } else {
            out.push_str(line);
        }
    }
    out
}

fn tier2_error_status_label(err: &VerifiedDomainError) -> &'static str {
    match err {
        VerifiedDomainError::Spec { .. } => "SPEC ERROR",
        VerifiedDomainError::Annotation { .. } => "ANNOTATION ERROR",
        VerifiedDomainError::DomainMismatch { .. }
        | VerifiedDomainError::TvNotApplicable { .. } => "DOMAIN MISMATCH",
        VerifiedDomainError::TierConflict { .. } => "TIER CONFLICT",
        VerifiedDomainError::KernelRejected { .. } => "REJECTED",
        _ => "ERROR",
    }
}

fn tier2_load_error_evidence_inputs(stage: Tier2LoadErrorStage) -> (&'static str, DeclTvEvidence) {
    match stage {
        Tier2LoadErrorStage::PreTv { parse_status } => (parse_status, DeclTvEvidence::NotRun),
        Tier2LoadErrorStage::TvFail {
            obligations_checked,
        } => (
            "executed",
            DeclTvEvidence::Fail {
                obligations_checked,
            },
        ),
        Tier2LoadErrorStage::TvNotApplicable => ("executed", DeclTvEvidence::NotApplicable),
        Tier2LoadErrorStage::KernelRejected {
            obligations_checked,
        } => (
            "executed",
            DeclTvEvidence::Error {
                obligations_checked,
                kernel_rejected: true,
            },
        ),
        Tier2LoadErrorStage::SolverOrTool {
            obligations_checked,
        } => (
            "executed",
            DeclTvEvidence::Error {
                obligations_checked,
                kernel_rejected: false,
            },
        ),
        Tier2LoadErrorStage::NotRun => ("not_run", DeclTvEvidence::NotRun),
        Tier2LoadErrorStage::ParseOrSpec => ("failed", DeclTvEvidence::NotRun),
    }
}

fn set_json_object_field(obj: &mut Vec<(String, Json)>, key: &str, val: Json) {
    if let Some((_, existing)) = obj.iter_mut().find(|(k, _)| k == key) {
        *existing = val;
    } else {
        obj.push((key.to_string(), val));
    }
}

/// Construct fail-closed `xiryu-evidence/v1` for a native Tier 2 `VerifiedDomain` or Tier 2
/// external plugin failure without claiming `kernel_certified: true` or falsifying TV status.
#[allow(clippy::too_many_arguments)]
pub(crate) fn tier2_failure_evidence(
    domain_name: &str,
    parse_status: &'static str,
    tv: &DeclTvEvidence,
    cnf_executed: bool,
    solver_failed: bool,
    status_label: &str,
    spec_sha256: Option<&str>,
    explicit: &ExplicitOutcome,
    spec: Option<&crate::cnf::Spec>,
    decl: Option<&xiryu_decl_ir::DeclarativeSpec>,
    verify_out: Option<&VerifyOutput>,
) -> Json {
    let (tv_passed, tv_obligations) = match tv {
        DeclTvEvidence::Pass {
            obligations_checked,
        } => (true, *obligations_checked),
        DeclTvEvidence::Fail {
            obligations_checked,
        }
        | DeclTvEvidence::Error {
            obligations_checked,
            ..
        } => (false, *obligations_checked),
        _ => (false, 0),
    };
    let mut ev = evidence::decl_evidence(
        parse_status,
        tv,
        cnf_executed,
        spec,
        decl,
        verify_out,
        solver_failed,
        false,
        explicit,
    );
    DefaultVerifiedDomainEngine.attach_tier2_evidence(
        &mut ev,
        domain_name,
        Tier2Assurance::None,
        tv_obligations,
    );
    if !tv_passed {
        if let Json::Object(ref mut top) = ev {
            if let Some((_, Json::Object(ref mut nd))) =
                top.iter_mut().find(|(k, _)| k == "native_domain")
            {
                set_json_object_field(nd, "direct_tv", Json::Bool(false));
                set_json_object_field(nd, "translation_validated", Json::Bool(false));
            }
        }
    }
    let mode_str = spec.map(|s| match s.mode {
        Mode::Bmc => "bmc",
        Mode::Induction => "induction",
        Mode::Ltl => "ltl",
        Mode::LtlComplete => "ltl_complete",
    });
    let fail_status = if status_label == "VERIFIED" {
        "ERROR"
    } else {
        status_label
    };
    evidence::attach_bridge_metadata(
        &mut ev,
        fail_status,
        mode_str,
        spec.map(|s| s.steps),
        spec_sha256,
        &[],
    );
    ev
}

#[allow(clippy::too_many_arguments)]
pub fn check_verified_domain_spec(
    cfg: &SolverConfig,
    registry: &DefaultVerifiedDomainRegistry,
    domain_name: &str,
    source: &str,
    source_name: &str,
    auto_steps: Option<i64>,
    max_states: usize,
    timeout_s: Option<f64>,
    require_reference: bool,
    include_xry: bool,
    include_evidence: bool,
) -> (bool, Json, u8) {
    let spec_sha = include_evidence.then(|| crate::sha256::sha256_hex(source.as_bytes()));
    let model = match load_verified_domain_model_staged(
        registry,
        VerifiedDomainCommand::Check,
        domain_name,
        source,
        source_name,
        cfg,
    ) {
        Ok(m) => m,
        Err((err, stage)) => {
            let code = err.exit_code();
            let mut pairs = vec![
                ("ok".into(), Json::Bool(false)),
                ("error_kind".into(), Json::Str(error_kind_for(&err).into())),
                ("exit_code".into(), Json::Int(code as i64)),
                ("domain_name".into(), Json::Str(domain_name.into())),
                ("message".into(), Json::Str(err.to_string())),
            ];
            if include_evidence {
                let (parse_status, tv_ev) = tier2_load_error_evidence_inputs(stage);
                pairs.push((
                    "evidence".into(),
                    tier2_failure_evidence(
                        domain_name,
                        parse_status,
                        &tv_ev,
                        false,
                        false,
                        tier2_error_status_label(&err),
                        spec_sha.as_deref(),
                        &ExplicitOutcome::NotRun,
                        None,
                        None,
                        None,
                    ),
                ));
            }
            return (false, Json::Object(pairs), code);
        }
    };

    let (pipe_res, final_steps, auto_steps_log) =
        match verify_with_optional_auto_steps(cfg, &model, auto_steps) {
            Ok(v) => v,
            Err(err) => {
                let (msg, cnf_executed, solver_failed) = match err {
                    VerifyAutoStepsError::InvalidArgs(m) => (m, false, false),
                    VerifyAutoStepsError::Solver(m) => (m, true, true),
                };
                let mut pairs = vec![
                    ("ok".into(), Json::Bool(false)),
                    ("error_kind".into(), Json::Str("tool".into())),
                    ("exit_code".into(), Json::Int(2)),
                    ("domain_name".into(), Json::Str(model.domain_name.clone())),
                    ("message".into(), Json::Str(msg)),
                ];
                if include_evidence {
                    pairs.push((
                        "evidence".into(),
                        tier2_failure_evidence(
                            &model.domain_name,
                            "executed",
                            &DeclTvEvidence::Pass {
                                obligations_checked: model.tv_obligations,
                            },
                            cnf_executed,
                            solver_failed,
                            "ERROR",
                            spec_sha.as_deref(),
                            &ExplicitOutcome::NotRun,
                            Some(&model.spec),
                            Some(&model.bundle.decl),
                            None,
                        ),
                    ));
                }
                return (false, Json::Object(pairs), 2);
            }
        };

    let Tier2ExplicitVerdict {
        status,
        phase,
        detail,
        assurance,
        explicit_outcome,
    } = match evaluate_tier2_explicit_check(
        &pipe_res,
        model.spec.mode,
        &model.sem,
        final_steps,
        max_states,
        timeout_s,
        require_reference,
        model.tv_obligations,
        "steps",
    ) {
        Ok(v) => v,
        Err(msg) => {
            let mut pairs = vec![
                ("ok".into(), Json::Bool(false)),
                ("error_kind".into(), Json::Str("domain_mismatch".into())),
                ("exit_code".into(), Json::Int(2)),
                ("domain_name".into(), Json::Str(model.domain_name.clone())),
                ("message".into(), Json::Str(msg)),
            ];
            if include_evidence {
                let (final_decl, final_spec, _) = tier2_at_final_steps(
                    &model.bundle.decl,
                    &model.spec,
                    &model.xry_text,
                    final_steps,
                );
                pairs.push((
                    "evidence".into(),
                    tier2_failure_evidence(
                        &model.domain_name,
                        "executed",
                        &DeclTvEvidence::Pass {
                            obligations_checked: model.tv_obligations,
                        },
                        true,
                        false,
                        "DOMAIN MISMATCH",
                        spec_sha.as_deref(),
                        &ExplicitOutcome::Error,
                        Some(final_spec.as_ref()),
                        Some(final_decl.as_ref()),
                        Some(&pipe_res),
                    ),
                ));
            }
            return (false, Json::Object(pairs), 2);
        }
    };

    let (final_decl, final_spec, final_xry_text) =
        tier2_at_final_steps(&model.bundle.decl, &model.spec, &model.xry_text, final_steps);

    let translator_trace = format_domain_translator_trace(&model, &pipe_res);
    let mode_str = match model.spec.mode {
        Mode::Bmc => "bmc",
        Mode::Induction => "induction",
        Mode::Ltl => "ltl",
        Mode::LtlComplete => "ltl_complete",
    };

    let mut pairs = vec![
        ("ok".into(), Json::Bool(true)),
        ("status".into(), Json::Str(status.into())),
        ("mode".into(), Json::Str(mode_str.into())),
        ("steps".into(), Json::Int(final_steps as i64)),
        ("phase".into(), Json::Str(phase.into())),
        ("detail".into(), Json::Str(detail)),
        ("assurance".into(), Json::Str(assurance.key().into())),
        ("domain_name".into(), Json::Str(model.domain_name.clone())),
        (
            "tv_obligations".into(),
            Json::Int(model.tv_obligations as i64),
        ),
        ("tv_status".into(), Json::Str(model.tv_status.into())),
        // Translator-side `pipe_res` traces are never labeled as independent Path B witnesses.
        ("reference_witness".into(), Json::Array(Vec::new())),
        ("translator_trace".into(), translator_trace),
        (
            "translator_trace_kind".into(),
            Json::Str(crate::cli::check_json::trace_kind(pipe_res.status, &pipe_res.phase).into()),
        ),
        (
            "auto_steps_log".into(),
            Json::Array(auto_steps_log.into_iter().map(Json::Str).collect()),
        ),
    ];
    if let Some(ls) = pipe_res.loop_start {
        pairs.push(("loop_start".into(), Json::Int(ls as i64)));
        pairs.push(("translator_loop_start".into(), Json::Int(ls as i64)));
    }
    if include_xry && matches!(status, "VERIFIED" | "VIOLATION") {
        pairs.push(("xry".into(), Json::Str(final_xry_text.into_owned())));
    }
    if include_evidence {
        let mut ev = evidence::decl_evidence(
            "executed",
            &DeclTvEvidence::Pass {
                obligations_checked: model.tv_obligations,
            },
            true,
            Some(final_spec.as_ref()),
            Some(final_decl.as_ref()),
            Some(&pipe_res),
            status == "ERROR",
            false,
            &explicit_outcome,
        );
        if let Err(err) = evidence::apply_tier2_domain_evidence(
            &mut ev,
            &model.domain_name,
            &model.source_name,
            assurance,
            model.tv_obligations,
        ) {
            let code = err.exit_code();
            let err_ev = tier2_failure_evidence(
                &model.domain_name,
                "executed",
                &DeclTvEvidence::NotRun,
                false,
                false,
                tier2_error_status_label(&err),
                spec_sha.as_deref(),
                &ExplicitOutcome::NotRun,
                None,
                None,
                None,
            );
            let resp = Json::Object(vec![
                ("ok".into(), Json::Bool(false)),
                ("error_kind".into(), Json::Str(error_kind_for(&err).into())),
                ("exit_code".into(), Json::Int(code as i64)),
                ("domain_name".into(), Json::Str(model.domain_name)),
                ("message".into(), Json::Str(err.to_string())),
                ("evidence".into(), err_ev),
            ]);
            return (false, resp, code);
        }
        evidence::attach_bridge_metadata(
            &mut ev,
            status,
            Some(mode_str),
            Some(final_steps),
            spec_sha.as_deref(),
            &[],
        );
        pairs.push(("evidence".into(), ev));
    }

    let exit_code = match status {
        "VERIFIED" => 0,
        "VIOLATION" => 1,
        "INCONCLUSIVE" | "VACUOUS" => 3,
        "REJECTED" => 4,
        _ => 2,
    };
    (true, Json::Object(pairs), exit_code)
}

/// Convenience wrapper for `check` using `DEFAULT_EXPLICIT_MAX_STATES`.
pub fn default_max_states() -> usize {
    DEFAULT_EXPLICIT_MAX_STATES
}

fn outcome_kind_for_mutant_status(status: &str) -> MetaOutcomeKind {
    match status {
        "VIOLATION" => MetaOutcomeKind::Passed,
        "VERIFIED" => MetaOutcomeKind::Failed,
        "INCONCLUSIVE" => MetaOutcomeKind::Inconclusive,
        "VACUOUS" => MetaOutcomeKind::Vacuous,
        "REJECTED" | "SPEC ERROR" | _ => MetaOutcomeKind::ReviewRequired,
    }
}

fn outcome_label(k: MetaOutcomeKind) -> &'static str {
    match k {
        MetaOutcomeKind::Passed => "KILLED",
        MetaOutcomeKind::Failed => "SURVIVED",
        MetaOutcomeKind::Inconclusive => "INCONCLUSIVE",
        MetaOutcomeKind::Vacuous => "VACUOUS",
        MetaOutcomeKind::ReviewRequired => "REVIEW_REQUIRED",
        MetaOutcomeKind::Waived => "WAIVED",
    }
}

fn role_label(r: MetaRole) -> &'static str {
    match r {
        MetaRole::User => "user",
        MetaRole::Synthetic => "synthetic",
    }
}

/// Execute `xiryu meta` against a Tier 2 native verified domain (`[Q10]`).
pub fn run_verified_domain_meta(
    cfg: &SolverConfig,
    registry: &DefaultVerifiedDomainRegistry,
    domain_name: &str,
    source: &str,
    source_name: &str,
    include_synthetic: bool,
    include_json_report: bool,
) -> (bool, Json) {
    let Some(domain) = registry.lookup_by_name(domain_name) else {
        let err = VerifiedDomainError::UnknownDomain {
            name: domain_name.to_string(),
        };
        return (
            false,
            Json::Object(vec![
                ("error_kind".into(), Json::Str("tool".into())),
                ("exit_code".into(), Json::Int(err.exit_code() as i64)),
                ("message".into(), Json::Str(err.to_string())),
            ]),
        );
    };

    let base_model = match load_verified_domain_model(
        registry,
        VerifiedDomainCommand::Meta,
        domain_name,
        source,
        source_name,
        cfg,
    ) {
        Ok(m) => m,
        Err(err) => {
            return (
                false,
                Json::Object(vec![
                    ("error_kind".into(), Json::Str(error_kind_for(&err).into())),
                    ("exit_code".into(), Json::Int(err.exit_code() as i64)),
                    ("message".into(), Json::Str(err.to_string())),
                ]),
            );
        }
    };

    let base_out = match verify_spec(cfg, &base_model.spec) {
        Ok(o) => o,
        Err(e) => {
            return (
                false,
                Json::Object(vec![
                    ("error_kind".into(), Json::Str("tool".into())),
                    ("exit_code".into(), Json::Int(2)),
                    ("message".into(), Json::Str(e.message().to_string())),
                ]),
            );
        }
    };

    let mut logs = vec![format!("[meta] Base spec: {}", base_out.status)];
    if base_out.status != "VERIFIED" {
        let assurance_level = Tier2Assurance::None;
        let assurance_line = tier2_assurance_line(&base_model.domain_name, assurance_level);
        let unmodeled_line = tier2_unmodeled_line(
            "anything not declared in the spec or mutated by domain_mutants",
            &base_model.domain_name,
        );
        logs.push("[meta] FAIL: Base spec must be VERIFIED before meta-check.".to_string());
        logs.push(format!("[xiryu] Assurance: {assurance_line}"));
        logs.push(format!(
            "[xiryu] Scope: Tier 2 native domain mutation analysis skipped (base spec is {}); unmodeled: {unmodeled_line}",
            base_out.status
        ));
        let exit_code = crate::cli::tools::check_exit_code(base_out.status) as u8;
        let mut resp = vec![
            ("domain".into(), Json::Str(base_model.domain_name.clone())),
            ("base_status".into(), Json::Str(base_out.status.into())),
            ("assurance".into(), Json::Str(assurance_level.key().into())),
            ("assurance_line".into(), Json::Str(assurance_line)),
            ("unmodeled".into(), Json::Str(unmodeled_line.clone())),
            ("filtered_synthetic".into(), Json::Int(0)),
            ("survivors".into(), Json::Int(0)),
            ("exit_code".into(), Json::Int(exit_code as i64)),
            (
                "logs".into(),
                Json::Array(logs.into_iter().map(Json::Str).collect()),
            ),
        ];
        if include_json_report {
            resp.push((
                "json_report".into(),
                Json::Object(vec![
                    ("schema".into(), Json::Str("xiryu-meta/v1".into())),
                    ("surface".into(), Json::Str("native_verified_domain".into())),
                    ("domain".into(), Json::Str(base_model.domain_name)),
                    ("base_status".into(), Json::Str(base_out.status.into())),
                    ("assurance".into(), Json::Str(assurance_level.tag().into())),
                    ("unmodeled".into(), Json::Str(unmodeled_line)),
                    ("filtered_synthetic".into(), Json::Int(0)),
                    ("mutants".into(), Json::Array(Vec::new())),
                    ("groups".into(), Json::Array(Vec::new())),
                ]),
            ));
        }
        return (true, Json::Object(resp));
    }

    let raw_mutants = match domain.domain_mutants(source, source_name) {
        Ok(m) => m,
        Err(err) => {
            return (
                false,
                Json::Object(vec![
                    ("error_kind".into(), Json::Str(error_kind_for(&err).into())),
                    ("exit_code".into(), Json::Int(err.exit_code() as i64)),
                    ("message".into(), Json::Str(err.to_string())),
                ]),
            );
        }
    };

    let policy = DefaultMetaOriginPolicy;
    let target_records: Vec<MetaTargetRecord> = raw_mutants
        .iter()
        .enumerate()
        .map(|(idx, m)| MetaTargetRecord {
            id: m.id.clone(),
            category: MetaTargetCategory::Weakening,
            kind: m.kind.clone(),
            label: m.label.clone(),
            file: Some(source_name.to_string()),
            line: idx + 1,
            role: m.role,
            group: m.group.clone(),
            src: m.src.clone(),
            outcome: None,
        })
        .collect();
    let filtered = policy.filter_targets(&target_records, include_synthetic);
    let filtered_out = filtered.excluded_synthetic_count;
    let mut mutant_by_id: BTreeMap<&str, &crate::verified_domain_spec::DomainMutant> =
        BTreeMap::new();
    for m in &raw_mutants {
        mutant_by_id.insert(m.id.as_str(), m);
    }

    let mut evaluated_targets = Vec::new();
    let mut records = Vec::new();
    let mut survivors = 0usize;
    let mut errors = 0usize;
    let mut rejected = 0usize;

    for mut rec in filtered.active {
        let Some(m) = mutant_by_id.get(rec.id.as_str()).copied() else {
            continue;
        };
        let (outcome, raw_label) = match load_verified_domain_model(
            registry,
            VerifiedDomainCommand::Meta,
            domain_name,
            &m.mutated_source,
            &format!("{source_name}#mutant:{}", m.id),
            cfg,
        ) {
            Ok(mut_model) => match verify_spec(cfg, &mut_model.spec) {
                Ok(out) => {
                    let okind = outcome_kind_for_mutant_status(out.status);
                    if out.status == "REJECTED" {
                        rejected += 1;
                    }
                    let lbl = match out.status {
                        "REJECTED" => "REJECTED",
                        _ => outcome_label(okind),
                    };
                    (okind, lbl)
                }
                Err(_) => {
                    errors += 1;
                    (MetaOutcomeKind::ReviewRequired, "ERROR")
                }
            },
            Err(VerifiedDomainError::KernelRejected { .. }) => {
                rejected += 1;
                (MetaOutcomeKind::ReviewRequired, "REJECTED")
            }
            Err(VerifiedDomainError::Spec { .. }) => {
                errors += 1;
                (MetaOutcomeKind::ReviewRequired, "SPEC_ERROR")
            }
            Err(_) => {
                errors += 1;
                (MetaOutcomeKind::ReviewRequired, "ERROR")
            }
        };
        if outcome == MetaOutcomeKind::Failed {
            survivors += 1;
        }
        logs.push(format!(
            "[meta] {raw_label}: {} ({}) role={}",
            m.id,
            m.label,
            role_label(m.role)
        ));
        rec.outcome = Some(outcome);
        evaluated_targets.push(rec);
        records.push(Json::Object(vec![
            ("id".into(), Json::Str(m.id.clone())),
            ("kind".into(), Json::Str(m.kind.clone())),
            ("label".into(), Json::Str(m.label.clone())),
            ("outcome".into(), Json::Str(raw_label.into())),
            ("role".into(), Json::Str(role_label(m.role).into())),
            (
                "group".into(),
                m.group.clone().map(Json::Str).unwrap_or(Json::Null),
            ),
            (
                "src".into(),
                Json::Array(m.src.iter().cloned().map(Json::Str).collect()),
            ),
        ]));
    }

    let group_summaries: Vec<Json> = policy
        .group_targets(&evaluated_targets)
        .into_iter()
        .filter_map(|g| {
            let gid = g.group_id?;
            let worst = g.rollup_outcome.unwrap_or(MetaOutcomeKind::Passed);
            let member_ids: Vec<Json> = g
                .members
                .into_iter()
                .map(|m| Json::Str(m.id))
                .collect();
            Some(Json::Object(vec![
                ("group".into(), Json::Str(gid)),
                ("outcome".into(), Json::Str(outcome_label(worst).into())),
                ("src".into(), Json::Array(g.src.into_iter().map(Json::Str).collect())),
                ("members".into(), Json::Array(member_ids)),
            ]))
        })
        .collect();

    let no_mutants = evaluated_targets.is_empty();
    if no_mutants {
        if filtered_out > 0 {
            logs.push(format!(
                "[meta] FAIL: no mutants executed ({filtered_out} synthetic mutant(s) excluded by default; re-run with --include-synthetic to audit them)."
            ));
        } else {
            logs.push(
                "[meta] FAIL: no mutants executed (domain generated no mutable flags, assumptions, or other weakening targets)."
                    .to_string(),
            );
        }
    }

    let assurance_level = Tier2Assurance::NativeDomainTv;
    let assurance_line = tier2_assurance_line(&base_model.domain_name, assurance_level);
    let unmodeled_line = tier2_unmodeled_line(
        "anything not declared in the spec or mutated by domain_mutants",
        &base_model.domain_name,
    );
    logs.push(format!("[xiryu] Assurance: {assurance_line}"));
    logs.push(format!(
        "[xiryu] Scope: Tier 2 native domain mutation analysis (1-step DRAT TV per mutant); unmodeled: {unmodeled_line}"
    ));

    let exit_code = if rejected > 0 {
        4
    } else if errors > 0 {
        2
    } else if no_mutants || survivors > 0 {
        1
    } else {
        0
    };

    let mut resp = vec![
        ("domain".into(), Json::Str(base_model.domain_name.clone())),
        ("base_status".into(), Json::Str(base_out.status.into())),
        ("assurance".into(), Json::Str(assurance_level.key().into())),
        (
            "assurance_line".into(),
            Json::Str(assurance_line.clone()),
        ),
        ("unmodeled".into(), Json::Str(unmodeled_line.clone())),
        ("filtered_synthetic".into(), Json::Int(filtered_out as i64)),
        ("survivors".into(), Json::Int(survivors as i64)),
        ("exit_code".into(), Json::Int(exit_code as i64)),
        (
            "logs".into(),
            Json::Array(logs.into_iter().map(Json::Str).collect()),
        ),
    ];
    if include_json_report {
        resp.push((
            "json_report".into(),
            Json::Object(vec![
                ("schema".into(), Json::Str("xiryu-meta/v1".into())),
                ("surface".into(), Json::Str("native_verified_domain".into())),
                ("domain".into(), Json::Str(base_model.domain_name)),
                ("base_status".into(), Json::Str(base_out.status.into())),
                ("assurance".into(), Json::Str(assurance_level.tag().into())),
                ("unmodeled".into(), Json::Str(unmodeled_line)),
                ("filtered_synthetic".into(), Json::Int(filtered_out as i64)),
                ("mutants".into(), Json::Array(records)),
                ("groups".into(), Json::Array(group_summaries)),
            ]),
        ));
    }
    (true, Json::Object(resp))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cnf::DeclKind;
    use crate::solver::TempDirGuard;
    use crate::tv::{BExpr, BSemantics, BTransition, BVar};
    use crate::verified_domain_spec::{DomainNames, DomainVarName};
    use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
    use xiryu_decl_ir::schema::load_declarative_schema_from_source;

    struct BadOnlyMismatchDomain;

    impl VerifiedDomain for BadOnlyMismatchDomain {
        fn name(&self) -> &'static str {
            "bad_only_mismatch"
        }

        fn description(&self) -> &'static str {
            "Unit-test domain where Path B disagrees only on bad"
        }

        fn extensions(&self) -> &'static [&'static str] {
            &[".bom"]
        }

        fn lower_to_decl(
            &self,
            _source: &str,
            source_name: &str,
        ) -> Result<LoweredDomainBundle, VerifiedDomainError> {
            let schema_toml = "\
[domain]
name = \"bad_only_mismatch\"
description = \"Minimal state machine for TV fail obligation count test\"
default_mode = \"bmc\"
allowed_modes = [\"bmc\"]
default_steps = 1

[limits]
max_steps = 4
max_states = 4
max_enums = 4
max_enum_values = 4
max_flags = 4
max_ints = 0
max_int_width = 0
max_roles = 0
max_users = 0
max_records = 0
max_transitions = 4

[features]
state_machine = true
initial_required = true
roles = false
users = false
flags = true
vars = false
ints = false
enums = false
init = true
assume = false
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = \"none\"

[properties.invariant]
kind = \"forbid\"
params = [{ name = \"cond\", type = \"expr\" }]
expr = \"not ({cond})\"
";
            let dsl = "\
mode bmc
steps 1
states s0, s1
initial s0
flags ok
transition go: s0 -> s1 set ok
invariant state != s1 or ok
";
            let guard = TempDirGuard::new().map_err(|e| VerifiedDomainError::Tool {
                detail: e.message().to_string(),
            })?;
            let schema_path = guard.path().join("schema.toml");
            std::fs::write(&schema_path, schema_toml.as_bytes()).map_err(|e| {
                VerifiedDomainError::Tool {
                    detail: e.to_string(),
                }
            })?;
            let schema = load_declarative_schema_from_source(
                schema_path.to_str().expect("utf8 temp path"),
                None,
                None,
            )
            .map_err(|e| VerifiedDomainError::Schema {
                domain: self.name().to_string(),
                detail: e.message,
            })?;
            let decl = parse_declarative_spec(
                &schema,
                dsl,
                &ParseOptions {
                    source_name: Some(source_name),
                    ..Default::default()
                },
            )
            .map_err(|e| VerifiedDomainError::Spec {
                domain: self.name().to_string(),
                detail: e.message,
            })?;
            Ok(LoweredDomainBundle {
                decl,
                annotated_dsl: Some(dsl.to_string()),
                domain_names: DomainNames {
                    vars: vec![
                        DomainVarName {
                            xry_name: "wf_state".to_string(),
                            display_name: "state".to_string(),
                            value_labels: vec![
                                ("st_s0".to_string(), "s0".to_string()),
                                ("st_s1".to_string(), "s1".to_string()),
                            ],
                        },
                        DomainVarName {
                            xry_name: "flg_ok".to_string(),
                            display_name: "ok".to_string(),
                            value_labels: Vec::new(),
                        },
                    ],
                    actions: Vec::new(),
                },
                meta_groups: Vec::new(),
                origin_entries: Vec::new(),
                source_name: source_name.to_string(),
            })
        }

        fn build_reference_semantics(
            &self,
            _source: &str,
            _source_name: &str,
        ) -> Result<BSemantics, VerifiedDomainError> {
            let vars = vec![
                BVar {
                    name: "wf_state".to_string(),
                    kind: DeclKind::Enum,
                    values: vec![Val::Enum("st_s0".to_string()), Val::Enum("st_s1".to_string())],
                },
                BVar {
                    name: "flg_ok".to_string(),
                    kind: DeclKind::Bool,
                    values: vec![Val::Bool(true), Val::Bool(false)],
                },
            ];
            Ok(BSemantics {
                mode: Mode::Bmc,
                horizon: 1,
                vars,
                // Matches Path A on Init, Assume, and Trans(go).
                init: BExpr::And(vec![BExpr::Cur(0, 0), BExpr::Cur(1, 1)]),
                assume: BExpr::Const(true),
                // Disagrees only on Bad.
                bad: BExpr::Const(true),
                transitions: vec![BTransition {
                    name: "act_go".to_string(),
                    label: "go".to_string(),
                    rel: BExpr::And(vec![
                        BExpr::Cur(0, 0),
                        BExpr::Next(0, 1),
                        BExpr::Next(1, 0),
                    ]),
                }],
                eventuallies: Vec::new(),
                always_eventuallies: Vec::new(),
                justices: Vec::new(),
                compassions: Vec::new(),
            })
        }
    }

    fn test_solver_cfg() -> SolverConfig {
        let cadical = std::env::var_os("XIRYU_CADICAL")
            .filter(|v| !v.is_empty())
            .map(std::path::PathBuf::from)
            .or_else(|| crate::cli::tools::find_cadical().ok())
            .or_else(|| {
                std::env::var_os("HOME")
                    .map(|h| std::path::PathBuf::from(h).join(".local/bin/cadical"))
                    .filter(|p| p.is_file())
            })
            .expect("cadical binary required for TV unit test");
        let kernel = std::env::var_os("XIRYU_KERNEL")
            .filter(|v| !v.is_empty())
            .map(std::path::PathBuf::from)
            .or_else(|| crate::cli::tools::find_kernel("XIRYU_KERNEL", "xiryu-kernel").ok())
            .or_else(|| {
                let p = Path::new(env!("CARGO_MANIFEST_DIR"))
                    .parent()?
                    .join("xiryu-kernel/target/release/xiryu-kernel");
                p.is_file().then_some(p)
            })
            .expect("xiryu-kernel binary required for TV unit test");
        SolverConfig {
            cadical,
            kernel,
            threads: 1,
            skip_protocol_check: false,
            cancel: None,
            parent_cancel: None,
        }
    }

    #[test]
    fn tv_failure_on_bad_preserves_completed_obligations_checked() {
        let cfg = test_solver_cfg();
        let mut reg = DefaultVerifiedDomainRegistry::default();
        reg.register(Box::new(BadOnlyMismatchDomain))
            .expect("register test domain");

        let (ok, resp, exit_code) = check_verified_domain_spec(
            &cfg,
            &reg,
            "bad_only_mismatch",
            "placeholder\n",
            "bad.bom",
            None,
            DEFAULT_EXPLICIT_MAX_STATES,
            None,
            false,
            false,
            true,
        );
        assert!(!ok);
        assert_eq!(exit_code, 2, "resp={}", resp.to_json_string());
        let ev = resp.get("evidence").expect("evidence present");
        let stage = ev
            .get("stages")
            .and_then(|s| s.get("dsfl_translation"))
            .expect("dsfl_translation stage present");
        assert_eq!(
            stage.get("tv_status").and_then(Json::as_str),
            Some("FAIL"),
            "stage={}",
            stage.to_json_string()
        );
        let checked = stage
            .get("obligations_checked")
            .and_then(Json::as_i64)
            .expect("obligations_checked integer");
        assert!(
            checked >= 3,
            "expected >= 3 completed UNSAT obligations (Init, Assume, Trans(go)), got {checked}; stage={}",
            stage.to_json_string()
        );
        assert_eq!(
            ev.get("native_domain")
                .and_then(|nd| nd.get("tv_obligations"))
                .and_then(Json::as_i64),
            Some(checked)
        );
        assert_eq!(
            ev.get("native_domain")
                .and_then(|nd| nd.get("translation_validated"))
                .and_then(Json::as_bool),
            Some(false)
        );
    }

    #[cfg(unix)]
    #[test]
    fn tv_solver_error_on_second_obligation_preserves_partial_count() {
        use std::os::unix::fs::PermissionsExt;

        let mut cfg = test_solver_cfg();
        let guard = TempDirGuard::new().expect("temp dir");
        let count_path = guard.path().join("call_count");
        let wrapper_path = guard.path().join("cadical_fail_second.sh");
        let sh_quote = |p: &Path| p.to_string_lossy().replace('\'', "'\\''");
        let script = format!(
            "#!/bin/sh\n\
             count_file='{}'\n\
             n=0\n\
             if [ -f \"$count_file\" ]; then\n\
                 n=$(cat \"$count_file\")\n\
             fi\n\
             n=$((n + 1))\n\
             printf '%s' \"$n\" > \"$count_file\"\n\
             if [ \"$n\" -eq 1 ]; then\n\
                 exec '{}' \"$@\"\n\
             fi\n\
             echo 'simulated cadical failure on obligation 2' >&2\n\
             exit 1\n",
            sh_quote(&count_path),
            sh_quote(&cfg.cadical),
        );
        std::fs::write(&wrapper_path, script.as_bytes()).expect("write wrapper");
        let mut perms = std::fs::metadata(&wrapper_path)
            .expect("metadata")
            .permissions();
        perms.set_mode(0o755);
        std::fs::set_permissions(&wrapper_path, perms).expect("chmod wrapper");
        cfg.cadical = wrapper_path;
        cfg.threads = 1;

        let mut reg = DefaultVerifiedDomainRegistry::default();
        reg.register(Box::new(BadOnlyMismatchDomain))
            .expect("register test domain");

        let (ok, resp, exit_code) = check_verified_domain_spec(
            &cfg,
            &reg,
            "bad_only_mismatch",
            "placeholder\n",
            "partial_err.bom",
            None,
            DEFAULT_EXPLICIT_MAX_STATES,
            None,
            false,
            false,
            true,
        );
        assert!(!ok);
        assert_eq!(exit_code, 2, "resp={}", resp.to_json_string());
        let ev = resp.get("evidence").expect("evidence present");
        assert_eq!(
            ev.get("scope_kind").and_then(Json::as_str),
            Some("no_verdict"),
            "ev={}",
            ev.to_json_string()
        );
        assert_eq!(
            ev.get("kernel_certified").and_then(Json::as_bool),
            Some(false),
            "ev={}",
            ev.to_json_string()
        );
        let stage = ev
            .get("stages")
            .and_then(|s| s.get("dsfl_translation"))
            .expect("dsfl_translation stage present");
        assert_eq!(
            stage.get("status").and_then(Json::as_str),
            Some("failed"),
            "stage={}",
            stage.to_json_string()
        );
        assert_eq!(
            stage.get("tv_status").and_then(Json::as_str),
            Some("ERROR"),
            "stage={}",
            stage.to_json_string()
        );
        assert_eq!(
            stage.get("obligations_checked").and_then(Json::as_i64),
            Some(1),
            "expected partial obligations_checked=1 after obligation #2 solver failure; stage={}",
            stage.to_json_string()
        );
        assert_eq!(
            ev.get("native_domain")
                .and_then(|nd| nd.get("tv_obligations"))
                .and_then(Json::as_i64),
            Some(1)
        );
        assert_eq!(
            ev.get("native_domain")
                .and_then(|nd| nd.get("translation_validated"))
                .and_then(Json::as_bool),
            Some(false)
        );
        let calls = std::fs::read_to_string(&count_path).expect("read call_count");
        assert_eq!(
            calls.trim(),
            "2",
            "wrapper should have been called exactly twice"
        );
    }
}
