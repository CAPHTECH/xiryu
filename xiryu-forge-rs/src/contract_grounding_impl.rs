//! Disposable BoDD Phase B implementation for `contract_grounding_spec` (Issue #453).
//!
//! Zero external dependencies; zero direct filesystem, process, clock, or env I/O.
//! All side effects go through [`MetaRunner`], [`ConformanceRunner`], and
//! [`SourceExtractorPort`].

use std::path::Path;

use crate::contract_grounding_spec::{
    ConformanceGateConfig, ConformanceRunner, ConformanceSurface, ContractGroundingEngine,
    ExtractedSourceConfig, ExtractedSourceExtractor, GroundingCheckResult, GroundingError,
    GroundingInputs, GroundingState, MetaGateConfig, MetaReportState, MetaRunner, MetaSurface,
    RuntimeGrounding, SourceExtractorPort, MAX_CONFORMANCE_TIMEOUT_MS, MAX_SQL_EXTRACTOR_HORIZON,
    MAX_WARNING_CHARS, MIN_CONFORMANCE_TIMEOUT_MS, UNSANDBOXED_CONFORMANCE_WARNING_PREFIX,
};
use crate::json::Json;
use crate::meta_common::printable;

/// Default stateless implementation of [`ContractGroundingEngine`].
#[derive(Debug, Clone, Copy, Default)]
pub struct DefaultContractGroundingEngine;

fn unsupported_flag(section: &'static str, flag: &'static str, surface: String) -> GroundingError {
    GroundingError::UnsupportedFlag {
        section,
        flag,
        surface,
    }
}

fn invalid_config(section: &'static str, detail: String) -> GroundingError {
    GroundingError::InvalidConfig { section, detail }
}

fn truncate_chars(text: &str, max_chars: usize) -> String {
    text.chars().take(max_chars).collect()
}

fn single_line_printable(text: &str) -> String {
    printable(text)
        .chars()
        .map(|c| if c.is_control() { '?' } else { c })
        .collect()
}

fn first_diff_line(expected: &str, actual: &str) -> usize {
    let mut expected_lines = expected.split('\n');
    let mut actual_lines = actual.split('\n');
    let mut line = 1usize;
    loop {
        match (expected_lines.next(), actual_lines.next()) {
            (Some(e), Some(a)) if e == a => line += 1,
            _ => return line,
        }
    }
}

fn attach_unused_allow_survived(report: Option<Json>, unused: &[String]) -> Option<Json> {
    if unused.is_empty() {
        return report;
    }
    let arr = Json::Array(unused.iter().cloned().map(Json::Str).collect());
    match report {
        Some(Json::Object(mut fields)) => {
            if let Some((_, value)) = fields
                .iter_mut()
                .find(|(key, _)| key == "unused_allow_survived")
            {
                *value = arr;
            } else {
                fields.push(("unused_allow_survived".to_owned(), arr));
            }
            Some(Json::Object(fields))
        }
        None => Some(Json::Object(vec![("unused_allow_survived".to_owned(), arr)])),
        other => other,
    }
}

fn meta_early_result(
    status: &'static str,
    exit_code: u8,
    detail: String,
    report: Option<Json>,
) -> GroundingCheckResult {
    GroundingCheckResult {
        kind: "meta",
        status,
        exit_code,
        detail,
        warnings: Vec::new(),
        unused_allow_survived: Vec::new(),
        report,
    }
}

impl ContractGroundingEngine for DefaultContractGroundingEngine {
    fn validate_meta_config(
        &self,
        cfg: &MetaGateConfig,
        surface: MetaSurface,
    ) -> Result<(), GroundingError> {
        let surface_name = surface.as_str();
        match surface {
            MetaSurface::CoreXry | MetaSurface::Tier2FrontendPlugin => {
                if cfg.strict {
                    return Err(unsupported_flag("meta", "strict", surface_name.to_owned()));
                }
                if cfg.include_synthetic {
                    return Err(unsupported_flag(
                        "meta",
                        "include_synthetic",
                        surface_name.to_owned(),
                    ));
                }
            }
            MetaSurface::Tier2NativeDomain => {
                if cfg.strict {
                    return Err(unsupported_flag("meta", "strict", surface_name.to_owned()));
                }
                if cfg.depth.is_some() {
                    return Err(unsupported_flag("meta", "depth", surface_name.to_owned()));
                }
            }
            MetaSurface::Declarative | MetaSurface::Tier1FrontendPlugin => {}
        }

        if let Some(depth) = cfg.depth {
            if depth < 0 {
                return Err(invalid_config(
                    "meta",
                    format!("depth must be non-negative, got {depth}"),
                ));
            }
        }

        for (idx, label) in cfg.allow_survived.iter().enumerate() {
            if label.trim().is_empty() {
                return Err(invalid_config(
                    "meta",
                    format!("allow_survived[{idx}] must not be empty or whitespace-only"),
                ));
            }
            if label.chars().any(char::is_control) {
                return Err(invalid_config(
                    "meta",
                    format!("allow_survived[{idx}] contains non-printable control characters"),
                ));
            }
        }

        Ok(())
    }

    fn validate_conformance_config(
        &self,
        cfg: &ConformanceGateConfig,
        surface: ConformanceSurface,
    ) -> Result<(), GroundingError> {
        let Some(program) = cfg.cmd.first() else {
            return Err(invalid_config(
                "conformance",
                "cmd must not be empty".to_owned(),
            ));
        };
        if program.trim().is_empty() {
            return Err(invalid_config(
                "conformance",
                "cmd[0] must not be empty or whitespace-only".to_owned(),
            ));
        }
        for (idx, arg) in cfg.cmd.iter().enumerate() {
            if arg.contains('\0') {
                return Err(invalid_config(
                    "conformance",
                    format!("cmd[{idx}] must not contain NUL bytes"),
                ));
            }
        }

        if cfg.obs.as_os_str().is_empty()
            || cfg.obs.to_str().is_some_and(|s| s.trim().is_empty())
        {
            return Err(invalid_config(
                "conformance",
                "obs path must not be empty".to_owned(),
            ));
        }

        if !(MIN_CONFORMANCE_TIMEOUT_MS..=MAX_CONFORMANCE_TIMEOUT_MS).contains(&cfg.timeout_ms) {
            return Err(invalid_config(
                "conformance",
                format!(
                    "timeout_ms must be in {MIN_CONFORMANCE_TIMEOUT_MS}..={MAX_CONFORMANCE_TIMEOUT_MS}, got {}",
                    cfg.timeout_ms
                ),
            ));
        }

        if cfg.plan.is_some() && !surface.has_domain() {
            return Err(unsupported_flag(
                "conformance",
                "plan",
                surface.as_str().to_owned(),
            ));
        }

        Ok(())
    }

    fn validate_extracted_source_config(
        &self,
        cfg: &ExtractedSourceConfig,
    ) -> Result<(), GroundingError> {
        let extractor_name = cfg.extractor.as_str();

        if cfg.ignore_kind.is_some() && cfg.extractor != ExtractedSourceExtractor::K8s {
            return Err(unsupported_flag(
                "extracted_source",
                "ignore_kind",
                extractor_name.to_owned(),
            ));
        }

        if cfg.extractor.is_config() {
            if cfg.inputs.len() != 1 {
                return Err(invalid_config(
                    "extracted_source",
                    format!(
                        "extractor '{extractor_name}' requires exactly 1 input file, got {}",
                        cfg.inputs.len()
                    ),
                ));
            }
            if cfg.releases.is_some() {
                return Err(unsupported_flag(
                    "extracted_source",
                    "releases",
                    extractor_name.to_owned(),
                ));
            }
            if cfg.horizon.is_some() {
                return Err(unsupported_flag(
                    "extracted_source",
                    "horizon",
                    extractor_name.to_owned(),
                ));
            }
            if cfg.allow_rollback.is_some() {
                return Err(unsupported_flag(
                    "extracted_source",
                    "allow_rollback",
                    extractor_name.to_owned(),
                ));
            }
            if let Some(max_replicas) = cfg.max_replicas {
                if max_replicas < 1 {
                    return Err(invalid_config(
                        "extracted_source",
                        format!("max_replicas must be >= 1, got {max_replicas}"),
                    ));
                }
            }
        } else {
            if cfg.inputs.is_empty() {
                return Err(invalid_config(
                    "extracted_source",
                    format!("extractor '{extractor_name}' requires at least 1 input file"),
                ));
            }
            if cfg.max_replicas.is_some() {
                return Err(unsupported_flag(
                    "extracted_source",
                    "max_replicas",
                    extractor_name.to_owned(),
                ));
            }
            if cfg.emit_pools.is_some() {
                return Err(unsupported_flag(
                    "extracted_source",
                    "emit_pools",
                    extractor_name.to_owned(),
                ));
            }
            if let Some(horizon) = cfg.horizon {
                if !(1..=MAX_SQL_EXTRACTOR_HORIZON).contains(&horizon) {
                    return Err(invalid_config(
                        "extracted_source",
                        format!(
                            "horizon must be in 1..={MAX_SQL_EXTRACTOR_HORIZON}, got {horizon}"
                        ),
                    ));
                }
            }
        }

        for (idx, path) in cfg.inputs.iter().enumerate() {
            if path.as_os_str().is_empty() {
                return Err(invalid_config(
                    "extracted_source",
                    format!("inputs[{idx}] must not be empty"),
                ));
            }
        }

        if let Some(target) = &cfg.target {
            if target.as_os_str().is_empty() {
                return Err(invalid_config(
                    "extracted_source",
                    "target must not be empty".to_owned(),
                ));
            }
        }

        Ok(())
    }

    fn unsandboxed_conformance_warning(&self, contract: &str, argv: &[String]) -> String {
        let safe_contract = single_line_printable(contract);
        let safe_argv = argv
            .iter()
            .map(|arg| single_line_printable(arg))
            .collect::<Vec<_>>()
            .join(" ");
        let raw = format!(
            "{UNSANDBOXED_CONFORMANCE_WARNING_PREFIX}: contract={safe_contract} argv=[{safe_argv}]"
        );
        truncate_chars(&raw, MAX_WARNING_CHARS)
    }

    fn normalize_line_endings(&self, text: &str) -> String {
        text.replace("\r\n", "\n")
    }

    fn run_meta_gate(
        &self,
        contract: &str,
        cfg: &MetaGateConfig,
        surface: MetaSurface,
        runner: &dyn MetaRunner,
    ) -> Result<GroundingCheckResult, GroundingError> {
        self.validate_meta_config(cfg, surface)?;
        let outcome = runner.run_meta(contract, cfg, surface)?;

        // Malformed reports always fail closed to ERROR (exit 2), beating exits 3 and 4.
        match &outcome.report_state {
            MetaReportState::Malformed(reason) => {
                let detail = format!(
                    "meta report malformed: {}",
                    single_line_printable(reason)
                );
                return Ok(meta_early_result("ERROR", 2, detail, outcome.raw_report));
            }
            MetaReportState::Absent if matches!(outcome.exit_code, 0 | 1) => {
                let detail = format!(
                    "meta report absent on exit {}",
                    outcome.exit_code
                );
                return Ok(meta_early_result("ERROR", 2, detail, outcome.raw_report));
            }
            MetaReportState::Absent | MetaReportState::Valid => {}
        }

        match outcome.exit_code {
            0 | 1 => {}
            2 => {
                return Ok(meta_early_result(
                    "ERROR",
                    2,
                    "meta verification error".to_owned(),
                    outcome.raw_report,
                ));
            }
            3 => {
                return Ok(meta_early_result(
                    "INCONCLUSIVE",
                    3,
                    "meta verification inconclusive".to_owned(),
                    outcome.raw_report,
                ));
            }
            4 => {
                return Ok(meta_early_result(
                    "REJECTED",
                    4,
                    "kernel rejected meta proof".to_owned(),
                    outcome.raw_report,
                ));
            }
            other => {
                return Ok(meta_early_result(
                    "ERROR",
                    2,
                    format!("unexpected meta exit code {other}"),
                    outcome.raw_report,
                ));
            }
        }

        let mut failures = Vec::new();
        if outcome.base_failed {
            failures.push("base verification failed".to_owned());
        }
        if outcome.no_checks_executed {
            failures.push("no checks executed".to_owned());
        }

        if !outcome.non_waivable_failures.is_empty() {
            let sanitized: Vec<String> = outcome
                .non_waivable_failures
                .iter()
                .map(|item| single_line_printable(item))
                .collect();
            failures.push(format!("non-waivable failures: {}", sanitized.join(", ")));
        }

        let unallowed_survived: Vec<String> = outcome
            .survived_labels
            .iter()
            .filter(|label| !cfg.allow_survived.contains(*label))
            .map(|label| single_line_printable(label))
            .collect();
        if !unallowed_survived.is_empty() {
            failures.push(format!(
                "unallowed survived mutants: {}",
                unallowed_survived.join(", ")
            ));
        }

        let mut unused_allow_survived = Vec::new();
        for label in &cfg.allow_survived {
            if !outcome.survived_labels.contains(label) && !unused_allow_survived.contains(label) {
                unused_allow_survived.push(label.clone());
            }
        }

        let waived_count = outcome.survived_labels.len() - unallowed_survived.len();

        if cfg.strict {
            if outcome.reach_warnings > 0 {
                failures.push(format!("reach_warnings={}", outcome.reach_warnings));
            }
            if outcome.reachability_over_budget {
                failures.push("reachability_over_budget=true".to_owned());
            }
            if outcome.vacuous > 0 {
                failures.push(format!("vacuous={}", outcome.vacuous));
            }
            if outcome.inconclusive > 0 {
                failures.push(format!("inconclusive={}", outcome.inconclusive));
            }
            if outcome.prop_failures > 0 {
                failures.push(format!("prop_failures={}", outcome.prop_failures));
            }
            if outcome.liveness_failures > 0 {
                failures.push(format!("liveness_failures={}", outcome.liveness_failures));
            }
            if !unused_allow_survived.is_empty() {
                let sanitized: Vec<String> = unused_allow_survived
                    .iter()
                    .map(|label| single_line_printable(label))
                    .collect();
                failures.push(format!("unused allow_survived: {}", sanitized.join(", ")));
            }
        }

        let report = attach_unused_allow_survived(outcome.raw_report, &unused_allow_survived);

        // An exit 1 with no failure and no waived survivor is unexplained: fail closed to ERROR (2).
        if outcome.exit_code == 1 && failures.is_empty() && outcome.survived_labels.is_empty() {
            return Ok(GroundingCheckResult {
                kind: "meta",
                status: "ERROR",
                exit_code: 2,
                detail: "meta exited 1 without an explained failure or waived survivor".to_owned(),
                warnings: Vec::new(),
                unused_allow_survived,
                report,
            });
        }

        let unused_note = if !cfg.strict && !unused_allow_survived.is_empty() {
            let sanitized: Vec<String> = unused_allow_survived
                .iter()
                .map(|label| single_line_printable(label))
                .collect();
            Some(format!("unused allow_survived: {}", sanitized.join(", ")))
        } else {
            None
        };

        let (status, exit_code, detail) = if failures.is_empty() {
            let mut parts = Vec::new();
            if waived_count > 0 {
                parts.push(format!("{waived_count} survived mutant(s) allowed"));
            }
            if let Some(note) = unused_note {
                parts.push(note);
            }
            let detail = if parts.is_empty() {
                "all meta checks passed".to_owned()
            } else {
                format!("passed ({})", parts.join("; "))
            };
            ("PASS", 0, detail)
        } else {
            if let Some(note) = unused_note {
                failures.push(note);
            }
            ("FAIL", 1, failures.join("; "))
        };

        Ok(GroundingCheckResult {
            kind: "meta",
            status,
            exit_code,
            detail,
            warnings: Vec::new(),
            unused_allow_survived,
            report,
        })
    }

    fn run_conformance_gate(
        &self,
        contract: &str,
        cfg: &ConformanceGateConfig,
        surface: ConformanceSurface,
        allow_exec: bool,
        runner: &dyn ConformanceRunner,
    ) -> Result<GroundingCheckResult, GroundingError> {
        if !allow_exec {
            return Err(GroundingError::ExecNotAllowed {
                contract: contract.to_owned(),
            });
        }
        self.validate_conformance_config(cfg, surface)?;

        let warning = self.unsandboxed_conformance_warning(contract, &cfg.cmd);
        let outcome = runner.run_conformance(contract, cfg, surface, &warning)?;

        let status = match outcome.exit_code {
            0 => "PASS",
            1 => "FAIL",
            3 => "INCONCLUSIVE",
            5 => "INVALID_TRACE",
            _ => "ERROR",
        };

        Ok(GroundingCheckResult {
            kind: "conformance",
            status,
            exit_code: outcome.exit_code,
            detail: single_line_printable(&outcome.summary),
            warnings: vec![warning],
            unused_allow_survived: Vec::new(),
            report: outcome.raw_report,
        })
    }

    fn run_extracted_source_gate(
        &self,
        contract_spec: &Path,
        cfg: &ExtractedSourceConfig,
        port: &dyn SourceExtractorPort,
    ) -> Result<GroundingCheckResult, GroundingError> {
        self.validate_extracted_source_config(cfg)?;
        let effective_target = cfg.target.as_deref().unwrap_or(contract_spec);
        let artifacts = port.extract_and_read_target(cfg, effective_target)?;

        let expected = self.normalize_line_endings(&artifacts.extracted_text);
        let actual = self.normalize_line_endings(&artifacts.committed_text);
        let target_label = single_line_printable(&artifacts.target_label);
        let extractor_name = cfg.extractor.as_str();

        let (status, exit_code, detail) = if expected == actual {
            (
                "PASS",
                0,
                format!("{target_label} matches {extractor_name} extraction"),
            )
        } else {
            let line = first_diff_line(&expected, &actual);
            (
                "FAIL",
                1,
                format!("{target_label} drifted from {extractor_name} extraction at line {line}"),
            )
        };

        Ok(GroundingCheckResult {
            kind: "extracted_source",
            status,
            exit_code,
            detail,
            warnings: Vec::new(),
            unused_allow_survived: Vec::new(),
            report: None,
        })
    }

    fn derive_grounding_state(&self, inputs: GroundingInputs) -> GroundingState {
        let model_mutation_audited = inputs.meta_exit == Some(0);
        let conformance_ok = inputs.conformance_exit == Some(0);
        let trace_ok = inputs.trace_check_exit == Some(0);
        let runtime_grounding = match (conformance_ok, trace_ok) {
            (true, true) => RuntimeGrounding::Both,
            (true, false) => RuntimeGrounding::Conformance,
            (false, true) => RuntimeGrounding::TraceCheck,
            (false, false) => RuntimeGrounding::None,
        };
        let extraction_verified = inputs.extracted_source_exit.map(|code| code == 0);

        GroundingState {
            model_mutation_audited,
            runtime_grounding,
            extraction_verified,
        }
    }
}
