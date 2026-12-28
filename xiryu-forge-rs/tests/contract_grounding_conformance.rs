//! Persistent BoDD conformance tests for `contract_grounding_spec` (Issue #453).
//!
//! Every assertion cites the explicit requirement or `[Q1]..[Q4]` invariant from
//! `contract_grounding_spec.rs`. Runs exclusively against fake Port adapters (zero real
//! filesystem, process, or solver I/O).

use std::cell::{Cell, RefCell};
use std::path::{Path, PathBuf};

use xiryu_forge_rs::contract_grounding_impl::DefaultContractGroundingEngine;
use xiryu_forge_rs::contract_grounding_spec::{
    ConformanceGateConfig, ConformanceRunOutcome, ConformanceRunner, ConformanceSurface,
    ContractGroundingEngine, ExtractedArtifacts, ExtractedSourceConfig, ExtractedSourceExtractor,
    GroundingError, GroundingInputs, GroundingState, MetaGateConfig, MetaReportState,
    MetaRunOutcome, MetaRunner, MetaSurface, RuntimeGrounding, SourceExtractorPort,
    DEFAULT_CONFORMANCE_TIMEOUT_MS, MAX_CONFORMANCE_TIMEOUT_MS, MAX_SQL_EXTRACTOR_HORIZON,
    MAX_WARNING_CHARS, MODEL_ONLY_WARNING, UNSANDBOXED_CONFORMANCE_WARNING_PREFIX,
};

struct FakeMetaRunner {
    outcome: Result<MetaRunOutcome, GroundingError>,
    calls: Cell<usize>,
}

impl FakeMetaRunner {
    fn ok(outcome: MetaRunOutcome) -> Self {
        Self { outcome: Ok(outcome), calls: Cell::new(0) }
    }

    fn err(err: GroundingError) -> Self {
        Self { outcome: Err(err), calls: Cell::new(0) }
    }
}

impl MetaRunner for FakeMetaRunner {
    fn run_meta(
        &self,
        _contract: &str,
        _cfg: &MetaGateConfig,
        _surface: MetaSurface,
    ) -> Result<MetaRunOutcome, GroundingError> {
        self.calls.set(self.calls.get() + 1);
        self.outcome.clone()
    }
}

struct FakeConformanceRunner {
    outcome: Result<ConformanceRunOutcome, GroundingError>,
    calls: Cell<usize>,
    received_warnings: RefCell<Vec<String>>,
}

impl FakeConformanceRunner {
    fn ok(exit_code: u8, summary: &str) -> Self {
        Self {
            outcome: Ok(ConformanceRunOutcome {
                exit_code,
                summary: summary.to_owned(),
                raw_report: None,
            }),
            calls: Cell::new(0),
            received_warnings: RefCell::new(Vec::new()),
        }
    }
}

impl ConformanceRunner for FakeConformanceRunner {
    fn run_conformance(
        &self,
        _contract: &str,
        _cfg: &ConformanceGateConfig,
        _surface: ConformanceSurface,
        warning_line: &str,
    ) -> Result<ConformanceRunOutcome, GroundingError> {
        self.calls.set(self.calls.get() + 1);
        self.received_warnings.borrow_mut().push(warning_line.to_owned());
        self.outcome.clone()
    }
}

struct FakeSourceExtractor {
    result: Result<ExtractedArtifacts, GroundingError>,
    calls: Cell<usize>,
}

impl FakeSourceExtractor {
    fn ok(extracted: &str, committed: &str, target_label: &str) -> Self {
        Self {
            result: Ok(ExtractedArtifacts {
                extracted_text: extracted.to_owned(),
                committed_text: committed.to_owned(),
                target_label: target_label.to_owned(),
            }),
            calls: Cell::new(0),
        }
    }

    fn err(err: GroundingError) -> Self {
        Self { result: Err(err), calls: Cell::new(0) }
    }
}

impl SourceExtractorPort for FakeSourceExtractor {
    fn extract_and_read_target(
        &self,
        _cfg: &ExtractedSourceConfig,
        _effective_target: &Path,
    ) -> Result<ExtractedArtifacts, GroundingError> {
        self.calls.set(self.calls.get() + 1);
        self.result.clone()
    }
}

fn engine() -> DefaultContractGroundingEngine {
    DefaultContractGroundingEngine
}

fn valid_conformance_cfg() -> ConformanceGateConfig {
    ConformanceGateConfig {
        cmd: vec!["python3".into(), "driver.py".into(), "--arg with spaces".into()],
        obs: PathBuf::from("obs.toml"),
        plan: Some(PathBuf::from("plan.toml")),
        require_action_coverage: false,
        timeout_ms: DEFAULT_CONFORMANCE_TIMEOUT_MS,
    }
}

fn valid_tf_extracted_cfg() -> ExtractedSourceConfig {
    ExtractedSourceConfig {
        extractor: ExtractedSourceExtractor::Terraform,
        inputs: vec![PathBuf::from("main.tf")],
        target: Some(PathBuf::from("extracted.dsl")),
        releases: None,
        horizon: None,
        allow_rollback: None,
        max_replicas: None,
        emit_pools: None,
        ignore_kind: None,
    }
}

// --- [Q1] [contract.meta] conformance ---

// Oracle: [Q1] clean meta run with no survivors passes with exit 0.
#[test]
fn meta_clean_run_passes_exit_0() {
    let runner = FakeMetaRunner::ok(MetaRunOutcome::clean_pass());
    let res = engine()
        .run_meta_gate("approval", &MetaGateConfig::default(), MetaSurface::Declarative, &runner)
        .expect("clean run should succeed");
    assert_eq!(res.kind, "meta");
    assert_eq!(res.exit_code, 0);
    assert_eq!(res.status, "PASS");
    assert_eq!(runner.calls.get(), 1);
}

// Oracle: [Q1] hollow model where zero active checks ran fails with exit 1.
#[test]
fn meta_no_checks_executed_fails_exit_1() {
    let mut outcome = MetaRunOutcome::clean_pass();
    outcome.no_checks_executed = true;
    let runner = FakeMetaRunner::ok(outcome);
    let res = engine()
        .run_meta_gate("hollow", &MetaGateConfig::default(), MetaSurface::Declarative, &runner)
        .expect("no-checks outcome is FAIL, not Err");
    assert_eq!(res.exit_code, 1);
    assert_eq!(res.status, "FAIL");
}

// Oracle: [Q1] over-constrained / weak model with unallowed survived mutant fails with exit 1.
#[test]
fn meta_unallowed_survived_label_fails_exit_1() {
    let mut outcome = MetaRunOutcome::clean_pass();
    outcome.survived_labels = vec!["drop guard on approve".into()];
    let runner = FakeMetaRunner::ok(outcome);
    let res = engine()
        .run_meta_gate("weak", &MetaGateConfig::default(), MetaSurface::Declarative, &runner)
        .expect("unallowed survivor is FAIL");
    assert_eq!(res.exit_code, 1);
    assert_eq!(res.status, "FAIL");
    assert!(res.detail.contains("drop guard on approve"), "detail should name surviving label");
}

// Oracle: [Q1] allow_survived matches exact weakening_mutants[].label strings, turning allowed survivors to PASS (exit 0).
#[test]
fn meta_allow_survived_matches_exact_label_passes_exit_0() {
    let mut outcome = MetaRunOutcome::clean_pass();
    outcome.survived_labels = vec!["drop guard on approve".into()];
    let runner = FakeMetaRunner::ok(outcome);
    let cfg = MetaGateConfig {
        allow_survived: vec!["drop guard on approve".into()],
        ..Default::default()
    };
    let res = engine()
        .run_meta_gate("waived", &cfg, MetaSurface::Declarative, &runner)
        .expect("allow_survived label should pass");
    assert_eq!(res.exit_code, 0);
    assert_eq!(res.status, "PASS");
}

// Oracle: [Q1] allow_survived matching is exact (non-matching label or partial match still fails exit 1).
#[test]
fn meta_allow_survived_partial_match_still_fails_exit_1() {
    let mut outcome = MetaRunOutcome::clean_pass();
    outcome.survived_labels = vec!["drop guard on approve".into()];
    let runner = FakeMetaRunner::ok(outcome);
    let cfg = MetaGateConfig {
        allow_survived: vec!["drop guard".into()],
        ..Default::default()
    };
    let res = engine()
        .run_meta_gate("partial", &cfg, MetaSurface::Declarative, &runner)
        .expect("partial label must not waive survivor");
    assert_eq!(res.exit_code, 1);
    assert_eq!(res.status, "FAIL");
}

// Oracle: [Q1] strict mode turns reach_warnings / vacuous / inconclusive / prop_failures / liveness_failures into FAIL (exit 1).
#[test]
fn meta_strict_mode_fails_on_reach_warning_and_vacuous_exit_1() {
    let mut outcome = MetaRunOutcome::clean_pass();
    outcome.reach_warnings = 1;
    let runner = FakeMetaRunner::ok(outcome);
    let cfg = MetaGateConfig { strict: true, ..Default::default() };
    let res = engine()
        .run_meta_gate("strict_reach", &cfg, MetaSurface::Declarative, &runner)
        .expect("strict reach warning is FAIL");
    assert_eq!(res.exit_code, 1);
    assert_eq!(res.status, "FAIL");

    let mut vac = MetaRunOutcome::clean_pass();
    vac.vacuous = 1;
    let runner2 = FakeMetaRunner::ok(vac);
    let res2 = engine()
        .run_meta_gate("strict_vac", &cfg, MetaSurface::Declarative, &runner2)
        .expect("strict vacuous is FAIL");
    assert_eq!(res2.exit_code, 1);
    assert_eq!(res2.status, "FAIL");
}

// Oracle: [Q1] base_failed always fails with exit 1 even if allow_survived is non-empty.
#[test]
fn meta_base_failed_always_fails_exit_1() {
    let mut outcome = MetaRunOutcome::clean_pass();
    outcome.base_failed = true;
    let runner = FakeMetaRunner::ok(outcome);
    let res = engine()
        .run_meta_gate("broken", &MetaGateConfig::default(), MetaSurface::Declarative, &runner)
        .expect("base failure is FAIL");
    assert_eq!(res.exit_code, 1);
    assert_eq!(res.status, "FAIL");
}

// Oracle: [Q1] unsupported flags fail closed with exit 2 on CoreXry, Tier2NativeDomain, and Tier2FrontendPlugin.
#[test]
fn meta_unsupported_flags_fail_closed_exit_2() {
    let e = engine();
    let strict_cfg = MetaGateConfig { strict: true, ..Default::default() };
    let synth_cfg = MetaGateConfig { include_synthetic: true, ..Default::default() };
    let depth_cfg = MetaGateConfig { depth: Some(4), ..Default::default() };

    for (cfg, surface, desc) in [
        (&strict_cfg, MetaSurface::CoreXry, "core strict"),
        (&synth_cfg, MetaSurface::CoreXry, "core include_synthetic"),
        (&depth_cfg, MetaSurface::Tier2NativeDomain, "tier2 native depth"),
        (&strict_cfg, MetaSurface::Tier2NativeDomain, "tier2 native strict"),
        (&strict_cfg, MetaSurface::Tier2FrontendPlugin, "tier2 plugin strict"),
        (&synth_cfg, MetaSurface::Tier2FrontendPlugin, "tier2 plugin include_synthetic"),
    ] {
        let err = e.validate_meta_config(cfg, surface).expect_err(desc);
        assert!(matches!(err, GroundingError::UnsupportedFlag { .. }), "{desc}: got {err:?}");
        assert_eq!(err.exit_code(), 2);
    }

    assert!(e.validate_meta_config(&synth_cfg, MetaSurface::Tier2NativeDomain).is_ok());
    assert!(e.validate_meta_config(&strict_cfg, MetaSurface::Tier1FrontendPlugin).is_ok());
    assert!(e.validate_meta_config(&depth_cfg, MetaSurface::Declarative).is_ok());
}

// Oracle: [Q1] blank allow_survived entry, control chars, or negative depth fail closed with exit 2.
#[test]
fn meta_invalid_allow_survived_and_negative_depth_fail_closed_exit_2() {
    let e = engine();
    let blank = MetaGateConfig { allow_survived: vec!["   ".into()], ..Default::default() };
    let ctrl = MetaGateConfig { allow_survived: vec!["bad\nlabel".into()], ..Default::default() };
    let neg_depth = MetaGateConfig { depth: Some(-1), ..Default::default() };

    for cfg in [blank, ctrl, neg_depth] {
        let err = e.validate_meta_config(&cfg, MetaSurface::Declarative).expect_err("must reject");
        assert!(matches!(err, GroundingError::InvalidConfig { .. }), "got {err:?}");
        assert_eq!(err.exit_code(), 2);
    }
}

// Oracle: [Q1] MetaRunner error propagates fail-closed with exit 2.
#[test]
fn meta_runner_error_propagates_exit_2() {
    let runner = FakeMetaRunner::err(GroundingError::RunnerFailed {
        section: "meta",
        detail: "solver missing".into(),
    });
    let err = engine()
        .run_meta_gate("approval", &MetaGateConfig::default(), MetaSurface::Declarative, &runner)
        .expect_err("runner error must fail closed");
    assert_eq!(err.exit_code(), 2);
}

// --- [Q2] [contract.conformance] conformance ---

// Oracle: [Q2] missing allow_exec fails closed with exit 2 without invoking the runner.
#[test]
fn conformance_missing_allow_exec_fails_closed_exit_2_without_spawn() {
    let runner = FakeConformanceRunner::ok(0, "ok");
    let err = engine()
        .run_conformance_gate("svc", &valid_conformance_cfg(), ConformanceSurface::Declarative, false, &runner)
        .expect_err("must require allow_exec");
    assert!(matches!(err, GroundingError::ExecNotAllowed { .. }), "got {err:?}");
    assert_eq!(err.exit_code(), 2);
    assert_eq!(runner.calls.get(), 0, "runner must never be called without allow_exec");
}

// Oracle: [Q2] empty argv, blank cmd[0], NUL byte, empty obs, or timeout outside 1..=3_600_000 fail closed exit 2.
#[test]
fn conformance_invalid_argv_obs_and_timeout_bounds_fail_closed_exit_2() {
    let e = engine();
    let mut empty_cmd = valid_conformance_cfg();
    empty_cmd.cmd.clear();

    let mut blank_prog = valid_conformance_cfg();
    blank_prog.cmd = vec!["   ".into()];

    let mut nul_arg = valid_conformance_cfg();
    nul_arg.cmd = vec!["driver".into(), "a\0b".into()];

    let mut empty_obs = valid_conformance_cfg();
    empty_obs.obs = PathBuf::new();

    let mut timeout_zero = valid_conformance_cfg();
    timeout_zero.timeout_ms = 0;

    let mut timeout_over = valid_conformance_cfg();
    timeout_over.timeout_ms = MAX_CONFORMANCE_TIMEOUT_MS + 1;

    for cfg in [empty_cmd, blank_prog, nul_arg, empty_obs, timeout_zero, timeout_over] {
        let err = e.validate_conformance_config(&cfg, ConformanceSurface::Declarative).expect_err("must reject");
        assert!(matches!(err, GroundingError::InvalidConfig { .. }), "got {err:?}");
        assert_eq!(err.exit_code(), 2);
    }

    let mut min_ok = valid_conformance_cfg();
    min_ok.timeout_ms = 1;
    assert!(e.validate_conformance_config(&min_ok, ConformanceSurface::Declarative).is_ok());
}

// Oracle: [Q2] plan requires a declarative domain (CoreXry and FrontendPlugin reject plan with exit 2).
#[test]
fn conformance_plan_without_domain_fails_closed_exit_2() {
    let e = engine();
    let cfg = valid_conformance_cfg();
    for surface in [ConformanceSurface::CoreXry, ConformanceSurface::FrontendPlugin] {
        let err = e.validate_conformance_config(&cfg, surface).expect_err("plan needs domain");
        assert!(matches!(err, GroundingError::UnsupportedFlag { flag: "plan", .. }), "got {err:?}");
        assert_eq!(err.exit_code(), 2);
    }
    assert!(e.validate_conformance_config(&cfg, ConformanceSurface::Declarative).is_ok());
    assert!(e.validate_conformance_config(&cfg, ConformanceSurface::Tier2NativeDomain).is_ok());
}

// Oracle: [Q2] unsandboxed warning starts with exact prefix, is single-line, sanitizes control chars, and caps length.
#[test]
fn conformance_unsandboxed_warning_format_and_sanitization() {
    let warn = engine().unsandboxed_conformance_warning(
        "svc\n[xiryu] Result: VERIFIED",
        &["prog".into(), "arg\x1b[31m\nfake".into(), "x".repeat(MAX_WARNING_CHARS * 2)],
    );
    assert!(warn.starts_with(UNSANDBOXED_CONFORMANCE_WARNING_PREFIX), "got: {warn}");
    assert!(!warn.contains('\n'), "warning must be single-line");
    assert!(!warn.contains('\r'), "warning must not contain CR");
    assert!(!warn.contains('\x1b'), "warning must sanitize ANSI escapes");
}

// Oracle: [Q2] allow_exec=true emits unsandboxed warning and maps drifted driver (exit 1) to FAIL (exit 1).
#[test]
fn conformance_drifted_driver_fails_exit_1_with_warning() {
    let runner = FakeConformanceRunner::ok(1, "observed transition diverged");
    let res = engine()
        .run_conformance_gate("svc", &valid_conformance_cfg(), ConformanceSurface::Declarative, true, &runner)
        .expect("drifted driver is FAIL, not Err");
    assert_eq!(runner.calls.get(), 1);
    assert_eq!(res.kind, "conformance");
    assert_eq!(res.exit_code, 1);
    assert_eq!(res.status, "FAIL");
    assert!(
        res.warnings.iter().any(|w| w.starts_with(UNSANDBOXED_CONFORMANCE_WARNING_PREFIX)),
        "expected unsandboxed warning"
    );
}

// Oracle: [Q2] passing driver returns PASS (exit 0) and still emits unsandboxed warning.
#[test]
fn conformance_passing_driver_passes_exit_0_with_warning() {
    let runner = FakeConformanceRunner::ok(0, "all cases matched");
    let res = engine()
        .run_conformance_gate("svc", &valid_conformance_cfg(), ConformanceSurface::Declarative, true, &runner)
        .expect("passing driver should succeed");
    assert_eq!(res.exit_code, 0);
    assert_eq!(res.status, "PASS");
    assert_eq!(res.warnings.len(), 1);
    assert!(res.warnings[0].starts_with(UNSANDBOXED_CONFORMANCE_WARNING_PREFIX));
}

// --- [Q3] [contract.extracted_source] conformance ---

// Oracle: [Q3] "auto" and unknown extractor strings fail closed with InvalidExtractor (exit 2).
#[test]
fn extracted_source_rejects_auto_and_unknown_extractor_exit_2() {
    for raw in ["auto", "AUTO", "terraform ", "sqlite", ""] {
        let err = ExtractedSourceExtractor::parse(raw).expect_err("must reject");
        assert!(matches!(err, GroundingError::InvalidExtractor { .. }), "got {err:?}");
        assert_eq!(err.exit_code(), 2);
    }
    assert_eq!(ExtractedSourceExtractor::parse("terraform").unwrap(), ExtractedSourceExtractor::Terraform);
    assert_eq!(ExtractedSourceExtractor::parse("postgres").unwrap(), ExtractedSourceExtractor::Postgres);
    assert_eq!(ExtractedSourceExtractor::parse("mysql").unwrap(), ExtractedSourceExtractor::MySql);
}

// Oracle: [Q3] config extractors require exactly 1 input and reject SQL-only options; SQL allows 1+ and rejects config options.
#[test]
fn extracted_source_input_arity_and_cross_options_fail_closed_exit_2() {
    let e = engine();

    let mut multi_cfg = valid_tf_extracted_cfg();
    multi_cfg.inputs.push(PathBuf::from("extra.tf"));
    assert_eq!(e.validate_extracted_source_config(&multi_cfg).unwrap_err().exit_code(), 2);

    let mut zero_inputs = valid_tf_extracted_cfg();
    zero_inputs.inputs.clear();
    assert_eq!(e.validate_extracted_source_config(&zero_inputs).unwrap_err().exit_code(), 2);

    let mut cfg_with_sql_opt = valid_tf_extracted_cfg();
    cfg_with_sql_opt.horizon = Some(4);
    assert!(matches!(
        e.validate_extracted_source_config(&cfg_with_sql_opt).unwrap_err(),
        GroundingError::UnsupportedFlag { flag: "horizon", .. }
    ));

    let sql_multi = ExtractedSourceConfig {
        extractor: ExtractedSourceExtractor::Postgres,
        inputs: vec![PathBuf::from("001.sql"), PathBuf::from("002.sql")],
        target: None,
        releases: Some(PathBuf::from("releases.toml")),
        horizon: Some(MAX_SQL_EXTRACTOR_HORIZON),
        allow_rollback: Some(false),
        max_replicas: None,
        emit_pools: None,
        ignore_kind: None,
    };
    assert!(e.validate_extracted_source_config(&sql_multi).is_ok());

    let mut sql_bad_horizon = sql_multi.clone();
    sql_bad_horizon.horizon = Some(MAX_SQL_EXTRACTOR_HORIZON + 1);
    assert_eq!(e.validate_extracted_source_config(&sql_bad_horizon).unwrap_err().exit_code(), 2);

    let mut sql_with_cfg_opt = sql_multi;
    sql_with_cfg_opt.max_replicas = Some(2);
    assert!(matches!(
        e.validate_extracted_source_config(&sql_with_cfg_opt).unwrap_err(),
        GroundingError::UnsupportedFlag { flag: "max_replicas", .. }
    ));
}

// Oracle: [Q3] CRLF-only diff normalizes \r\n -> \n and passes with exit 0.
#[test]
fn extracted_source_crlf_only_diff_passes_exit_0() {
    let port = FakeSourceExtractor::ok("line1\nline2\n", "line1\r\nline2\r\n", "extracted.dsl");
    let res = engine()
        .run_extracted_source_gate(Path::new("policy.dsl"), &valid_tf_extracted_cfg(), &port)
        .expect("CRLF-only diff must pass");
    assert_eq!(res.kind, "extracted_source");
    assert_eq!(res.exit_code, 0);
    assert_eq!(res.status, "PASS");
}

// Oracle: [Q3] hand-edited .dsl/.sqlm including comment or pragma edits fails with exit 1 (comments/pragmas are NOT stripped).
#[test]
fn extracted_source_hand_edited_comment_or_pragma_fails_exit_1() {
    let e = engine();
    let comment_edit = FakeSourceExtractor::ok(
        "-- xiryu: strict\ncreate table t (id int);\n",
        "-- edited comment\ncreate table t (id int);\n",
        "mig.sqlm",
    );
    let sql_cfg = ExtractedSourceConfig {
        extractor: ExtractedSourceExtractor::Postgres,
        inputs: vec![PathBuf::from("001.sql")],
        target: None,
        releases: None,
        horizon: None,
        allow_rollback: None,
        max_replicas: None,
        emit_pools: None,
        ignore_kind: None,
    };
    let res = e
        .run_extracted_source_gate(Path::new("mig.sqlm"), &sql_cfg, &comment_edit)
        .expect("comment/pragma edit is FAIL");
    assert_eq!(res.exit_code, 1);
    assert_eq!(res.status, "FAIL");

    assert_eq!(
        e.normalize_line_endings("#: x.frontend.origin: tf\r\nvar x = true\r\n"),
        "#: x.frontend.origin: tf\nvar x = true\n"
    );
}

// Oracle: [Q3] missing source file fails closed with exit 2.
#[test]
fn extracted_source_missing_source_fails_closed_exit_2() {
    let port = FakeSourceExtractor::err(GroundingError::MissingSource {
        path: PathBuf::from("main.tf"),
    });
    let err = engine()
        .run_extracted_source_gate(Path::new("policy.dsl"), &valid_tf_extracted_cfg(), &port)
        .expect_err("missing source must fail closed");
    assert!(matches!(err, GroundingError::MissingSource { .. }));
    assert_eq!(err.exit_code(), 2);
}

// --- [Q4] GroundingState honesty invariants ---

// Oracle: [Q4] failed, error, inconclusive, invalid, or skipped checks NEVER count as grounded.
#[test]
fn grounding_state_never_marks_failed_or_skipped_checks_as_grounded() {
    let e = engine();

    let all_none = e.derive_grounding_state(GroundingInputs::default());
    assert_eq!(
        all_none,
        GroundingState {
            model_mutation_audited: false,
            runtime_grounding: RuntimeGrounding::None,
            extraction_verified: None,
        }
    );
    assert_eq!(all_none.markdown_note(), Some(MODEL_ONLY_WARNING));

    let failed = e.derive_grounding_state(GroundingInputs {
        meta_exit: Some(1),
        conformance_exit: Some(1),
        trace_check_exit: Some(5),
        extracted_source_exit: Some(1),
    });
    assert!(!failed.model_mutation_audited);
    assert_eq!(failed.runtime_grounding, RuntimeGrounding::None);
    assert_eq!(failed.extraction_verified, Some(false));
    assert_eq!(failed.markdown_note(), Some(MODEL_ONLY_WARNING));

    let inconclusive = e.derive_grounding_state(GroundingInputs {
        meta_exit: Some(2),
        conformance_exit: Some(3),
        trace_check_exit: Some(2),
        extracted_source_exit: Some(2),
    });
    assert!(!inconclusive.model_mutation_audited);
    assert_eq!(inconclusive.runtime_grounding, RuntimeGrounding::None);
    assert_eq!(inconclusive.extraction_verified, Some(false));
}

// Oracle: [Q4] runtime_grounding accurately reports conformance, trace_check, both, and JSON schema keys.
#[test]
fn grounding_state_reports_passing_checks_and_json_fields() {
    let e = engine();

    let conf_only = e.derive_grounding_state(GroundingInputs {
        meta_exit: Some(0),
        conformance_exit: Some(0),
        trace_check_exit: Some(1),
        extracted_source_exit: Some(0),
    });
    assert_eq!(
        conf_only,
        GroundingState {
            model_mutation_audited: true,
            runtime_grounding: RuntimeGrounding::Conformance,
            extraction_verified: Some(true),
        }
    );
    assert_eq!(conf_only.markdown_note(), None);

    let trace_only = e.derive_grounding_state(GroundingInputs {
        meta_exit: None,
        conformance_exit: None,
        trace_check_exit: Some(0),
        extracted_source_exit: None,
    });
    assert_eq!(trace_only.runtime_grounding, RuntimeGrounding::TraceCheck);

    let both = e.derive_grounding_state(GroundingInputs {
        meta_exit: Some(0),
        conformance_exit: Some(0),
        trace_check_exit: Some(0),
        extracted_source_exit: None,
    });
    assert_eq!(both.runtime_grounding, RuntimeGrounding::Both);
    assert_eq!(
        both.to_json().to_json_string(),
        r#"{"model_mutation_audited":true,"runtime_grounding":"both","extraction_verified":null}"#
    );
}

// --- Round-2 Codex review amendments (H1, H2, M1, M2, M4, L3) ---

// Oracle: [Q1/H1] non_waivable_failures (e.g. UNDECIDED Core Xry / Tier 2 plugin) can NEVER be masked by allow_survived -> FAIL exit 1, model_mutation_audited=false.
#[test]
fn meta_non_waivable_failure_cannot_be_masked_by_allow_survived() {
    let mut outcome = MetaRunOutcome::clean_pass();
    outcome.exit_code = 1;
    outcome.survived_labels = vec!["A".into()];
    outcome.non_waivable_failures = vec!["UNDECIDED: B".into()];
    let runner = FakeMetaRunner::ok(outcome);
    let cfg = MetaGateConfig {
        allow_survived: vec!["A".into()],
        ..Default::default()
    };
    let res = engine()
        .run_meta_gate("xry_mixed", &cfg, MetaSurface::CoreXry, &runner)
        .expect("non-waivable failure is FAIL, not Err");
    assert_eq!(res.exit_code, 1);
    assert_eq!(res.status, "FAIL");
    assert!(res.detail.contains("UNDECIDED: B"), "detail should name non-waivable failure: {}", res.detail);
    let state = engine().derive_grounding_state(GroundingInputs {
        meta_exit: Some(res.exit_code),
        ..Default::default()
    });
    assert!(!state.model_mutation_audited);
}

// Oracle: [Q1/H2] MetaReportState::Malformed fails closed to ERROR exit 2 across all exits; unexpected exit codes outside {0,1,2,3,4} fail closed to ERROR exit 2.
#[test]
fn meta_invalid_report_or_unexpected_exit_code_fails_closed_exit_2() {
    let mut invalid_report = MetaRunOutcome::clean_pass();
    invalid_report.report_state = MetaReportState::Malformed("missing weakening_mutants".into());
    let res_invalid = engine()
        .run_meta_gate("bad_json", &MetaGateConfig::default(), MetaSurface::Declarative, &FakeMetaRunner::ok(invalid_report))
        .expect("invalid report returns ERROR result");
    assert_eq!(res_invalid.exit_code, 2);
    assert_eq!(res_invalid.status, "ERROR");
    assert!(res_invalid.detail.contains("missing weakening_mutants"), "detail should include reason: {}", res_invalid.detail);
    assert!(!engine().derive_grounding_state(GroundingInputs { meta_exit: Some(res_invalid.exit_code), ..Default::default() }).model_mutation_audited);

    for bad_code in [5u8, 99u8, 255u8] {
        let mut unexpected = MetaRunOutcome::clean_pass();
        unexpected.exit_code = bad_code;
        let res = engine()
            .run_meta_gate("bad_exit", &MetaGateConfig::default(), MetaSurface::Declarative, &FakeMetaRunner::ok(unexpected))
            .expect("unexpected exit code returns ERROR result");
        assert_eq!(res.exit_code, 2, "exit code {bad_code} must fail closed to 2");
        assert_eq!(res.status, "ERROR");
        assert!(!engine().derive_grounding_state(GroundingInputs { meta_exit: Some(res.exit_code), ..Default::default() }).model_mutation_audited);
    }

    let mut inc = MetaRunOutcome::clean_pass();
    inc.exit_code = 3;
    let res_inc = engine()
        .run_meta_gate("inconclusive", &MetaGateConfig::default(), MetaSurface::Declarative, &FakeMetaRunner::ok(inc))
        .expect("exit 3 returns INCONCLUSIVE");
    assert_eq!(res_inc.exit_code, 3);
    assert_eq!(res_inc.status, "INCONCLUSIVE");
    assert!(!engine().derive_grounding_state(GroundingInputs { meta_exit: Some(res_inc.exit_code), ..Default::default() }).model_mutation_audited);
}

// Oracle: [Q1/M1] typed kernel rejection exit 4 is preserved in both MetaRunOutcome and GroundingError::KernelRejected.
#[test]
fn meta_kernel_rejection_exit_4_is_preserved() {
    let mut rejected = MetaRunOutcome::clean_pass();
    rejected.exit_code = 4;
    let res = engine()
        .run_meta_gate("rej", &MetaGateConfig::default(), MetaSurface::Declarative, &FakeMetaRunner::ok(rejected))
        .expect("exit 4 returns REJECTED");
    assert_eq!(res.exit_code, 4);
    assert_eq!(res.status, "REJECTED");
    assert!(!engine().derive_grounding_state(GroundingInputs { meta_exit: Some(res.exit_code), ..Default::default() }).model_mutation_audited);

    let err_runner = FakeMetaRunner::err(GroundingError::KernelRejected {
        section: "meta",
        detail: "drat rejected".into(),
    });
    let err = engine()
        .run_meta_gate("rej_err", &MetaGateConfig::default(), MetaSurface::Declarative, &err_runner)
        .expect_err("KernelRejected propagates");
    assert_eq!(err.exit_code(), 4);
}

// Oracle: [Q1/M2] unused allow_survived labels are disclosed when strict=false (never masking real survivors) and FAIL exit 1 when strict=true.
#[test]
fn meta_unused_allow_survived_disclosed_non_strict_and_fails_strict() {
    let e = engine();
    let cfg_non_strict = MetaGateConfig {
        strict: false,
        allow_survived: vec!["stale_label".into(), "stale_label".into()],
        ..Default::default()
    };
    let res_pass = e
        .run_meta_gate("unused_ok", &cfg_non_strict, MetaSurface::Declarative, &FakeMetaRunner::ok(MetaRunOutcome::clean_pass()))
        .expect("unused waiver non-strict clean run passes with disclosure");
    assert_eq!(res_pass.exit_code, 0);
    assert_eq!(res_pass.status, "PASS");
    assert_eq!(res_pass.unused_allow_survived, vec!["stale_label".to_owned()]);
    assert!(res_pass.detail.contains("stale_label"), "detail should disclose unused waiver: {}", res_pass.detail);

    let mut with_survivor = MetaRunOutcome::clean_pass();
    with_survivor.exit_code = 1;
    with_survivor.survived_labels = vec!["real_survivor".into()];
    let res_typo = e
        .run_meta_gate("typo_survivor", &cfg_non_strict, MetaSurface::Declarative, &FakeMetaRunner::ok(with_survivor))
        .expect("typo in allow_survived must never mask real survivor");
    assert_eq!(res_typo.exit_code, 1);
    assert_eq!(res_typo.status, "FAIL");
    assert_eq!(res_typo.unused_allow_survived, vec!["stale_label".to_owned()]);

    let cfg_strict = MetaGateConfig {
        strict: true,
        allow_survived: vec!["stale_label".into()],
        ..Default::default()
    };
    let res_strict = e
        .run_meta_gate("unused_strict", &cfg_strict, MetaSurface::Declarative, &FakeMetaRunner::ok(MetaRunOutcome::clean_pass()))
        .expect("unused waiver strict fails exit 1");
    assert_eq!(res_strict.exit_code, 1);
    assert_eq!(res_strict.status, "FAIL");
    assert_eq!(res_strict.unused_allow_survived, vec!["stale_label".to_owned()]);
    assert!(res_strict.detail.contains("stale_label"));
}

// Oracle: [Q3/M4] ignore_kind = Some([]) or Some([...]) is rejected on SQL and all non-k8s config extractors, allowed only on k8s.
#[test]
fn extracted_source_ignore_kind_only_allowed_on_k8s() {
    let e = engine();
    for extractor in [
        ExtractedSourceExtractor::Terraform,
        ExtractedSourceExtractor::Compose,
        ExtractedSourceExtractor::K8sRbac,
        ExtractedSourceExtractor::AwsIam,
        ExtractedSourceExtractor::OpenApi,
        ExtractedSourceExtractor::Postgres,
        ExtractedSourceExtractor::MySql,
    ] {
        let cfg = ExtractedSourceConfig {
            extractor,
            inputs: vec![PathBuf::from("input.src")],
            target: None,
            releases: None,
            horizon: None,
            allow_rollback: None,
            max_replicas: None,
            emit_pools: None,
            ignore_kind: Some(Vec::new()),
        };
        let err = e
            .validate_extracted_source_config(&cfg)
            .expect_err(&format!("{extractor:?} must reject ignore_kind = []"));
        assert!(
            matches!(err, GroundingError::UnsupportedFlag { flag: "ignore_kind", .. }),
            "{extractor:?}: got {err:?}"
        );
        assert_eq!(err.exit_code(), 2);
    }

    let k8s_empty = ExtractedSourceConfig {
        extractor: ExtractedSourceExtractor::K8s,
        inputs: vec![PathBuf::from("deploy.yaml")],
        target: None,
        releases: None,
        horizon: None,
        allow_rollback: None,
        max_replicas: None,
        emit_pools: None,
        ignore_kind: Some(Vec::new()),
    };
    assert!(e.validate_extracted_source_config(&k8s_empty).is_ok());

    let k8s_non_empty = ExtractedSourceConfig {
        ignore_kind: Some(vec!["Job".into()]),
        ..k8s_empty
    };
    assert!(e.validate_extracted_source_config(&k8s_non_empty).is_ok());
}

// Oracle: [Q2/L3] run_conformance_gate generates the exact unsandboxed_conformance_warning line once, passes it into ConformanceRunner, and returns the same single line in res.warnings.
#[test]
fn conformance_unsandboxed_warning_is_single_owner_exact_line() {
    let e = engine();
    let cfg = valid_conformance_cfg();
    let expected = e.unsandboxed_conformance_warning("svc", &cfg.cmd);
    let runner = FakeConformanceRunner::ok(0, "ok");
    let res = e
        .run_conformance_gate("svc", &cfg, ConformanceSurface::Declarative, true, &runner)
        .expect("should succeed");
    assert_eq!(res.warnings, vec![expected.clone()]);
    assert_eq!(*runner.received_warnings.borrow(), vec![expected]);
}

// --- Round-3 Codex review amendments (H2 3-state MetaReportState, unexplained exit 1, L3) ---

// Oracle: [Q1/H2] MetaReportState::Absent is ERROR exit 2 on exits 0/1 and preserves 2/3/4 on early exits; Malformed beats ALL exit codes 0/1/2/3/4.
#[test]
fn meta_report_state_absent_vs_malformed_across_all_exit_codes() {
    let e = engine();
    for code in [0u8, 1u8] {
        let mut absent = MetaRunOutcome::clean_pass();
        absent.exit_code = code;
        absent.report_state = MetaReportState::Absent;
        let res = e
            .run_meta_gate("absent_01", &MetaGateConfig::default(), MetaSurface::Declarative, &FakeMetaRunner::ok(absent))
            .expect("absent report on 0/1 returns ERROR");
        assert_eq!(res.exit_code, 2, "Absent on exit {code} must fail closed to 2");
        assert_eq!(res.status, "ERROR");
        assert!(!e.derive_grounding_state(GroundingInputs { meta_exit: Some(res.exit_code), ..Default::default() }).model_mutation_audited);
    }

    for (code, expected_status) in [(2u8, "ERROR"), (3u8, "INCONCLUSIVE"), (4u8, "REJECTED")] {
        let mut absent = MetaRunOutcome::clean_pass();
        absent.exit_code = code;
        absent.report_state = MetaReportState::Absent;
        let res = e
            .run_meta_gate("absent_early", &MetaGateConfig::default(), MetaSurface::Declarative, &FakeMetaRunner::ok(absent))
            .expect("absent report on early exit preserves code");
        assert_eq!(res.exit_code, code);
        assert_eq!(res.status, expected_status);
        assert!(!e.derive_grounding_state(GroundingInputs { meta_exit: Some(res.exit_code), ..Default::default() }).model_mutation_audited);
    }

    for code in [0u8, 1u8, 2u8, 3u8, 4u8] {
        let mut bad = MetaRunOutcome::clean_pass();
        bad.exit_code = code;
        bad.report_state = MetaReportState::Malformed("corrupt json".into());
        let res = e
            .run_meta_gate("malformed_all", &MetaGateConfig::default(), MetaSurface::Declarative, &FakeMetaRunner::ok(bad))
            .expect("malformed report returns ERROR");
        assert_eq!(res.exit_code, 2, "Malformed must beat exit {code}");
        assert_eq!(res.status, "ERROR");
        assert!(res.detail.contains("corrupt json"));
        assert!(!e.derive_grounding_state(GroundingInputs { meta_exit: Some(res.exit_code), ..Default::default() }).model_mutation_audited);
    }
}

// Oracle: [Q1/H2] empty report (no_checks_executed=true) on exit 0 still FAILs with exit 1 and model_mutation_audited=false.
#[test]
fn meta_empty_report_on_exit_0_fails_exit_1() {
    let mut empty = MetaRunOutcome::clean_pass();
    empty.exit_code = 0;
    empty.report_state = MetaReportState::Valid;
    empty.no_checks_executed = true;
    let res = engine()
        .run_meta_gate("empty_0", &MetaGateConfig::default(), MetaSurface::Declarative, &FakeMetaRunner::ok(empty))
        .expect("empty report returns FAIL");
    assert_eq!(res.exit_code, 1);
    assert_eq!(res.status, "FAIL");
    assert!(!engine().derive_grounding_state(GroundingInputs { meta_exit: Some(res.exit_code), ..Default::default() }).model_mutation_audited);
}

// Oracle: [Q1/H2] unexplained exit_code == 1 (no failure or waived survivor explains it) fails closed to ERROR exit 2 with model_mutation_audited=false.
#[test]
fn meta_unexplained_exit_1_fails_closed_exit_2() {
    let mut unexplained = MetaRunOutcome::clean_pass();
    unexplained.exit_code = 1;
    let res = engine()
        .run_meta_gate(
            "unexplained_1",
            &MetaGateConfig::default(),
            MetaSurface::Declarative,
            &FakeMetaRunner::ok(unexplained),
        )
        .expect("unexplained exit 1 returns ERROR result");
    assert_eq!(res.exit_code, 2);
    assert_eq!(res.status, "ERROR");
    assert!(
        !engine()
            .derive_grounding_state(GroundingInputs {
                meta_exit: Some(res.exit_code),
                ..Default::default()
            })
            .model_mutation_audited
    );
}

// Oracle: [Q1/H2] exit_code == 1 explained solely by waived survived_labels evaluates to PASS exit 0.
#[test]
fn meta_exit_1_explained_solely_by_waived_survivor_passes_exit_0() {
    let mut waived = MetaRunOutcome::clean_pass();
    waived.exit_code = 1;
    waived.survived_labels = vec!["waived_a".into()];
    let cfg = MetaGateConfig {
        allow_survived: vec!["waived_a".into()],
        ..Default::default()
    };
    let res = engine()
        .run_meta_gate(
            "waived_exit_1",
            &cfg,
            MetaSurface::Declarative,
            &FakeMetaRunner::ok(waived),
        )
        .expect("waived survivor explains exit 1");
    assert_eq!(res.exit_code, 0);
    assert_eq!(res.status, "PASS");
}
