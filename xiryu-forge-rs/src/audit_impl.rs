//! Volatile BoDD Phase B implementation for [`crate::audit_spec::AuditEngine`] (Issue #452).
//!
//! Stateless engine implementing single-parse requirements auditing (`xiryu-audit/v1`),
//! fail-closed validation and aggregation, and grouped top-level help formatting strictly
//! against `audit_spec.rs`. Zero external dependencies, zero panics, zero direct I/O.

use std::collections::BTreeSet;
use std::fmt::Write as _;

use crate::audit_spec::{
    AUDIT_SCHEMA_VERSION, AuditEngine, AuditError, AuditNextAction, AuditReport, AuditRequest,
    AuditStageName, AuditStageResult, AuditStageRunner, NOT_REQUESTED_STATUS, SKIPPED_STATUS,
    TOP_HELP_TAGLINE, TOP_HELP_USAGE, TOP_SUBCOMMANDS, TopHelpGroup,
};

/// Default stateless engine implementing [`AuditEngine`].
#[derive(Debug, Clone, Copy, Default)]
pub struct DefaultAuditEngine;

fn skipped_stage(stage: AuditStageName, check_reason: &str) -> AuditStageResult {
    AuditStageResult {
        stage,
        executed: false,
        status: SKIPPED_STATUS.to_owned(),
        exit_code: None,
        assurance: None,
        scope: format!("{} was not executed because check did not pass", stage.as_str()),
        unmodeled: format!(
            "{} remains unchecked because check failed ({check_reason})",
            stage.as_str()
        ),
        detail: format!("skipped because check failed: {check_reason}"),
        report: None,
    }
}

fn not_requested_stage(stage: AuditStageName) -> AuditStageResult {
    AuditStageResult {
        stage,
        executed: false,
        status: NOT_REQUESTED_STATUS.to_owned(),
        exit_code: None,
        assurance: None,
        scope: format!("{} was not executed (not requested)", stage.as_str()),
        unmodeled: format!("{} remains unchecked (not requested)", stage.as_str()),
        detail: format!("not requested; {} was not executed", stage.as_str()),
        report: None,
    }
}

fn check_passed(res: &AuditStageResult) -> bool {
    res.executed && res.exit_code == Some(0)
}

fn aggregate_disclosures(
    stages: &[AuditStageResult],
    pick: impl Fn(&AuditStageResult) -> &str,
    skipped_prefix: &str,
    not_requested_prefix: &str,
    empty_fallback: &str,
) -> String {
    let mut parts: Vec<String> = Vec::new();
    let mut skipped: Vec<&str> = Vec::new();
    let mut not_requested: Vec<&str> = Vec::new();

    for res in stages {
        if res.executed {
            let text = pick(res).trim();
            if !text.is_empty() {
                parts.push(format!("{}: {text}", res.stage.as_str()));
            }
        } else if res.status == NOT_REQUESTED_STATUS {
            not_requested.push(res.stage.as_str());
        } else {
            skipped.push(res.stage.as_str());
        }
    }

    if !skipped.is_empty() {
        parts.push(format!("{skipped_prefix}: {}", skipped.join(", ")));
    }
    if !not_requested.is_empty() {
        parts.push(format!(
            "{not_requested_prefix}: {}",
            not_requested.join(", ")
        ));
    }

    if parts.is_empty() {
        empty_fallback.to_owned()
    } else {
        parts.join("; ")
    }
}

impl AuditEngine for DefaultAuditEngine {
    fn validate_request(&self, req: &AuditRequest) -> Result<(), AuditError> {
        let Some(spec) = req.specs.first() else {
            return Err(AuditError::InvalidRequest(
                "check --audit requires exactly one spec path (got 0)".to_owned(),
            ));
        };
        if req.specs.len() != 1 {
            return Err(AuditError::InvalidRequest(format!(
                "check --audit requires exactly one spec path (got {})",
                req.specs.len()
            )));
        }
        if spec.trim().is_empty() {
            return Err(AuditError::InvalidRequest(
                "check --audit spec path must not be empty".to_owned(),
            ));
        }

        if req.is_python_dsfl {
            return Err(AuditError::UnsupportedForPythonDsfl(
                "check --audit does not support custom Python DSFL domains".to_owned(),
            ));
        }

        if req.domain.is_some() && req.frontend_plugin.is_some() {
            return Err(AuditError::InvalidRequest(
                "check --audit does not allow --domain and --frontend-plugin together".to_owned(),
            ));
        }
        if req.domain.as_deref().is_some_and(|d| d.trim().is_empty()) {
            return Err(AuditError::InvalidRequest(
                "check --audit --domain must not be empty".to_owned(),
            ));
        }
        if req
            .frontend_plugin
            .as_deref()
            .is_some_and(|p| p.trim().is_empty())
        {
            return Err(AuditError::InvalidRequest(
                "check --audit --frontend-plugin must not be empty".to_owned(),
            ));
        }

        let incompatible_flags = [
            (req.proof_bundle, "--proof-bundle"),
            (req.recheck_bundle, "--recheck-bundle"),
            (req.manifest_sha256, "--manifest-sha256"),
            (req.kernel_override, "--kernel"),
            (req.emit_xry, "--emit-xry"),
        ];
        for (enabled, flag) in incompatible_flags {
            if enabled {
                return Err(AuditError::InvalidRequest(format!(
                    "check --audit cannot be combined with {flag}"
                )));
            }
        }

        if let Some(steps) = req.auto_steps {
            if steps < 0 {
                return Err(AuditError::InvalidRequest(format!(
                    "check --audit --auto-steps must be non-negative (got {steps})"
                )));
            }
        }

        if req.evidence && !req.json && req.json_out.is_none() {
            return Err(AuditError::InvalidRequest(
                "check --audit --evidence requires --json or --json-out".to_owned(),
            ));
        }

        Ok(())
    }

    fn run_audit(
        &self,
        req: &AuditRequest,
        runner: &mut dyn AuditStageRunner,
    ) -> Result<AuditReport, AuditError> {
        self.validate_request(req)?;

        let model = match runner.parse_once(req) {
            Ok(model) => model,
            Err(failure) => {
                let normalized_code = if failure.exit_code == 0 {
                    2
                } else {
                    failure.exit_code
                };
                let mut stages = Vec::with_capacity(AuditStageName::ALL.len());
                let check_reason = if failure.detail.trim().is_empty() {
                    failure.status.clone()
                } else {
                    failure.detail.clone()
                };
                stages.push(AuditStageResult {
                    stage: AuditStageName::Check,
                    executed: true,
                    status: failure.status,
                    exit_code: Some(normalized_code),
                    assurance: failure.assurance,
                    scope: failure.scope,
                    unmodeled: failure.unmodeled,
                    detail: failure.detail,
                    report: failure.report,
                });
                for stage in &AuditStageName::ALL[1..] {
                    stages.push(skipped_stage(*stage, &check_reason));
                }
                return Ok(self.aggregate_stages(req, &stages));
            }
        };

        let mut stages = Vec::with_capacity(AuditStageName::ALL.len());
        let mut check_result = runner.run_stage(AuditStageName::Check, &model, req);
        check_result.stage = AuditStageName::Check;

        if !check_passed(&check_result) {
            let check_reason = if check_result.detail.trim().is_empty() {
                check_result.status.clone()
            } else {
                check_result.detail.clone()
            };
            stages.push(check_result);
            for stage in &AuditStageName::ALL[1..] {
                stages.push(skipped_stage(*stage, &check_reason));
            }
            return Ok(self.aggregate_stages(req, &stages));
        }

        stages.push(check_result);
        for stage in &AuditStageName::ALL[1..] {
            if req.is_stage_enabled(*stage) {
                let mut result = runner.run_stage(*stage, &model, req);
                result.stage = *stage;
                stages.push(result);
            } else {
                stages.push(not_requested_stage(*stage));
            }
        }

        Ok(self.aggregate_stages(req, &stages))
    }

    fn aggregate_stages(&self, req: &AuditRequest, stages: &[AuditStageResult]) -> AuditReport {
        let check_ok = stages
            .iter()
            .find(|s| s.stage == AuditStageName::Check)
            .is_some_and(check_passed);

        let mut executed_eff: Vec<(AuditStageName, u8, &str)> = Vec::new();
        for res in stages {
            if res.executed {
                match res.exit_code {
                    Some(code) => executed_eff.push((res.stage, code, res.status.as_str())),
                    None => executed_eff.push((res.stage, 2, "ERROR")),
                }
            } else if res.stage == AuditStageName::Check
                || (check_ok && req.is_stage_enabled(res.stage))
            {
                // Unexpected non-execution for check or an enabled stage when check passed fails closed.
                executed_eff.push((res.stage, 2, "ERROR"));
            }
        }

        let (exit_code, status, next_action) = if executed_eff.is_empty() {
            (2u8, "ERROR".to_owned(), AuditNextAction::FixModel)
        } else {
            let max_code = executed_eff
                .iter()
                .map(|(_, code, _)| *code)
                .max()
                .unwrap_or(2);

            let top_status = match max_code {
                0 => "PASS",
                4 => "REJECTED",
                3 => {
                    if executed_eff
                        .iter()
                        .filter(|(_, c, _)| *c == 3)
                        .all(|(_, _, s)| *s == "VACUOUS")
                    {
                        "VACUOUS"
                    } else {
                        "INCONCLUSIVE"
                    }
                }
                2 => {
                    if executed_eff
                        .iter()
                        .filter(|(_, c, _)| *c == 2)
                        .all(|(_, _, s)| *s == "SPEC ERROR")
                    {
                        "SPEC ERROR"
                    } else {
                        "ERROR"
                    }
                }
                1 => {
                    if executed_eff
                        .iter()
                        .filter(|(_, c, _)| *c == 1)
                        .all(|(stage, _, s)| *stage == AuditStageName::Ambiguity && *s == "DIVERGENT")
                    {
                        "DIVERGENT"
                    } else {
                        "VIOLATION"
                    }
                }
                _ => "ERROR",
            };

            let action = if max_code == 0 {
                AuditNextAction::None
            } else if max_code == 1
                && executed_eff
                    .iter()
                    .filter(|(_, c, _)| *c != 0)
                    .all(|(stage, _, s)| *stage == AuditStageName::Ambiguity && *s == "DIVERGENT")
            {
                AuditNextAction::AskHuman
            } else {
                AuditNextAction::FixModel
            };

            (max_code, top_status.to_owned(), action)
        };

        let scope = aggregate_disclosures(
            stages,
            |s| s.scope.as_str(),
            "not executed (skipped)",
            "not executed (not requested)",
            "no stages executed",
        );
        let unmodeled = aggregate_disclosures(
            stages,
            |s| s.unmodeled.as_str(),
            "skipped (unchecked)",
            "not requested (unchecked)",
            "no stages executed; all stages remain unchecked",
        );

        AuditReport {
            schema: AUDIT_SCHEMA_VERSION.to_owned(),
            spec: req.specs.first().cloned().unwrap_or_default(),
            domain: req.domain.clone(),
            frontend_plugin: req.frontend_plugin.clone(),
            status,
            exit_code,
            next_action,
            scope,
            unmodeled,
            stages: stages.to_vec(),
        }
    }

    fn validate_top_help_groups(&self, groups: &[TopHelpGroup]) -> Result<(), AuditError> {
        let expected: BTreeSet<&str> = TOP_SUBCOMMANDS.iter().copied().collect();
        let mut seen: BTreeSet<&str> = BTreeSet::new();

        for group in groups {
            if group.heading.trim().is_empty() {
                return Err(AuditError::InvalidHelpGroups(
                    "top help group heading must not be empty".to_owned(),
                ));
            }
            for entry in group.commands {
                if !expected.contains(entry.name) {
                    return Err(AuditError::InvalidHelpGroups(format!(
                        "unknown subcommand in top help groups: {}",
                        entry.name
                    )));
                }
                if !seen.insert(entry.name) {
                    return Err(AuditError::InvalidHelpGroups(format!(
                        "duplicate subcommand in top help groups: {}",
                        entry.name
                    )));
                }
            }
        }

        let missing: Vec<&str> = TOP_SUBCOMMANDS
            .iter()
            .copied()
            .filter(|name| !seen.contains(name))
            .collect();
        if !missing.is_empty() {
            return Err(AuditError::InvalidHelpGroups(format!(
                "missing subcommands in top help groups: {}",
                missing.join(", ")
            )));
        }

        Ok(())
    }

    fn format_grouped_top_help(&self, groups: &[TopHelpGroup]) -> Result<String, AuditError> {
        self.validate_top_help_groups(groups)?;

        let max_name_len = groups
            .iter()
            .flat_map(|g| g.commands.iter())
            .map(|e| e.name.len())
            .max()
            .unwrap_or(0);

        let mut out = String::new();
        let _ = writeln!(out, "{TOP_HELP_USAGE}");
        let _ = writeln!(out);
        let _ = writeln!(out, "{TOP_HELP_TAGLINE}");

        for group in groups {
            let _ = writeln!(out);
            let _ = writeln!(out, "{}:", group.heading);
            for entry in group.commands {
                let pad = max_name_len.saturating_sub(entry.name.len());
                let _ = writeln!(out, "  {}{:pad$}  {}", entry.name, "", entry.summary);
            }
        }

        Ok(out)
    }
}
