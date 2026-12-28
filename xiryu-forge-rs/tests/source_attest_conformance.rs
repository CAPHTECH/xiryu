//! Persistent BoDD Phase A conformance suite for Issue #457 **Step 2/3**:
//! native Rust `xiryu trace attest`.
//!
//! Every assertion cites an explicit Oracle in `xiryu-forge/source_attest.py`,
//! `xiryu-forge/delegate.py`, or `tests/test_source_attest.py`.
//!
//! Test fakes strictly emulate their Port contracts (canonical path normalization,
//! symlink/hardlink checks, real `parse_xry_spec` + `annotations::read_xry_annotations`,
//! strict JSON key order assertions, and call-order recording).

use std::cell::{Cell, RefCell};
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Component, Path, PathBuf};

use xiryu_forge_rs::annotations::{read_xry_annotations, SpecAnnotations};
use xiryu_forge_rs::conformance::Names;
use xiryu_forge_rs::json::{parse_json, Json};
use xiryu_forge_rs::source_attest_impl::DefaultSourceAttestEngine;
use xiryu_forge_rs::source_attest_spec::{
    ActionAttestStatus, ActionReason, AttestError, AttestReason, AttestRequest, AttestSink,
    AttestStatus, CliArgs, CoverageReader, DispatchDecision, FileCoverage, FiredKind, LcovInput,
    LocationResult, ParsedTraceSummary, PathMap, RawStepSummary, SourceAttestEngine, SourceFs,
    SrcKind, StepObsCheck, TraceAttestReport, TraceObsCheck, TraceRefineCall, TraceRefinePort,
    LCOV_HITS_NOTE, MAX_LISTED_STEPS, SCHEMA_VERSION,
};
use xiryu_forge_rs::trace_json::PyVal;
use xiryu_forge_rs::trace_refine_spec::{
    CoverageReport, LeafCounts, LoadedSpec, ObsAudit, Outcome, PremisesReport, ReasonCode,
    StepInternal, StepRecord, TraceInput, TraceRefineReport, TraceRefineStatus, TraceResult,
    REJECTED_LABEL, STUTTER_LABEL, TRANS_LABEL,
};
use xiryu_forge_rs::xry_parser::{parse_xry_resolved, XryLine};

fn engine() -> DefaultSourceAttestEngine {
    DefaultSourceAttestEngine
}

fn s(v: &str) -> String {
    v.to_owned()
}

fn args(list: &[&str]) -> Vec<String> {
    list.iter().map(|x| (*x).to_owned()).collect()
}

// ------------------------------------------------------------------ Faithful fakes

/// Normalize a virtual POSIX path (collapses `.`, `..`, duplicate `/`).
fn norm_path(p: &Path) -> PathBuf {
    let mut parts: Vec<Component<'_>> = Vec::new();
    for c in p.components() {
        match c {
            Component::CurDir => {}
            Component::ParentDir => {
                if let Some(Component::Normal(_)) = parts.last() {
                    parts.pop();
                } else if !matches!(parts.last(), Some(Component::RootDir)) {
                    parts.push(c);
                }
            }
            other => parts.push(other),
        }
    }
    if parts.is_empty() {
        PathBuf::from(".")
    } else {
        parts.iter().collect()
    }
}

/// Faithful in-memory `SourceFs` supporting virtual root, symlinks, directories, files, and stdin.
#[derive(Default)]
struct FakeSourceFs {
    dirs: BTreeSet<PathBuf>,
    files: BTreeMap<PathBuf, Vec<u8>>,
    symlinks: BTreeMap<PathBuf, PathBuf>,
    hardlinks: BTreeMap<PathBuf, u64>, // path -> inode
    stdin: Option<String>,
    cwd: PathBuf,
    events: RefCell<Vec<String>>,
}

impl FakeSourceFs {
    fn clone_for_src_test(&self) -> Self {
        Self {
            dirs: self.dirs.clone(),
            files: self.files.clone(),
            symlinks: self.symlinks.clone(),
            hardlinks: self.hardlinks.clone(),
            stdin: self.stdin.clone(),
            cwd: self.cwd.clone(),
            events: RefCell::new(Vec::new()),
        }
    }

    fn new(cwd: &str) -> Self {
        let mut fs = Self {
            cwd: PathBuf::from(cwd),
            ..Self::default()
        };
        fs.dirs.insert(PathBuf::from(cwd));
        fs
    }

    fn add_file(&mut self, p: &str, content: &str) {
        let full = self.resolve_raw(Path::new(p));
        if let Some(parent) = full.parent() {
            self.add_all_parents(parent);
        }
        self.files.insert(full, content.as_bytes().to_vec());
    }

    fn add_bytes(&mut self, p: &str, content: Vec<u8>) {
        let full = self.resolve_raw(Path::new(p));
        if let Some(parent) = full.parent() {
            self.add_all_parents(parent);
        }
        self.files.insert(full, content);
    }

    fn add_symlink(&mut self, link: &str, target: &str) {
        let l = self.resolve_raw(Path::new(link));
        let t = self.resolve_raw(Path::new(target));
        self.symlinks.insert(l, t);
    }

    fn add_hardlink(&mut self, path_a: &str, path_b: &str, inode: u64) {
        let a = self.resolve_raw(Path::new(path_a));
        let b = self.resolve_raw(Path::new(path_b));
        self.hardlinks.insert(a, inode);
        self.hardlinks.insert(b, inode);
    }

    fn add_all_parents(&mut self, p: &Path) {
        let mut cur = p.to_path_buf();
        loop {
            self.dirs.insert(cur.clone());
            match cur.parent() {
                Some(parent) if parent != cur => cur = parent.to_path_buf(),
                _ => break,
            }
        }
    }

    fn resolve_raw(&self, p: &Path) -> PathBuf {
        if p.is_absolute() {
            norm_path(p)
        } else {
            norm_path(&self.cwd.join(p))
        }
    }

    fn canon_follow(&self, p: &Path) -> PathBuf {
        let mut cur = self.resolve_raw(p);
        for _ in 0..16 {
            if let Some(target) = self.symlinks.get(&cur) {
                cur = target.clone();
            } else {
                break;
            }
        }
        cur
    }
}

impl SourceFs for FakeSourceFs {
    fn is_dir(&self, path: &Path) -> bool {
        let key = self.canon_follow(path);
        self.dirs.contains(&key)
    }

    fn canonicalize(&self, path: &Path) -> Result<PathBuf, AttestError> {
        Ok(self.canon_follow(path))
    }

    fn read_bytes(&self, path: &Path) -> Result<Vec<u8>, AttestError> {
        self.events
            .borrow_mut()
            .push(format!("read:{}", path.display()));
        let key = self.canon_follow(path);
        self.files
            .get(&key)
            .cloned()
            .ok_or_else(|| AttestError::new(format!("No such file: {}", path.display())))
    }

    fn read_stdin_utf8(&self, what: &str) -> Result<String, AttestError> {
        self.events.borrow_mut().push(format!("stdin:{what}"));
        self.stdin
            .clone()
            .ok_or_else(|| AttestError::new(format!("cannot read {what} from stdin")))
    }

    fn include_base(&self, spec_path: &Path) -> (Option<PathBuf>, Option<String>) {
        let full = self.resolve_raw(spec_path);
        let base = full.parent().map(Path::to_path_buf);
        let name = spec_path.file_name().map(|n| n.to_string_lossy().into_owned());
        (base, name)
    }
}

/// Faithful in-memory `CoverageReader`.
#[derive(Default)]
struct FakeCoverageReader {
    files: BTreeMap<String, String>,
    stdin: Option<String>,
}

impl CoverageReader for FakeCoverageReader {
    fn read_lcov(&self, arg: &str) -> Result<LcovInput, AttestError> {
        if arg == "-" {
            let text = self
                .stdin
                .clone()
                .ok_or_else(|| AttestError::new("cannot read lcov from stdin"))?;
            return Ok(LcovInput {
                name: s("<stdin>"),
                text,
            });
        }
        let text = self
            .files
            .get(arg)
            .cloned()
            .ok_or_else(|| AttestError::new(format!("cannot read lcov {arg}: No such file")))?;
        Ok(LcovInput {
            name: arg.to_owned(),
            text,
        })
    }
}

/// Faithful in-memory `AttestSink` enforcing `keep_inputs` (literal `"-"` stdout only,
/// normalized paths, symlinks, hardlinks) and recording call order.
struct FakeAttestSink {
    cwd: PathBuf,
    symlinks: BTreeMap<PathBuf, PathBuf>,
    hardlinks: BTreeMap<PathBuf, u64>,
    existing_inputs: BTreeSet<PathBuf>,
    check_calls: Cell<usize>,
    written: RefCell<BTreeMap<String, String>>,
    stdout: RefCell<String>,
    events: RefCell<Vec<String>>,
}

impl FakeAttestSink {
    fn new(cwd: &str) -> Self {
        Self {
            cwd: PathBuf::from(cwd),
            symlinks: BTreeMap::new(),
            hardlinks: BTreeMap::new(),
            existing_inputs: BTreeSet::new(),
            check_calls: Cell::new(0),
            written: RefCell::new(BTreeMap::new()),
            stdout: RefCell::new(String::new()),
            events: RefCell::new(Vec::new()),
        }
    }

    fn identity(&self, raw: &str) -> (PathBuf, Option<u64>) {
        let p = Path::new(raw);
        let mut cur = if p.is_absolute() {
            norm_path(p)
        } else {
            norm_path(&self.cwd.join(p))
        };
        for _ in 0..16 {
            if let Some(t) = self.symlinks.get(&cur) {
                cur = t.clone();
            } else {
                break;
            }
        }
        let ino = self.hardlinks.get(&cur).copied();
        (cur, ino)
    }

    fn with_input(mut self, p: &str) -> Self {
        let (canon, _) = self.identity(p);
        self.existing_inputs.insert(canon);
        self
    }

    fn with_fs_links(mut self, fs: &FakeSourceFs) -> Self {
        self.symlinks = fs.symlinks.clone();
        self.hardlinks = fs.hardlinks.clone();
        for k in fs.files.keys() {
            self.existing_inputs.insert(k.clone());
        }
        self
    }
}

impl AttestSink for FakeAttestSink {
    fn check_output_path(&self, json_out: Option<&str>, inputs: &[&str]) -> Result<(), AttestError> {
        self.check_calls.set(self.check_calls.get() + 1);
        self.events.borrow_mut().push(format!(
            "check_output_path:{}",
            json_out.unwrap_or("<none>")
        ));
        let Some(out) = json_out else {
            return Ok(());
        };
        // ONLY literal "-" is stdout; "./-", "./-/", "-/" are filesystem paths!
        if out == "-" {
            return Ok(());
        }
        let (out_canon, out_ino) = self.identity(out);
        for inp in inputs {
            if *inp == "-" {
                continue;
            }
            let (in_canon, in_ino) = self.identity(inp);
            if out_canon == in_canon || (out_ino.is_some() && out_ino == in_ino) {
                return Err(AttestError::new(format!(
                    "--json-out would overwrite the input {inp}"
                )));
            }
        }
        Ok(())
    }

    fn write_json_file(&self, path: &str, payload: &str) -> Result<(), AttestError> {
        self.events.borrow_mut().push(format!("write:{path}"));
        self.written
            .borrow_mut()
            .insert(path.to_owned(), payload.to_owned());
        Ok(())
    }

    fn write_stdout(&self, text: &str) -> Result<(), AttestError> {
        self.events.borrow_mut().push(s("stdout"));
        self.stdout.borrow_mut().push_str(text);
        Ok(())
    }
}

/// Faithful fake `TraceRefinePort` backed by real `parse_xry_spec` + `read_xry_annotations`,
/// returning scenario-defined `TraceRefineReport`s and tracking call count/inputs for
/// recomputation-equality and tampering tests.
struct FakeRefinePort {
    first_report: TraceRefineReport,
    second_report: Option<TraceRefineReport>,
    parsed_traces: Vec<ParsedTraceSummary>,
    calls: RefCell<Vec<TraceRefineCall>>,
    events: RefCell<Vec<String>>,
    /// If true, returns `first_report` on call 1 and `second_report.unwrap_or(first)` on call 2.
    recompute_override: Option<Result<TraceRefineReport, AttestError>>,
    parse_error: Option<AttestError>,
    ann_error: Option<AttestError>,
}

impl FakeRefinePort {
    fn new(report: TraceRefineReport, parsed_traces: Vec<ParsedTraceSummary>) -> Self {
        Self {
            first_report: report,
            second_report: None,
            parsed_traces,
            calls: RefCell::new(Vec::new()),
            events: RefCell::new(Vec::new()),
            recompute_override: None,
            parse_error: None,
            ann_error: None,
        }
    }

    fn with_second_report(mut self, second: TraceRefineReport) -> Self {
        self.second_report = Some(second);
        self
    }

    fn with_parse_error(mut self, err: AttestError) -> Self {
        self.parse_error = Some(err);
        self
    }
}

impl TraceRefinePort for FakeRefinePort {
    fn load_spec(
        &self,
        spec_text: &str,
        _base_dir: Option<&Path>,
        source_name: Option<&str>,
    ) -> Result<LoadedSpec, AttestError> {
        self.events.borrow_mut().push(s("load_spec"));
        let xry_lines: Vec<XryLine<'_>> = spec_text
            .split('\n')
            .enumerate()
            .map(|(i, raw)| XryLine {
                text: raw.strip_suffix('\r').unwrap_or(raw),
                file: source_name,
                line_no: i + 1,
            })
            .collect();
        let spec = parse_xry_resolved(&xry_lines).map_err(AttestError::new)?;
        let names = Names::xry(&spec);
        Ok(LoadedSpec {
            spec,
            names,
            domain: None,
            domain_expr_count: 0,
        })
    }

    fn read_annotations(
        &self,
        spec: &LoadedSpec,
        spec_text: &str,
        base_dir: Option<&Path>,
        source_name: Option<&str>,
    ) -> Result<SpecAnnotations, AttestError> {
        self.events.borrow_mut().push(s("read_annotations"));
        if let Some(e) = &self.ann_error {
            return Err(e.clone());
        }
        read_xry_annotations(spec_text, base_dir, source_name, &spec.spec)
            .map_err(|e| AttestError::new(e.to_string()))
    }

    fn parse_input_traces(
        &self,
        _spec: &LoadedSpec,
        _obs_text: &str,
        _obs_name: &str,
        _traces: &[TraceInput],
        _jsonl: bool,
    ) -> Result<Vec<ParsedTraceSummary>, AttestError> {
        self.events.borrow_mut().push(s("parse_input_traces"));
        if let Some(e) = &self.parse_error {
            return Err(e.clone());
        }
        Ok(self.parsed_traces.clone())
    }

    fn refine(&self, call: &TraceRefineCall) -> Result<TraceRefineReport, AttestError> {
        let idx = self.calls.borrow().len();
        self.events.borrow_mut().push(format!("refine:{idx}"));
        self.calls.borrow_mut().push(call.clone());
        if idx == 0 {
            Ok(self.first_report.clone())
        } else if let Some(ov) = &self.recompute_override {
            ov.clone()
        } else {
            Ok(self
                .second_report
                .clone()
                .unwrap_or_else(|| self.first_report.clone()))
        }
    }
}

// ------------------------------------------------------------------ Fixture builders

fn make_step(
    index: usize,
    action_pub: Option<&str>,
    action_int: Option<&str>,
    outcome: Outcome,
    observed: BTreeMap<String, PyVal>,
    explanations_int: &[&str],
    certain_int: Option<&str>,
) -> StepRecord {
    StepRecord {
        index,
        action: action_pub.map(str::to_owned),
        outcome,
        observed,
        ghost: BTreeMap::new(),
        rank: None,
        belief_size: 1,
        explained_belief_size: 1,
        abstract_state: None,
        explanations: explanations_int.iter().map(|x| (*x).to_owned()).collect(),
        certain_label: certain_int.map(str::to_owned),
        internal: StepInternal {
            action: action_int.map(str::to_owned),
            explanations: explanations_int.iter().map(|x| (*x).to_owned()).collect(),
            certain_label: certain_int.map(str::to_owned),
        },
    }
}

fn obs_str(k: &str, v: &str) -> BTreeMap<String, PyVal> {
    let mut m = BTreeMap::new();
    m.insert(k.to_owned(), PyVal::Str(v.to_owned()));
    m
}

fn make_refine_report(
    status: TraceRefineStatus,
    check_init: bool,
    traces: Vec<TraceResult>,
) -> TraceRefineReport {
    TraceRefineReport {
        schema: s("xiryu-trace-refine/v1"),
        status,
        exit_code: status.exit_code(),
        assurance: s("dynamic conformance of the observed traces only; not a proof"),
        check_init,
        hidden: vec![],
        ghosts: vec![],
        rank: false,
        require_action_coverage: false,
        assurance_warnings: vec![],
        premises: PremisesReport {
            spec_mode: s("bmc"),
            spec_steps: 4,
            spec_properties: s("not checked by trace refine"),
            max_abstract_depth_upper_bound: 3,
            properties_checked_on_traces: false,
            depth_note: None,
        },
        obs_audit: ObsAudit {
            findings: vec![],
            leaf_values: LeafCounts::default(),
            strict: false,
        },
        partition_by: None,
        spec_domain: None,
        coverage: CoverageReport {
            actions_total: 3,
            actions_covered: vec![],
            actions_possibly_covered: vec![],
            actions_uncovered: vec![],
            stutter_steps: 0,
            rejected_steps: 0,
            actions_rejected: vec![],
            distinct_abstract_states: 1,
            distinct_abstract_transitions: 0,
            reachable_abstract_states: None,
            reachable_transitions: None,
            transitions_covered: None,
            transition_coverage_ratio: None,
            transitions_outside_reachable: None,
            reachable_transitions_note: s(""),
            counted_over: s(""),
        },
        traces,
        scope: s("1 observed trace(s)"),
        unmodeled: s("runs other than these traces"),
        var_order: vec![],
    }
}

fn make_conforms_trace(name: &str, steps: Vec<StepRecord>) -> TraceResult {
    TraceResult {
        trace: name.to_owned(),
        partition: None,
        status: TraceRefineStatus::Conforms,
        reason_code: None,
        failed_step: None,
        failing_prefix_length: None,
        diagnostic: None,
        property_warnings: vec![],
        certificate: None,
        steps,
    }
}

fn make_failing_trace(
    name: &str,
    status: TraceRefineStatus,
    reason: ReasonCode,
    failed_step: usize,
) -> TraceResult {
    TraceResult {
        trace: name.to_owned(),
        partition: None,
        status,
        reason_code: Some(reason),
        failed_step: Some(failed_step),
        failing_prefix_length: Some(failed_step + 1),
        diagnostic: None,
        property_warnings: vec![],
        certificate: None,
        steps: vec![],
    }
}

const SIMPLE_SPEC: &str = "\
mode bmc
steps 3
enum st = draft | submitted | done
init st == draft
#: src: svc.py#@submit
action submit: st == draft => next.st == submitted
#: src: svc.py#@fast
action fast_submit: st == draft => next.st == submitted
#: src: svc.py#fn:finish
action finish: st == submitted => next.st == done
forbid false
";

const SIMPLE_OBS: &str = "\
schema = \"xiryu-obs/v1\"
[map]
st = 'case { $.s == \"D\" -> draft; $.s == \"S\" -> submitted; $.s == \"F\" -> done }'
";

const SIMPLE_SRC: &str = "\
def submit(o):
    o[\"s\"] = \"S\"  # xiryu-anchor: submit


def fast_submit(o):
    o[\"s\"] = \"S\"  # xiryu-anchor: fast


def finish(o):
    o[\"s\"] = \"F\"
";

const SIMPLE_LCOV: &str = "\
TN:
SF:svc.py
FN:1,submit
FN:5,fast_submit
FN:9,finish
FNDA:1,submit
FNDA:0,fast_submit
FNDA:1,finish
FNF:3
FNH:2
DA:1,1
DA:2,1
DA:5,1
DA:6,0
DA:9,1
DA:10,1
LF:6
LH:5
end_of_record
";

fn simple_request(spec: &str, lcov: &str) -> AttestRequest {
    AttestRequest {
        spec_text: spec.to_owned(),
        obs_text: SIMPLE_OBS.to_owned(),
        traces: vec![TraceInput {
            name: s("t.json"),
            text: s("{}"),
        }],
        lcovs: vec![LcovInput {
            name: s("c.lcov"),
            text: lcov.to_owned(),
        }],
        base_dir: Some(PathBuf::from("/w")),
        source_name: Some(s("s.xry")),
        obs_name: s("obs.toml"),
        jsonl: false,
        check_init: true,
        src_root: Some(PathBuf::from("/w")),
        path_maps: vec![],
    }
}

fn simple_explicit_refine() -> (TraceRefineReport, Vec<ParsedTraceSummary>) {
    let steps = vec![
        make_step(0, None, None, Outcome::Applied, obs_str("st", "draft"), &[], None),
        make_step(
            1,
            Some("submit"),
            Some("submit"),
            Outcome::Applied,
            obs_str("st", "submitted"),
            &["submit"],
            Some("submit"),
        ),
        make_step(
            2,
            Some("finish"),
            Some("finish"),
            Outcome::Applied,
            obs_str("st", "done"),
            &["finish"],
            Some("finish"),
        ),
    ];
    let parsed = vec![ParsedTraceSummary {
        name: s("t.json"),
        steps: vec![
            RawStepSummary {
                action: None,
                outcome: Outcome::Applied,
            },
            RawStepSummary {
                action: Some(s("submit")),
                outcome: Outcome::Applied,
            },
            RawStepSummary {
                action: Some(s("finish")),
                outcome: Outcome::Applied,
            },
        ],
    }];
    let report = make_refine_report(
        TraceRefineStatus::Conforms,
        true,
        vec![make_conforms_trace("t.json", steps)],
    );
    (report, parsed)
}

fn simple_fs(src: &str) -> FakeSourceFs {
    let mut fs = FakeSourceFs::new("/w");
    fs.add_file("/w/svc.py", src);
    fs
}

fn json_keys_in_order(obj: &str) -> Vec<String> {
    // Parse top-level object keys in exact source order (Json uses BTreeMap or Vec).
    let mut keys = Vec::new();
    let mut depth = 0usize;
    let mut in_str = false;
    let mut escape = false;
    let mut cur = String::new();
    let mut after_key = false;
    for ch in obj.chars() {
        if in_str {
            if escape {
                cur.push(ch);
                escape = false;
            } else if ch == '\\' {
                escape = true;
            } else if ch == '"' {
                in_str = false;
                if depth == 1 && !after_key {
                    keys.push(std::mem::take(&mut cur));
                    after_key = true;
                } else {
                    cur.clear();
                }
            } else {
                cur.push(ch);
            }
            continue;
        }
        match ch {
            '"' => in_str = true,
            '{' => depth += 1,
            '}' => depth = depth.saturating_sub(1),
            '[' => depth += 1,
            ']' => depth = depth.saturating_sub(1),
            ',' if depth == 1 => after_key = false,
            _ => {}
        }
    }
    keys
}

// ================================================================== 1. CLI argparse parity

// Oracle: xiryu-forge/delegate.py:708-764 (`trace attest` subparser).
#[test]
fn cli_dispatch_full_options_and_defaults() {
    let e = engine();
    let got = e.classify_dispatch(&args(&[
        "order.xry",
        "obs.toml",
        "t1.json",
        "t2.json",
        "--lcov",
        "a.lcov",
        "--lcov=b.lcov",
        "--src-root",
        ".",
        "--path-map",
        "/srv=.",
        "--path-map=/app=/w",
        "--jsonl",
        "--no-check-init",
        "--json-out",
        "out.json",
        "--json",
    ]));
    assert_eq!(
        got,
        DispatchDecision::Run(CliArgs {
            spec: s("order.xry"),
            obs: s("obs.toml"),
            traces: args(&["t1.json", "t2.json"]),
            lcovs: args(&["a.lcov", "b.lcov"]),
            src_root: Some(s(".")),
            path_maps: args(&["/srv=.", "/app=/w"]),
            jsonl: true,
            check_init: false,
            json_out: Some(s("out.json")),
            json_compact: true,
        })
    );
}

// Oracle: delegate.py:708-764 & CPython 3.13 (bare `-h` / `--help`, `-hx`, `--help=x`, `--lcov` required).
#[test]
fn cli_dispatch_help_and_required_lcov() {
    let e = engine();
    assert_eq!(e.classify_dispatch(&args(&["-h"])), DispatchDecision::Help);
    assert_eq!(e.classify_dispatch(&args(&["--help"])), DispatchDecision::Help);
    // Codex #5: `-hx` triggers `-h` immediately in CPython 3.13 argparse (exit 0 / help).
    assert_eq!(e.classify_dispatch(&args(&["-hx"])), DispatchDecision::Help);
    // Codex #5: `--help=x` rejects explicit value (exit 2 / error).
    assert!(matches!(
        e.classify_dispatch(&args(&["--help=x"])),
        DispatchDecision::Error(ref m) if m.contains("ignored explicit argument")
    ));
    assert!(matches!(
        e.classify_dispatch(&args(&["order.xry", "obs.toml", "t.json"])),
        DispatchDecision::Error(ref m) if m.contains("--lcov")
    ));
}

// Oracle: CPython 3.13 argparse unique prefix abbreviations, ambiguity rejection,
// bare "-" option values, `--` separator, and TRACE+ termination.
#[test]
fn cli_dispatch_cpython313_argparse_edge_cases() {
    let e = engine();
    // Unique prefix abbreviations.
    assert!(matches!(
        e.classify_dispatch(&args(&[
            "s.xry", "o.toml", "t.json", "--lc", "-", "--src", ".", "--path", "/a=/b", "--no", "--json-o", "-"
        ])),
        DispatchDecision::Run(ref a)
            if a.lcovs == args(&["-"])
                && a.src_root == Some(s("."))
                && a.path_maps == args(&["/a=/b"])
                && !a.check_init
                && a.json_out == Some(s("-"))
                && !a.json_compact
    ));
    // Ambiguous `--j` / `--js` / `--json`? Note `--json` is exact match so it is NOT ambiguous!
    assert!(matches!(
        e.classify_dispatch(&args(&["s.xry", "o.toml", "t.json", "--lcov", "c.lcov", "--j"])),
        DispatchDecision::Error(_)
    ));
    assert!(matches!(
        e.classify_dispatch(&args(&["s.xry", "o.toml", "t.json", "--lcov", "c.lcov", "--json-"])),
        DispatchDecision::Error(_)
    ));
    // Exact `--json` succeeds.
    assert!(matches!(
        e.classify_dispatch(&args(&["s.xry", "o.toml", "t.json", "--lcov", "c.lcov", "--json"])),
        DispatchDecision::Run(ref a) if a.json_compact
    ));
    // CPython 3.13 TRACE+ termination: post-option positional cannot resume TRACE+.
    // Codex #5: payload MUST NOT duplicate the "unrecognized arguments: " prefix.
    assert_eq!(
        e.classify_dispatch(&args(&[
            "s.xry", "o.toml", "t1.json", "--lcov", "c.lcov", "--jsonl", "t2.json"
        ])),
        DispatchDecision::Unrecognized(s("t2.json"))
    );
    // Flags belonging to `trace refine` are rejected by `trace attest`.
    for bad in [
        "--domain",
        "--strict-obs",
        "--require-action-coverage",
        "--emit-certificate",
        "--check-properties",
        "--concurrent",
    ] {
        assert!(
            matches!(
                e.classify_dispatch(&args(&["s.xry", "o.toml", "t.json", "--lcov", "c.lcov", bad])),
                DispatchDecision::Unrecognized(_)
            ),
            "expected {bad} to be rejected"
        );
    }
    // `--` terminates option parsing.
    assert!(matches!(
        e.classify_dispatch(&args(&["--lcov", "c.lcov", "--", "--json", "o.toml", "t.json"])),
        DispatchDecision::Run(ref a) if a.spec == "--json" && !a.json_compact
    ));
}

// ================================================================== 2. LCOV parser

// Oracle: tests/test_source_attest.py::LcovParserTest::test_parses_lcov1_and_lcov2_records.
#[test]
fn lcov_parses_v1_and_v2_and_merges_duplicate_sf() {
    let text = concat!(
        "\u{feff}TN:t\r\nSF:a.py\r\nFN:1,3,f\r\nFNDA:2,f\r\nFNF:1\r\nFNH:1\r\n",
        "BRDA:2,0,0,-\r\nBRDA:2,e1,1,3\r\nBRF:2\r\nBRH:1\r\n",
        "DA:1,2,abcdEF==\r\nDA:2,0\r\nLF:2\r\nLH:1\r\nend_of_record\r\n",
        "VER:2\nSF:b.py\nFNL:0,4,6\nFNA:0,0,g\nFNF:1\nFNH:0\nDA:5,0\nMCDC:5,2,t,1,0,a\nend_of_record\n",
        "SF:a.py\nDA:2,5\nend_of_record\n"
    );
    let cov = engine().parse_lcov(text, "x").expect("valid lcov");
    assert_eq!(cov["a.py"].lines, BTreeMap::from([(1, 2), (2, 5)]));
    assert_eq!(cov["a.py"].functions["f"], BTreeSet::from([1]));
    assert_eq!(cov["a.py"].function_hits["f"], 2);
    assert!(cov["a.py"].referenced_lines.contains(&3)); // FN end line
    assert!(cov["a.py"].referenced_lines.contains(&2)); // BRDA line
    assert_eq!(cov["b.py"].functions["g"], BTreeSet::from([4]));
    assert_eq!(cov["b.py"].function_hits["g"], 0);
    assert!(cov["b.py"].referenced_lines.contains(&4)); // FNL start line (Codex #4)
    assert!(cov["b.py"].referenced_lines.contains(&6)); // FNL end line
    assert!(cov["b.py"].referenced_lines.contains(&5)); // MCDC line
    // Codex #4: FNL without any FNA still records its start line for stale-coverage checks.
    let fnl_orphan = "SF:c.py\nDA:1,1\nFNL:123,9999\nend_of_record\n";
    let cov_orphan = engine().parse_lcov(fnl_orphan, "orphan").expect("valid syntax");
    assert!(cov_orphan["c.py"].referenced_lines.contains(&9999));
}

// Oracle: tests/test_source_attest.py::LcovParserTest (VER, comments, commas in BRDA & FN).
#[test]
fn lcov_ver_comments_and_commas() {
    let e = engine();
    let t1 = "#written\nTN:t\nSF:a.py\nVER:abc123\n#inside\nDA:1,1\nLF:1\nLH:1\nend_of_record\n#tail\n";
    assert_eq!(e.parse_lcov(t1, "x").unwrap()["a.py"].lines[&1], 1);
    let t2 = "SF:a.py\nBRDA:3,0,(a, b) true,1\nBRF:1\nBRH:1\nend_of_record\n";
    assert!(e.parse_lcov(t2, "x").is_ok());
    let t3 = "SF:c.cpp\nFN:3,ns::f(int, int)\nFNDA:1,ns::f(int, int)\nend_of_record\n";
    assert_eq!(
        e.parse_lcov(t3, "x").unwrap()["c.cpp"].function_hits["ns::f(int, int)"],
        1
    );
}

// Oracle: [Q3] summing two 19-digit DA hit counts uses u128 without overflow.
#[test]
fn lcov_sums_19_digit_hits_without_overflow() {
    let text = concat!(
        "SF:a.py\nDA:1,9999999999999999999\nend_of_record\n",
        "SF:a.py\nDA:1,9999999999999999999\nend_of_record\n"
    );
    let cov = engine().parse_lcov(text, "big").unwrap();
    assert_eq!(cov["a.py"].lines[&1], 19_999_999_999_999_999_998u128);
}

// Oracle: tests/test_source_attest.py::LcovParserTest::test_malformed_inputs_fail_closed.
#[test]
fn lcov_malformed_inputs_fail_closed() {
    let e = engine();
    let huge = "1".repeat(5000);
    let huge_cnt = format!("SF:a.py\nDA:1,{huge}\nend_of_record\n");
    let huge_ln = format!("SF:a.py\nDA:{huge},1\nend_of_record\n");
    let cases: Vec<(&str, &str)> = vec![
        ("empty", ""),
        ("only TN", "TN:\n"),
        ("DA outside record", "DA:1,1\n"),
        ("truncated", "SF:a.py\nDA:1,1\n"),
        ("nested SF", "SF:a.py\nSF:b.py\nend_of_record\n"),
        ("unknown record", "SF:a.py\nXX:1\nend_of_record\n"),
        ("garbage line", "SF:a.py\nhello\nend_of_record\n"),
        ("stray end_of_record", "end_of_record\n"),
        ("line 0", "SF:a.py\nDA:0,1\nend_of_record\n"),
        ("negative hits", "SF:a.py\nDA:1,-1\nend_of_record\n"),
        ("float hits", "SF:a.py\nDA:1,1.0\nend_of_record\n"),
        ("missing hits", "SF:a.py\nDA:1\nend_of_record\n"),
        ("too many fields", "SF:a.py\nDA:1,1,x,y\nend_of_record\n"),
        ("LF mismatch", "SF:a.py\nDA:1,1\nLF:2\nLH:1\nend_of_record\n"),
        ("LH mismatch", "SF:a.py\nDA:1,0\nLF:1\nLH:1\nend_of_record\n"),
        ("duplicate LF", "SF:a.py\nDA:1,1\nLF:1\nLF:1\nend_of_record\n"),
        ("FNDA undeclared", "SF:a.py\nFNDA:1,f\nend_of_record\n"),
        ("FNF mismatch", "SF:a.py\nFN:1,f\nFNF:2\nend_of_record\n"),
        ("FNH mismatch", "SF:a.py\nFN:1,f\nFNDA:0,f\nFNH:1\nend_of_record\n"),
        ("FNA undeclared index", "SF:a.py\nFNA:0,1,f\nend_of_record\n"),
        ("duplicate FNL index", "SF:a.py\nFNL:0,1\nFNL:0,2\nend_of_record\n"),
        ("BRDA malformed", "SF:a.py\nBRDA:1,0,0\nend_of_record\n"),
        ("BRH > BRF", "SF:a.py\nBRF:1\nBRH:2\nend_of_record\n"),
        ("FNH > FNF with FNL", "SF:a.py\nFNL:0,1\nFNA:0,1,f\nFNF:1\nFNH:2\nend_of_record\n"),
        ("empty SF", "SF:\nend_of_record\n"),
        ("non-printable SF", "SF:a\x07.py\nend_of_record\n"),
        ("TN inside record", "SF:a.py\nTN:x\nend_of_record\n"),
        ("FN end before start", "SF:a.py\nFN:33,1,f\nend_of_record\n"),
        ("FNL end before start", "SF:a.py\nFNL:0,33,1\nend_of_record\n"),
        ("huge count", &huge_cnt),
        ("huge line", &huge_ln),
    ];
    for (label, text) in cases {
        assert!(
            e.parse_lcov(text, label).is_err(),
            "expected parse_lcov failure for case: {label}"
        );
    }
}

// ================================================================== 3. path_map & merge_coverage

// Oracle: tests/test_source_attest.py::LcovParserTest::test_path_map & source_attest.py:285-320.
#[test]
fn path_map_rules_and_merge_coverage() {
    let e = engine();
    let pm = |a: &str, b: &str| PathMap {
        from: s(a),
        to: s(b),
    };
    assert_eq!(e.apply_path_map("/app/x/y.py", &[pm("/app", "/w")]), "/w/x/y.py");
    assert_eq!(e.apply_path_map("/apple/y.py", &[pm("/app", "/w")]), "/apple/y.py");
    assert_eq!(e.apply_path_map("/app/y.py", &[pm("/", "/w/")]), "/w/app/y.py");
    assert_eq!(e.apply_path_map("rel/y.py", &[pm("/", "/w")]), "rel/y.py");
    // Exact match and trailing slashes.
    assert_eq!(e.apply_path_map("/app", &[pm("/app/", "/w")]), "/w");
    // First match wins.
    assert_eq!(
        e.apply_path_map("/app/x.py", &[pm("/app", "/first"), pm("/app", "/second")]),
        "/first/x.py"
    );
    // Malformed --path-map specs rejected.
    assert!(e.parse_path_map("noequals").is_err());
    assert!(e.parse_path_map("=to").is_err());
    assert!(e.parse_path_map("from=").is_err());

    // Relative SF without src_root fails closed.
    let fs = FakeSourceFs::new("/w");
    let mut rec = FileCoverage::default();
    rec.lines.insert(1, 3);
    let parsed = vec![(s("c.lcov"), BTreeMap::from([(s("app/a.py"), rec.clone())]))];
    assert!(e.merge_coverage(&parsed, None, &[], &fs).is_err());

    // Merging across multiple LCOVs sums hits after canonicalization (incl. `..` traversal).
    let mut rec2 = FileCoverage::default();
    rec2.lines.insert(1, 7);
    let parsed2 = vec![
        (s("c1.lcov"), BTreeMap::from([(s("/srv/app/../app/a.py"), rec)])),
        (s("c2.lcov"), BTreeMap::from([(s("app/a.py"), rec2)])),
    ];
    let merged = e
        .merge_coverage(&parsed2, Some(Path::new("/w")), &[pm("/srv", "/w")], &fs)
        .unwrap();
    assert_eq!(merged.len(), 1);
    assert_eq!(merged[Path::new("/w/app/a.py")].lines[&1], 10);
}

// ================================================================== 4. #: src: grammar

// Oracle: tests/test_source_attest.py::LcovParserTest::test_src_entry_forms.
#[test]
fn src_entry_valid_and_malformed_forms() {
    let e = engine();
    let l1 = e.parse_src_entry("a/b.py:12:3", "x").unwrap();
    assert_eq!((l1.kind, l1.line, l1.is_checked()), (SrcKind::Line, Some(12), true));
    let l2 = e.parse_src_entry("a/b.py#@x.y", "x").unwrap();
    assert_eq!((l2.kind, l2.name.as_deref()), (SrcKind::Anchor, Some("x.y")));
    let l3 = e.parse_src_entry("a/b.py#fn:C.m", "x").unwrap();
    assert_eq!((l3.kind, l3.name.as_deref()), (SrcKind::Function, Some("C.m")));
    let l4 = e.parse_src_entry("C:/w/b.py:7", "x").unwrap();
    assert_eq!((l4.path.as_deref(), l4.line), (Some("C:/w/b.py"), Some(7)));
    let l5 = e.parse_src_entry("https://h/x#L1", "x").unwrap();
    assert_eq!((l5.kind, l5.is_checked()), (SrcKind::Url, false));
    let l6 = e.parse_src_entry("a/b.py", "x").unwrap();
    assert_eq!((l6.kind, l6.is_checked()), (SrcKind::PathOnly, false));
    let l7 = e.parse_src_entry("C:/w/b.py", "x").unwrap();
    assert_eq!(l7.kind, SrcKind::PathOnly);

    let bad = [
        "a/b.py:21:",
        "a/b.py:",
        "a/b.py:1:2:3",
        "a/b:c.py",
        "C:/w/b.py:x",
        "a/b.py#L2",
        "a/b.py:2#@submit",
        "a/b.py#@1x",
        "a/b.py#fn:   ",
        "a/b.py:0",
        "a/b.py:\u{ff12}",
        "a/b.py:1000000000",
        ":1",
    ];
    for entry in bad {
        assert!(
            e.parse_src_entry(entry, "x").is_err(),
            "expected parse_src_entry error for {entry:?}"
        );
    }
}

// ================================================================== 5. Attestation verdicts

// Oracle: tests/test_source_attest.py::AttestSemanticsTest::test_explicit_action_is_attested.
#[test]
fn attest_explicit_actions_returns_attested_exit_0() {
    let fs = simple_fs(SIMPLE_SRC);
    let (ref_rep, parsed) = simple_explicit_refine();
    let port = FakeRefinePort::new(ref_rep, parsed);
    let rep = engine()
        .attest(&simple_request(SIMPLE_SPEC, SIMPLE_LCOV), &fs, &port)
        .unwrap();
    assert_eq!(rep.schema, SCHEMA_VERSION);
    assert_eq!(rep.status, AttestStatus::Attested);
    assert_eq!(rep.exit_code, 0);
    assert_eq!(rep.reason_code, None);
    assert_eq!(rep.unfired_actions, Some(vec![s("fast_submit")]));
    assert_eq!(rep.unattested_actions, Some(vec![]));
    assert!(rep.assurance.starts_with("dynamic evidence"));
    assert_eq!(rep.lcov.hits, LCOV_HITS_NOTE);
    // Recomputation called refine twice on CONFORMS.
    assert_eq!(port.calls.borrow().len(), 2);
}

// Oracle: tests/test_source_attest.py::AttestSemanticsTest::test_possible_explanation_must_be_attested_too.
#[test]
fn attest_possible_explanation_unexecuted_returns_exit_4() {
    let fs = simple_fs(SIMPLE_SRC);
    let steps = vec![
        make_step(0, None, None, Outcome::Applied, obs_str("st", "draft"), &[], None),
        make_step(
            1,
            None,
            None,
            Outcome::Applied,
            obs_str("st", "submitted"),
            &["fast_submit", "submit"],
            None,
        ),
        make_step(
            2,
            Some("finish"),
            Some("finish"),
            Outcome::Applied,
            obs_str("st", "done"),
            &["finish"],
            Some("finish"),
        ),
    ];
    let parsed = vec![ParsedTraceSummary {
        name: s("t.json"),
        steps: vec![
            RawStepSummary { action: None, outcome: Outcome::Applied },
            RawStepSummary { action: None, outcome: Outcome::Applied },
            RawStepSummary { action: Some(s("finish")), outcome: Outcome::Applied },
        ],
    }];
    let port = FakeRefinePort::new(
        make_refine_report(
            TraceRefineStatus::Conforms,
            true,
            vec![make_conforms_trace("t.json", steps)],
        ),
        parsed,
    );
    let rep = engine()
        .attest(&simple_request(SIMPLE_SPEC, SIMPLE_LCOV), &fs, &port)
        .unwrap();
    assert_eq!(rep.status, AttestStatus::UnattestedSourceExecution);
    assert_eq!(rep.reason_code, Some(AttestReason::UnattestedAction));
    assert_eq!(rep.exit_code, 4);
    assert!(rep.assurance.starts_with("no attestation"));
    assert_eq!(rep.unattested_actions, Some(vec![s("fast_submit")]));
    let acts = rep.actions.unwrap();
    let fast = acts.iter().find(|a| a.action == "fast_submit").unwrap();
    assert_eq!(fast.fired, FiredKind::Possible);
    assert_eq!(fast.status, ActionAttestStatus::Unattested);
    assert_eq!(fast.reason_code, Some(ActionReason::SrcNotExecuted));
    assert_eq!(fast.locations[0].result, LocationResult::NotExecuted);
    assert_eq!(fast.locations[0].hits, Some(0));
}

// Oracle: tests/test_source_attest.py::AttestSemanticsTest (SRC_MISSING, SRC_NOT_CHECKABLE,
// NOT_INSTRUMENTED, FILE_NOT_IN_LCOV, NO_FIRED_ACTION).
#[test]
fn attest_missing_uncheckable_not_instrumented_file_missing_and_no_fired() {
    let e = engine();
    let fs = simple_fs(SIMPLE_SRC);

    // 1. SRC_MISSING
    let spec_no_fin = SIMPLE_SPEC.replace("#: src: svc.py#fn:finish\n", "");
    let (r1, p1) = simple_explicit_refine();
    let rep1 = e
        .attest(&simple_request(&spec_no_fin, SIMPLE_LCOV), &fs, &FakeRefinePort::new(r1, p1))
        .unwrap();
    let fin1 = rep1.actions.unwrap().into_iter().find(|a| a.action == "finish").unwrap();
    assert_eq!(fin1.reason_code, Some(ActionReason::SrcMissing));
    assert_eq!(rep1.exit_code, 4);

    // 2. SRC_NOT_CHECKABLE (URL + bare path)
    let spec_url = SIMPLE_SPEC.replace("svc.py#fn:finish", "https://example.com/finish svc.py");
    let (r2, p2) = simple_explicit_refine();
    let rep2 = e
        .attest(&simple_request(&spec_url, SIMPLE_LCOV), &fs, &FakeRefinePort::new(r2, p2))
        .unwrap();
    let fin2 = rep2.actions.unwrap().into_iter().find(|a| a.action == "finish").unwrap();
    assert_eq!(fin2.reason_code, Some(ActionReason::SrcNotCheckable));
    assert_eq!(
        fin2.locations.iter().map(|l| l.kind).collect::<Vec<_>>(),
        vec![SrcKind::Url, SrcKind::PathOnly]
    );

    // 3. NOT_INSTRUMENTED (line 3 has no DA record)
    let spec_l3 = SIMPLE_SPEC.replace("svc.py#@submit", "svc.py:3");
    let (r3, p3) = simple_explicit_refine();
    let rep3 = e
        .attest(&simple_request(&spec_l3, SIMPLE_LCOV), &fs, &FakeRefinePort::new(r3, p3))
        .unwrap();
    let sub3 = rep3.actions.unwrap().into_iter().find(|a| a.action == "submit").unwrap();
    assert_eq!(sub3.locations[0].result, LocationResult::NotInstrumented);
    assert_eq!(rep3.exit_code, 4);

    // 4. FILE_NOT_IN_LCOV
    let other_lcov = "SF:other.py\nDA:1,1\nLF:1\nLH:1\nend_of_record\n";
    let (r4, p4) = simple_explicit_refine();
    let rep4 = e
        .attest(&simple_request(SIMPLE_SPEC, other_lcov), &fs, &FakeRefinePort::new(r4, p4))
        .unwrap();
    for a in rep4.actions.unwrap() {
        for l in a.locations {
            assert_eq!(l.result, LocationResult::FileNotInLcov);
        }
    }
    assert_eq!(rep4.exit_code, 4);

    // 5. NO_FIRED_ACTION (stutter only)
    let st_steps = vec![
        make_step(0, None, None, Outcome::Applied, obs_str("st", "draft"), &[], None),
        make_step(1, None, None, Outcome::Applied, obs_str("st", "draft"), &[STUTTER_LABEL], Some(STUTTER_LABEL)),
    ];
    let st_parsed = vec![ParsedTraceSummary {
        name: s("t.json"),
        steps: vec![
            RawStepSummary { action: None, outcome: Outcome::Applied },
            RawStepSummary { action: None, outcome: Outcome::Applied },
        ],
    }];
    let st_port = FakeRefinePort::new(
        make_refine_report(TraceRefineStatus::Conforms, true, vec![make_conforms_trace("t.json", st_steps)]),
        st_parsed,
    );
    let rep5 = e.attest(&simple_request(SIMPLE_SPEC, SIMPLE_LCOV), &fs, &st_port).unwrap();
    assert_eq!(
        (rep5.status, rep5.reason_code, rep5.exit_code),
        (AttestStatus::UnattestedSourceExecution, Some(AttestReason::NoFiredAction), 4)
    );
    assert!(rep5.scope.starts_with("not a proof"));
}

// Oracle: tests/test_source_attest.py::ExampleEndToEndTest::test_refinement_failures_keep_trace_refine_codes
// and test_malformed_lcov_is_exit_2_and_writes_nothing.
#[test]
fn attest_refinement_failure_exit_codes_and_lcov_precedence() {
    let e = engine();
    let fs = simple_fs(SIMPLE_SRC);

    // REFINEMENT_VIOLATED -> exit 1, actions None.
    let viol = make_refine_report(
        TraceRefineStatus::RefinementViolated,
        true,
        vec![make_failing_trace(
            "t.json",
            TraceRefineStatus::RefinementViolated,
            ReasonCode::GuardFalse,
            2,
        )],
    );
    let rep_v = e
        .attest(&simple_request(SIMPLE_SPEC, SIMPLE_LCOV), &fs, &FakeRefinePort::new(viol.clone(), vec![]))
        .unwrap();
    assert_eq!((rep_v.status, rep_v.exit_code), (AttestStatus::RefinementViolated, 1));
    assert_eq!(rep_v.actions, None);
    assert_eq!(rep_v.unattested_actions, None);
    assert_eq!(rep_v.unfired_actions, None);

    // INVALID_TRACE -> exit 5, actions None.
    let inv = make_refine_report(
        TraceRefineStatus::InvalidTrace,
        true,
        vec![make_failing_trace(
            "t.json",
            TraceRefineStatus::InvalidTrace,
            ReasonCode::MapNotTotal,
            1,
        )],
    );
    let rep_i = e
        .attest(&simple_request(SIMPLE_SPEC, SIMPLE_LCOV), &fs, &FakeRefinePort::new(inv, vec![]))
        .unwrap();
    assert_eq!((rep_i.status, rep_i.exit_code), (AttestStatus::InvalidTrace, 5));
    assert_eq!(rep_i.actions, None);

    // Malformed LCOV beats REFINEMENT_VIOLATED (must exit 2, never invoke refine).
    let port_trunc = FakeRefinePort::new(viol, vec![]);
    let err = e
        .attest(&simple_request(SIMPLE_SPEC, "SF:svc.py\nDA:1,1\n"), &fs, &port_trunc)
        .unwrap_err();
    assert_eq!(err.exit_code(), 2);
    assert!(port_trunc.calls.borrow().is_empty());
}

// Oracle: tests/test_source_attest.py::AttestLabelTest (public names, rejected steps fire nothing).
#[test]
fn attest_map_spec_public_names_and_rejected_steps() {
    let spec = "\
mode bmc
steps 4
map locked : alice | bob -> bool = false
var opened
init not opened
#: src: map_svc.py#fn:open_door
action open_door: not opened => next.opened
#: src: map_svc.py#fn:lock
action lock(k in locked): opened and not locked[k] => next.locked[k]
forbid false
";
    let src = "def open_door(o):\n    o['open'] = True\n\ndef lock(o, k):\n    o['held'].append(k)\n";
    let lcov = "SF:map_svc.py\nFN:1,open_door\nFN:4,lock\nFNDA:1,open_door\nFNDA:1,lock\nFNF:2\nFNH:2\nDA:1,1\nDA:2,1\nDA:4,1\nDA:5,1\nLF:4\nLH:4\nend_of_record\n";
    let mut fs = FakeSourceFs::new("/w");
    fs.add_file("/w/map_svc.py", src);

    let steps = vec![
        make_step(0, None, None, Outcome::Applied, obs_str("opened", "false"), &[], None),
        make_step(1, Some("open_door"), Some("open_door"), Outcome::Applied, obs_str("opened", "true"), &["open_door"], Some("open_door")),
        make_step(2, Some("lock(alice)"), Some("@a1.0"), Outcome::Applied, obs_str("locked[alice]", "true"), &["@a1.0"], Some("@a1.0")),
        make_step(3, Some("lock(alice)"), Some("@a1.0"), Outcome::Rejected, obs_str("locked[alice]", "true"), &[REJECTED_LABEL], Some(REJECTED_LABEL)),
    ];
    let parsed = vec![ParsedTraceSummary {
        name: s("t.json"),
        steps: vec![
            RawStepSummary { action: None, outcome: Outcome::Applied },
            RawStepSummary { action: Some(s("open_door")), outcome: Outcome::Applied },
            RawStepSummary { action: Some(s("lock(alice)")), outcome: Outcome::Applied },
            RawStepSummary { action: Some(s("lock(alice)")), outcome: Outcome::Rejected },
        ],
    }];
    let port = FakeRefinePort::new(
        make_refine_report(TraceRefineStatus::Conforms, true, vec![make_conforms_trace("t.json", steps)]),
        parsed,
    );
    let rep = engine().attest(&simple_request(spec, lcov), &fs, &port).unwrap();
    assert_eq!((rep.status, rep.exit_code), (AttestStatus::Attested, 0));
    let acts = rep.actions.unwrap();
    assert_eq!(
        acts.iter().map(|a| (a.action.as_str(), a.steps)).collect::<Vec<_>>(),
        vec![("open_door", 1), ("lock(alice)", 1)] // rejected step fires nothing
    );
    assert_eq!(rep.unfired_actions, Some(vec![s("lock(bob)")]));
    let json = engine().render_json(&TraceAttestReport { actions: Some(acts), ..rep }, true);
    assert!(!json.contains('@'));
}

// Oracle: tests/test_source_attest.py::AttestSemanticsTest::test_fail_closed_src_errors & test_review_regressions_fail_closed.
#[test]
fn attest_fail_closed_source_and_stale_lcov_errors() {
    let e = engine();
    let check_err = |label: &str, spec: &str, src: &str, lcov: &str, base_dir: Option<&str>| {
        let mut fs = FakeSourceFs::new("/w");
        fs.add_file("/w/svc.py", src);
        let mut req = simple_request(spec, lcov);
        req.base_dir = base_dir.map(PathBuf::from);
        let (r, p) = simple_explicit_refine();
        let res = e.attest(&req, &fs, &FakeRefinePort::new(r, p));
        assert!(res.is_err(), "expected AttestError for {label}");
        assert_eq!(res.unwrap_err().exit_code(), 2);
    };

    check_err("anchor not found", &SIMPLE_SPEC.replace("#@submit", "#@nope"), SIMPLE_SRC, SIMPLE_LCOV, Some("/w"));
    check_err("anchor twice", SIMPLE_SPEC, &format!("{SIMPLE_SRC}# xiryu-anchor: submit\n"), SIMPLE_LCOV, Some("/w"));
    check_err("line past EOF", &SIMPLE_SPEC.replace("#@submit", ":99"), SIMPLE_SRC, SIMPLE_LCOV, Some("/w"));
    check_err("missing source file", &SIMPLE_SPEC.replace("svc.py#@submit", "gone.py#@submit"), SIMPLE_SRC, SIMPLE_LCOV, Some("/w"));
    check_err("relative src without base_dir", SIMPLE_SPEC, SIMPLE_SRC, SIMPLE_LCOV, None);
    check_err("stale DA", SIMPLE_SPEC, SIMPLE_SRC, &SIMPLE_LCOV.replace("DA:10,1\n", "DA:10,1\nDA:40,1\n").replace("LF:6\nLH:5", "LF:7\nLH:6"), Some("/w"));
    check_err("stale FN end", SIMPLE_SPEC, SIMPLE_SRC, &SIMPLE_LCOV.replace("FN:9,finish", "FN:9,999,finish"), Some("/w"));
    // Codex #4 (intentional soundness correction vs source_attest.py): stale FNL without FNA must fail closed.
    check_err("stale FNL start without FNA", SIMPLE_SPEC, SIMPLE_SRC, &SIMPLE_LCOV.replace("end_of_record", "FNL:123,9999\nend_of_record"), Some("/w"));
    check_err("stale BRDA", SIMPLE_SPEC, SIMPLE_SRC, &SIMPLE_LCOV.replace("DA:1,1\n", "BRDA:50,0,0,1\nDA:1,1\n"), Some("/w"));
    check_err("no function records", SIMPLE_SPEC, SIMPLE_SRC, "SF:svc.py\nDA:2,1\nDA:10,1\nend_of_record\n", Some("/w"));
    check_err("function renamed", &SIMPLE_SPEC.replace("#fn:finish", "#fn:renamed"), SIMPLE_SRC, SIMPLE_LCOV, Some("/w"));
    check_err("ambiguous function", SIMPLE_SPEC, SIMPLE_SRC, &SIMPLE_LCOV.replace("FN:9,finish\n", "FN:9,finish\nFN:1,finish\n").replace("FNF:3", "FNF:4"), Some("/w"));
    check_err("lone CR", SIMPLE_SPEC, &format!("X = 1 # a\r# b\n{SIMPLE_SRC}"), SIMPLE_LCOV, Some("/w"));
    check_err("U+2028", SIMPLE_SPEC, &format!("# a\u{2028}b\n{SIMPLE_SRC}"), SIMPLE_LCOV, Some("/w"));
    check_err("U+2029", SIMPLE_SPEC, &format!("# a\u{2029}b\n{SIMPLE_SRC}"), SIMPLE_LCOV, Some("/w"));
    check_err("suffixed marker", SIMPLE_SPEC, &SIMPLE_SRC.replace("xiryu-anchor: submit", "xiryu-anchor: submit-legacy"), SIMPLE_LCOV, Some("/w"));
    check_err("prefixed marker", SIMPLE_SPEC, &SIMPLE_SRC.replace("xiryu-anchor: submit", "notxiryu-anchor: submit"), SIMPLE_LCOV, Some("/w"));
    check_err("dotted marker", SIMPLE_SPEC, &SIMPLE_SRC.replace("xiryu-anchor: submit", "xiryu-anchor: submit.old"), SIMPLE_LCOV, Some("/w"));

    // CRLF preserves line numbers and succeeds.
    let fs_crlf = simple_fs(&SIMPLE_SRC.replace('\n', "\r\n"));
    let (r_ok, p_ok) = simple_explicit_refine();
    assert_eq!(
        e.attest(&simple_request(SIMPLE_SPEC, SIMPLE_LCOV), &fs_crlf, &FakeRefinePort::new(r_ok, p_ok))
            .unwrap()
            .status,
        AttestStatus::Attested
    );

    // Invalid UTF-8 source file fails closed.
    let mut fs_bin = FakeSourceFs::new("/w");
    fs_bin.add_bytes("/w/svc.py", vec![0xff, 0xfe]);
    let (r_b, p_b) = simple_explicit_refine();
    assert!(e.attest(&simple_request(SIMPLE_SPEC, SIMPLE_LCOV), &fs_bin, &FakeRefinePort::new(r_b, p_b)).is_err());
}

// Oracle: source_attest.py::_check_explanation_rule & tests/test_source_attest.py::AttestReportConsistencyTest.
#[test]
fn explanation_rule_and_report_cross_check() {
    let e = engine();
    let names = vec![s("open_door"), s("lock")];
    let step_chk = |index, outcome, act: Option<&str>, expl: &[&str], cert: Option<&str>, obs: BTreeMap<String, PyVal>| StepObsCheck {
        index,
        outcome,
        internal_action: act.map(str::to_owned),
        internal_explanations: expl.iter().map(|x| (*x).to_owned()).collect(),
        internal_certain_label: cert.map(str::to_owned),
        observed: obs,
    };

    // Valid trace: step 0, applied explicit, unlabelled stutter, rejected.
    let valid = vec![TraceObsCheck {
        trace: s("t"),
        steps: vec![
            step_chk(0, Outcome::Applied, None, &[], None, obs_str("s", "0")),
            step_chk(1, Outcome::Applied, Some("open_door"), &["open_door"], Some("open_door"), obs_str("s", "1")),
            step_chk(2, Outcome::Applied, None, &[STUTTER_LABEL], Some(STUTTER_LABEL), obs_str("s", "1")),
            step_chk(3, Outcome::Rejected, Some("lock"), &[REJECTED_LABEL], Some(REJECTED_LABEL), obs_str("s", "1")),
        ],
    }];
    assert!(e.check_explanation_rule(&valid, &names).is_ok());

    // Valid actionless spec with <trans>.
    let actionless = vec![TraceObsCheck {
        trace: s("n"),
        steps: vec![
            step_chk(0, Outcome::Applied, None, &[], None, obs_str("a", "false")),
            step_chk(1, Outcome::Applied, None, &[TRANS_LABEL], Some(TRANS_LABEL), obs_str("a", "true")),
        ],
    }];
    assert!(e.check_explanation_rule(&actionless, &[]).is_ok());

    // Tampered cases must all fail closed.
    let bad_cases = vec![
        ("step 0 with explanation", vec![step_chk(0, Outcome::Applied, None, &["open_door"], None, obs_str("s", "0"))]),
        ("empty explanations on applied", vec![step_chk(0, Outcome::Applied, None, &[], None, obs_str("s", "0")), step_chk(1, Outcome::Applied, Some("open_door"), &[], None, obs_str("s", "1"))]),
        ("unsorted explanations", vec![step_chk(0, Outcome::Applied, None, &[], None, obs_str("s", "0")), step_chk(1, Outcome::Applied, None, &["open_door", "lock"], None, obs_str("s", "1"))]),
        ("duplicate explanations", vec![step_chk(0, Outcome::Applied, None, &[], None, obs_str("s", "0")), step_chk(1, Outcome::Applied, None, &["lock", "lock"], None, obs_str("s", "1"))]),
        ("stutter on changed obs", vec![step_chk(0, Outcome::Applied, None, &[], None, obs_str("s", "0")), step_chk(1, Outcome::Applied, None, &[STUTTER_LABEL], Some(STUTTER_LABEL), obs_str("s", "1"))]),
        ("trans when actions exist", vec![step_chk(0, Outcome::Applied, None, &[], None, obs_str("s", "0")), step_chk(1, Outcome::Applied, None, &[TRANS_LABEL], Some(TRANS_LABEL), obs_str("s", "1"))]),
        ("rejected step fires action", vec![step_chk(0, Outcome::Applied, None, &[], None, obs_str("s", "0")), step_chk(1, Outcome::Rejected, Some("lock"), &["lock"], Some("lock"), obs_str("s", "0"))]),
        ("outcome error", vec![step_chk(0, Outcome::Applied, None, &[], None, obs_str("s", "0")), step_chk(1, Outcome::Error, None, &[], None, obs_str("s", "0"))]),
    ];
    for (label, steps) in bad_cases {
        let tr = vec![TraceObsCheck { trace: s("t"), steps }];
        assert!(e.check_explanation_rule(&tr, &names).is_err(), "expected failure for {label}");
    }

    // Disallowed refinement status (PROPERTY_VIOLATED) fails closed.
    let fs = simple_fs(SIMPLE_SRC);
    let prop_viol = make_refine_report(
        TraceRefineStatus::PropertyViolated,
        true,
        vec![make_failing_trace("t.json", TraceRefineStatus::PropertyViolated, ReasonCode::ForbidReached, 1)],
    );
    assert!(e.attest(&simple_request(SIMPLE_SPEC, SIMPLE_LCOV), &fs, &FakeRefinePort::new(prop_viol, vec![])).is_err());

    // Recomputation mismatch (e.g. check_init flipped on 2nd call) fails closed.
    let (r1, p1) = simple_explicit_refine();
    let mut r2 = r1.clone();
    r2.check_init = false;
    let port_mismatch = FakeRefinePort::new(r1, p1).with_second_report(r2);
    assert!(e.attest(&simple_request(SIMPLE_SPEC, SIMPLE_LCOV), &fs, &port_mismatch).is_err());

    // Input action mismatch (undeclared action) fails closed.
    let (r3, mut p3) = simple_explicit_refine();
    p3[0].steps[1].action = Some(s("@a9.9"));
    assert!(e.attest(&simple_request(SIMPLE_SPEC, SIMPLE_LCOV), &fs, &FakeRefinePort::new(r3, p3)).is_err());

    // Failure re-reading input traces fails closed with exit 2.
    let (r4, p4) = simple_explicit_refine();
    let port_parse_err = FakeRefinePort::new(r4, p4).with_parse_error(AttestError::new("bad trace json"));
    assert_eq!(
        e.attest(&simple_request(SIMPLE_SPEC, SIMPLE_LCOV), &fs, &port_parse_err)
            .unwrap_err()
            .exit_code(),
        2
    );
}

// ================================================================== 6. Safe output protection & run_cli

// Oracle: source_attest.py:937-980 & AGENTS.md safe output protection contract.
#[test]
fn run_cli_keep_inputs_and_literal_dash_stdout_only() {
    let e = engine();
    let mut fs = FakeSourceFs::new("/w");
    fs.add_file("/w/order.xry", SIMPLE_SPEC);
    fs.add_file("/w/obs.toml", SIMPLE_OBS);
    fs.add_file("/w/t.json", "{}");
    fs.add_file("/w/c.lcov", SIMPLE_LCOV);
    fs.add_file("/w/svc.py", SIMPLE_SRC);
    fs.add_file("/w/-", "sensitive");
    fs.add_symlink("/w/link.json", "/w/order.xry");
    fs.add_hardlink("/w/hard.json", "/w/order.xry", 42);
    let mut cov = FakeCoverageReader::default();
    cov.files.insert(s("c.lcov"), SIMPLE_LCOV.to_owned());

    // Overwriting spec, normalized alias, symlink, hardlink, or `./-` / `-/` input MUST fail before reading.
    for out in ["order.xry", "./order.xry", "link.json", "hard.json", "./-", "./-/", "-/"] {
        let (r, p) = simple_explicit_refine();
        let port = FakeRefinePort::new(r, p);
        let sink = FakeAttestSink::new("/w").with_fs_links(&fs);
        let mut a = CliArgs {
            spec: s("order.xry"),
            obs: s("obs.toml"),
            traces: args(&["t.json"]),
            lcovs: args(&["c.lcov"]),
            src_root: Some(s("/w")),
            path_maps: vec![],
            jsonl: false,
            check_init: true,
            json_out: Some(out.to_owned()),
            json_compact: false,
        };
        if matches!(out, "./-" | "./-/" | "-/") {
            a.traces = args(&["./-"]);
        }
        let err = e.run_cli(&a, &cov, &fs, &port, &sink).unwrap_err();
        assert_eq!(err.exit_code(), 2, "expected exit 2 for --json-out {out}");
        assert!(sink.check_calls.get() >= 1);
        assert!(sink.events.borrow()[0].starts_with("check_output_path:"));
        assert!(port.calls.borrow().is_empty());
        assert!(sink.written.borrow().is_empty());
    }

    // Literal "-" writes indented JSON to stdout only (no file written).
    let (r, p) = simple_explicit_refine();
    let sink_stdout = FakeAttestSink::new("/w").with_fs_links(&fs);
    let code = e
        .run_cli(
            &CliArgs {
                spec: s("order.xry"),
                obs: s("obs.toml"),
                traces: args(&["t.json"]),
                lcovs: args(&["c.lcov"]),
                src_root: Some(s("/w")),
                path_maps: vec![],
                jsonl: false,
                check_init: true,
                json_out: Some(s("-")),
                json_compact: false,
            },
            &cov,
            &fs,
            &FakeRefinePort::new(r, p),
            &sink_stdout,
        )
        .unwrap();
    assert_eq!(code, 0);
    assert!(sink_stdout.written.borrow().is_empty());
    assert!(sink_stdout.stdout.borrow().contains('\n'));
    assert_eq!(parse_json(&sink_stdout.stdout.borrow()).unwrap().get("status").and_then(Json::as_str), Some("ATTESTED"));

    // `--json` + `--json-out PATH` writes indented JSON to PATH and compact single-line JSON to stdout.
    let (r2, p2) = simple_explicit_refine();
    let sink_both = FakeAttestSink::new("/w").with_fs_links(&fs);
    let code2 = e
        .run_cli(
            &CliArgs {
                spec: s("order.xry"),
                obs: s("obs.toml"),
                traces: args(&["t.json"]),
                lcovs: args(&["c.lcov"]),
                src_root: Some(s("/w")),
                path_maps: vec![],
                jsonl: false,
                check_init: true,
                json_out: Some(s("out/report.json")),
                json_compact: true,
            },
            &cov,
            &fs,
            &FakeRefinePort::new(r2, p2),
            &sink_both,
        )
        .unwrap();
    assert_eq!(code2, 0);
    assert_eq!(sink_both.stdout.borrow().lines().count(), 1);
    assert!(sink_both.written.borrow().contains_key("out/report.json"));
    assert!(sink_both.written.borrow()["out/report.json"].lines().count() > 1);

    // `./-` as `--json-out` (when NOT matching an input) writes to disk, NOT stdout JSON.
    let (r3, p3) = simple_explicit_refine();
    let sink_dashfile = FakeAttestSink::new("/w").with_input("order.xry");
    let _ = e
        .run_cli(
            &CliArgs {
                spec: s("order.xry"),
                obs: s("obs.toml"),
                traces: args(&["t.json"]),
                lcovs: args(&["c.lcov"]),
                src_root: Some(s("/w")),
                path_maps: vec![],
                jsonl: false,
                check_init: true,
                json_out: Some(s("./-")),
                json_compact: false,
            },
            &cov,
            &fs,
            &FakeRefinePort::new(r3, p3),
            &sink_dashfile,
        )
        .unwrap();
    assert!(sink_dashfile.written.borrow().contains_key("./-"));
    assert!(sink_dashfile.stdout.borrow().starts_with("[trace] Result: ATTESTED"));

    // Codex #1: `--json-out` MUST refuse to overwrite an anchored `#: src:` source file
    // (directly, via symlink, or via hardlink), writing nothing and printing no stdout.
    let mut fs_src = fs.clone_for_src_test();
    fs_src.add_symlink("/w/svc_link.py", "/w/svc.py");
    fs_src.add_hardlink("/w/svc_hard.py", "/w/svc.py", 99);
    for out in ["svc.py", "./svc.py", "svc_link.py", "svc_hard.py"] {
        let (r_s, p_s) = simple_explicit_refine();
        let sink_src = FakeAttestSink::new("/w").with_fs_links(&fs_src);
        let a_src = CliArgs {
            spec: s("order.xry"),
            obs: s("obs.toml"),
            traces: args(&["t.json"]),
            lcovs: args(&["c.lcov"]),
            src_root: Some(s("/w")),
            path_maps: vec![],
            jsonl: false,
            check_init: true,
            json_out: Some(out.to_owned()),
            json_compact: false,
        };
        let err = e
            .run_cli(&a_src, &cov, &fs_src, &FakeRefinePort::new(r_s, p_s), &sink_src)
            .unwrap_err();
        assert_eq!(err.exit_code(), 2, "expected exit 2 for --json-out {out}");
        assert!(
            sink_src.check_calls.get() >= 2,
            "expected pre-read and pre-write check_output_path calls for {out}"
        );
        assert!(sink_src.written.borrow().is_empty(), "must not write {out}");
        assert!(sink_src.stdout.borrow().is_empty(), "must not emit stdout when refusing {out}");
    }

    // Codex Round 2 #1: source-file overwrite protection MUST hold unconditionally, even on
    // REFINEMENT_VIOLATED and INVALID_TRACE (where `report.actions` is `None`), and for unfired
    // actions in the spec.
    for (label, fail_report) in [
        (
            "REFINEMENT_VIOLATED",
            make_refine_report(
                TraceRefineStatus::RefinementViolated,
                true,
                vec![make_failing_trace("t.json", TraceRefineStatus::RefinementViolated, ReasonCode::GuardFalse, 1)],
            ),
        ),
        (
            "INVALID_TRACE",
            make_refine_report(
                TraceRefineStatus::InvalidTrace,
                true,
                vec![make_failing_trace("t.json", TraceRefineStatus::InvalidTrace, ReasonCode::MapNotTotal, 1)],
            ),
        ),
    ] {
        let sink_fail = FakeAttestSink::new("/w").with_fs_links(&fs_src);
        let a_fail = CliArgs {
            spec: s("order.xry"),
            obs: s("obs.toml"),
            traces: args(&["t.json"]),
            lcovs: args(&["c.lcov"]),
            src_root: Some(s("/w")),
            path_maps: vec![],
            jsonl: false,
            check_init: true,
            json_out: Some(s("svc.py")),
            json_compact: false,
        };
        let err = e
            .run_cli(&a_fail, &cov, &fs_src, &FakeRefinePort::new(fail_report, vec![]), &sink_fail)
            .unwrap_err();
        assert_eq!(err.exit_code(), 2, "expected exit 2 for --json-out svc.py on {label}");
        assert!(sink_fail.check_calls.get() >= 2, "expected second check_output_path on {label}");
        assert!(sink_fail.written.borrow().is_empty(), "must not write svc.py on {label}");
        assert!(sink_fail.stdout.borrow().is_empty(), "must not print stdout when refusing svc.py on {label}");
    }
}

// Oracle: Codex #6 & Round 2 #4 — Python `str(Path(src_root))` normalization incl. POSIX `//dir`.
#[test]
fn attest_normalizes_displayed_src_root() {
    let e = engine();
    let mut fs = simple_fs(SIMPLE_SRC);
    fs.add_file("/w/sub/svc.py", SIMPLE_SRC);
    #[cfg(not(windows))]
    let cases = [
        ("./", "."),
        (".///", "."),
        ("/w//./", "/w"),
        ("/w/sub/", "/w/sub"),
        ("//dir", "//dir"),
        ("//dir/", "//dir"),
        ("///dir", "/dir"),
        ("////dir", "/dir"),
        ("//", "//"),
        ("///", "/"),
    ];
    #[cfg(windows)]
    let cases = [
        ("./", "."),
        (".///", "."),
        ("/w//./", "\\w"),
        ("/w/sub/", "\\w\\sub"),
        (r"C:\w\\.\", r"C:\w"),
        (r"C:\w\sub\", r"C:\w\sub"),
    ];
    for (raw, expected) in cases {
        let (r, p) = simple_explicit_refine();
        let mut req = simple_request(SIMPLE_SPEC, SIMPLE_LCOV);
        req.src_root = Some(PathBuf::from(raw));
        let rep = e.attest(&req, &fs, &FakeRefinePort::new(r, p)).unwrap();
        assert_eq!(
            rep.lcov.src_root.as_deref(),
            Some(expected),
            "src_root {raw:?} should normalize to {expected:?}"
        );
    }
}

// Oracle: source_attest.py:948-958 (stdin rules & --src-root dir check).
#[test]
fn run_cli_stdin_and_src_root_validation() {
    let e = engine();
    let fs = simple_fs(SIMPLE_SRC);
    let cov = FakeCoverageReader::default();

    let run = |spec: &str, obs: &str, traces: Vec<String>, lcovs: Vec<String>, src_root: Option<&str>| {
        let (r, p) = simple_explicit_refine();
        let sink = FakeAttestSink::new("/w");
        e.run_cli(
            &CliArgs {
                spec: s(spec),
                obs: s(obs),
                traces,
                lcovs,
                src_root: src_root.map(str::to_owned),
                path_maps: vec![],
                jsonl: false,
                check_init: true,
                json_out: Some(s("r.json")),
                json_compact: false,
            },
            &cov,
            &fs,
            &FakeRefinePort::new(r, p),
            &sink,
        )
    };

    assert!(run("-", "obs.toml", args(&["t.json"]), args(&["c.lcov"]), Some("/w")).is_err());
    assert!(run("order.xry", "-", args(&["t.json"]), args(&["c.lcov"]), Some("/w")).is_err());
    assert!(run("order.xry", "obs.toml", args(&["-"]), args(&["-"]), Some("/w")).is_err());
    assert!(run("order.xry", "obs.toml", args(&["t.json"]), args(&["c.lcov"]), Some("/no/such/dir")).is_err());
}

// ================================================================== 7. Exact JSON & text format

// Oracle: source_attest.py:766-920 & tests/test_source_attest.py:114 (exact key order + text lines).
#[test]
fn json_key_order_and_text_report_parity() {
    let e = engine();
    let fs = simple_fs(SIMPLE_SRC);
    let (r, p) = simple_explicit_refine();
    let rep = e
        .attest(&simple_request(SIMPLE_SPEC, SIMPLE_LCOV), &fs, &FakeRefinePort::new(r, p))
        .unwrap();

    let compact = e.render_json(&rep, true);
    assert_eq!(compact.lines().count(), 1);
    assert_eq!(
        json_keys_in_order(compact.trim()),
        vec![
            "schema",
            "status",
            "exit_code",
            "reason_code",
            "assurance",
            "check_init",
            "refinement",
            "lcov",
            "actions",
            "unattested_actions",
            "unfired_actions",
            "scope",
            "unmodeled",
        ]
    );
    let parsed = parse_json(compact.trim()).unwrap();
    assert_eq!(parsed.get("schema").and_then(Json::as_str), Some(SCHEMA_VERSION));

    let text = e.format_text_report(&rep);
    let lines: Vec<&str> = text.lines().collect();
    assert_eq!(lines[0], "[trace] Result: ATTESTED");
    assert!(lines[1].contains("dynamic evidence, not a proof"));
    assert!(lines[1].contains("1 trace, 1 LCOV input"));
    assert!(text.contains("svc.py#@submit -> svc.py:2 hits=1 HIT"));
    assert!(text.contains("svc.py#fn:finish -> svc.py:9 hits=1 HIT"));
    assert!(text.contains("[trace] Not fired (not attested): fast_submit"));
    assert!(lines.last().unwrap().starts_with("[xiryu] Scope: "));
    assert!(lines.last().unwrap().contains("not a proof; unmodeled: "));
    assert!(text.ends_with('\n'));
    assert_eq!(MAX_LISTED_STEPS, 5);

    // REFINEMENT_VIOLATED text format says "source execution not judged".
    let viol = make_refine_report(
        TraceRefineStatus::RefinementViolated,
        true,
        vec![make_failing_trace("t\nfake", TraceRefineStatus::RefinementViolated, ReasonCode::GuardFalse, 2)],
    );
    let rep_v = e
        .attest(&simple_request(SIMPLE_SPEC, SIMPLE_LCOV), &fs, &FakeRefinePort::new(viol, vec![]))
        .unwrap();
    let tv = e.format_text_report(&rep_v);
    assert!(tv.starts_with("[trace] Result: REFINEMENT_VIOLATED\n"));
    assert!(tv.contains("source execution not judged"));
    // Untrusted newline in trace name MUST be escaped by meta_common::printable / domain_tv.printable (no forged line).
    assert!(!tv.contains("\nfake:"));
    assert!(tv.contains("t\\u{a}fake"));
}

// Oracle: [Q6] MAX_LISTED_STEPS caps `ActionReport::at` at 5 entries even when action fires > 5 times.
#[test]
fn attest_caps_listed_steps_at_five() {
    let mut steps = vec![make_step(0, None, None, Outcome::Applied, obs_str("st", "draft"), &[], None)];
    let mut raw = vec![RawStepSummary { action: None, outcome: Outcome::Applied }];
    for i in 1..=7 {
        steps.push(make_step(
            i,
            Some("submit"),
            Some("submit"),
            Outcome::Applied,
            obs_str("st", "submitted"),
            &["submit"],
            Some("submit"),
        ));
        raw.push(RawStepSummary { action: Some(s("submit")), outcome: Outcome::Applied });
    }
    let fs = simple_fs(SIMPLE_SRC);
    let port = FakeRefinePort::new(
        make_refine_report(TraceRefineStatus::Conforms, true, vec![make_conforms_trace("t.json", steps)]),
        vec![ParsedTraceSummary { name: s("t.json"), steps: raw }],
    );
    let rep = engine().attest(&simple_request(SIMPLE_SPEC, SIMPLE_LCOV), &fs, &port).unwrap();
    let sub = &rep.actions.unwrap()[0];
    assert_eq!(sub.steps, 7);
    assert_eq!(sub.at.len(), MAX_LISTED_STEPS);
}
