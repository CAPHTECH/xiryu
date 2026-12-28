//! Persistent BoDD conformance tests for `trace_refine_spec::TraceRefineEngine`
//! (Issue #457 Step 1: native serial `xiryu trace refine`).
//!
//! Every assertion cites its resolved Phase A decision (`[Q1]`..`[Q9]`) or `trace_refine.py`
//! parity oracle. In Phase A these tests compile cleanly against the empty `todo!()` Hole stubs in
//! `trace_refine_impl.rs` and are executed in Phase B.

use std::cell::{Cell, RefCell};
use std::path::{Path, PathBuf};

use xiryu_forge_rs::cnf::CompiledCnf;
use xiryu_forge_rs::conformance::Names;
use xiryu_forge_rs::trace_refine_impl::DefaultTraceRefineEngine;
use xiryu_forge_rs::trace_refine_spec::{
    CertificateStatus, DispatchDecision, KernelCertResult, KernelCertifier, KernelSatResult,
    LoadedSpec, ReasonCode, RefineRequest, ReportSink, SpecLoader, TraceInput, TraceRefineEngine,
    TraceRefineError, TraceRefineStatus, OBS_SCHEMA, SCHEMA_VERSION,
};
use xiryu_forge_rs::xry_parser::parse_xry_spec;

// ------------------------------------------------------------------ Test Doubles (Ports)

struct XryLoader {
    calls: Cell<usize>,
    override_err: Option<TraceRefineError>,
}

impl XryLoader {
    fn ok() -> Self {
        Self { calls: Cell::new(0), override_err: None }
    }

    fn err(e: TraceRefineError) -> Self {
        Self { calls: Cell::new(0), override_err: Some(e) }
    }
}

impl SpecLoader for XryLoader {
    fn load_spec(
        &self,
        spec_text: &str,
        _base_dir: Option<&Path>,
        _source_name: Option<&str>,
        domain: Option<&str>,
        _spec_path: Option<&Path>,
    ) -> Result<LoadedSpec, TraceRefineError> {
        self.calls.set(self.calls.get() + 1);
        if let Some(e) = &self.override_err {
            return Err(e.clone());
        }
        let spec = parse_xry_spec(spec_text).map_err(TraceRefineError::Spec)?;
        let names = Names::xry(&spec);
        Ok(LoadedSpec {
            spec,
            names,
            domain: domain.map(str::to_owned),
            domain_expr_count: 0,
        })
    }
}

/// Tiny test-only DPLL solver with unit propagation for faithful `KernelCertifier::check_sat`
/// simulation over 1-indexed DIMACS clauses (`assignment[v - 1]` is variable `v`).
fn solve_dpll(cnf: &CompiledCnf) -> KernelSatResult {
    fn propagate(clauses: &[Vec<i32>], assign: &mut [Option<bool>]) -> Result<bool, ()> {
        loop {
            let mut changed = false;
            let mut all_sat = true;
            for clause in clauses {
                let mut sat = false;
                let mut unassigned_lit: Option<i32> = None;
                let mut unassigned_count = 0usize;
                for &lit in clause {
                    let var = lit.unsigned_abs() as usize;
                    if var == 0 || var > assign.len() {
                        continue;
                    }
                    match assign[var - 1] {
                        Some(val) => {
                            if val == (lit > 0) {
                                sat = true;
                                break;
                            }
                        }
                        None => {
                            unassigned_lit = Some(lit);
                            unassigned_count += 1;
                        }
                    }
                }
                if sat {
                    continue;
                }
                all_sat = false;
                if unassigned_count == 0 {
                    return Err(());
                }
                if unassigned_count == 1 {
                    if let Some(lit) = unassigned_lit {
                        let var = lit.unsigned_abs() as usize;
                        assign[var - 1] = Some(lit > 0);
                        changed = true;
                    }
                }
            }
            if all_sat {
                return Ok(true);
            }
            if !changed {
                return Ok(false);
            }
        }
    }

    fn dpll(clauses: &[Vec<i32>], assign: &mut [Option<bool>]) -> bool {
        match propagate(clauses, assign) {
            Err(()) => return false,
            Ok(true) => return true,
            Ok(false) => {}
        }
        let Some(next) = assign.iter().position(Option::is_none) else {
            return true;
        };
        for val in [true, false] {
            let mut branch = assign.to_vec();
            branch[next] = Some(val);
            if dpll(clauses, &mut branch) {
                assign.copy_from_slice(&branch);
                return true;
            }
        }
        false
    }

    let mut assign = vec![None; cnf.num_vars];
    if dpll(&cnf.clauses, &mut assign) {
        let model: Vec<bool> = assign.into_iter().map(|v| v.unwrap_or(false)).collect();
        KernelSatResult::Sat(model)
    } else {
        KernelSatResult::Unsat
    }
}

#[derive(Clone, Copy)]
enum SatMode {
    Solve,
    ForceUnsat,
    ForceInvalidSat,
}

struct FakeCertifier {
    sat_calls: RefCell<Vec<usize>>,
    unsat_calls: RefCell<Vec<usize>>,
    sat_mode: SatMode,
    unsat_result: KernelCertResult,
}

impl FakeCertifier {
    fn accept(_sat_assignment_len: usize) -> Self {
        Self::with_sat_mode(SatMode::Solve)
    }

    fn with_sat_mode(sat_mode: SatMode) -> Self {
        Self {
            sat_calls: RefCell::new(Vec::new()),
            unsat_calls: RefCell::new(Vec::new()),
            sat_mode,
            unsat_result: KernelCertResult::Accepted {
                cnf_bytes: b"p cnf 1 1\n1 0\n-1 0\n".to_vec(),
                drat_bytes: b"0\n".to_vec(),
            },
        }
    }

    fn reject() -> Self {
        Self {
            sat_calls: RefCell::new(Vec::new()),
            unsat_calls: RefCell::new(Vec::new()),
            sat_mode: SatMode::Solve,
            unsat_result: KernelCertResult::Rejected {
                detail: "DRAT proof rejected by xiryu-kernel".to_owned(),
            },
        }
    }
}

impl KernelCertifier for FakeCertifier {
    fn check_sat(&self, cnf: &CompiledCnf) -> Result<KernelSatResult, TraceRefineError> {
        self.sat_calls.borrow_mut().push(cnf.steps);
        match self.sat_mode {
            SatMode::Solve => Ok(solve_dpll(cnf)),
            SatMode::ForceUnsat => Ok(KernelSatResult::Unsat),
            SatMode::ForceInvalidSat => Ok(match solve_dpll(cnf) {
                KernelSatResult::Sat(model) => {
                    KernelSatResult::Sat(model.into_iter().map(|b| !b).collect())
                }
                KernelSatResult::Unsat => KernelSatResult::Sat(vec![false; cnf.num_vars]),
            }),
        }
    }

    fn certify_unsat(&self, cnf: &CompiledCnf) -> Result<KernelCertResult, TraceRefineError> {
        self.unsat_calls.borrow_mut().push(cnf.steps);
        Ok(self.unsat_result.clone())
    }
}

#[derive(Default)]
struct FakeSink {
    check_calls: Cell<usize>,
    certs_written: RefCell<Vec<(PathBuf, String)>>,
    json_written: RefCell<Vec<(String, String)>>,
    stdout: RefCell<String>,
    reject_path: Option<String>,
}

impl FakeSink {
    fn rejecting(msg: &str) -> Self {
        Self { reject_path: Some(msg.to_owned()), ..Self::default() }
    }
}

impl ReportSink for FakeSink {
    fn check_output_path(
        &self,
        json_out: Option<&str>,
        certificate_dir: Option<&Path>,
        inputs: &[&str],
    ) -> Result<(), TraceRefineError> {
        self.check_calls.set(self.check_calls.get() + 1);
        if let Some(m) = &self.reject_path {
            return Err(TraceRefineError::Error(m.clone()));
        }
        if let Some(out) = json_out.filter(|p| *p != "-") {
            if inputs.contains(&out) {
                return Err(TraceRefineError::Error(format!(
                    "--json-out {out} would overwrite input file"
                )));
            }
            if let Some(dir) = certificate_dir {
                let p = Path::new(out);
                if p.parent() == Some(dir) {
                    if let Some(name) = p.file_name().and_then(|s| s.to_str()) {
                        let is_cert = name
                            .strip_prefix("trace")
                            .and_then(|r| {
                                r.strip_suffix(".cnf").or_else(|| r.strip_suffix(".drat"))
                            })
                            .is_some_and(|digits| {
                                !digits.is_empty() && digits.chars().all(|c| c.is_ascii_digit())
                            });
                        if is_cert {
                            return Err(TraceRefineError::Error(format!(
                                "--json-out {out} would overwrite a certificate file"
                            )));
                        }
                    }
                }
            }
        }
        Ok(())
    }

    fn write_certificate(
        &self,
        out_dir: &Path,
        stem: &str,
        _cnf_bytes: &[u8],
        _drat_bytes: &[u8],
    ) -> Result<(PathBuf, PathBuf), TraceRefineError> {
        self.certs_written
            .borrow_mut()
            .push((out_dir.to_path_buf(), stem.to_owned()));
        Ok((out_dir.join(format!("{stem}.cnf")), out_dir.join(format!("{stem}.drat"))))
    }

    fn write_json_file(&self, path: &str, payload: &str) -> Result<(), TraceRefineError> {
        self.json_written.borrow_mut().push((path.to_owned(), payload.to_owned()));
        Ok(())
    }

    fn write_stdout(&self, text: &str) -> Result<(), TraceRefineError> {
        self.stdout.borrow_mut().push_str(text);
        Ok(())
    }
}

fn base_req(spec_text: &str, obs_text: &str, trace_text: &str) -> RefineRequest {
    RefineRequest {
        spec_arg: "spec.xry".to_owned(),
        spec_text: spec_text.to_owned(),
        base_dir: None,
        source_name: Some("spec.xry".to_owned()),
        spec_path: Some(PathBuf::from("spec.xry")),
        obs_arg: "obs.toml".to_owned(),
        obs_text: obs_text.to_owned(),
        traces: vec![TraceInput { name: "trace.json".to_owned(), text: trace_text.to_owned() }],
        jsonl: false,
        json_out: None,
        check_init: true,
        require_action_coverage: false,
        domain: None,
        certificate_dir: None,
        strict_obs: false,
        check_properties: false,
        json_compact: false,
        reach_budget: 300_000,
    }
}

fn argv(items: &[&str]) -> Vec<String> {
    items.iter().map(|s| (*s).to_owned()).collect()
}

const SIMPLE_SPEC: &str = "\
mode bmc
steps 4
enum state = idle | busy
init state == idle
action start: state == idle => next.state == busy
action finish: state == busy => next.state == idle
forbid false
";

const SIMPLE_OBS: &str = "\
schema = \"xiryu-obs/v1\"
[map]
state = \"$.state\"
";

// ------------------------------------------------------------------ Conformance Tests

/// Oracle: [Q5], [Q9], `trace_refine.py:check_traces` — conforming trace exits 0 with `CONFORMS`,
/// full disclosure of dynamic conformance, and accurate action coverage.
#[test]
fn conforms_exit_0_basic_action_and_coverage() {
    let engine = DefaultTraceRefineEngine;
    let trace = r#"{"steps":[{"state":{"state":"idle"}},{"action":"start","state":{"state":"busy"}},{"action":"finish","state":{"state":"idle"}}]}"#;
    let req = base_req(SIMPLE_SPEC, SIMPLE_OBS, trace);
    let sink = FakeSink::default();

    let report = engine
        .run(&req, &XryLoader::ok(), &FakeCertifier::accept(0), &sink)
        .expect("conforming trace must succeed");

    assert_eq!(report.schema, SCHEMA_VERSION);
    assert_eq!(report.status, TraceRefineStatus::Conforms);
    assert_eq!(report.exit_code, 0);
    assert_eq!(report.coverage.actions_total, 2);
    assert_eq!(report.coverage.actions_covered, vec!["start", "finish"]);
    assert!(report.coverage.actions_uncovered.is_empty());
    assert!(report.assurance.contains("not a proof"));
    assert!(!report.scope.is_empty());
    assert!(!report.unmodeled.is_empty());
    assert_eq!(sink.check_calls.get(), 1);
}

/// Oracle: [Q7], `trace_refine.py:_check_one_trace` — hidden variable belief tracking accepts
/// stutter steps only when `rank` decreases strictly, and narrows belief state across steps.
#[test]
fn stutter_and_hidden_state_belief_progression() {
    let engine = DefaultTraceRefineEngine;
    let spec = "\
mode bmc
steps 4
enum vis = a | b
var secret
init vis == a
action flip: vis == a and secret => next.vis == b
forbid false
";
    let obs = format!(
        "schema = \"{OBS_SCHEMA}\"\nhidden = [\"secret\"]\nrank = \"$.r\"\n[map]\nvis = \"$.v\"\n"
    );
    let trace = r#"{"steps":[
      {"state":{"v":"a","r":3}},
      {"state":{"v":"a","r":2}},
      {"action":"flip","state":{"v":"b","r":1}}
    ]}"#;
    let req = base_req(spec, &obs, trace);

    let report = engine
        .run(&req, &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("hidden-state stutter trace must conform");

    assert_eq!(report.status, TraceRefineStatus::Conforms);
    assert_eq!(report.exit_code, 0);
    assert_eq!(report.hidden, vec!["secret"]);
    assert!(report.rank);
    assert_eq!(report.coverage.stutter_steps, 1);
    assert_eq!(report.traces[0].steps[0].belief_size, 2);
    assert_eq!(report.traces[0].steps[0].explained_belief_size, 1);
}

/// Oracle: [Q6], `trace_refine.py:certify_failure` — `REFINEMENT_VIOLATED` (exit 1) with a
/// certifiable reason checks prefix `length - 1` SAT before certifying prefix `length` UNSAT,
/// and writes certificate files only after `KernelCertResult::Accepted`.
#[test]
fn refinement_violated_with_kernel_certified_unsat_proof() {
    let engine = DefaultTraceRefineEngine;
    let trace = r#"{"steps":[{"state":{"state":"idle"}},{"action":"finish","state":{"state":"idle"}}]}"#;
    let mut req = base_req(SIMPLE_SPEC, SIMPLE_OBS, trace);
    req.certificate_dir = Some(PathBuf::from("/tmp/certs"));
    let certifier = FakeCertifier::accept(0);
    let sink = FakeSink::default();

    let report = engine
        .run(&req, &XryLoader::ok(), &certifier, &sink)
        .expect("violation report must be returned");

    assert_eq!(report.status, TraceRefineStatus::RefinementViolated);
    assert_eq!(report.exit_code, 1);
    assert_eq!(report.traces[0].reason_code, Some(ReasonCode::GuardFalse));
    assert_eq!(report.traces[0].failed_step, Some(1));
    assert_eq!(report.traces[0].failing_prefix_length, Some(2));
    assert_eq!(certifier.sat_calls.borrow().len(), 1);
    assert_eq!(certifier.unsat_calls.borrow().len(), 1);
    assert_eq!(sink.certs_written.borrow().len(), 1);
    let cert = report.traces[0].certificate.as_ref().expect("certificate info required");
    assert_eq!(cert.status, CertificateStatus::KernelAccepted);
}

/// Oracle: [Q6] — when `xiryu-kernel` rejects a DRAT proof, exit code MUST be 4 (`REJECTED`)
/// and zero certificate files may be written.
#[test]
fn kernel_rejected_drat_proof_exit_4_writes_no_certificate() {
    let engine = DefaultTraceRefineEngine;
    let trace = r#"{"steps":[{"state":{"state":"idle"}},{"action":"finish","state":{"state":"idle"}}]}"#;
    let mut req = base_req(SIMPLE_SPEC, SIMPLE_OBS, trace);
    req.certificate_dir = Some(PathBuf::from("/tmp/certs"));
    let certifier = FakeCertifier::reject();
    let sink = FakeSink::default();

    let report = engine
        .run(&req, &XryLoader::ok(), &certifier, &sink)
        .expect("kernel rejection must surface as REJECTED report (exit 4)");

    assert_eq!(report.status, TraceRefineStatus::Rejected);
    assert_eq!(report.exit_code, 4);
    assert!(sink.certs_written.borrow().is_empty());
    let cert = report.traces[0].certificate.as_ref().expect("certificate info required");
    assert_eq!(cert.status, CertificateStatus::KernelRejected);
}

/// Oracle: [Q6] — when `KernelCertifier::check_sat` returns `Unsat` or a non-satisfying `Sat`
/// assignment for `prefix_length - 1`, `run()` MUST fail closed with exit 2 (`ERROR`) and write
/// zero certificate files (encoder/checker disagreement).
#[test]
fn prefix_crosscheck_unsat_or_invalid_sat_fails_closed_exit_2() {
    let engine = DefaultTraceRefineEngine;
    let trace = r#"{"steps":[{"state":{"state":"idle"}},{"action":"finish","state":{"state":"idle"}}]}"#;
    let mut req = base_req(SIMPLE_SPEC, SIMPLE_OBS, trace);
    req.certificate_dir = Some(PathBuf::from("/tmp/certs"));

    let unsat_cert = FakeCertifier::with_sat_mode(SatMode::ForceUnsat);
    let unsat_sink = FakeSink::default();
    let err = engine
        .run(&req, &XryLoader::ok(), &unsat_cert, &unsat_sink)
        .expect_err("UNSAT on explainable prefix length - 1 must fail closed with exit 2");
    assert_eq!(err.exit_code(), 2);
    assert_eq!(unsat_cert.sat_calls.borrow().len(), 1);
    assert!(unsat_cert.unsat_calls.borrow().is_empty());
    assert!(unsat_sink.certs_written.borrow().is_empty());

    let bad_sat_cert = FakeCertifier::with_sat_mode(SatMode::ForceInvalidSat);
    let bad_sat_sink = FakeSink::default();
    let err = engine
        .run(&req, &XryLoader::ok(), &bad_sat_cert, &bad_sat_sink)
        .expect_err("invalid SAT assignment on prefix length - 1 must fail closed with exit 2");
    assert_eq!(err.exit_code(), 2);
    assert_eq!(bad_sat_cert.sat_calls.borrow().len(), 1);
    assert!(bad_sat_cert.unsat_calls.borrow().is_empty());
    assert!(bad_sat_sink.certs_written.borrow().is_empty());
}

/// Oracle: [Q8], `trace_refine.py:_check_one_trace` — under `--check-properties`, a trace whose
/// every explanation enters a `forbid` state is `PROPERTY_VIOLATED` (exit 1, `FORBID_REACHED`).
#[test]
fn property_violated_under_check_properties() {
    let engine = DefaultTraceRefineEngine;
    let spec = "\
mode bmc
steps 4
enum state = idle | bad
init state == idle
action break_it: state == idle => next.state == bad
forbid state == bad
";
    let trace = r#"{"steps":[{"state":{"state":"idle"}},{"action":"break_it","state":{"state":"bad"}}]}"#;
    let mut req = base_req(spec, SIMPLE_OBS, trace);
    req.check_properties = true;

    let report = engine
        .run(&req, &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("property check must return report");

    assert_eq!(report.status, TraceRefineStatus::PropertyViolated);
    assert_eq!(report.exit_code, 1);
    assert_eq!(report.traces[0].reason_code, Some(ReasonCode::ForbidReached));
    assert_eq!(report.traces[0].failed_step, Some(1));
    assert!(report.premises.properties_checked_on_traces);
}

/// Oracle: [Q8] — when only SOME hidden-state explanations satisfy a `forbid`, the trace stays
/// `CONFORMS` (exit 0) and emits `FORBID_POSSIBLE` warning.
#[test]
fn partial_forbid_emits_warning_without_violating() {
    let engine = DefaultTraceRefineEngine;
    let spec = "\
mode bmc
steps 2
enum vis = a | b
var secret
init vis == a
forbid secret
";
    let obs = format!("schema = \"{OBS_SCHEMA}\"\nhidden = [\"secret\"]\n[map]\nvis = \"$.v\"\n");
    let trace = r#"{"steps":[{"state":{"v":"a"}}]}"#;
    let mut req = base_req(spec, &obs, trace);
    req.check_properties = true;

    let report = engine
        .run(&req, &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("partial forbid trace must succeed");

    assert_eq!(report.status, TraceRefineStatus::Conforms);
    assert_eq!(report.exit_code, 0);
    assert!(!report.traces[0].property_warnings.is_empty());
    assert!(report.assurance_warnings.iter().any(|w| w.contains("FORBID_POSSIBLE")));
}

/// Oracle: [Q5], `trace_refine.py:check_traces` — `--require-action-coverage` exits 3
/// (`COVERAGE_INSUFFICIENT`) when all traces conform but an action is never uniquely covered.
#[test]
fn coverage_insufficient_under_require_action_coverage() {
    let engine = DefaultTraceRefineEngine;
    let trace = r#"{"steps":[{"state":{"state":"idle"}},{"action":"start","state":{"state":"busy"}}]}"#;
    let mut req = base_req(SIMPLE_SPEC, SIMPLE_OBS, trace);
    req.require_action_coverage = true;

    let report = engine
        .run(&req, &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("coverage check must return report");

    assert_eq!(report.status, TraceRefineStatus::CoverageInsufficient);
    assert_eq!(report.exit_code, 3);
    assert_eq!(report.coverage.actions_covered, vec!["start"]);
    assert_eq!(report.coverage.actions_uncovered, vec!["finish"]);
}

/// Oracle: [Q5], `trace_refine.py:_check_one_trace` — unmapped JSON fields and out-of-range
/// values produce `INVALID_TRACE` (exit 5), never `REFINEMENT_VIOLATED` (exit 1).
#[test]
fn invalid_trace_exit_5_for_unmapped_and_out_of_range() {
    let engine = DefaultTraceRefineEngine;

    let unmapped_trace = r#"{"steps":[{"state":{"state":"idle","extra":1}}]}"#;
    let report = engine
        .run(
            &base_req(SIMPLE_SPEC, SIMPLE_OBS, unmapped_trace),
            &XryLoader::ok(),
            &FakeCertifier::accept(0),
            &FakeSink::default(),
        )
        .expect("unmapped field must yield INVALID_TRACE report");
    assert_eq!(report.status, TraceRefineStatus::InvalidTrace);
    assert_eq!(report.exit_code, 5);
    assert_eq!(report.traces[0].reason_code, Some(ReasonCode::UnmappedField));

    let bad_val_trace = r#"{"steps":[{"state":{"state":"unknown"}}]}"#;
    let report = engine
        .run(
            &base_req(SIMPLE_SPEC, SIMPLE_OBS, bad_val_trace),
            &XryLoader::ok(),
            &FakeCertifier::accept(0),
            &FakeSink::default(),
        )
        .expect("out-of-range value must yield INVALID_TRACE report");
    assert_eq!(report.status, TraceRefineStatus::InvalidTrace);
    assert_eq!(report.exit_code, 5);
    assert_eq!(report.traces[0].reason_code, Some(ReasonCode::MapNotTotal));
}

/// Oracle: [Q5] — malformed `obs.toml`, `--strict-obs` warnings, and `SpecLoader` errors
/// all return `TraceRefineError` with exit code 2.
#[test]
fn spec_error_and_malformed_obs_and_strict_obs_exit_2() {
    let engine = DefaultTraceRefineEngine;
    let trace = r#"{"steps":[{"state":{"state":"idle"}}]}"#;

    let err = engine
        .run(
            &base_req(SIMPLE_SPEC, SIMPLE_OBS, trace),
            &XryLoader::err(TraceRefineError::Spec("bad spec".to_owned())),
            &FakeCertifier::accept(0),
            &FakeSink::default(),
        )
        .expect_err("spec error must fail with exit 2");
    assert_eq!(err.exit_code(), 2);
    assert_eq!(err.tag(), "SPEC ERROR");

    let err = engine
        .run(
            &base_req(SIMPLE_SPEC, "schema = \"wrong/v0\"\n[map]\nstate = \"$.state\"\n", trace),
            &XryLoader::ok(),
            &FakeCertifier::accept(0),
            &FakeSink::default(),
        )
        .expect_err("wrong obs schema must fail with exit 2");
    assert_eq!(err.exit_code(), 2);

    let mut strict_req = base_req(
        SIMPLE_SPEC,
        "schema = \"xiryu-obs/v1\"\nunmapped_fields = \"allow\"\n[map]\nstate = \"$.state\"\n",
        trace,
    );
    strict_req.strict_obs = true;
    let err = engine
        .run(&strict_req, &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect_err("--strict-obs must reject unmapped_fields = \"allow\"");
    assert_eq!(err.exit_code(), 2);
}

/// Oracle: [Q4] — `keep_inputs` and certificate-collision checks run BEFORE `SpecLoader`
/// or `KernelCertifier` are called, refusing overwrites with exit code 2.
#[test]
fn keep_inputs_and_certificate_collision_refusal_exit_2() {
    let engine = DefaultTraceRefineEngine;
    let trace = r#"{"steps":[{"state":{"state":"idle"}}]}"#;

    let mut req = base_req(SIMPLE_SPEC, SIMPLE_OBS, trace);
    req.json_out = Some("obs.toml".to_owned());
    let loader = XryLoader::ok();
    let certifier = FakeCertifier::accept(0);
    let sink = FakeSink::default();

    let err = engine
        .run(&req, &loader, &certifier, &sink)
        .expect_err("--json-out overwriting obs.toml must fail");
    assert_eq!(err.exit_code(), 2);
    assert_eq!(sink.check_calls.get(), 1);
    assert_eq!(loader.calls.get(), 0);
    assert!(certifier.unsat_calls.borrow().is_empty());

    let mut cert_collision = base_req(SIMPLE_SPEC, SIMPLE_OBS, trace);
    cert_collision.certificate_dir = Some(PathBuf::from("/tmp/certs"));
    cert_collision.json_out = Some("/tmp/certs/trace0.cnf".to_owned());
    let loader2 = XryLoader::ok();
    let err = engine
        .run(&cert_collision, &loader2, &FakeCertifier::accept(0), &FakeSink::default())
        .expect_err("--json-out overwriting trace0.cnf must fail");
    assert_eq!(err.exit_code(), 2);
    assert_eq!(loader2.calls.get(), 0);

    let err = engine
        .run(&base_req(SIMPLE_SPEC, SIMPLE_OBS, trace), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::rejecting("blocked"))
        .expect_err("sink refusal must propagate as exit 2");
    assert_eq!(err.exit_code(), 2);
}

/// Oracle: [Q1], [Q5], `trace_refine.py:split_partitions` — `partition_by` splits interleaved entities
/// into independent traces and rejects mixed string/int partition keys with exit 2 (`ERROR`).
#[test]
fn partition_by_isolates_interleaved_entities() {
    let engine = DefaultTraceRefineEngine;
    let obs = format!(
        "schema = \"{OBS_SCHEMA}\"\npartition_by = \"$.id\"\n[map]\nstate = \"$.state\"\n"
    );
    let trace = r#"{"steps":[
      {"state":{"id":"a","state":"idle"}},
      {"state":{"id":"b","state":"idle"}},
      {"action":"start","state":{"id":"a","state":"busy"}},
      {"action":"start","state":{"id":"b","state":"busy"}}
    ]}"#;

    let report = engine
        .run(&base_req(SIMPLE_SPEC, &obs, trace), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("interleaved partitioned trace must conform");
    assert_eq!(report.status, TraceRefineStatus::Conforms);
    assert_eq!(report.exit_code, 0);
    assert_eq!(report.partition_by.as_deref(), Some("$.id"));
    assert_eq!(report.traces.len(), 2);

    let mixed_trace = r#"{"steps":[{"state":{"id":"a","state":"idle"}},{"state":{"id":1,"state":"idle"}}]}"#;
    let err = engine
        .run(&base_req(SIMPLE_SPEC, &obs, mixed_trace), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect_err("mixed partition_by key types must fail");
    assert_eq!(err.exit_code(), 2);
}

/// Oracle: [Q1], Issue #119 Phase 3 — whole-map `object($..., ...)` projection accepts declared
/// keys with default and reports `MAP_NOT_TOTAL` (exit 5) on unexpected keys outside the domain.
#[test]
fn whole_map_object_projection_and_unexpected_key() {
    let engine = DefaultTraceRefineEngine;
    let spec = "\
mode bmc
steps 2
map held : alice | bob -> bool = false
action take(u in held): not held[u] => next.held[u]
forbid false
";
    let obs = format!(
        "schema = \"{OBS_SCHEMA}\"\n[map]\nheld = 'object($.held, @, default = false)'\n"
    );
    let ok_trace = r#"{"steps":[{"state":{"held":{}}},{"action":"take(alice)","state":{"held":{"alice":true}}}]}"#;
    let report = engine
        .run(&base_req(spec, &obs, ok_trace), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("whole-map object() trace must conform");
    assert_eq!(report.status, TraceRefineStatus::Conforms);
    assert_eq!(report.exit_code, 0);

    let bad_key = r#"{"steps":[{"state":{"held":{"eve":true}}}]}"#;
    let report = engine
        .run(&base_req(spec, &obs, bad_key), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("unexpected key must yield INVALID_TRACE");
    assert_eq!(report.status, TraceRefineStatus::InvalidTrace);
    assert_eq!(report.exit_code, 5);
    assert_eq!(report.traces[0].reason_code, Some(ReasonCode::MapNotTotal));
}

/// Oracle: [Q2], [Q4], CPython 3.13 argparse — `--concurrent` routes to `DelegateConcurrent`
/// before `--`, stays `Native` after `--`, rejects `--domain`/`--check-properties`, and enforces
/// exact abbreviation/help/error behavior.
#[test]
fn concurrent_dispatch_routing_respects_double_dash_and_argparse() {
    let engine = DefaultTraceRefineEngine;

    assert!(matches!(
        engine.classify_dispatch(&argv(&["--concurrent", "s.xry", "obs.toml", "t.json"])),
        DispatchDecision::DelegateConcurrent(a) if a.concurrent && a.spec == "s.xry"
    ));
    assert!(matches!(
        engine.classify_dispatch(&argv(&["--con", "s.xry", "obs.toml", "t.json"])),
        DispatchDecision::DelegateConcurrent(a) if a.concurrent
    ));
    assert!(matches!(
        engine.classify_dispatch(&argv(&["--", "--concurrent", "obs.toml", "t.json"])),
        DispatchDecision::Native(a) if !a.concurrent && a.spec == "--concurrent" && a.obs == "obs.toml"
    ));
    assert!(matches!(
        engine.classify_dispatch(&argv(&["--concurrent", "--domain", "d", "s.dsl", "obs.toml", "t.json"])),
        DispatchDecision::Error(_)
    ));
    assert!(matches!(
        engine.classify_dispatch(&argv(&["--concurrent", "--check-properties", "s.xry", "obs.toml", "t.json"])),
        DispatchDecision::Error(_)
    ));
    assert!(matches!(
        engine.classify_dispatch(&argv(&["--js", "s.xry", "obs.toml", "t.json"])),
        DispatchDecision::Error(m) if m.contains("ambiguous option")
    ));
    assert!(matches!(engine.classify_dispatch(&argv(&["--he"])), DispatchDecision::Help));
    assert!(matches!(
        engine.classify_dispatch(&argv(&["s.xry", "obs.toml", "t1.json", "t2.json"])),
        DispatchDecision::Native(a) if a.traces.len() == 2
    ));
    assert!(matches!(
        engine.classify_dispatch(&argv(&["-", "obs.toml", "t.json"])),
        DispatchDecision::Native(a) if a.spec == "-"
    ));
}

/// Oracle: [Q4], `trace_refine.py:_run_trace_refine_cli` — `SPEC` and `OBS` cannot be stdin,
/// and at most one `TRACE` may read from stdin (all exit 2).
#[test]
fn stdin_target_conflicts_exit_2() {
    let engine = DefaultTraceRefineEngine;
    let trace = r#"{"steps":[{"state":{"state":"idle"}}]}"#;

    let mut spec_stdin = base_req(SIMPLE_SPEC, SIMPLE_OBS, trace);
    spec_stdin.spec_arg = "-".to_owned();
    let err = engine
        .run(&spec_stdin, &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect_err("SPEC == '-' must fail");
    assert_eq!(err.exit_code(), 2);

    let mut obs_stdin = base_req(SIMPLE_SPEC, SIMPLE_OBS, trace);
    obs_stdin.obs_arg = "-".to_owned();
    let err = engine
        .run(&obs_stdin, &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect_err("OBS == '-' must fail");
    assert_eq!(err.exit_code(), 2);

    let mut two_traces_stdin = base_req(SIMPLE_SPEC, SIMPLE_OBS, trace);
    two_traces_stdin.traces = vec![
        TraceInput { name: "-".to_owned(), text: trace.to_owned() },
        TraceInput { name: "-".to_owned(), text: trace.to_owned() },
    ];
    let err = engine
        .run(&two_traces_stdin, &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect_err("two stdin traces must fail");
    assert_eq!(err.exit_code(), 2);
}

/// Oracle: [Q6], [Q7] — `outcome: "error"` is an immediate `OUTCOME_ERROR` violation with no
/// certificate obligation; `outcome: "rejected"` fails with `REJECTION_GUARD_TRUE` (certifiable)
/// or `REJECTED_RANK_INCREASED` (non-certifiable).
#[test]
fn outcome_error_and_rejected_semantics() {
    let engine = DefaultTraceRefineEngine;

    let err_trace = r#"{"steps":[{"state":{"state":"idle"}},{"outcome":"error","state":{"state":"idle"}}]}"#;
    let mut req = base_req(SIMPLE_SPEC, SIMPLE_OBS, err_trace);
    req.certificate_dir = Some(PathBuf::from("/tmp/certs"));
    let report = engine
        .run(&req, &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("outcome error must return report");
    assert_eq!(report.status, TraceRefineStatus::RefinementViolated);
    assert_eq!(report.exit_code, 1);
    assert_eq!(report.traces[0].reason_code, Some(ReasonCode::OutcomeError));
    assert_eq!(
        report.traces[0].certificate.as_ref().map(|c| c.status),
        Some(CertificateStatus::NotApplicable)
    );

    let rej_trace = r#"{"steps":[{"state":{"state":"idle"}},{"action":"start","outcome":"rejected","state":{"state":"idle"}}]}"#;
    let report = engine
        .run(&base_req(SIMPLE_SPEC, SIMPLE_OBS, rej_trace), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("false rejection must return report");
    assert_eq!(report.status, TraceRefineStatus::RefinementViolated);
    assert_eq!(report.exit_code, 1);
    assert_eq!(report.traces[0].reason_code, Some(ReasonCode::RejectionGuardTrue));
    assert!(ReasonCode::RejectionGuardTrue.is_certifiable());
}

/// Oracle: [Q5] — multi-trace precedence:
/// `INVALID_TRACE (5) > REJECTED (4) > REFINEMENT_VIOLATED (1) > PROPERTY_VIOLATED (1) > COVERAGE_INSUFFICIENT (3) > CONFORMS (0)`.
#[test]
fn multi_trace_precedence_invalid_beats_rejected_and_violated() {
    let engine = DefaultTraceRefineEngine;
    let mut req = base_req(
        SIMPLE_SPEC,
        SIMPLE_OBS,
        r#"{"steps":[{"state":{"state":"idle"}},{"action":"finish","state":{"state":"idle"}}]}"#,
    );
    req.traces.push(TraceInput {
        name: "bad.json".to_owned(),
        text: r#"{"steps":[{"state":{"state":"nope"}}]}"#.to_owned(),
    });
    req.certificate_dir = Some(PathBuf::from("/tmp/certs"));

    let report = engine
        .run(&req, &XryLoader::ok(), &FakeCertifier::reject(), &FakeSink::default())
        .expect("precedence run must return report");
    assert_eq!(report.status, TraceRefineStatus::InvalidTrace);
    assert_eq!(report.exit_code, 5);
}

/// Oracle: [Q9] — text and JSON formatters expose `xiryu-trace-refine/v1`, `[trace] Result:`,
/// compact single-line JSON (`--json`), and indented JSON (`--json-out`).
#[test]
fn format_text_and_render_json_contract() {
    let engine = DefaultTraceRefineEngine;
    let trace = r#"{"steps":[{"state":{"state":"idle"}},{"action":"start","state":{"state":"busy"}}]}"#;
    let report = engine
        .run(&base_req(SIMPLE_SPEC, SIMPLE_OBS, trace), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("trace must succeed");

    let text = engine.format_text_report(&report);
    assert!(text.contains("[trace] Result: CONFORMS"));
    assert!(text.contains("dynamic conformance, not a proof"));

    let compact = engine.render_json(&report, true);
    assert!(!compact.trim_end().contains('\n'));
    assert!(compact.contains(SCHEMA_VERSION));

    let indented = engine.render_json(&report, false);
    assert!(indented.contains("\n  \"schema\""));
    assert!(indented.contains(SCHEMA_VERSION));
}

/// Oracle: [Q9], `trace_refine.py:2850, 2882` — `distinct_abstract_transitions` and
/// `transitions_outside_reachable` count ONLY edges whose `certain_label` is `Some` and neither
/// `<stutter>` nor `<rejected>`, and `transition_coverage_ratio` is rounded to 4 decimals.
#[test]
fn transition_coverage_excludes_rejected_and_stutter_and_rounds_ratio() {
    let engine = DefaultTraceRefineEngine;
    // `start` takes idle -> busy, then `start` is rejected at busy -> busy (guard false),
    // then `finish` takes busy -> idle. Wait: to have both a rejected edge and a non-trivial
    // rounded ratio, use a 3-state spec (7 reachable transitions -> 1/7 = 0.1429).
    let spec = "\
mode bmc
steps 4
enum state = a | b | c
init state == a
action ab: state == a => next.state == b
action bc: state == b => next.state == c
action ca: state == c => next.state == a
action ba: state == b => next.state == a
action ac: state == a => next.state == c
action cb: state == c => next.state == b
action aa: state == a => next.state == a
forbid false
";
    let trace = r#"{"steps":[
      {"state":{"state":"a"}},
      {"action":"ab","state":{"state":"b"}},
      {"action":"ab","outcome":"rejected","state":{"state":"b"}}
    ]}"#;
    let report = engine
        .run(&base_req(spec, SIMPLE_OBS, trace), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("applied + rejected trace must conform");

    assert_eq!(report.status, TraceRefineStatus::Conforms);
    assert_eq!(report.coverage.rejected_steps, 1);
    assert_eq!(report.coverage.actions_rejected, vec!["ab"]);
    assert_eq!(report.coverage.distinct_abstract_transitions, 1);
    assert_eq!(report.coverage.transitions_outside_reachable, Some(0));
    assert_eq!(report.coverage.reachable_transitions, Some(7));
    assert_eq!(report.coverage.transitions_covered, Some(1));
    assert_eq!(report.coverage.transition_coverage_ratio, Some(0.1429));
}

/// Oracle: [Q9], `trace_refine.py:2844-2853, 2925-2934` — transitivity premise computes exact
/// `max_abstract_depth_upper_bound`, emits `UNCHECKED_START` + `depth_note` for `--no-check-init`,
/// and emits `BMC_BOUND_EXCEEDED` when `max_depth > spec.steps`.
#[test]
fn premises_depth_unchecked_start_and_bmc_bound_exceeded() {
    let engine = DefaultTraceRefineEngine;

    // 1. Failing trace with 0 conforming traces -> max_abstract_depth_upper_bound == 0.
    let fail_trace = r#"{"steps":[{"state":{"state":"idle"}},{"action":"finish","state":{"state":"idle"}}]}"#;
    let fail_report = engine
        .run(&base_req(SIMPLE_SPEC, SIMPLE_OBS, fail_trace), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("violated trace must return report");
    assert_eq!(fail_report.premises.max_abstract_depth_upper_bound, 0);
    assert_eq!(fail_report.premises.depth_note, None);

    // 2. `--no-check-init` sets `depth_note` and emits `UNCHECKED_START` warning.
    let no_init_trace = r#"{"steps":[{"state":{"state":"busy"}},{"action":"finish","state":{"state":"idle"}}]}"#;
    let mut no_init_req = base_req(SIMPLE_SPEC, SIMPLE_OBS, no_init_trace);
    no_init_req.check_init = false;
    let no_init_report = engine
        .run(&no_init_req, &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("--no-check-init trace must conform");
    assert_eq!(no_init_report.premises.max_abstract_depth_upper_bound, 1);
    assert!(no_init_report.premises.depth_note.as_deref().is_some_and(|n| n.contains("--no-check-init")));
    assert!(no_init_report.assurance_warnings.iter().any(|w| w.starts_with("UNCHECKED_START:")));

    // 3. `max_depth > spec.steps` (3 > 2) emits `BMC_BOUND_EXCEEDED`.
    let short_spec = "\
mode bmc
steps 2
enum state = idle | busy
init state == idle
action start: state == idle => next.state == busy
action finish: state == busy => next.state == idle
forbid false
";
    let long_trace = r#"{"steps":[
      {"state":{"state":"idle"}},
      {"action":"start","state":{"state":"busy"}},
      {"action":"finish","state":{"state":"idle"}},
      {"action":"start","state":{"state":"busy"}}
    ]}"#;
    let long_report = engine
        .run(&base_req(short_spec, SIMPLE_OBS, long_trace), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("long trace must conform");
    assert_eq!(long_report.premises.max_abstract_depth_upper_bound, 3);
    assert!(long_report.assurance_warnings.iter().any(|w| w.starts_with("BMC_BOUND_EXCEEDED:")));
}

/// Oracle: [Q9], `trace_refine.py:2024, 2036, 2257, 2974` — failing traces retain prefix `steps`
/// and `failing_prefix_length = failed_step + 1`; JSON omits `spec_domain` when `None` and omits
/// `property_warnings` on early-fail `REFINEMENT_VIOLATED` / `INVALID_TRACE` traces.
#[test]
fn failing_trace_prefix_and_json_key_omission_parity() {
    let engine = DefaultTraceRefineEngine;

    // `REFINEMENT_VIOLATED` at step 2 retains steps 0 and 1.
    let viol_trace = r#"{"steps":[
      {"state":{"state":"idle"}},
      {"action":"start","state":{"state":"busy"}},
      {"action":"start","state":{"state":"busy"}}
    ]}"#;
    let viol = engine
        .run(&base_req(SIMPLE_SPEC, SIMPLE_OBS, viol_trace), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("violation must return report");
    assert_eq!(viol.traces[0].status, TraceRefineStatus::RefinementViolated);
    assert_eq!(viol.traces[0].failed_step, Some(2));
    assert_eq!(viol.traces[0].failing_prefix_length, Some(3));
    assert_eq!(viol.traces[0].steps.len(), 2);
    let viol_json = engine.render_json(&viol, true);
    assert!(!viol_json.contains("\"spec_domain\""));
    assert!(!viol_json.contains("\"property_warnings\""));

    // `INVALID_TRACE` at step 2 retains steps 0 and 1.
    let inv_trace = r#"{"steps":[
      {"state":{"state":"idle"}},
      {"action":"start","state":{"state":"busy"}},
      {"state":{"state":"unknown"}}
    ]}"#;
    let inv = engine
        .run(&base_req(SIMPLE_SPEC, SIMPLE_OBS, inv_trace), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("invalid trace must return report");
    assert_eq!(inv.traces[0].status, TraceRefineStatus::InvalidTrace);
    assert_eq!(inv.traces[0].failed_step, Some(2));
    assert_eq!(inv.traces[0].failing_prefix_length, Some(3));
    assert_eq!(inv.traces[0].steps.len(), 2);
    let inv_json = engine.render_json(&inv, true);
    assert!(!inv_json.contains("\"spec_domain\""));
    assert!(!inv_json.contains("\"property_warnings\""));

    // Conforming trace includes `property_warnings` key even when empty.
    let ok_trace = r#"{"steps":[{"state":{"state":"idle"}},{"action":"start","state":{"state":"busy"}}]}"#;
    let ok = engine
        .run(&base_req(SIMPLE_SPEC, SIMPLE_OBS, ok_trace), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("conforming trace must return report");
    let ok_json = engine.render_json(&ok, true);
    assert!(!ok_json.contains("\"spec_domain\""));
    assert!(ok_json.contains("\"property_warnings\":[]"));
}

/// Oracle: [Q10], `trace_refine.py:1829, 1844-1927`, `tests/test_trace_refine_maps.py:818` —
/// `UNMAPPED_FIELD` populates `diagnostic.item` with the first unmapped JSON path; `MAP_NOT_TOTAL`
/// populates `diagnostic.item` with `"map <name>"` (never `None`).
#[test]
fn diagnostic_item_parity_for_unmapped_and_map_not_total() {
    let engine = DefaultTraceRefineEngine;

    // 1. UNMAPPED_FIELD -> first unmapped JSON path.
    let unm_trace = r#"{"steps":[{"state":{"state":"idle","extra":1,"other":2}}]}"#;
    let unm = engine
        .run(&base_req(SIMPLE_SPEC, SIMPLE_OBS, unm_trace), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("unmapped field must yield INVALID_TRACE");
    assert_eq!(unm.traces[0].reason_code, Some(ReasonCode::UnmappedField));
    assert_eq!(
        unm.traces[0].diagnostic.as_ref().and_then(|d| d.item.as_deref()),
        Some("$.extra")
    );

    // 2. Scalar MAP_NOT_TOTAL -> "map <label>".
    let bad_val = r#"{"steps":[{"state":{"state":"unknown"}}]}"#;
    let mnt = engine
        .run(&base_req(SIMPLE_SPEC, SIMPLE_OBS, bad_val), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("out-of-range value must yield INVALID_TRACE");
    assert_eq!(mnt.traces[0].reason_code, Some(ReasonCode::MapNotTotal));
    assert_eq!(
        mnt.traces[0].diagnostic.as_ref().and_then(|d| d.item.as_deref()),
        Some("map state")
    );

    // 3. Whole-map object(...) unexpected key -> "map <om.name>".
    let map_spec = "\
mode bmc
steps 2
map held : alice | bob -> bool = false
action take(u in held): not held[u] => next.held[u]
forbid false
";
    let map_obs = format!(
        "schema = \"{OBS_SCHEMA}\"\n[map]\nheld = 'object($.held, @, default = false)'\n"
    );
    let extra_key = r#"{"steps":[{"state":{"held":{"eve":true}}}]}"#;
    let om = engine
        .run(&base_req(map_spec, &map_obs, extra_key), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("unexpected key must yield INVALID_TRACE");
    assert_eq!(om.traces[0].reason_code, Some(ReasonCode::MapNotTotal));
    assert_eq!(
        om.traces[0].diagnostic.as_ref().and_then(|d| d.item.as_deref()),
        Some("map held")
    );
}

/// Oracle: [Q9], `tests/golden/spec_ir.golden.json` (`serial`, `violation`) — locks exact
/// `format_text_report` lines, exact `xiryu-trace-refine/v1` JSON prose & `0.0` float formatting,
/// omitted optional keys, early-fail `steps[]` shape, and AST conjunct rendering in
/// `near_miss.failing_effect` (never the action name).
#[test]
fn golden_text_json_and_near_miss_conjunct_parity() {
    let engine = DefaultTraceRefineEngine;

    // 1. Conforming text format parity.
    let ok_trace = r#"{"steps":[{"state":{"state":"idle"}},{"action":"start","state":{"state":"busy"}}]}"#;
    let ok = engine
        .run(&base_req(SIMPLE_SPEC, SIMPLE_OBS, ok_trace), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("conforming trace must succeed");
    let expected_text = "\
[trace] Result: CONFORMS\n\
[trace] Detail: trace refinement (1 trace; dynamic conformance, not a proof), check_init=true, hidden=-, ghosts=-, rank=false\n\
[trace] Action coverage: 1/2 (uncovered: finish), stutter_steps=0, abstract_transitions=1\n\
[trace] Transition coverage: 1/2 reachable abstract transitions (50.0%)\n\
[trace] Premise: not checked by trace refine: the spec's forbid/invariant carry over to the implementation only if `xiryu check` on this spec returns VERIFIED (refinement transitivity) (mode bmc, steps 4; refining traces take <= 1 abstract steps)\n\
[trace] trace.json: CONFORMS (2 steps)\n";
    assert_eq!(engine.format_text_report(&ok), expected_text);

    // 2. Violation JSON parity: `0.0` ratio, exact prose, omitted optional keys, early-fail step shape,
    //    and `near_miss.failing_effect` naming the failing AST conjunct (not the action name).
    let eff_spec = "\
mode bmc
steps 4
enum st = submitted | approved
var sod_ok
init st == submitted and not sod_ok
action approve: st == submitted => next.st == approved and next.sod_ok
forbid false
";
    let eff_obs = format!(
        "schema = \"{OBS_SCHEMA}\"\n[map]\nst = \"$.st\"\nsod_ok = \"$.sod_ok\"\n"
    );
    let eff_trace = r#"{"steps":[
      {"state":{"st":"submitted","sod_ok":false}},
      {"action":"approve","state":{"st":"approved","sod_ok":false}}
    ]}"#;
    let viol = engine
        .run(&base_req(eff_spec, &eff_obs, eff_trace), &XryLoader::ok(), &FakeCertifier::accept(0), &FakeSink::default())
        .expect("effect mismatch must return report");
    assert_eq!(viol.status, TraceRefineStatus::RefinementViolated);
    assert_eq!(viol.traces[0].reason_code, Some(ReasonCode::EffectMismatch));
    let nm = viol.traces[0]
        .diagnostic
        .as_ref()
        .and_then(|d| d.near_miss.as_ref())
        .expect("near_miss required on applied EFFECT_MISMATCH");
    assert_eq!(nm.action, "approve");
    assert_eq!(nm.failing_effect, vec!["next.sod_ok"]);
    assert_eq!(viol.var_order, vec!["st", "sod_ok"]);

    let j = engine.render_json(&viol, true);
    // `st` precedes `sod_ok` in `obs.order()` (reverse of alphabetical `BTreeMap` order).
    assert!(j.contains("\"observed\":{\"st\":\"approved\",\"sod_ok\":false}"));
    assert!(j.contains("\"prev_belief_sample\":[{\"st\":\"submitted\",\"sod_ok\":false}]"));
    assert!(j.contains("\"detail\":\"step 0 -> 1 does not match `approve` effect, auto-frame, or `trans`\""));
    assert!(!j.contains("\"var_order\""));
    assert!(j.contains("\"transition_coverage_ratio\":0.0"));
    assert!(j.contains("\"assurance\":\"dynamic conformance of the observed traces only; not a proof\""));
    assert!(j.contains("\"scope\":\"1 observed trace(s) (1 explained steps) through the obs.toml projection, not a proof about other runs\""));
    assert!(j.contains("\"unmodeled\":\"runs other than these traces, implementation state not read by obs.toml, interleavings between partitions, the spec's own properties (see premises)\""));
    assert!(j.contains("\"internal\":{\"action\":null}"));
    assert!(!j.contains("\"depth_note\""));
    assert!(!j.contains("\"certificate\""));
    assert!(!j.contains("\"explanation_sample\""));
    assert!(!j.contains("\"explained_belief_size\""));
    assert!(!j.contains("\"abstract\""));
    assert!(!j.contains("\"certain_label\""));
    assert!(!j.contains("\"property_warnings\""));
    assert!(!j.contains("\"spec_domain\""));
}
