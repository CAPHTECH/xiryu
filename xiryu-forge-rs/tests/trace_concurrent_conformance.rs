//! Persistent BoDD conformance tests for `trace_concurrent_spec::ConcurrentTraceEngine`
//! (Issue #457 Step 3/3: native Rust `xiryu trace refine --concurrent`).
//!
//! Every assertion cites its resolved Phase A decision (`[Q1]`..`[Q9]`), `trace_concurrent.py`,
//! or `tests/golden/spec_ir.golden.json`. In Phase A these tests compile cleanly against the
//! empty `todo!()` Hole stubs in `trace_concurrent_impl.rs` and run in Phase B.

use std::cell::{Cell, RefCell};
use std::path::{Path, PathBuf};

use xiryu_forge_rs::cnf::CompiledCnf;
use xiryu_forge_rs::conformance::Names;
use xiryu_forge_rs::trace_concurrent_impl::DefaultConcurrentTraceEngine;
use xiryu_forge_rs::trace_concurrent_spec::{
    CertificateStatus, ConcurrentCertResult, ConcurrentDispatch, ConcurrentError,
    ConcurrentKernelCertifier, ConcurrentReasonCode, ConcurrentReportSink, ConcurrentRequest,
    ConcurrentSatResult, ConcurrentSpecLoader, ConcurrentStatus, ConcurrentTraceEngine,
    FailedEvent, HistoryInput, LoadedConcurrentSpec, PendingCertificate, SeqNum,
    MAX_CERT_CLAUSES, MAX_CONCURRENCY, MAX_LIN_WORK, MAX_SUCCESSOR_ENUM, OBS_SCHEMA,
    SCHEMA_VERSION,
};
use xiryu_forge_rs::py_text::PyInt;
use xiryu_forge_rs::trace_json::PyVal;
use xiryu_forge_rs::xry_parser::parse_xry_spec_with_frames;

// ------------------------------------------------------------------ Fixtures

const COUNTER_SPEC: &str = "\
mode bmc
steps 6
int ctr 0..3
var closed

init ctr == 0 and not closed

action inc: not closed and ctr < 3 => next.ctr == ctr + 1
action close: not closed => next.closed

forbid closed and ctr > 3
";

const COUNTER_OBS: &str = "\
schema = \"xiryu-obs/v1\"
[map]
ctr = \"$.counter\"
closed = \"$.closed\"

[op.inc]
post = { ctr = \"$.response.value\" }
rejected = { closed = '$.response.error == \"closed\"' }

[op.close]
";

const COUNTER_OBS_PLAIN: &str = "\
schema = \"xiryu-obs/v1\"
[map]
ctr = \"$.counter\"
closed = \"$.closed\"
";

const GOOD_JSONL: &str = "\
{\"seq\": 0, \"state\": {\"counter\": 0, \"closed\": false}}
{\"id\": \"a\", \"action\": \"inc\", \"start_seq\": 1, \"end_seq\": 4, \"response\": {\"value\": 2}}
{\"id\": \"b\", \"action\": \"inc\", \"start_seq\": 2, \"end_seq\": 3, \"response\": {\"value\": 1}}
{\"seq\": 5, \"state\": {\"counter\": 2, \"closed\": false}}
{\"id\": \"c\", \"action\": \"close\", \"start_seq\": 6, \"end_seq\": 8}
{\"id\": \"d\", \"action\": \"inc\", \"start_seq\": 7, \"end_seq\": 9, \"outcome\": \"rejected\", \"response\": {\"error\": \"closed\"}}
{\"seq\": 10, \"state\": {\"counter\": 2, \"closed\": true}}
";

const LOST_JSONL: &str = "\
{\"seq\": 0, \"state\": {\"counter\": 0, \"closed\": false}}
{\"id\": \"a\", \"action\": \"inc\", \"start_seq\": 1, \"end_seq\": 4, \"response\": {\"value\": 1}}
{\"id\": \"b\", \"action\": \"inc\", \"start_seq\": 2, \"end_seq\": 3, \"response\": {\"value\": 1}}
{\"seq\": 5, \"state\": {\"counter\": 1, \"closed\": false}}
";

// ------------------------------------------------------------------ Test Doubles (Ports)

struct XryLoader {
    calls: Cell<usize>,
    override_err: Option<ConcurrentError>,
}

impl XryLoader {
    fn ok() -> Self {
        Self { calls: Cell::new(0), override_err: None }
    }

    fn err(e: ConcurrentError) -> Self {
        Self { calls: Cell::new(0), override_err: Some(e) }
    }
}

impl ConcurrentSpecLoader for XryLoader {
    fn load_spec(
        &self,
        spec_text: &str,
        _base_dir: Option<&Path>,
        _source_name: Option<&str>,
    ) -> Result<LoadedConcurrentSpec, ConcurrentError> {
        self.calls.set(self.calls.get() + 1);
        if let Some(e) = &self.override_err {
            return Err(e.clone());
        }
        let (spec, action_frames) =
            parse_xry_spec_with_frames(spec_text).map_err(ConcurrentError::Spec)?;
        let names = Names::xry(&spec);
        Ok(LoadedConcurrentSpec {
            spec,
            names,
            domain_expr_count: 0,
            action_frames,
        })
    }
}

/// Faithful test-only DPLL SAT solver with unit propagation over 1-indexed DIMACS clauses
/// (`assignment[v - 1]` is variable `v`). Never returns bogus all-false assignments.
fn solve_dpll(cnf: &CompiledCnf) -> ConcurrentSatResult {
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
        ConcurrentSatResult::Sat(assign.into_iter().map(|v| v.unwrap_or(false)).collect())
    } else {
        ConcurrentSatResult::Unsat
    }
}

/// Checks whether a candidate assignment satisfies every clause of `cnf`.
fn verifies_cnf(cnf: &CompiledCnf, assign: &[bool]) -> bool {
    if assign.len() < cnf.num_vars {
        return false;
    }
    cnf.clauses.iter().all(|clause| {
        clause.iter().any(|&lit| {
            let var = lit.unsigned_abs() as usize;
            var >= 1 && var <= assign.len() && assign[var - 1] == (lit > 0)
        })
    })
}

#[derive(Clone, Copy)]
enum SatMode {
    Solve,
    ForceUnsat,
    ForceInvertedSat,
}

struct FakeCertifier {
    sat_calls: RefCell<Vec<usize>>,
    unsat_calls: RefCell<Vec<usize>>,
    sat_mode: SatMode,
    /// Results popped sequentially per `certify_unsat` call; last entry repeats if exhausted.
    unsat_results: Vec<ConcurrentCertResult>,
}

impl FakeCertifier {
    fn accept() -> Self {
        Self::with_sat_mode(SatMode::Solve)
    }

    fn with_sat_mode(sat_mode: SatMode) -> Self {
        Self {
            sat_calls: RefCell::new(Vec::new()),
            unsat_calls: RefCell::new(Vec::new()),
            sat_mode,
            unsat_results: vec![ConcurrentCertResult::Accepted {
                cnf_bytes: b"p cnf 1 2\n1 0\n-1 0\n".to_vec(),
                drat_bytes: b"0\n".to_vec(),
            }],
        }
    }

    fn reject() -> Self {
        Self {
            sat_calls: RefCell::new(Vec::new()),
            unsat_calls: RefCell::new(Vec::new()),
            sat_mode: SatMode::Solve,
            unsat_results: vec![ConcurrentCertResult::Rejected {
                detail: "DRAT proof rejected by xiryu-kernel".to_owned(),
            }],
        }
    }

    fn accept_then_reject() -> Self {
        Self {
            sat_calls: RefCell::new(Vec::new()),
            unsat_calls: RefCell::new(Vec::new()),
            sat_mode: SatMode::Solve,
            unsat_results: vec![
                ConcurrentCertResult::Accepted {
                    cnf_bytes: b"p cnf 1 2\n1 0\n-1 0\n".to_vec(),
                    drat_bytes: b"0\n".to_vec(),
                },
                ConcurrentCertResult::Rejected {
                    detail: "second history DRAT proof rejected".to_owned(),
                },
            ],
        }
    }
}

impl ConcurrentKernelCertifier for FakeCertifier {
    fn check_sat(&self, cnf: &CompiledCnf) -> Result<ConcurrentSatResult, ConcurrentError> {
        self.sat_calls.borrow_mut().push(cnf.steps);
        match self.sat_mode {
            SatMode::Solve => Ok(solve_dpll(cnf)),
            SatMode::ForceUnsat => Ok(ConcurrentSatResult::Unsat),
            SatMode::ForceInvertedSat => Ok(match solve_dpll(cnf) {
                ConcurrentSatResult::Sat(model) => {
                    let flipped: Vec<bool> = model.into_iter().map(|b| !b).collect();
                    assert!(!verifies_cnf(cnf, &flipped));
                    ConcurrentSatResult::Sat(flipped)
                }
                ConcurrentSatResult::Unsat => {
                    panic!("expected shorter prefix to be SAT in ForceInvertedSat test")
                }
            }),
        }
    }

    fn certify_unsat(&self, cnf: &CompiledCnf) -> Result<ConcurrentCertResult, ConcurrentError> {
        // Verify the proof obligation CNF is genuinely UNSAT under DPLL when we are simulating acceptance.
        let idx = self.unsat_calls.borrow().len();
        self.unsat_calls.borrow_mut().push(cnf.steps);
        let res = self
            .unsat_results
            .get(idx)
            .or_else(|| self.unsat_results.last())
            .cloned()
            .expect("unsat_results must be non-empty");
        if matches!(res, ConcurrentCertResult::Accepted { .. }) {
            assert_eq!(
                solve_dpll(cnf),
                ConcurrentSatResult::Unsat,
                "certify_unsat received a SAT CNF for failing prefix"
            );
        }
        Ok(res)
    }
}

#[derive(Default)]
struct FakeSink {
    check_calls: Cell<usize>,
    batch_calls: Cell<usize>,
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

impl ConcurrentReportSink for FakeSink {
    fn check_output_path(
        &self,
        json_out: Option<&str>,
        certificate_dir: Option<&Path>,
        inputs: &[&str],
    ) -> Result<(), ConcurrentError> {
        self.check_calls.set(self.check_calls.get() + 1);
        if let Some(m) = &self.reject_path {
            return Err(ConcurrentError::Error(m.clone()));
        }
        if let Some(out) = json_out.filter(|p| *p != "-") {
            if inputs.contains(&out) {
                return Err(ConcurrentError::Error(format!(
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
                            return Err(ConcurrentError::Error(format!(
                                "--json-out {out} would overwrite a certificate file in --emit-certificate {}",
                                dir.display()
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
    ) -> Result<(PathBuf, PathBuf), ConcurrentError> {
        self.certs_written.borrow_mut().push((out_dir.to_path_buf(), stem.to_owned()));
        Ok((
            out_dir.join(format!("{stem}.cnf")),
            out_dir.join(format!("{stem}.drat")),
        ))
    }

    fn write_certificates(
        &self,
        certs: &[PendingCertificate],
    ) -> Result<Vec<(PathBuf, PathBuf)>, ConcurrentError> {
        self.batch_calls.set(self.batch_calls.get() + 1);
        let mut out = Vec::with_capacity(certs.len());
        for cert in certs {
            out.push(self.write_certificate(
                &cert.out_dir,
                &cert.stem,
                &cert.cnf_bytes,
                &cert.drat_bytes,
            )?);
        }
        Ok(out)
    }

    fn write_json_file(&self, path: &str, payload: &str) -> Result<(), ConcurrentError> {
        self.json_written.borrow_mut().push((path.to_owned(), payload.to_owned()));
        Ok(())
    }

    fn write_stdout(&self, text: &str) -> Result<(), ConcurrentError> {
        self.stdout.borrow_mut().push_str(text);
        Ok(())
    }
}

fn req_with(spec: &str, obs: &str, histories: Vec<(&str, &str)>, jsonl: bool) -> ConcurrentRequest {
    ConcurrentRequest {
        spec_arg: "counter.xry".to_owned(),
        spec_text: spec.to_owned(),
        base_dir: None,
        source_name: None,
        obs_arg: "obs_counter.toml".to_owned(),
        obs_text: obs.to_owned(),
        histories: histories
            .into_iter()
            .map(|(n, t)| HistoryInput { name: n.to_owned(), text: t.to_owned() })
            .collect(),
        jsonl,
        json_out: None,
        check_init: true,
        require_action_coverage: false,
        certificate_dir: None,
        strict_obs: false,
        json_compact: false,
        work_budget: MAX_LIN_WORK,
        cert_clause_limit: MAX_CERT_CLAUSES,
    }
}

fn argv(items: &[&str]) -> Vec<String> {
    items.iter().map(|s| (*s).to_owned()).collect()
}

// ------------------------------------------------------------------ [Q2] CLI Dispatch & Argparse

#[test]
fn dispatch_concurrent_flags_and_conflicts() {
    // Oracle: [Q2], trace_refine.py:3128-3131, CPython 3.13 argparse rules.
    let engine = DefaultConcurrentTraceEngine;

    match engine.classify_dispatch(&argv(&[
        "--concurrent",
        "--jsonl",
        "counter.xry",
        "obs.toml",
        "h.jsonl",
    ])) {
        ConcurrentDispatch::Concurrent(args) => {
            assert!(args.concurrent);
            assert!(args.jsonl);
            assert_eq!(args.spec, "counter.xry");
            assert_eq!(args.obs, "obs.toml");
            assert_eq!(args.traces, vec!["h.jsonl"]);
        }
        other => panic!("expected Concurrent, got {other:?}"),
    }

    // Unique prefix abbreviation (`--con` matches `--concurrent`).
    assert!(matches!(
        engine.classify_dispatch(&argv(&["--con", "s.xry", "o.toml", "h.json"])),
        ConcurrentDispatch::Concurrent(_)
    ));

    // `--` stops option parsing so `--concurrent` becomes SPEC positional.
    match engine.classify_dispatch(&argv(&["--", "--concurrent", "o.toml", "h.json"])) {
        ConcurrentDispatch::Serial(args) => {
            assert!(!args.concurrent);
            assert_eq!(args.spec, "--concurrent");
        }
        other => panic!("expected Serial, got {other:?}"),
    }

    // `--concurrent` conflicts with `--domain` and `--check-properties` (exit 2).
    for flag_args in [
        vec!["--concurrent", "--domain", "state_machine", "s.xry", "o.toml", "h.json"],
        vec!["--concurrent", "--check-properties", "s.xry", "o.toml", "h.json"],
    ] {
        match engine.classify_dispatch(&argv(&flag_args)) {
            ConcurrentDispatch::Error(msg) => {
                assert!(
                    msg.contains("trace refine --concurrent does not support"),
                    "unexpected message: {msg}"
                );
            }
            other => panic!("expected Error for {flag_args:?}, got {other:?}"),
        }
    }

    // CPython 3.13 TRACE+ positional termination: post-option positional cannot resume TRACE+.
    assert!(matches!(
        engine.classify_dispatch(&argv(&["--concurrent", "s.xry", "o.toml", "h1.json", "--json", "h2.json"])),
        ConcurrentDispatch::Unrecognized(_)
    ));

    // Ambiguous prefix (`--js` matches `--jsonl`, `--json-out`, `--json`).
    assert!(matches!(
        engine.classify_dispatch(&argv(&["--js", "s.xry", "o.toml", "h.json"])),
        ConcurrentDispatch::Error(_)
    ));

    assert!(matches!(
        engine.classify_dispatch(&argv(&["--help"])),
        ConcurrentDispatch::Help
    ));
}

#[test]
fn run_checks_output_path_before_loading_spec_or_certifying() {
    // Oracle: [Q2], Postcondition on ConcurrentTraceEngine::run.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();
    let certifier = FakeCertifier::accept();
    let sink = FakeSink::rejecting("refusing to overwrite input file");
    let mut req = req_with(COUNTER_SPEC, COUNTER_OBS, vec![("h.jsonl", GOOD_JSONL)], true);
    req.json_out = Some("counter.xry".to_owned());

    let err = engine.run(&req, &loader, &certifier, &sink).unwrap_err();
    assert_eq!(err.exit_code(), 2);
    assert_eq!(sink.check_calls.get(), 1);
    assert_eq!(loader.calls.get(), 0, "load_spec must not run before check_output_path");
    assert!(certifier.unsat_calls.borrow().is_empty());
}

#[test]
fn run_rejects_empty_histories_and_invalid_stdin_targets() {
    // Oracle: [Q2], trace_refine.py:3132-3136, trace_concurrent.py:869.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();
    let certifier = FakeCertifier::accept();
    let sink = FakeSink::default();

    let empty = req_with(COUNTER_SPEC, COUNTER_OBS, vec![], false);
    assert_eq!(engine.run(&empty, &loader, &certifier, &sink).unwrap_err().exit_code(), 2);

    let mut stdin_spec = req_with(COUNTER_SPEC, COUNTER_OBS, vec![("h", GOOD_JSONL)], true);
    stdin_spec.spec_arg = "-".to_owned();
    assert_eq!(engine.run(&stdin_spec, &loader, &certifier, &sink).unwrap_err().exit_code(), 2);

    let mut stdin_obs = req_with(COUNTER_SPEC, COUNTER_OBS, vec![("h", GOOD_JSONL)], true);
    stdin_obs.obs_arg = "/dev/stdin".to_owned();
    assert_eq!(engine.run(&stdin_obs, &loader, &certifier, &sink).unwrap_err().exit_code(), 2);
}

// ------------------------------------------------------------------ [Q3]/[Q8]/[Q9] CONFORMS & Formatting

#[test]
fn linearizable_example_conforms_with_exact_golden_text_and_json_contract() {
    // Oracle: [Q3], [Q6], [Q8], [Q9], tests/golden/spec_ir.golden.json (`counter_linearizable`).
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();
    let certifier = FakeCertifier::accept();
    let sink = FakeSink::default();
    let req = req_with(
        COUNTER_SPEC,
        COUNTER_OBS,
        vec![("counter_linearizable.jsonl", GOOD_JSONL)],
        true,
    );

    let rep = engine.run(&req, &loader, &certifier, &sink).expect("expected CONFORMS");
    assert_eq!(rep.schema, SCHEMA_VERSION);
    assert_eq!(rep.mode, "concurrent");
    assert_eq!(rep.status, ConcurrentStatus::Conforms);
    assert_eq!(rep.exit_code, 0);
    assert_eq!(rep.linearizability.as_deref(), Some("linearized"));
    assert_eq!(rep.limits.max_concurrency, MAX_CONCURRENCY);
    assert_eq!(rep.limits.work_budget, MAX_LIN_WORK);
    assert_eq!(rep.limits.max_successor_assignments, MAX_SUCCESSOR_ENUM);
    assert!(certifier.sat_calls.borrow().is_empty());
    assert!(certifier.unsat_calls.borrow().is_empty());
    assert!(sink.certs_written.borrow().is_empty());

    let r = &rep.traces[0];
    assert_eq!(r.status, ConcurrentStatus::Conforms);
    assert!(r.linearized);
    assert_eq!(r.max_concurrency, 2);
    let ids: Vec<&str> = r
        .linearization
        .as_ref()
        .expect("witness required")
        .iter()
        .map(|o| o.id.as_str())
        .collect();
    assert_eq!(ids, vec!["b", "a", "c", "d"]);
    let ctrs: Vec<&PyVal> = r
        .linearization_states
        .as_ref()
        .expect("states required")
        .iter()
        .map(|s| &s["ctr"])
        .collect();
    let py_int = |v: i128| {
        if v == 0 {
            PyVal::Int(PyInt { neg: false, digits: String::new() })
        } else if v < 0 {
            PyVal::Int(PyInt { neg: true, digits: v.unsigned_abs().to_string() })
        } else {
            PyVal::Int(PyInt { neg: false, digits: v.to_string() })
        }
    };
    assert_eq!(
        ctrs,
        vec![
            &py_int(0),
            &py_int(1),
            &py_int(2),
            &py_int(2),
            &py_int(2),
        ]
    );
    assert!(r.replay.as_deref().unwrap().contains("independent replay"));
    assert_eq!(rep.coverage.actions_covered, vec!["inc", "close"]);
    assert_eq!(rep.coverage.actions_rejected, vec!["inc"]);
    assert_eq!(
        rep.coverage.overlapping_action_pairs,
        vec!["close || inc", "inc || inc"]
    );

    // Exact text golden parity (`tests/golden/spec_ir.golden.json`).
    let text = engine.format_text_report(&rep);
    let expected = concat!(
        "[trace] Result: CONFORMS (linearized)\n",
        "[trace] Detail: concurrent trace refinement (linearizability; 1 history; dynamic conformance, not a proof), check_init=true, hidden=-\n",
        "[trace] Action coverage: 2/2, applied=3, rejected=1\n",
        "[trace] Overlapping action pairs: close || inc, inc || inc\n",
        "[trace] Premise: not checked by trace refine: the spec's forbid/invariant carry over to the implementation only if `xiryu check` on this spec returns VERIFIED (refinement transitivity) (mode bmc, steps 6; linearizable histories apply <= 3 operations)\n",
        "[trace] counter_linearizable.jsonl: CONFORMS (linearized; 4 operations, 3 snapshots, max concurrency 2): b < a < c < d\n",
    );
    assert_eq!(text, expected);

    // Compact JSON is single-line and omits internal `var_order` and absent `certificate`.
    let compact = engine.render_json(&rep, true);
    assert_eq!(compact.lines().count(), 1);
    assert!(compact.contains("\"schema\":\"xiryu-trace-refine/v1\""));
    assert!(compact.contains("\"mode\":\"concurrent\""));
    assert!(compact.contains("\"linearizability\":\"linearized\""));
    assert!(!compact.contains("\"var_order\""));
    assert!(!compact.contains("\"certificate\""));
    // Indented JSON spans multiple lines.
    assert!(engine.render_json(&rep, false).contains("\n  \"schema\": \"xiryu-trace-refine/v1\""));
}

#[test]
fn lost_update_non_linearizable_matches_golden_text_and_certifies_unsat() {
    // Oracle: [Q3], [Q6], [Q7], [Q9], tests/golden/spec_ir.golden.json (`counter_lost_update`),
    // tests/test_trace_concurrent.py::CertificateTest::test_lost_update_certificate_is_kernel_checked_and_tamper_evident.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();
    let certifier = FakeCertifier::accept();
    let sink = FakeSink::default();
    let mut req = req_with(
        COUNTER_SPEC,
        COUNTER_OBS,
        vec![("counter_lost_update.jsonl", LOST_JSONL)],
        true,
    );
    req.certificate_dir = Some(PathBuf::from("/tmp/certs"));

    let rep = engine.run(&req, &loader, &certifier, &sink).expect("expected NON_LINEARIZABLE");
    assert_eq!(rep.status, ConcurrentStatus::NonLinearizable);
    assert_eq!(rep.exit_code, 1);
    assert_eq!(rep.linearizability, None);

    let r = &rep.traces[0];
    assert_eq!(r.reason_code, Some(ConcurrentReasonCode::NoLinearization));
    assert!(!r.linearized);
    assert!(r.linearization.is_none());
    assert!(r.linearization_states.is_none());
    assert!(r.replay.is_none());
    assert_eq!(r.failing_prefix_events, Some(2));
    assert!(matches!(
        &r.failed_event,
        Some(FailedEvent::Segment { first_seq, last_seq, .. })
            if *first_seq == SeqNum::from_u64(1) && *last_seq == SeqNum::from_u64(4)
    ));

    // Shorter prefix (1 event: initial snapshot) SAT-checked; failing prefix (2 events) certified UNSAT.
    assert_eq!(*certifier.sat_calls.borrow(), vec![0]);
    assert_eq!(*certifier.unsat_calls.borrow(), vec![2]);
    assert_eq!(sink.batch_calls.get(), 1);
    assert_eq!(
        *sink.certs_written.borrow(),
        vec![(PathBuf::from("/tmp/certs"), "trace0".to_owned())]
    );

    let cert = r.certificate.as_ref().expect("certificate info required");
    assert_eq!(cert.status, CertificateStatus::KernelAccepted);
    assert_eq!(cert.prefix_events, Some(2));
    let expected_cnf = PathBuf::from("/tmp/certs").join("trace0.cnf").to_string_lossy().into_owned();
    let expected_drat = PathBuf::from("/tmp/certs").join("trace0.drat").to_string_lossy().into_owned();
    assert_eq!(cert.cnf.as_deref(), Some(expected_cnf.as_str()));
    assert_eq!(cert.drat.as_deref(), Some(expected_drat.as_str()));
    assert!(cert
        .cross_check
        .as_deref()
        .unwrap()
        .contains("replays as a linearization"));

    // Verify exact golden prefix lines without certificate line first.
    let mut no_cert = rep.clone();
    no_cert.traces[0].certificate = None;
    let expected = concat!(
        "[trace] Result: NON_LINEARIZABLE\n",
        "[trace] Detail: concurrent trace refinement (linearizability; 1 history; dynamic conformance, not a proof), check_init=true, hidden=-\n",
        "[trace] Action coverage: 0/2 (uncovered: inc, close), applied=0, rejected=0\n",
        "[trace] Overlapping action pairs: none\n",
        "[trace] Premise: not checked by trace refine: the spec's forbid/invariant carry over to the implementation only if `xiryu check` on this spec returns VERIFIED (refinement transitivity) (mode bmc, steps 6; linearizable histories apply <= 0 operations)\n",
        "[trace] counter_lost_update.jsonl: NON_LINEARIZABLE (NO_LINEARIZATION) at segment seq 1..4: no order of the 2 operation(s) in this segment that respects real time is admissible for the spec (actions, outcomes and projected arguments/responses)\n",
        "[trace]   longest admissible prefix: a; not placeable after it: b\n",
    );
    assert_eq!(engine.format_text_report(&no_cert), expected);

    // With certificate, format_text_report appends the exact KERNEL_ACCEPTED path line.
    let with_cert = engine.format_text_report(&rep);
    let expected_cert_line = format!(
        "[trace]   certificate: KERNEL_ACCEPTED {expected_cnf} {expected_drat} (prefix of 2 events)\n"
    );
    assert!(with_cert.contains(&expected_cert_line));
}

#[test]
fn lost_update_seen_only_in_final_snapshot_fails_at_snapshot_and_certifies() {
    // Oracle: [Q6], [Q7], tests/test_trace_concurrent.py::test_lost_update_seen_only_in_the_final_snapshot.
    let h = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 4},
        {"id": "b", "action": "inc", "start_seq": 2, "end_seq": 3},
        {"seq": 5, "state": {"counter": 1, "closed": false}}
    ]}"#;
    let engine = DefaultConcurrentTraceEngine;
    let certifier = FakeCertifier::accept();
    let sink = FakeSink::default();
    let mut req = req_with(COUNTER_SPEC, COUNTER_OBS_PLAIN, vec![("h", h)], false);
    req.certificate_dir = Some(PathBuf::from("/tmp/certs"));

    let rep = engine.run(&req, &XryLoader::ok(), &certifier, &sink).unwrap();
    assert_eq!(rep.status, ConcurrentStatus::NonLinearizable);
    assert_eq!(rep.exit_code, 1);
    let r = &rep.traces[0];
    assert_eq!(r.failing_prefix_events, Some(3));
    assert!(matches!(
        &r.failed_event,
        Some(FailedEvent::Snapshot { seq, record: 3 }) if *seq == SeqNum::from_u64(5)
    ));
    assert_eq!(
        r.certificate.as_ref().unwrap().status,
        CertificateStatus::KernelAccepted
    );
    assert_eq!(r.certificate.as_ref().unwrap().prefix_events, Some(3));
}

// ------------------------------------------------------------------ [Q7] Kernel REJECTED & Path Honesty

#[test]
fn kernel_rejected_exits_4_and_writes_zero_certificates() {
    // Oracle: [Q3], [Q7] (native promotion of kernel REJECTED to exit 4 with 0 files written).
    let engine = DefaultConcurrentTraceEngine;
    let certifier = FakeCertifier::reject();
    let sink = FakeSink::default();
    let mut req = req_with(COUNTER_SPEC, COUNTER_OBS, vec![("lost.jsonl", LOST_JSONL)], true);
    req.certificate_dir = Some(PathBuf::from("/tmp/certs"));

    let rep = engine.run(&req, &XryLoader::ok(), &certifier, &sink).unwrap();
    assert_eq!(rep.status, ConcurrentStatus::Rejected);
    assert_eq!(rep.exit_code, 4);
    assert!(sink.certs_written.borrow().is_empty(), "must write 0 certs on kernel rejection");
    assert_eq!(sink.batch_calls.get(), 0, "must not call write_certificates on rejection");
    let cert = rep.traces[0].certificate.as_ref().unwrap();
    assert_eq!(cert.status, CertificateStatus::KernelRejected);
    assert!(cert.cnf.is_none());
    assert!(cert.drat.is_none());
}

#[test]
fn deferred_batch_withholds_paths_when_later_history_rejected() {
    // Oracle: [Q7] deferred all-or-nothing batch publication + path honesty.
    let engine = DefaultConcurrentTraceEngine;
    let certifier = FakeCertifier::accept_then_reject();
    let sink = FakeSink::default();
    let mut req = req_with(
        COUNTER_SPEC,
        COUNTER_OBS,
        vec![("h0.jsonl", LOST_JSONL), ("h1.jsonl", LOST_JSONL)],
        true,
    );
    req.certificate_dir = Some(PathBuf::from("/tmp/certs"));

    let rep = engine.run(&req, &XryLoader::ok(), &certifier, &sink).unwrap();
    assert_eq!(rep.status, ConcurrentStatus::Rejected);
    assert_eq!(rep.exit_code, 4);
    assert!(sink.certs_written.borrow().is_empty());
    assert_eq!(sink.batch_calls.get(), 0);

    let c0 = rep.traces[0].certificate.as_ref().unwrap();
    assert_eq!(c0.status, CertificateStatus::KernelAccepted);
    assert!(c0.cnf.is_none(), "accepted cert path must remain None when batch is withheld");
    assert!(c0.drat.is_none(), "accepted cert path must remain None when batch is withheld");
    assert!(c0.detail.is_some(), "withheld detail must be populated");

    let c1 = rep.traces[1].certificate.as_ref().unwrap();
    assert_eq!(c1.status, CertificateStatus::KernelRejected);
    assert!(c1.cnf.is_none());
    assert!(c1.drat.is_none());

    let text = engine.format_text_report(&rep);
    assert!(text.contains("[trace]   certificate: KERNEL_ACCEPTED ("));
    let expected_cnf = PathBuf::from("/tmp/certs").join("trace0.cnf").display().to_string();
    assert!(!text.contains(&expected_cnf));
}

#[test]
fn encoder_disagreement_on_shorter_prefix_exits_2_writing_no_certs() {
    // Oracle: [Q7] SAT cross-check failure / invalid replay -> exit 2, 0 files written.
    let engine = DefaultConcurrentTraceEngine;
    let sink = FakeSink::default();
    let mut req = req_with(COUNTER_SPEC, COUNTER_OBS, vec![("lost.jsonl", LOST_JSONL)], true);
    req.certificate_dir = Some(PathBuf::from("/tmp/certs"));

    let err_unsat = engine
        .run(&req, &XryLoader::ok(), &FakeCertifier::with_sat_mode(SatMode::ForceUnsat), &sink)
        .unwrap_err();
    assert_eq!(err_unsat.exit_code(), 2);
    assert!(sink.certs_written.borrow().is_empty());

    let err_bad_model = engine
        .run(
            &req,
            &XryLoader::ok(),
            &FakeCertifier::with_sat_mode(SatMode::ForceInvertedSat),
            &sink,
        )
        .unwrap_err();
    assert_eq!(err_bad_model.exit_code(), 2);
    assert!(sink.certs_written.borrow().is_empty());
}

// ------------------------------------------------------------------ [Q3]/[Q5]/[Q6] Semantics & Exit Codes

#[test]
fn outcome_error_init_violated_and_coverage_insufficient() {
    // Oracle: [Q3], [Q5], [Q7], tests/test_trace_concurrent.py.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();
    let sink = FakeSink::default();

    // OUTCOME_ERROR is REFINEMENT_VIOLATED (1) and NOT_APPLICABLE for certification.
    let err_hist = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 2, "outcome": "error"}
    ]}"#;
    let mut req = req_with(COUNTER_SPEC, COUNTER_OBS, vec![("e", err_hist)], false);
    req.certificate_dir = Some(PathBuf::from("/tmp/certs"));
    let rep = engine.run(&req, &loader, &FakeCertifier::accept(), &sink).unwrap();
    assert_eq!(rep.status, ConcurrentStatus::RefinementViolated);
    assert_eq!(rep.exit_code, 1);
    assert_eq!(rep.traces[0].reason_code, Some(ConcurrentReasonCode::OutcomeError));
    assert_eq!(
        rep.traces[0].certificate.as_ref().unwrap().status,
        CertificateStatus::NotApplicable
    );
    assert!(sink.certs_written.borrow().is_empty());

    // INIT_VIOLATED (1) with certifiable obligation (`n_events == 1` -> no shorter cross-check).
    let init_hist = r#"{"history": [{"seq": 0, "state": {"counter": 2, "closed": false}}]}"#;
    let mut req2 = req_with(COUNTER_SPEC, COUNTER_OBS, vec![("i", init_hist)], false);
    req2.certificate_dir = Some(PathBuf::from("/tmp/certs"));
    let certifier2 = FakeCertifier::accept();
    let rep2 = engine.run(&req2, &loader, &certifier2, &FakeSink::default()).unwrap();
    assert_eq!(rep2.status, ConcurrentStatus::RefinementViolated);
    assert_eq!(rep2.traces[0].reason_code, Some(ConcurrentReasonCode::InitViolated));
    assert!(certifier2.sat_calls.borrow().is_empty());
    assert_eq!(
        rep2.traces[0].certificate.as_ref().unwrap().cross_check.as_deref(),
        Some("none (the failing event is the first snapshot)")
    );

    // --no-check-init turns INIT_VIOLATED into CONFORMS with UNCHECKED_START warning.
    req2.check_init = false;
    req2.certificate_dir = None;
    let rep3 = engine.run(&req2, &loader, &FakeCertifier::accept(), &FakeSink::default()).unwrap();
    assert_eq!(rep3.status, ConcurrentStatus::Conforms);
    assert!(rep3.assurance_warnings.iter().any(|w| w.starts_with("UNCHECKED_START:")));

    // COVERAGE_INSUFFICIENT (3).
    let partial = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 2, "response": {"value": 1}}
    ]}"#;
    let mut req4 = req_with(COUNTER_SPEC, COUNTER_OBS, vec![("p", partial)], false);
    req4.require_action_coverage = true;
    let rep4 = engine.run(&req4, &loader, &FakeCertifier::accept(), &FakeSink::default()).unwrap();
    assert_eq!(rep4.status, ConcurrentStatus::CoverageInsufficient);
    assert_eq!(rep4.exit_code, 3);
    assert_eq!(rep4.linearizability.as_deref(), Some("linearized"));
    assert_eq!(rep4.coverage.actions_uncovered, vec!["close"]);
}

#[test]
fn real_time_order_rejection_hidden_state_and_bmc_warning() {
    // Oracle: [Q6], [Q8], tests/test_trace_concurrent.py::SemanticsTest.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();

    // Sequential out-of-order responses -> NON_LINEARIZABLE; overlapping -> CONFORMS (b < a).
    let seq = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 2, "response": {"value": 2}},
        {"id": "b", "action": "inc", "start_seq": 3, "end_seq": 4, "response": {"value": 1}}
    ]}"#;
    let par = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 3, "response": {"value": 2}},
        {"id": "b", "action": "inc", "start_seq": 2, "end_seq": 4, "response": {"value": 1}}
    ]}"#;
    let r_seq = engine
        .run(&req_with(COUNTER_SPEC, COUNTER_OBS, vec![("s", seq)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap();
    assert_eq!(r_seq.status, ConcurrentStatus::NonLinearizable);
    let r_par = engine
        .run(&req_with(COUNTER_SPEC, COUNTER_OBS, vec![("p", par)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap();
    assert_eq!(r_par.status, ConcurrentStatus::Conforms);
    let order: Vec<&str> = r_par.traces[0]
        .linearization
        .as_ref()
        .unwrap()
        .iter()
        .map(|o| o.id.as_str())
        .collect();
    assert_eq!(order, vec!["b", "a"]);

    // State change between snapshots without operations -> NON_LINEARIZABLE at snapshot.
    let gap = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"seq": 1, "state": {"counter": 1, "closed": false}}
    ]}"#;
    let r_gap = engine
        .run(&req_with(COUNTER_SPEC, COUNTER_OBS, vec![("g", gap)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap();
    assert_eq!(r_gap.status, ConcurrentStatus::NonLinearizable);
    assert!(matches!(
        &r_gap.traces[0].failed_event,
        Some(FailedEvent::Snapshot { seq, .. }) if *seq == SeqNum::from_u64(1)
    ));

    // Hidden state carried across segments.
    let h_spec = "\
mode bmc
steps 4
var armed
var fired
init not armed and not fired
action arm: not armed => next.armed
action fire: armed and not fired => next.fired
forbid false
";
    let h_obs = "schema = \"xiryu-obs/v1\"\nhidden = [\"armed\"]\n[map]\nfired = \"$.fired\"\n";
    let h_ok = r#"{"history": [
        {"seq": 0, "state": {"fired": false}},
        {"id": "x", "action": "arm", "start_seq": 1, "end_seq": 2},
        {"seq": 3, "state": {"fired": false}},
        {"id": "y", "action": "fire", "start_seq": 4, "end_seq": 5},
        {"seq": 6, "state": {"fired": true}}
    ]}"#;
    let r_hid = engine
        .run(&req_with(h_spec, h_obs, vec![("hid", h_ok)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap();
    assert_eq!(r_hid.status, ConcurrentStatus::Conforms);
    let armed: Vec<&PyVal> = r_hid.traces[0]
        .linearization_states
        .as_ref()
        .unwrap()
        .iter()
        .map(|s| &s["armed"])
        .collect();
    assert_eq!(armed, vec![&PyVal::Bool(false), &PyVal::Bool(true), &PyVal::Bool(true)]);

    // BMC_BOUND_EXCEEDED warning when applied ops > spec.steps.
    let short_spec = COUNTER_SPEC.replace("steps 6", "steps 2");
    let three_ops = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "o0", "action": "inc", "start_seq": 1, "end_seq": 2, "response": {"value": 1}},
        {"id": "o1", "action": "inc", "start_seq": 3, "end_seq": 4, "response": {"value": 2}},
        {"id": "o2", "action": "inc", "start_seq": 5, "end_seq": 6, "response": {"value": 3}}
    ]}"#;
    let r_bmc = engine
        .run(&req_with(&short_spec, COUNTER_OBS, vec![("b", three_ops)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap();
    assert_eq!(r_bmc.status, ConcurrentStatus::Conforms);
    assert!(r_bmc.assurance_warnings.iter().any(|w| w.starts_with("BMC_BOUND_EXCEEDED:")));
}

#[test]
fn invalid_trace_exit_5_and_precedence_over_rejected() {
    // Oracle: [Q3], [Q5], tests/test_trace_concurrent.py::ProjectionTest.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();

    let unmapped = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 2, "response": {"value": 1, "extra": 5}}
    ]}"#;
    let r_unm = engine
        .run(&req_with(COUNTER_SPEC, COUNTER_OBS, vec![("u", unmapped)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap();
    assert_eq!(r_unm.status, ConcurrentStatus::InvalidTrace);
    assert_eq!(r_unm.exit_code, 5);
    assert_eq!(r_unm.traces[0].reason_code, Some(ConcurrentReasonCode::UnmappedField));
    assert_eq!(
        r_unm.traces[0].diagnostic.as_ref().unwrap().item.as_deref(),
        Some("$.response.extra")
    );

    let out_of_domain = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 2, "response": {"value": 7}}
    ]}"#;
    let r_dom = engine
        .run(&req_with(COUNTER_SPEC, COUNTER_OBS, vec![("d", out_of_domain)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap();
    assert_eq!(r_dom.status, ConcurrentStatus::InvalidTrace);
    assert_eq!(r_dom.exit_code, 5);
    assert_eq!(r_dom.traces[0].reason_code, Some(ConcurrentReasonCode::MapNotTotal));
    assert_eq!(
        r_dom.traces[0].diagnostic.as_ref().unwrap().item.as_deref(),
        Some("operation 'a' [op.inc] post.ctr")
    );

    // Snapshot MAP_NOT_TOTAL and UNMAPPED_FIELD carry exact `diagnostic.item` ([Q5]).
    let snap_bad_dom = r#"{"history": [{"seq": 0, "state": {"counter": 9, "closed": false}}]}"#;
    let r_snap_dom = engine
        .run(&req_with(COUNTER_SPEC, COUNTER_OBS, vec![("sd", snap_bad_dom)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap();
    assert_eq!(r_snap_dom.status, ConcurrentStatus::InvalidTrace);
    assert_eq!(r_snap_dom.exit_code, 5);
    assert_eq!(r_snap_dom.traces[0].reason_code, Some(ConcurrentReasonCode::MapNotTotal));
    assert_eq!(
        r_snap_dom.traces[0].diagnostic.as_ref().unwrap().item.as_deref(),
        Some("map ctr")
    );

    let snap_unm = r#"{"history": [{"seq": 0, "state": {"counter": 0, "closed": false, "extra": 1}}]}"#;
    let r_snap_unm = engine
        .run(&req_with(COUNTER_SPEC, COUNTER_OBS, vec![("su", snap_unm)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap();
    assert_eq!(r_snap_unm.status, ConcurrentStatus::InvalidTrace);
    assert_eq!(r_snap_unm.exit_code, 5);
    assert_eq!(r_snap_unm.traces[0].reason_code, Some(ConcurrentReasonCode::UnmappedField));
    assert_eq!(
        r_snap_unm.traces[0].diagnostic.as_ref().unwrap().item.as_deref(),
        Some("$.extra")
    );

    // Precedence: INVALID_TRACE (5) beats REJECTED (4), and 0 certs are written.
    let sink = FakeSink::default();
    let mut req = req_with(
        COUNTER_SPEC,
        COUNTER_OBS,
        vec![("lost.jsonl", LOST_JSONL), ("unmapped.json", unmapped)],
        false,
    );
    // Use valid JSON wrapper for both.
    let lost_json = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 4, "response": {"value": 1}},
        {"id": "b", "action": "inc", "start_seq": 2, "end_seq": 3, "response": {"value": 1}},
        {"seq": 5, "state": {"counter": 1, "closed": false}}
    ]}"#;
    req.histories = vec![
        HistoryInput { name: "lost.json".to_owned(), text: lost_json.to_owned() },
        HistoryInput { name: "unmapped.json".to_owned(), text: unmapped.to_owned() },
    ];
    req.certificate_dir = Some(PathBuf::from("/tmp/certs"));
    let rep = engine.run(&req, &loader, &FakeCertifier::reject(), &sink).unwrap();
    assert_eq!(rep.status, ConcurrentStatus::InvalidTrace);
    assert_eq!(rep.exit_code, 5);
    assert!(sink.certs_written.borrow().is_empty());
}

// ------------------------------------------------------------------ [Q4]/[Q5]/[Q6] Fail-Closed Exit 2

#[test]
fn malformed_histories_and_strict_json_exit_2() {
    // Oracle: [Q4], tests/test_trace_concurrent.py::FailClosedTest::test_malformed_histories_exit_2.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();
    let cases = [
        // duplicate seq
        r#"{"history": [{"seq": 0, "state": {"counter": 0, "closed": false}}, {"id": "a", "action": "inc", "start_seq": 0, "end_seq": 2, "response": {"value": 1}}]}"#,
        // end <= start
        r#"{"history": [{"seq": 0, "state": {"counter": 0, "closed": false}}, {"id": "a", "action": "inc", "start_seq": 3, "end_seq": 2, "response": {"value": 1}}]}"#,
        // missing end_seq
        r#"{"history": [{"seq": 0, "state": {"counter": 0, "closed": false}}, {"action": "inc", "start_seq": 1}]}"#,
        // undeclared action
        r#"{"history": [{"seq": 0, "state": {"counter": 0, "closed": false}}, {"id": "a", "action": "dec", "start_seq": 1, "end_seq": 2}]}"#,
        // no snapshot
        r#"{"history": [{"id": "a", "action": "inc", "start_seq": 1, "end_seq": 2, "response": {"value": 1}}]}"#,
        // op before first snapshot
        r#"{"history": [{"id": "a", "action": "inc", "start_seq": 1, "end_seq": 2, "response": {"value": 1}}, {"seq": 3, "state": {"counter": 1, "closed": false}}]}"#,
        // non-quiescent snapshot
        r#"{"history": [{"seq": 0, "state": {"counter": 0, "closed": false}}, {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 3, "response": {"value": 1}}, {"seq": 2, "state": {"counter": 0, "closed": false}}]}"#,
        // unknown key on op
        r#"{"history": [{"seq": 0, "state": {"counter": 0, "closed": false}}, {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 2, "when": "x"}]}"#,
        // duplicate id
        r#"{"history": [{"seq": 0, "state": {"counter": 0, "closed": false}}, {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 2, "response": {"value": 1}}, {"id": "a", "action": "inc", "start_seq": 3, "end_seq": 4, "response": {"value": 2}}]}"#,
        // bool seq
        r#"{"history": [{"seq": true, "state": {"counter": 0, "closed": false}}]}"#,
        // float seq
        r#"{"history": [{"seq": 0.5, "state": {"counter": 0, "closed": false}}]}"#,
        // negative seq
        r#"{"history": [{"seq": -1, "state": {"counter": 0, "closed": false}}]}"#,
        // explicit null outcome
        r#"{"history": [{"seq": 0, "state": {"counter": 0, "closed": false}}, {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 2, "outcome": null}]}"#,
        // neither snapshot nor op
        r#"{"history": [{"seq": 0, "state": {"counter": 0, "closed": false}}, {"start_seq": 1, "end_seq": 2}]}"#,
        // serial trace input
        r#"{"steps": [{"state": {"counter": 0, "closed": false}}]}"#,
        // empty history
        r#"{"history": []}"#,
        // duplicate JSON key (strict_json)
        r#"{"history": [{"seq": 0, "seq": 1, "state": {"counter": 0, "closed": false}}]}"#,
        // NaN (strict_json)
        r#"{"history": [{"seq": 0, "state": {"counter": NaN, "closed": false}}]}"#,
    ];

    for (idx, body) in cases.iter().enumerate() {
        let req = req_with(COUNTER_SPEC, COUNTER_OBS, vec![("bad", body)], false);
        let err = match engine.run(&req, &loader, &FakeCertifier::accept(), &FakeSink::default()) {
            Err(e) => e,
            Ok(_) => panic!("case {idx} should fail with exit 2: {body}"),
        };
        assert_eq!(err.exit_code(), 2);
    }
}

#[test]
fn exceeding_max_concurrency_and_work_budget_exit_2() {
    // Oracle: [Q6], tests/test_trace_concurrent.py::test_concurrency_width_is_bounded / test_budget_overrun_is_no_verdict.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();

    let mut recs = vec![r#"{"seq": 0, "state": {"counter": 0, "closed": false}}"#.to_owned()];
    for i in 0..=MAX_CONCURRENCY {
        recs.push(format!(
            r#"{{"id": "o{i}", "action": "close", "start_seq": {}, "end_seq": {}}}"#,
            1 + i,
            1000 + i
        ));
    }
    let wide = format!(r#"{{"history": [{}]}}"#, recs.join(","));
    let err = engine
        .run(&req_with(COUNTER_SPEC, COUNTER_OBS_PLAIN, vec![("w", &wide)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap_err();
    assert_eq!(err.exit_code(), 2);
    assert!(err.message().contains("pending at once"));

    // Budget overrun.
    let mut brecs = vec![r#"{"seq": 0, "state": {"counter": 0, "closed": false}}"#.to_owned()];
    for i in 0..10 {
        brecs.push(format!(
            r#"{{"id": "o{i}", "action": "close", "start_seq": {}, "end_seq": {}}}"#,
            1 + i,
            100 + i
        ));
    }
    let busy = format!(r#"{{"history": [{}]}}"#, brecs.join(","));
    let mut req = req_with(COUNTER_SPEC, COUNTER_OBS_PLAIN, vec![("b", &busy)], false);
    req.work_budget = 50;
    let berr = engine.run(&req, &loader, &FakeCertifier::accept(), &FakeSink::default()).unwrap_err();
    assert_eq!(berr.exit_code(), 2);
    assert!(berr.message().contains("exceeded 50 steps"));
}

#[test]
fn invalid_obs_op_tables_missing_response_and_strict_obs_exit_2() {
    // Oracle: [Q5], tests/test_trace_concurrent.py::FailClosedTest / ProjectionTest.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();
    let base_hist = r#"{"history": [{"seq": 0, "state": {"counter": 0, "closed": false}}]}"#;

    for bad_obs in [
        format!("partition_by = \"$.id\"\n{COUNTER_OBS_PLAIN}"),
        format!("rank = \"0\"\n{COUNTER_OBS_PLAIN}"),
        format!("{COUNTER_OBS_PLAIN}[ghost.g]\ntype = \"bool\"\ninit = \"false\"\nnext = \"false\"\n"),
        format!("{COUNTER_OBS_PLAIN}[op.dec]\n"),
        format!("{COUNTER_OBS_PLAIN}[op.inc]\nresult = {{}}\n"),
    ] {
        let req = req_with(COUNTER_SPEC, &bad_obs, vec![("h", base_hist)], false);
        assert_eq!(
            engine.run(&req, &loader, &FakeCertifier::accept(), &FakeSink::default()).unwrap_err().exit_code(),
            2
        );
    }

    // Missing response body referenced by `[op.inc].post` is exit 2 (`undefined`).
    let no_resp = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 2}
    ]}"#;
    let err = engine
        .run(&req_with(COUNTER_SPEC, COUNTER_OBS, vec![("h", no_resp)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap_err();
    assert_eq!(err.exit_code(), 2);
    assert!(err.message().contains("undefined"));

    // Dynamic EXCESSIVE_IGNORE under --strict-obs fails with exit 2 and writes 0 certificates.
    let obs_ign = format!("{COUNTER_OBS_PLAIN}[op.inc]\nignore = [\"$.response\"]\n");
    let ign_hist = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 2, "response": {"value": 1, "x": 1, "y": 2, "z": 3}}
    ]}"#;
    let mut req_ign = req_with(COUNTER_SPEC, &obs_ign, vec![("h", ign_hist)], false);
    req_ign.strict_obs = true;
    req_ign.certificate_dir = Some(PathBuf::from("/tmp/certs"));
    let sink = FakeSink::default();
    let e_ign = engine.run(&req_ign, &loader, &FakeCertifier::accept(), &sink).unwrap_err();
    assert_eq!(e_ign.exit_code(), 2);
    assert!(e_ign.message().contains("EXCESSIVE_IGNORE"));
    assert!(sink.certs_written.borrow().is_empty());
}

#[test]
fn loader_error_variant_tags_and_exit_code_2() {
    // Oracle: [Q3], ConcurrentError contract.
    let engine = DefaultConcurrentTraceEngine;
    let req = req_with(COUNTER_SPEC, COUNTER_OBS, vec![("h", GOOD_JSONL)], true);
    let err = engine
        .run(
            &req,
            &XryLoader::err(ConcurrentError::Spec("bad spec".to_owned())),
            &FakeCertifier::accept(),
            &FakeSink::default(),
        )
        .unwrap_err();
    assert_eq!(err.exit_code(), 2);
    assert_eq!(err.tag(), "SPEC ERROR");
    assert_eq!(ConcurrentStatus::Rejected.exit_code(), 4);
    assert_eq!(OBS_SCHEMA, "xiryu-obs/v1");
}

#[test]
fn pre_projection_rejected_guard_and_zero_action_spec() {
    // Oracle: [Q5], [Q6], tests/test_trace_concurrent.py::SemanticsTest.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();

    // `pre` projection from arguments.
    let obs_pre = format!("{COUNTER_OBS_PLAIN}[op.inc]\npre = {{ ctr = \"$.args.expected\" }}\n");
    let both0 = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 3, "args": {"expected": 0}},
        {"id": "b", "action": "inc", "start_seq": 2, "end_seq": 4, "args": {"expected": 0}}
    ]}"#;
    let ok_pre = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 3, "args": {"expected": 1}},
        {"id": "b", "action": "inc", "start_seq": 2, "end_seq": 4, "args": {"expected": 0}}
    ]}"#;
    assert_eq!(
        engine.run(&req_with(COUNTER_SPEC, &obs_pre, vec![("b", both0)], false), &loader, &FakeCertifier::accept(), &FakeSink::default()).unwrap().status,
        ConcurrentStatus::NonLinearizable
    );
    let r_ok = engine
        .run(&req_with(COUNTER_SPEC, &obs_pre, vec![("o", ok_pre)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap();
    assert_eq!(r_ok.status, ConcurrentStatus::Conforms);
    let ids: Vec<&str> = r_ok.traces[0]
        .linearization
        .as_ref()
        .unwrap()
        .iter()
        .map(|o| o.id.as_str())
        .collect();
    assert_eq!(ids, vec!["b", "a"]);

    // Rejected op requires false guard and unchanged state.
    let rej_true = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "d", "action": "inc", "start_seq": 1, "end_seq": 2, "outcome": "rejected", "response": {"error": "closed"}}
    ]}"#;
    assert_eq!(
        engine.run(&req_with(COUNTER_SPEC, COUNTER_OBS, vec![("r", rej_true)], false), &loader, &FakeCertifier::accept(), &FakeSink::default()).unwrap().status,
        ConcurrentStatus::NonLinearizable
    );

    let rej_mut = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": true}},
        {"id": "d", "action": "inc", "start_seq": 1, "end_seq": 2, "outcome": "rejected", "response": {"error": "closed"}},
        {"seq": 3, "state": {"counter": 1, "closed": true}}
    ]}"#;
    let mut req_mut = req_with(COUNTER_SPEC, COUNTER_OBS, vec![("m", rej_mut)], false);
    req_mut.check_init = false;
    assert_eq!(
        engine.run(&req_mut, &loader, &FakeCertifier::accept(), &FakeSink::default()).unwrap().status,
        ConcurrentStatus::NonLinearizable
    );

    // Spec with zero actions is rejected with exit 2.
    let no_act = "mode bmc\nsteps 2\nvar x\ninit not x\ntrans next.x == x\nforbid false\n";
    let h0 = r#"{"history": [{"seq": 0, "state": {"counter": 0, "closed": false}}]}"#;
    let obs0 = "schema = \"xiryu-obs/v1\"\n[map]\nx = \"$.closed\"\n";
    let err = engine
        .run(&req_with(no_act, obs0, vec![("h", h0)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap_err();
    assert_eq!(err.exit_code(), 2);
}

#[test]
fn constant_op_projection_and_broad_ignore_audit_and_strict_obs() {
    // Oracle: [Q5], tests/test_trace_concurrent.py::test_constant_op_projection_is_audited_and_strict_rejects.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();
    let h = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 2}
    ]}"#;

    let obs_const = format!("{COUNTER_OBS_PLAIN}[op.inc]\npost = {{ ctr = \"1\" }}\n");
    let rep = engine
        .run(&req_with(COUNTER_SPEC, &obs_const, vec![("h", h)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap();
    assert!(rep
        .assurance_warnings
        .iter()
        .any(|w| w.contains("CONSTANT_PROJECTION")));
    let mut strict_req = req_with(COUNTER_SPEC, &obs_const, vec![("h", h)], false);
    strict_req.strict_obs = true;
    assert_eq!(
        engine.run(&strict_req, &loader, &FakeCertifier::accept(), &FakeSink::default()).unwrap_err().exit_code(),
        2
    );

    let obs_broad = format!("{COUNTER_OBS_PLAIN}[op.inc]\nignore = [\"$[*]\"]\n");
    let rep_b = engine
        .run(&req_with(COUNTER_SPEC, &obs_broad, vec![("h", h)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap();
    assert!(rep_b
        .assurance_warnings
        .iter()
        .any(|w| w.contains("BROAD_IGNORE")));
}

// ------------------------------------------------------------------ Codex #221 Regression Oracles

#[test]
fn unsupported_map_and_set_specs_exit_2() {
    // Oracle: [Q6] (Codex #221 Major #1), docs/trace-refinement.en.md:129, trace_refine.py:2690-2691.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();
    let h = r#"{"history": [{"seq": 0, "state": {"ok": false}}]}"#;
    let obs = "schema = \"xiryu-obs/v1\"\n[map]\nok = \"$.ok\"\n";

    let map_spec = "\
mode bmc
steps 2
enum key = a | b
var ok
map m : key -> bool = false
init not ok
action flip: not ok => next.ok
forbid false
";
    let err_map = engine
        .run(&req_with(map_spec, obs, vec![("h", h)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap_err();
    assert_eq!(err_map.exit_code(), 2);

    let set_spec = "\
mode bmc
steps 2
enum key = a | b
var ok
set s : key
init not ok
action flip: not ok => next.ok
forbid false
";
    let err_set = engine
        .run(&req_with(set_spec, obs, vec![("h", h)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap_err();
    assert_eq!(err_set.exit_code(), 2);
}

#[test]
fn explicit_self_assignments_stay_in_write_set_and_hit_successor_cap() {
    // Oracle: [Q6] (Codex #221 Major #2): 17 explicit `next.xN == xN` bool vars remain in the
    // declared write set (`ActionMetadata.frame` excludes them), so 2^17 = 131072 > 65536 exits 2.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();
    let decls: String = (0..17).map(|i| format!("var x{i}\n")).collect();
    let init_conj: String = (0..17).map(|i| format!("not x{i}")).collect::<Vec<_>>().join(" and ");
    let eff_conj: String = (0..17).map(|i| format!("next.x{i} == x{i}")).collect::<Vec<_>>().join(" and ");
    let spec = format!(
        "mode bmc\nsteps 2\n{decls}init {init_conj}\naction noop: true => {eff_conj}\nforbid false\n"
    );
    let obs_map: String = (0..17).map(|i| format!("x{i} = \"$.x{i}\"\n")).collect();
    let obs = format!("schema = \"xiryu-obs/v1\"\n[map]\n{obs_map}");
    let state_fields: String = (0..17).map(|i| format!("\"x{i}\": false")).collect::<Vec<_>>().join(", ");
    let h = format!(
        r#"{{"history": [{{"seq": 0, "state": {{{state_fields}}}}}, {{"id": "a", "action": "noop", "start_seq": 1, "end_seq": 2}}]}}"#
    );

    let err = engine
        .run(&req_with(&spec, &obs, vec![("h", &h)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap_err();
    assert_eq!(err.exit_code(), 2);
    assert!(
        err.message().contains("131072") && err.message().contains("65536"),
        "expected successor cap error mentioning 131072 > 65536, got: {}",
        err.message()
    );
}

#[test]
fn ignored_container_still_traverses_descendant_mappings() {
    // Oracle: [Q5] (Codex #221 Major #3): `ignore = ["$.obj"]` + `x = "$.obj.x"` on
    // `{"obj": {"x": false, "extra": 0}}` counts 1 read + 1 ignored (NOT 2 ignored), so
    // `--strict-obs` accepts the history as CONFORMS (0).
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();
    let spec = "mode bmc\nsteps 2\nvar x\ninit not x\naction flip: not x => next.x\nforbid false\n";
    let obs = "schema = \"xiryu-obs/v1\"\nignore = [\"$.obj\"]\n[map]\nx = \"$.obj.x\"\n";
    let h = r#"{"history": [{"seq": 0, "state": {"obj": {"x": false, "extra": 0}}}]}"#;
    let mut req = req_with(spec, obs, vec![("h", h)], false);
    req.strict_obs = true;

    let rep = engine
        .run(&req, &loader, &FakeCertifier::accept(), &FakeSink::default())
        .expect("1 read + 1 ignored must pass --strict-obs");
    assert_eq!(rep.status, ConcurrentStatus::Conforms);
    assert_eq!(rep.obs_audit.leaf_values.read, 1);
    assert_eq!(rep.obs_audit.leaf_values.ignored, 1);
    assert_eq!(rep.obs_audit.leaf_values.unmapped, 0);
}

#[test]
fn cert_clause_limit_enforced_for_snapshot_only_and_trailing_snapshots() {
    // Oracle: [Q7] (Codex #221 Major #4, Codex #228 Minor #2): `cert_clause_limit` is enforced
    // strictly past decl/rules/init clauses so snapshot-only and trailing-snapshot unit clauses
    // are genuinely gated, with exact off-by-one boundaries (`exact - 1` -> exit 2, `exact` -> OK).
    struct CountingCertifier {
        inner: FakeCertifier,
        last_unsat_clauses: Cell<usize>,
        last_sat_clauses: Cell<usize>,
    }
    impl ConcurrentKernelCertifier for CountingCertifier {
        fn check_sat(&self, cnf: &CompiledCnf) -> Result<ConcurrentSatResult, ConcurrentError> {
            self.last_sat_clauses.set(cnf.clauses.len());
            self.inner.check_sat(cnf)
        }
        fn certify_unsat(&self, cnf: &CompiledCnf) -> Result<ConcurrentCertResult, ConcurrentError> {
            self.last_unsat_clauses.set(cnf.clauses.len());
            self.inner.certify_unsat(cnf)
        }
    }

    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();

    // 1. Snapshot-only INIT_VIOLATED history (2 snapshot unit clauses: ctr==2, not closed).
    let snap_only = r#"{"history": [{"seq": 0, "state": {"counter": 2, "closed": false}}]}"#;
    let probe = CountingCertifier {
        inner: FakeCertifier::accept(),
        last_unsat_clauses: Cell::new(0),
        last_sat_clauses: Cell::new(0),
    };
    let mut req = req_with(COUNTER_SPEC, COUNTER_OBS, vec![("s", snap_only)], false);
    req.certificate_dir = Some(PathBuf::from("/tmp/certs"));
    let _ = engine.run(&req, &loader, &probe, &FakeSink::default()).unwrap();
    let n_snap = probe.last_unsat_clauses.get();
    assert!(n_snap >= 9, "expected decl(7)+init(>=1)+snap(2) clauses, got {n_snap}");

    // Cap at `n_snap - 1` clears decl+rules+init and trips on the snapshot unit clause.
    let sink_snap_over = FakeSink::default();
    req.cert_clause_limit = n_snap - 1;
    let err = engine
        .run(&req, &loader, &FakeCertifier::accept(), &sink_snap_over)
        .unwrap_err();
    assert_eq!(err.exit_code(), 2);
    assert!(err.message().contains("clauses"), "unexpected message: {}", err.message());
    assert!(sink_snap_over.certs_written.borrow().is_empty());

    // Exact boundary succeeds.
    req.cert_clause_limit = n_snap;
    let ok_snap = engine
        .run(&req, &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap();
    assert_eq!(
        ok_snap.traces[0].certificate.as_ref().unwrap().status,
        CertificateStatus::KernelAccepted
    );

    // 2. Trailing-snapshot NON_LINEARIZABLE history (final snapshot adds unit clauses after segment).
    let trailing = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 4},
        {"id": "b", "action": "inc", "start_seq": 2, "end_seq": 3},
        {"seq": 5, "state": {"counter": 1, "closed": false}}
    ]}"#;
    let probe2 = CountingCertifier {
        inner: FakeCertifier::accept(),
        last_unsat_clauses: Cell::new(0),
        last_sat_clauses: Cell::new(0),
    };
    let mut req2 = req_with(COUNTER_SPEC, COUNTER_OBS_PLAIN, vec![("t", trailing)], false);
    req2.certificate_dir = Some(PathBuf::from("/tmp/certs"));
    let _ = engine.run(&req2, &loader, &probe2, &FakeSink::default()).unwrap();
    let n_shorter = probe2.last_sat_clauses.get();
    let n_trailing = probe2.last_unsat_clauses.get();
    assert!(
        n_trailing > n_shorter,
        "trailing snapshot must add clauses ({n_trailing} <= {n_shorter})"
    );

    // Cap at `n_trailing - 1` allows the shorter prefix SAT cross-check and trips on the trailing snapshot.
    let sink_trail_over = FakeSink::default();
    req2.cert_clause_limit = n_trailing - 1;
    let err2 = engine
        .run(&req2, &loader, &FakeCertifier::accept(), &sink_trail_over)
        .unwrap_err();
    assert_eq!(err2.exit_code(), 2);
    assert!(err2.message().contains("clauses"), "unexpected message: {}", err2.message());
    assert!(sink_trail_over.certs_written.borrow().is_empty());

    // Exact boundary succeeds.
    req2.cert_clause_limit = n_trailing;
    let ok_trail = engine
        .run(&req2, &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap();
    assert_eq!(
        ok_trail.traces[0].certificate.as_ref().unwrap().status,
        CertificateStatus::KernelAccepted
    );
}

#[test]
fn ltl_fair_action_ref_is_allowed() {
    // Oracle: [Q6] (Codex #221 Minor #5), trace_refine.py:2738-2744.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();
    let spec = "\
mode ltl
steps 4
var x
init not x
action flip: not x => next.x
fair flip
eventually x
";
    let obs = "schema = \"xiryu-obs/v1\"\n[map]\nx = \"$.x\"\n";
    let h = r#"{"history": [
        {"seq": 0, "state": {"x": false}},
        {"id": "f", "action": "flip", "start_seq": 1, "end_seq": 2},
        {"seq": 3, "state": {"x": true}}
    ]}"#;

    let rep = engine
        .run(&req_with(spec, obs, vec![("h", h)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .expect("LTL `fair flip` must be allowed");
    assert_eq!(rep.status, ConcurrentStatus::Conforms);
}

#[test]
fn witness_selection_is_deterministic_for_overlapping_rejected_ops() {
    // Oracle: [Q6] (Codex #221 Minor #6): deterministic BFS ordering yields identical witnesses.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();
    let h = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": true}},
        {"id": "r1", "action": "inc", "start_seq": 1, "end_seq": 10, "outcome": "rejected", "response": {"error": "closed"}},
        {"id": "r2", "action": "inc", "start_seq": 2, "end_seq": 9, "outcome": "rejected", "response": {"error": "closed"}},
        {"id": "r3", "action": "inc", "start_seq": 3, "end_seq": 8, "outcome": "rejected", "response": {"error": "closed"}},
        {"seq": 11, "state": {"counter": 0, "closed": true}}
    ]}"#;
    let mut req = req_with(COUNTER_SPEC, COUNTER_OBS, vec![("h", h)], false);
    req.check_init = false;

    let mut first: Option<Vec<String>> = None;
    for _ in 0..20 {
        let rep = engine
            .run(&req, &loader, &FakeCertifier::accept(), &FakeSink::default())
            .unwrap();
        assert_eq!(rep.status, ConcurrentStatus::Conforms);
        let ids: Vec<String> = rep.traces[0]
            .linearization
            .as_ref()
            .unwrap()
            .iter()
            .map(|o| o.id.clone())
            .collect();
        match &first {
            None => first = Some(ids),
            Some(expected) => assert_eq!(&ids, expected, "witness order must be deterministic"),
        }
    }
}

#[test]
fn snapshot_unmapped_key_with_comma_preserves_structured_item() {
    // Oracle: [Q5] (Codex #221 Minor #7): structured first unmapped path instead of prose split.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();
    let h = r#"{"history": [{"seq": 0, "state": {"counter": 0, "closed": false, "x, y": 1}}]}"#;
    let rep = engine
        .run(&req_with(COUNTER_SPEC, COUNTER_OBS, vec![("h", h)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .unwrap();
    assert_eq!(rep.status, ConcurrentStatus::InvalidTrace);
    assert_eq!(rep.exit_code, 5);
    assert_eq!(rep.traces[0].reason_code, Some(ConcurrentReasonCode::UnmappedField));
    assert_eq!(
        rep.traces[0].diagnostic.as_ref().unwrap().item.as_deref(),
        Some("$[\"x, y\"]")
    );
}

#[test]
fn arbitrary_precision_seq_numbers_above_u64_max() {
    // Oracle: [Q4] (Codex #221 Minor #8), docs/trace-concurrent.en.md:22.
    let engine = DefaultConcurrentTraceEngine;
    let loader = XryLoader::ok();
    let h = r#"{"history": [
        {"seq": 0, "state": {"counter": 0, "closed": false}},
        {"id": "a", "action": "inc", "start_seq": 1, "end_seq": 18446744073709551616, "response": {"value": 1}},
        {"seq": 18446744073709551617, "state": {"counter": 1, "closed": false}}
    ]}"#;
    let rep = engine
        .run(&req_with(COUNTER_SPEC, COUNTER_OBS, vec![("h", h)], false), &loader, &FakeCertifier::accept(), &FakeSink::default())
        .expect("seq > u64::MAX must be accepted");
    assert_eq!(rep.status, ConcurrentStatus::Conforms);
    let lin = rep.traces[0].linearization.as_ref().unwrap();
    assert_eq!(lin[0].end_seq, SeqNum("18446744073709551616".to_owned()));
    let json = engine.render_json(&rep, true);
    assert!(json.contains("\"end_seq\":18446744073709551616"));
}
