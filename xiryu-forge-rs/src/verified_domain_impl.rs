//! Disposable BoDD Phase B implementation for Tier 2 `VerifiedDomain` registry,
//! direct 2-path 1-step DRAT TV loader, and Tier 2 evidence/assurance helpers (Issue #423).

use std::collections::{BTreeMap, BTreeSet};

use crate::json::Json;
use crate::solver::SolverConfig;
use crate::tv::{self, TvScope};
use crate::verified_domain_spec::{
    LoweredDomainBundle, Tier2Assurance, ValidatedDomainModel, VerifiedDomain,
    VerifiedDomainCommand, VerifiedDomainEngine, VerifiedDomainError, VerifiedDomainInfo,
    VerifiedDomainRegistry, NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION, NATIVE_DOMAIN_SURFACE,
};
use crate::xry_parser;

/// Default registry of native Tier 2 verified domains.
#[derive(Default)]
pub struct DefaultVerifiedDomainRegistry {
    domains: Vec<Box<dyn VerifiedDomain>>,
    by_name: BTreeMap<String, usize>,
    by_ext: BTreeMap<String, usize>,
}

/// Default stateless engine implementing direct 2-path DRAT TV and Tier 2 evidence disclosure.
#[derive(Debug, Clone, Copy, Default)]
pub struct DefaultVerifiedDomainEngine;

fn is_valid_domain_name(name: &str) -> bool {
    let mut bytes = name.bytes();
    let Some(first) = bytes.next() else {
        return false;
    };
    if !first.is_ascii_lowercase() {
        return false;
    }
    bytes.all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
}

fn is_valid_extension(ext: &str) -> bool {
    let Some(rest) = ext.strip_prefix('.') else {
        return false;
    };
    let mut bytes = rest.bytes();
    let Some(first) = bytes.next() else {
        return false;
    };
    if !(first.is_ascii_lowercase() || first.is_ascii_digit()) {
        return false;
    }
    bytes.all(|b| {
        b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'.' || b == b'_' || b == b'-'
    })
}

const SHARED_FRONTEND_UNPROVED: &str = "shared_declarative_frontend_unproved";
const SHARED_FRONTEND_NOT_COVERED: &str = "shared_declarative_frontend_not_covered_by_tv";
const DECLARATIVE_PARSING_SUBJECT: &str = "declarative_schema_and_dsl_spec";
const INDEPENDENT_PARSING_SUBJECT: &str = "independent_domain_source_path_a_and_path_b";
const DECLARATIVE_COMPONENT: &str = "xiryu-decl-ir";
const POST_IR_TV_SUBJECT: &str = "post_ir_lowering_path_a_vs_path_b";
const INDEPENDENT_TV_SUBJECT: &str = "independent_source_path_a_vs_path_b";

fn upsert_object_field(fields: &mut Vec<(String, Json)>, key: &str, value: Json) {
    if let Some((_, slot)) = fields.iter_mut().find(|(k, _)| k == key) {
        *slot = value;
    } else {
        fields.push((key.to_string(), value));
    }
}

fn replace_str_field_if_eq(fields: &mut [(String, Json)], key: &str, expected: &str, replacement: &str) {
    if let Some((_, slot)) = fields.iter_mut().find(|(k, _)| k == key) {
        if slot.as_str() == Some(expected) {
            *slot = Json::Str(replacement.to_string());
        }
    }
}

fn is_stale_shared_frontend_assumption(item: &Json) -> bool {
    matches!(
        item.as_str(),
        Some(SHARED_FRONTEND_UNPROVED | SHARED_FRONTEND_NOT_COVERED)
    )
}

fn strip_stale_shared_frontend_assumptions(arr: &mut Vec<Json>) {
    arr.retain(|item| !is_stale_shared_frontend_assumption(item));
}

fn ensure_assumption(arr: &mut Vec<Json>, assumption: &str) {
    if !arr.iter().any(|item| item.as_str() == Some(assumption)) {
        arr.push(Json::Str(assumption.to_string()));
    }
}

fn update_tier2_stages(stages_fields: &mut [(String, Json)], domain_name: &str) {
    for (stage_name, stage_val) in stages_fields {
        let Json::Object(stage_fields) = stage_val else {
            continue;
        };
        match stage_name.as_str() {
            "parsing" => {
                upsert_object_field(stage_fields, "shared_frontend", Json::Bool(false));
                replace_str_field_if_eq(
                    stage_fields,
                    "subject",
                    DECLARATIVE_PARSING_SUBJECT,
                    INDEPENDENT_PARSING_SUBJECT,
                );
                replace_str_field_if_eq(
                    stage_fields,
                    "component",
                    DECLARATIVE_COMPONENT,
                    domain_name,
                );
                if let Some((_, Json::Array(arr))) =
                    stage_fields.iter_mut().find(|(k, _)| k == "assumptions")
                {
                    strip_stale_shared_frontend_assumptions(arr);
                    ensure_assumption(arr, NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION);
                }
            }
            "dsfl_translation" => {
                replace_str_field_if_eq(
                    stage_fields,
                    "subject",
                    POST_IR_TV_SUBJECT,
                    INDEPENDENT_TV_SUBJECT,
                );
                if let Some((_, Json::Array(arr))) =
                    stage_fields.iter_mut().find(|(k, _)| k == "assumptions")
                {
                    strip_stale_shared_frontend_assumptions(arr);
                    ensure_assumption(arr, NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION);
                }
            }
            _ => {
                if let Some((_, Json::Array(arr))) =
                    stage_fields.iter_mut().find(|(k, _)| k == "assumptions")
                {
                    strip_stale_shared_frontend_assumptions(arr);
                }
            }
        }
    }
}

fn find_tier1_origin_in_dsl(dsl: &str) -> Option<usize> {
    crate::annotations::find_annotation_key_in_dsl(dsl, "x.frontend.origin")
}

impl VerifiedDomainRegistry for DefaultVerifiedDomainRegistry {
    fn register(&mut self, domain: Box<dyn VerifiedDomain>) -> Result<(), VerifiedDomainError> {
        let name = domain.name();
        if !is_valid_domain_name(name) {
            return Err(VerifiedDomainError::InvalidDomainName {
                name: name.to_string(),
                reason: "domain name must match ^[a-z][a-z0-9_]*$".to_string(),
            });
        }
        if self.by_name.contains_key(name) {
            return Err(VerifiedDomainError::DuplicateDomain {
                name: name.to_string(),
            });
        }
        let exts = domain.extensions();
        if exts.is_empty() {
            return Err(VerifiedDomainError::InvalidDomainName {
                name: name.to_string(),
                reason: "domain must register at least one file extension".to_string(),
            });
        }

        let mut normalized_exts = BTreeSet::new();
        for &ext in exts {
            let lower = ext.to_ascii_lowercase();
            if let Some(&existing_idx) = self.by_ext.get(&lower) {
                return Err(VerifiedDomainError::DuplicateExtension {
                    ext: ext.to_string(),
                    existing_domain: self.domains[existing_idx].name().to_string(),
                    new_domain: name.to_string(),
                });
            }
            if !is_valid_extension(ext) {
                return Err(VerifiedDomainError::InvalidDomainName {
                    name: name.to_string(),
                    reason: format!(
                        "extension {ext:?} must match ^[a-z0-9][a-z0-9._-]*$ with a leading '.'"
                    ),
                });
            }
            if !normalized_exts.insert(lower) {
                return Err(VerifiedDomainError::DuplicateExtension {
                    ext: ext.to_string(),
                    existing_domain: name.to_string(),
                    new_domain: name.to_string(),
                });
            }
        }

        let idx = self.domains.len();
        self.by_name.insert(name.to_string(), idx);
        for ext in normalized_exts {
            self.by_ext.insert(ext, idx);
        }
        self.domains.push(domain);
        Ok(())
    }

    fn lookup_by_name(&self, name: &str) -> Option<&dyn VerifiedDomain> {
        self.by_name
            .get(name)
            .map(|&idx| self.domains[idx].as_ref())
    }

    fn lookup_by_extension(&self, path: &str) -> Option<&dyn VerifiedDomain> {
        let lower_path = path.to_ascii_lowercase();
        let mut best: Option<(usize, usize)> = None;
        for (ext, &idx) in &self.by_ext {
            if lower_path.ends_with(ext.as_str())
                && best.is_none_or(|(best_len, _)| ext.len() > best_len)
            {
                best = Some((ext.len(), idx));
            }
        }
        best.map(|(_, idx)| self.domains[idx].as_ref())
    }

    fn list(&self) -> Vec<VerifiedDomainInfo> {
        self.by_name
            .values()
            .map(|&idx| {
                let dom = self.domains[idx].as_ref();
                let supported_commands = VerifiedDomainCommand::ALL_SUPPORTED
                    .iter()
                    .copied()
                    .filter(|&cmd| dom.supports_command(cmd))
                    .collect();
                VerifiedDomainInfo {
                    name: dom.name(),
                    description: dom.description(),
                    extensions: dom.extensions(),
                    supported_commands,
                }
            })
            .collect()
    }
}

impl DefaultVerifiedDomainEngine {
    pub(crate) fn compile_and_validate_domain_with_tv_count<D: VerifiedDomain + ?Sized>(
        &self,
        domain: &D,
        source: &str,
        source_name: &str,
        scope: TvScope,
        cfg: &SolverConfig,
    ) -> Result<ValidatedDomainModel, (VerifiedDomainError, usize)> {
        let domain_name = domain.name();
        let bundle = domain.lower_to_decl(source, source_name).map_err(|e| (e, 0))?;
        self.validate_bundle_tier(domain_name, &bundle)
            .map_err(|e| (e, 0))?;

        let xry_text = xiryu_decl_xry::emit_xry_checked(&bundle.decl).map_err(|err| {
            (
                VerifiedDomainError::Spec {
                    domain: domain_name.to_string(),
                    detail: err.message,
                },
                0,
            )
        })?;
        let spec = xry_parser::parse_xry_spec(&xry_text).map_err(|detail| {
            (
                VerifiedDomainError::DomainMismatch {
                    domain: domain_name.to_string(),
                    source_name: source_name.to_string(),
                    detail: format!("emitted .xry rejected by parser: {detail}"),
                },
                0,
            )
        })?;

        let sem = domain
            .build_reference_semantics(source, source_name)
            .map_err(|err| {
                (
                    VerifiedDomainError::DomainMismatch {
                        domain: domain_name.to_string(),
                        source_name: source_name.to_string(),
                        detail: format!("Path B rejected source accepted by Path A: {err}"),
                    },
                    0,
                )
            })?;

        let tv_out =
            tv::validate_translation_for_with_count(cfg, &sem, &spec, scope).map_err(
                |(err, checked)| {
                    let e = match err {
                        crate::solver::SolveError::Solver(detail) => VerifiedDomainError::Solver {
                            domain: domain_name.to_string(),
                            detail,
                        },
                        crate::solver::SolveError::Tool(detail) => {
                            VerifiedDomainError::Tool { detail }
                        }
                    };
                    (e, checked)
                },
            )?;
        let obligations_checked = tv_out.obligations_checked();
        match tv_out.status {
            "PASS" => Ok(ValidatedDomainModel {
                domain_name: domain_name.to_string(),
                source_name: source_name.to_string(),
                scope,
                bundle,
                xry_text,
                spec,
                sem,
                tv_status: "PASS",
                tv_obligations: obligations_checked,
                tv_seconds: tv_out.seconds(),
            }),
            "FAIL" => Err((
                VerifiedDomainError::DomainMismatch {
                    domain: domain_name.to_string(),
                    source_name: source_name.to_string(),
                    detail: tv_out.reason,
                },
                obligations_checked,
            )),
            "NOT_APPLICABLE" => Err((
                VerifiedDomainError::TvNotApplicable {
                    domain: domain_name.to_string(),
                    source_name: source_name.to_string(),
                    detail: tv_out.reason,
                },
                obligations_checked,
            )),
            _ => {
                if tv_out.has_rejected() {
                    Err((
                        VerifiedDomainError::KernelRejected {
                            domain: domain_name.to_string(),
                            source_name: source_name.to_string(),
                            detail: tv_out.reason,
                        },
                        obligations_checked,
                    ))
                } else {
                    Err((
                        VerifiedDomainError::Solver {
                            domain: domain_name.to_string(),
                            detail: tv_out.reason,
                        },
                        obligations_checked,
                    ))
                }
            }
        }
    }
}

impl VerifiedDomainEngine for DefaultVerifiedDomainEngine {
    fn validate_bundle_tier(
        &self,
        domain_name: &str,
        bundle: &LoweredDomainBundle,
    ) -> Result<(), VerifiedDomainError> {
        for entry in &bundle.origin_entries {
            if entry.frontend_origin.is_some() {
                return Err(VerifiedDomainError::TierConflict {
                    domain: domain_name.to_string(),
                    source_name: bundle.source_name.clone(),
                    detail: format!(
                        "origin entry {:?} claims Tier 1 x.frontend.origin",
                        entry.target_name
                    ),
                });
            }
        }
        if let Some(dsl) = bundle.annotated_dsl.as_deref() {
            if let Some(line_no) = find_tier1_origin_in_dsl(dsl) {
                return Err(VerifiedDomainError::TierConflict {
                    domain: domain_name.to_string(),
                    source_name: bundle.source_name.clone(),
                    detail: format!(
                        "annotated_dsl line {line_no} declares Tier 1 x.frontend.origin"
                    ),
                });
            }
        }
        Ok(())
    }

    fn compile_and_validate_domain(
        &self,
        domain: &dyn VerifiedDomain,
        source: &str,
        source_name: &str,
        scope: TvScope,
        cfg: &SolverConfig,
    ) -> Result<ValidatedDomainModel, VerifiedDomainError> {
        self.compile_and_validate_domain_with_tv_count(domain, source, source_name, scope, cfg)
            .map_err(|(e, _)| e)
    }

    fn load_for_command<R: VerifiedDomainRegistry>(
        &self,
        registry: &R,
        cmd: VerifiedDomainCommand,
        domain_name: &str,
        source: &str,
        source_name: &str,
        cfg: &SolverConfig,
    ) -> Result<ValidatedDomainModel, VerifiedDomainError> {
        if !cmd.is_supported_by_tier2() {
            return Err(VerifiedDomainError::UnsupportedCommand {
                domain: domain_name.to_string(),
                command: cmd,
                reason: "xiryu-tt is not extended for Tier 2 native domains".to_string(),
            });
        }
        let Some(domain) = registry.lookup_by_name(domain_name) else {
            return Err(VerifiedDomainError::UnknownDomain {
                name: domain_name.to_string(),
            });
        };
        if !domain.supports_command(cmd) {
            return Err(VerifiedDomainError::UnsupportedCommand {
                domain: domain.name().to_string(),
                command: cmd,
                reason: format!(
                    "domain {:?} does not support `{}`",
                    domain.name(),
                    cmd.as_str()
                ),
            });
        }
        let Some(scope) = cmd.default_tv_scope() else {
            return Err(VerifiedDomainError::UnsupportedCommand {
                domain: domain.name().to_string(),
                command: cmd,
                reason: "command has no default TV scope".to_string(),
            });
        };
        self.compile_and_validate_domain(domain, source, source_name, scope, cfg)
    }

    fn assurance_line(&self, level: Tier2Assurance) -> &'static str {
        match level {
            Tier2Assurance::NativeDomainTvExplore => {
                "native_domain+tv+explore (native domain frontend lowered directly to DeclarativeSpec/.xry and independent source-syntax BSemantics; 1-step DRAT TV passed and explicit-state explore() agreed)"
            }
            Tier2Assurance::NativeDomainTv => {
                "native_domain+tv (native domain frontend lowered directly to DeclarativeSpec/.xry and independent source-syntax BSemantics; 1-step DRAT TV passed; explicit-state explore() skipped or over budget)"
            }
            Tier2Assurance::None => "none (not a verdict)",
        }
    }

    fn apply_tier2_to_assurance(
        &self,
        base_assurance: &str,
        domain_name: &str,
        level: Tier2Assurance,
    ) -> String {
        let line = format!("{} [domain: {domain_name}]", self.assurance_line(level));
        let base = base_assurance.trim();
        if base.is_empty() {
            line
        } else {
            format!("{base}; {line}")
        }
    }

    fn apply_tier2_to_unmodeled(&self, base_unmodeled: &str, domain_name: &str) -> String {
        let disclosure = format!(
            "residual correlated-misreading risk between native domain Path A and Path B for {domain_name} (DRAT TV checks Path A == Path B on the parsed semantics, not against external runtime/specification intent)"
        );
        let base = base_unmodeled.trim();
        if base.is_empty() {
            disclosure
        } else {
            format!("{base}; {disclosure}")
        }
    }

    fn attach_tier2_evidence(
        &self,
        ev: &mut Json,
        domain_name: &str,
        level: Tier2Assurance,
        tv_obligations: usize,
    ) {
        let Json::Object(fields) = ev else {
            return;
        };

        upsert_object_field(
            fields,
            "surface",
            Json::Str(NATIVE_DOMAIN_SURFACE.to_string()),
        );

        if fields.iter().any(|(k, _)| k == "shared_frontend") {
            upsert_object_field(
                fields,
                "shared_frontend",
                Json::Object(vec![
                    ("present".to_string(), Json::Bool(false)),
                    ("component".to_string(), Json::Null),
                    ("shared_by".to_string(), Json::Array(Vec::new())),
                    ("checked_by_tv".to_string(), Json::Bool(false)),
                    ("assumption".to_string(), Json::Null),
                ]),
            );
        }

        let obligations_i64 = match i64::try_from(tv_obligations) {
            Ok(n) => n,
            Err(_) => i64::MAX,
        };
        upsert_object_field(
            fields,
            "native_domain",
            Json::Object(vec![
                ("present".to_string(), Json::Bool(true)),
                ("domain".to_string(), Json::Str(domain_name.to_string())),
                ("assurance".to_string(), Json::Str(level.tag().to_string())),
                ("direct_tv".to_string(), Json::Bool(true)),
                ("translation_validated".to_string(), Json::Bool(true)),
                ("tv_obligations".to_string(), Json::Int(obligations_i64)),
                ("shared_frontend".to_string(), Json::Bool(false)),
                ("correlated_misreading_disclosed".to_string(), Json::Bool(true)),
                (
                    "assumption".to_string(),
                    Json::Str(NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION.to_string()),
                ),
            ]),
        );

        if let Some((_, Json::Object(stages_fields))) =
            fields.iter_mut().find(|(k, _)| k == "stages")
        {
            update_tier2_stages(stages_fields, domain_name);
        }

        match fields.iter_mut().find(|(k, _)| k == "assumptions") {
            Some((_, Json::Array(arr))) => {
                strip_stale_shared_frontend_assumptions(arr);
                ensure_assumption(arr, NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION);
            }
            Some(_) => {}
            None => {
                fields.push((
                    "assumptions".to_string(),
                    Json::Array(vec![Json::Str(
                        NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION.to_string(),
                    )]),
                ));
            }
        }
    }
}
