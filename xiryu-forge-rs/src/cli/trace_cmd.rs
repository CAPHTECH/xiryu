//! `xiryu trace check` (Issue #137 P4b): the command line read as xiryu-forge/delegate.py's argparse parser reads it
//! (CPython 3.13: abbreviations, `--`, the `--jsonl` / `--from-cex` group, the order of its errors and
//! the exact usage / help text), then the check of `crate::trace_check` and its outputs.
//!
//! Exit codes: 0 CONFORMS, 1 PROPERTY_VIOLATED (flipped by `--expect-violation`), 5 INVALID_TRACE,
//! 2 for a usage, SPEC, ANNOTATION or other error (no report).

use std::cell::RefCell;
use std::fs;
use std::io::{Read as _, Write as _};
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use xiryu_decl_ir::expr::resolve_includes;
use xiryu_decl_ir::toml::{parse_toml, TomlVal};

use crate::annotations::{posix_normpath, read_xry_annotations, SpecAnnotations};
use crate::cnf::{DeclKind, Mode, Spec};
use crate::conformance::expr::{self, Allow, Expr, JPath, Root, Seg};
use crate::conformance::{strict_json, ConfErr, Names, Obs};
use crate::json::write_json_str;
use crate::meta_common::printable;
use crate::py_text::{py_decimal, py_isspace, py_repr, py_strerror, py_strip, py_utf8_reason};
use crate::solver::{solve_and_certify_capturing, verify_kernel_protocol, SolveOutcome, SolverConfig};
use crate::source_attest_impl::DefaultSourceAttestEngine;
use crate::source_attest_spec::{
    AttestError, AttestSink, CoverageReader, DispatchDecision as AttestDispatchDecision, LcovInput,
    ParsedTraceSummary, RawStepSummary, SourceAttestEngine, SourceFs, TraceRefineCall,
    TraceRefinePort,
};
use crate::trace_check::{check_trace, check_trace_mapped, format_text_report, with_trace_scope, CheckOptions, Fmt, TraceError};
use crate::trace_concurrent_impl::DefaultConcurrentTraceEngine;
use crate::trace_concurrent_spec::{
    ConcurrentCertResult, ConcurrentCliArgs, ConcurrentDispatch, ConcurrentError,
    ConcurrentKernelCertifier, ConcurrentReportSink, ConcurrentRequest, ConcurrentSatResult,
    ConcurrentSpecLoader, ConcurrentTraceEngine, HistoryInput, LoadedConcurrentSpec,
    PendingCertificate as ConcurrentPendingCertificate, MAX_CERT_CLAUSES, MAX_LIN_WORK,
};
use crate::trace_json::{code_points, int_str, jprintable, Out, PyVal};
use crate::trace_refine_impl::DefaultTraceRefineEngine;
use crate::trace_refine_spec::{
    KernelCertResult, KernelCertifier, KernelSatResult, LoadedSpec, Outcome,
    PendingCertificate, RefineRequest, ReportSink, SpecLoader, TraceInput, TraceRefineEngine,
    TraceRefineError, MAX_REACH_WORK,
};
use crate::tv::{validate_translation_for, TvScope};
use crate::xry_parser::{parse_xry_resolved, parse_xry_resolved_with_frames, parse_xry_spec, XryLine};

use super::fired_spec::{schema as load_decl_schema, traced, translate as translate_decl, Source};
use super::tools::{find_cadical, find_kernel, maps_unsupported_message};
use super::{include_base_for_path, py_path_str};

const USAGE: &str = "usage: xiryu trace check [-h] [--domain NAME_OR_TOML] [--map PATH]
                         [--require-action ACTION] [--jsonl | --from-cex]
                         [--json-out PATH] [--json] [--expect-violation]
                         [--no-check-init]
                         SPEC TRACE
";

const HELP_BODY: &str = "
positional arguments:
  SPEC                  Path to `.xry` spec file, or to a DSFL spec with
                        --domain
  TRACE                 Path to trace file, or '-' for stdin

options:
  -h, --help            show this help message and exit
  --domain NAME_OR_TOML
                        Read SPEC as a declarative DSFL spec and TRACE in its
                        names (built-in domain or .toml file)
  --map PATH            Project structured JSON / JSONL logs into spec names
                        with a `xiryu-trace-map/v1` TOML file (cannot be used
                        with --from-cex)
  --require-action ACTION
                        Fail closed (exit 5 INVALID_TRACE /
                        MISSING_REQUIRED_ACTION) unless ACTION is observed
                        (requires --map; repeatable)
  --jsonl               Parse TRACE as JSON-lines instead of JSON
  --from-cex            Parse TRACE as the counterexample that `xiryu check`
                        prints for the same kind of spec (rejects non-
                        VIOLATION blocks)
  --json-out PATH       Write JSON report (`xiryu-trace-check/v1`) to PATH, or
                        '-' for stdout-only JSON
  --json                Print the `xiryu-trace-check/v1` report as one compact
                        single-line JSON on stdout (no text report)
  --expect-violation    Flip property verdict exit codes (PROPERTY_VIOLATED ->
                        0, CONFORMS -> 1); INVALID_TRACE still exits 5
  --no-check-init       Skip `init` validation at step 0 (`assume` constraints
                        are still checked)
";

const TRACE_USAGE: &str = "usage: xiryu trace [-h] {check,refine,attest} ...\n";

const TRACE_HELP_BODY: &str = "
positional arguments:
  {check,refine,attest}
    check               Check a runtime trace against a `.xry` spec (runs in
                        the native xiryu binary; exits 0 CONFORMS, 1
                        PROPERTY_VIOLATED, 2 SPEC ERROR/ANNOTATION
                        ERROR/ERROR, 5 INVALID_TRACE)
    refine              Check raw-JSON implementation traces refine a `.xry`
                        spec through an obs.toml projection (runs in the
                        native xiryu binary; dynamic conformance, not a proof;
                        exits 0 CONFORMS, 1
                        REFINEMENT_VIOLATED/NON_LINEARIZABLE, 2 ERROR, 3
                        COVERAGE_INSUFFICIENT, 4 REJECTED, 5 INVALID_TRACE)
    attest              Refine raw-JSON implementation traces like `trace
                        refine`, then require every fired action's `#: src:`
                        location to be executed in LCOV coverage (runs in the
                        native xiryu binary; dynamic evidence, not a proof;
                        exits 0 ATTESTED, 1 REFINEMENT_VIOLATED, 2 ERROR, 4
                        UNATTESTED_SOURCE_EXECUTION, 5 INVALID_TRACE)

options:
  -h, --help            show this help message and exit
";

/// The top-level usage pinned by `tests/golden/trace.golden.json` (`trace check`).
pub(super) const TOP_USAGE: &str = "usage: xiryu [-h] [--version] {check,domain,trace,conformance,guard} ...\n";

/// The top-level usage `xiryu-forge/delegate.py` prints with `unrecognized arguments` (`trace refine`).
const REFINE_TOP_USAGE: &str = "usage: xiryu [-h] [--version] {test,check,domain,trace,guard} ...\n";

const REFINE_USAGE: &str = "usage: xiryu trace refine [-h] [--jsonl] [--json-out PATH] [--no-check-init]
                          [--require-action-coverage] [--domain DOMAIN]
                          [--emit-certificate DIR] [--strict-obs]
                          [--check-properties] [--concurrent] [--json]
                          SPEC OBS TRACE [TRACE ...]
";

const REFINE_HELP_BODY: &str = "
positional arguments:
  SPEC                  Path to the abstract `.xry` spec
  OBS                   Path to the observation projection (obs.toml)
  TRACE                 Raw JSON trace file(s); '-' reads one trace from stdin

options:
  -h, --help            show this help message and exit
  --jsonl               Parse TRACE files as JSON-lines step records
  --json-out PATH       Write JSON report (`xiryu-trace-refine/v1`) to PATH,
                        or '-' for stdout-only JSON
  --no-check-init       Do not require the first state to satisfy `init`
                        (`assume` is still checked)
  --require-action-coverage
                        Exit 3 (COVERAGE_INSUFFICIENT) unless every spec
                        action is the unique explanation of some step
  --domain DOMAIN       SPEC is a declarative `.dsl` of this declarative
                        domain (as in `refine --domain`; kernel-certified
                        1-step translation validation must pass, else exit 2)
  --emit-certificate DIR
                        For each REFINEMENT_VIOLATED trace whose belief set
                        became empty, write traceN.cnf and traceN.drat to DIR
                        after xiryu-kernel accepted the DRAT proof (needs
                        CaDiCaL; kernel rejection exits 4 REJECTED and writes
                        zero certificates; tool/solver errors exit 2)
  --strict-obs          Exit 2 if the obs.toml soundness audit has a warning
                        (constant projection, more than half of the variables
                        hidden, all-wildcard ignore, unmapped_fields =
                        \"allow\", more JSON values ignored than read)
  --check-properties    Also evaluate the spec's forbid/invariant lines on
                        every explained abstract state (exit 1
                        PROPERTY_VIOLATED)
  --concurrent          TRACE files are concurrent histories (operations with
                        [start_seq, end_seq] intervals and quiescent
                        snapshots): check linearizability against the spec
                        (exit 1 NON_LINEARIZABLE); see docs/trace-
                        concurrent.en.md
  --json                Print the `xiryu-trace-refine/v1` report as one
                        compact single-line JSON on stdout (no text report)
";

const ATTEST_USAGE: &str = "usage: xiryu trace attest [-h] --lcov PATH [--src-root DIR]
                          [--path-map FROM=TO] [--jsonl] [--no-check-init]
                          [--json-out PATH] [--json]
                          SPEC OBS TRACE [TRACE ...]
";

const ATTEST_HELP_BODY: &str = "
positional arguments:
  SPEC                Path to the abstract `.xry` spec with `#: src:`
                      annotations
  OBS                 Path to the observation projection (obs.toml)
  TRACE               Raw JSON trace file(s); '-' reads one trace from stdin

options:
  -h, --help          show this help message and exit
  --lcov PATH         LCOV tracefile of the run (repeatable; hits of all files
                      are summed, e.g. test runner + server process)
  --src-root DIR      Directory that relative LCOV `SF:` paths are relative to
                      (required if any is relative)
  --path-map FROM=TO  Rewrite the LCOV `SF:` path prefix FROM to TO
                      (repeatable, first match wins; e.g. /app=. for a
                      container)
  --jsonl             Parse TRACE files as JSON-lines step records
  --no-check-init     Do not require the first state to satisfy `init`
                      (`assume` is still checked)
  --json-out PATH     Write JSON report (`xiryu-trace-attest/v1`) to PATH, or
                      '-' for stdout-only JSON
  --json              Print the `xiryu-trace-attest/v1` report as one compact
                      single-line JSON on stdout (no text report)
";

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Act {
    Help,
    Domain,
    Map,
    RequireAction,
    Jsonl,
    FromCex,
    JsonOut,
    Json,
    ExpectViolation,
    NoCheckInit,
}

/// `_option_string_actions`, in the order the options were added.
const OPTION_STRINGS: [(&str, Act); 11] = [
    ("-h", Act::Help),
    ("--help", Act::Help),
    ("--domain", Act::Domain),
    ("--map", Act::Map),
    ("--require-action", Act::RequireAction),
    ("--jsonl", Act::Jsonl),
    ("--from-cex", Act::FromCex),
    ("--json-out", Act::JsonOut),
    ("--json", Act::Json),
    ("--expect-violation", Act::ExpectViolation),
    ("--no-check-init", Act::NoCheckInit),
];

fn act_name(a: Act) -> &'static str {
    match a {
        Act::Help => "-h/--help",
        Act::Domain => "--domain",
        Act::Map => "--map",
        Act::RequireAction => "--require-action",
        Act::Jsonl => "--jsonl",
        Act::FromCex => "--from-cex",
        Act::JsonOut => "--json-out",
        Act::Json => "--json",
        Act::ExpectViolation => "--expect-violation",
        Act::NoCheckInit => "--no-check-init",
    }
}

fn exact(s: &str) -> Option<Act> {
    OPTION_STRINGS.iter().find(|(n, _)| *n == s).map(|(_, a)| *a)
}

/// (action, option string, sep, explicit argument) of `_parse_optional`.
#[derive(Clone, Debug)]
struct Tuple {
    act: Option<Act>,
    opt: String,
    sep: Option<String>,
    explicit: Option<String>,
}

fn tuple(act: Option<Act>, opt: &str, sep: Option<&str>, explicit: Option<&str>) -> Tuple {
    Tuple { act, opt: opt.to_owned(), sep: sep.map(str::to_owned), explicit: explicit.map(str::to_owned) }
}

/// argparse `_negative_number_matcher` (`^-\d+$|^-\d*\.\d+$`, Unicode `\d`).
fn is_negative_number(s: &str) -> bool {
    let Some(rest) = s.strip_prefix('-') else { return false };
    let digits = |t: &str| !t.is_empty() && t.chars().all(|c| py_decimal(c).is_some());
    digits(rest) || rest.split_once('.').is_some_and(|(a, b)| (a.is_empty() || digits(a)) && digits(b))
}

/// `_parse_optional`: None for a positional ('A').
fn parse_optional(arg: &str) -> Option<Vec<Tuple>> {
    if !arg.starts_with('-') {
        return None;
    }
    if let Some(a) = exact(arg) {
        return Some(vec![tuple(Some(a), arg, None, None)]);
    }
    if arg.chars().count() == 1 {
        return None;
    }
    if let Some((head, explicit)) = arg.split_once('=') {
        if let Some(a) = exact(head) {
            return Some(vec![tuple(Some(a), head, Some("="), Some(explicit))]);
        }
    }
    let mut result = Vec::new();
    let (prefix, sep, explicit) = match arg.split_once('=') {
        Some((p, e)) => (p, Some("="), Some(e)),
        None => (arg, None, None),
    };
    if arg[1..].starts_with('-') {
        for (n, a) in OPTION_STRINGS {
            if n.starts_with(prefix) {
                result.push(tuple(Some(a), n, sep, explicit));
            }
        }
    } else {
        let k = 1 + arg[1..].chars().next().map_or(0, char::len_utf8);
        let (short, short_explicit) = arg.split_at(k);
        for (n, a) in OPTION_STRINGS {
            if n == short {
                result.push(tuple(Some(a), n, Some(""), Some(short_explicit)));
            } else if n.starts_with(prefix) {
                result.push(tuple(Some(a), n, sep, explicit));
            }
        }
    }
    if !result.is_empty() {
        return Some(result);
    }
    if is_negative_number(arg) || arg.contains(' ') {
        return None;
    }
    Some(vec![tuple(None, arg, None, None)])
}

/// What the command line asks for.
#[derive(Debug, Default)]
struct Args {
    spec: Option<String>,
    trace: Option<String>,
    domain: Option<String>,
    map: Option<String>,
    require_actions: Vec<String>,
    jsonl: bool,
    from_cex: bool,
    json_out: Option<String>,
    json: bool,
    expect_violation: bool,
    no_check_init: bool,
}

enum Parse {
    Run(Args),
    Help,
    /// `xiryu trace check: error: ...`
    Error(String),
    /// `xiryu: error: unrecognized arguments: ...`
    Unrecognized(String),
}

/// `(-*A-*)` matched `k` times at the start of `pat`, greedily as `re` does: the group lengths.
fn match_positionals(pat: &[char], k: usize) -> Option<Vec<usize>> {
    fn go(pat: &[char], at: usize, k: usize, out: &mut Vec<usize>) -> bool {
        if k == 0 {
            return true;
        }
        let mut i = at;
        while i < pat.len() && pat[i] == '-' {
            i += 1;
        }
        if i >= pat.len() || pat[i] != 'A' {
            return false;
        }
        let mut j = i + 1;
        while j < pat.len() && pat[j] == '-' {
            j += 1;
        }
        // Greedy trailing `-*`, backing off one `-` at a time.
        loop {
            out.push(j - at);
            if go(pat, j, k - 1, out) {
                return true;
            }
            out.pop();
            if j == i + 1 {
                return false;
            }
            j -= 1;
        }
    }
    let mut out = Vec::new();
    go(pat, 0, k, &mut out).then_some(out)
}

/// `ArgumentParser._parse_known_args` for this parser (not intermixed).
fn parse_args(argv: &[String]) -> Parse {
    let mut pattern: Vec<char> = Vec::with_capacity(argv.len());
    let mut options: std::collections::BTreeMap<usize, Vec<Tuple>> = Default::default();
    let mut it = argv.iter().enumerate();
    while let Some((i, a)) = it.next() {
        if a == "--" {
            pattern.push('-');
            pattern.extend(it.by_ref().map(|_| 'A'));
            break;
        }
        match parse_optional(a) {
            None => pattern.push('A'),
            Some(t) => {
                options.insert(i, t);
                pattern.push('O');
            }
        }
    }
    let mut args = Args::default();
    let mut seen_non_default: Vec<Act> = Vec::new();
    let mut positionals_left = 2usize;
    let mut extras: Vec<String> = Vec::new();

    // `take_action` for an option; Err(None) is the help request.
    let mut take = |a: Act, vals: &[String], args: &mut Args| -> Result<(), Option<String>> {
        seen_non_default.push(a);
        let conflicts: &[Act] = match a {
            Act::Jsonl => &[Act::FromCex],
            Act::FromCex => &[Act::Jsonl, Act::Map],
            Act::Map => &[Act::FromCex],
            _ => &[],
        };
        for &c in conflicts {
            if seen_non_default.contains(&c) {
                return Err(Some(format!("argument {}: not allowed with argument {}", act_name(a), act_name(c))));
            }
        }
        match a {
            Act::Help => return Err(None),
            Act::Domain => args.domain = vals.first().cloned(),
            Act::Map => args.map = vals.first().cloned(),
            Act::RequireAction => {
                if let Some(v) = vals.first() {
                    args.require_actions.push(v.clone());
                }
            }
            Act::Jsonl => args.jsonl = true,
            Act::FromCex => args.from_cex = true,
            Act::JsonOut => args.json_out = vals.first().cloned(),
            Act::Json => args.json = true,
            Act::ExpectViolation => args.expect_violation = true,
            Act::NoCheckInit => args.no_check_init = true,
        }
        Ok(())
    };
    let fail = |e: Option<String>| e.map_or(Parse::Help, Parse::Error);

    let consume_positionals = |start: usize, left: &mut usize, args: &mut Args| -> usize {
        let pat = &pattern[start..];
        let counts = (1..=*left).rev().find_map(|k| match_positionals(pat, k)).unwrap_or_default();
        let mut idx = start;
        for c in counts {
            let mut vals: Vec<&String> = argv[idx..idx + c].iter().collect();
            if pattern[idx..idx + c].contains(&'-') {
                if let Some(p) = vals.iter().position(|v| v.as_str() == "--") {
                    vals.remove(p);
                }
            }
            let v = vals.first().map(|s| (*s).clone());
            if *left == 2 {
                args.spec = v;
            } else {
                args.trace = v;
            }
            *left -= 1;
            idx += c;
        }
        idx
    };

    let max_option = options.keys().next_back().copied();
    let mut start = 0usize;
    while let Some(max_opt) = max_option.filter(|&m| start <= m) {
        let mut next_opt = start;
        while next_opt <= max_opt && !options.contains_key(&next_opt) {
            next_opt += 1;
        }
        if start != next_opt {
            let end = consume_positionals(start, &mut positionals_left, &mut args);
            if end > start {
                start = end;
                continue;
            }
            start = end;
        }
        if !options.contains_key(&start) {
            extras.extend(argv[start..next_opt].iter().cloned());
            start = next_opt;
        }
        // consume_optional
        let tuples = &options[&start];
        if tuples.len() > 1 {
            let names: Vec<&str> = tuples.iter().map(|t| t.opt.as_str()).collect();
            return Parse::Error(format!("ambiguous option: {} could match {}", argv[start], names.join(", ")));
        }
        let Tuple { act, opt, sep, explicit } = tuples[0].clone();
        let (mut act, mut opt, mut sep, mut explicit) = (act, opt, sep, explicit);
        let mut actions: Vec<(Act, Vec<String>)> = Vec::new();
        let stop;
        loop {
            let Some(a) = act else {
                extras.push(argv[start].clone());
                stop = start + 1;
                break;
            };
            let nargs = usize::from(matches!(a, Act::JsonOut | Act::Domain | Act::Map | Act::RequireAction));
            if let Some(ex) = explicit.clone() {
                if nargs == 0 && !opt[1..].starts_with('-') && !ex.is_empty() {
                    if sep.as_deref().is_some_and(|s| !s.is_empty()) || ex.starts_with('-') {
                        return Parse::Error(format!(
                            "argument {}: ignored explicit argument {}",
                            act_name(a),
                            py_repr(&ex)
                        ));
                    }
                    actions.push((a, Vec::new()));
                    let k = ex.chars().next().map_or(0, char::len_utf8);
                    let next_opt = format!("-{}", &ex[..k]);
                    match exact(&next_opt) {
                        Some(na) => {
                            act = Some(na);
                            opt = next_opt;
                            let rest = &ex[k..];
                            if rest.is_empty() {
                                sep = None;
                                explicit = None;
                            } else if let Some(r) = rest.strip_prefix('=') {
                                sep = Some("=".to_owned());
                                explicit = Some(r.to_owned());
                            } else {
                                sep = Some(String::new());
                                explicit = Some(rest.to_owned());
                            }
                            continue;
                        }
                        None => {
                            extras.push(format!("-{ex}"));
                            stop = start + 1;
                            break;
                        }
                    }
                } else if nargs == 1 {
                    actions.push((a, vec![ex]));
                    stop = start + 1;
                    break;
                } else {
                    return Parse::Error(format!(
                        "argument {}: ignored explicit argument {}",
                        act_name(a),
                        py_repr(&ex)
                    ));
                }
            }
            let s = start + 1;
            if nargs == 1 {
                if pattern.get(s) != Some(&'A') {
                    return Parse::Error(format!("argument {}: expected one argument", act_name(a)));
                }
                actions.push((a, vec![argv[s].clone()]));
                stop = s + 1;
            } else {
                actions.push((a, Vec::new()));
                stop = s;
            }
            break;
        }
        for (a, vals) in actions {
            if let Err(e) = take(a, &vals, &mut args) {
                return fail(e);
            }
        }
        start = stop;
    }
    let stop = consume_positionals(start, &mut positionals_left, &mut args);
    extras.extend(argv[stop..].iter().cloned());
    if positionals_left > 0 {
        let missing = if positionals_left == 2 { "SPEC, TRACE" } else { "TRACE" };
        return Parse::Error(format!("the following arguments are required: {missing}"));
    }
    if !extras.is_empty() {
        return Parse::Unrecognized(extras.join(" "));
    }
    Parse::Run(args)
}

/// Whitespace runs collapsed (`_one_line` before its `printable`).
fn collapse(m: &str) -> String {
    m.split(py_isspace).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" ")
}

/// `_one_line`: whitespace runs collapsed, then `printable`.
fn one_line(m: &str) -> String {
    printable(&collapse(m))
}

/// A diagnostic on stderr, best effort: a failed write is ignored, never a panic (`eprintln!` panics), and
/// the caller still exits 2 (Codex review of #148: stderr on `/dev/full` exited 101).
pub(super) fn diag(text: &str) {
    let mut err = std::io::stderr().lock();
    let _ = err.write_all(text.as_bytes()).and_then(|()| err.flush());
}

/// `[xiryu] PREFIX: message` (exit 2) for a message of plain text.
pub(super) fn fail(prefix: &str, m: &str) -> ExitCode {
    diag(&format!("[xiryu] {prefix}: {}\n", one_line(m)));
    ExitCode::from(2)
}

/// `[xiryu] ERROR: message` (exit 2) for a message of the check, which quotes the trace as J-text
/// (trace_json): shown as Python shows the strings it stands for.
fn fail_trace(m: &str) -> ExitCode {
    diag(&format!("[xiryu] ERROR: {}\n", jprintable(&collapse(m))));
    ExitCode::from(2)
}

/// `trace_check._is_stdin_target`.
pub(super) fn is_stdin_target(raw: &str) -> bool {
    if raw == "-" {
        return true;
    }
    if cfg!(windows) {
        return false;
    }
    let joined = if raw.starts_with('/') {
        raw.to_owned()
    } else {
        let cwd = std::env::current_dir().map(|p| p.to_string_lossy().into_owned()).unwrap_or_default();
        if cwd.ends_with('/') {
            format!("{cwd}{raw}")
        } else {
            format!("{cwd}/{raw}")
        }
    };
    let abs = posix_normpath(&joined);
    if matches!(abs.as_str(), "/dev/stdin" | "/dev/fd/0" | "/proc/self/fd/0") {
        return true;
    }
    abs.strip_prefix("/proc/")
        .and_then(|r| r.strip_suffix("/fd/0"))
        .is_some_and(|pid| !pid.is_empty() && pid.chars().all(|c| py_decimal(c).is_some()))
}

/// `runner._read_input(Path(raw))`.
fn read_input(raw: &str) -> Result<String, String> {
    let shown = py_path_str(Path::new(raw));
    let bytes = fs::read(&shown).map_err(|e| format!("cannot read {shown}: {}", py_strerror(&e)))?;
    String::from_utf8(bytes).map_err(|e| {
        let reason = py_utf8_reason(e.as_bytes(), &e.utf8_error());
        format!("cannot read {shown}: not UTF-8 text ({reason})")
    })
}

/// `_read_stdin_utf8(what)`.
fn read_stdin_what(what: &str) -> Result<String, String> {
    let mut bytes = Vec::new();
    std::io::stdin()
        .lock()
        .read_to_end(&mut bytes)
        .map_err(|e| format!("cannot read {what} from stdin: {}", py_strerror(&e)))?;
    String::from_utf8(bytes).map_err(|e| {
        let reason = py_utf8_reason(e.as_bytes(), &e.utf8_error());
        format!("cannot read {what} from stdin: not UTF-8 text ({reason})")
    })
}

/// `_read_stdin_utf8("trace")`.
fn read_stdin_trace() -> Result<String, String> {
    read_stdin_what("trace")
}

/// `_write_json_out`: parent directories made, then the file written.
pub(super) fn write_json_out(json_out: &str, payload: &str) -> Result<(), String> {
    let target = PathBuf::from(py_path_str(Path::new(json_out)));
    let res = match target.parent() {
        Some(p) => fs::create_dir_all(p),
        None => Ok(()),
    }
    .and_then(|()| fs::write(&target, payload));
    res.map_err(|e| format!("cannot write {json_out}: {}", py_strerror(&e)))
}

/// Python's exception class for an `OSError` with this errno (PEP 3151; the ones a write can raise).
fn os_error_class(e: &std::io::Error) -> &'static str {
    #[cfg(unix)]
    {
        // Linux and macOS numbers: EPERM 1, EINTR 4, EACCES 13, EAGAIN 11 / 35, EPIPE 32,
        // ECONNRESET 104 / 54, ESHUTDOWN 108 / 58.
        let (eagain, econnreset, eshutdown) = if cfg!(target_os = "linux") { (11, 104, 108) } else { (35, 54, 58) };
        match e.raw_os_error() {
            Some(32) => return "BrokenPipeError",
            Some(n) if n == eshutdown => return "BrokenPipeError",
            Some(n) if n == econnreset => return "ConnectionResetError",
            Some(n) if n == eagain => return "BlockingIOError",
            Some(4) => return "InterruptedError",
            Some(1 | 13) => return "PermissionError",
            _ => {}
        }
    }
    let _ = e;
    "OSError"
}

/// The verdict or the report on stdout. A failed write is Python's `aborted (...)` error: exit 2 and no
/// verdict, never the report's exit code (Codex review of #148: stdout on `/dev/full` exited 0 / 1).
pub(super) fn write_stdout(s: &str) -> Result<(), ExitCode> {
    // A stdout closed at start is /dev/null for a Rust program (the runtime reopens fds 0-2), so a write
    // there succeeds; Python has no `sys.stdout` then and aborts (exit 2). That difference is accepted.
    let mut out = std::io::stdout().lock();
    let res = out.write_all(s.as_bytes()).and_then(|()| out.flush());
    res.map_err(|e| {
        let detail = match e.raw_os_error() {
            Some(n) => format!("[Errno {n}] {}", py_strerror(&e)),
            None => py_strerror(&e),
        };
        diag(&format!("[xiryu] ERROR: aborted ({}: {}); no verdict\n", os_error_class(&e), one_line(&detail)));
        ExitCode::from(2)
    })
}

/// File-level overwrite check is handled natively inside each `trace` subcommand handler;
/// remove once no external caller references `keep_inputs`.

/// `xiryu trace check ARGS` (`args`: the words after `check`).
pub fn cmd_trace_check(argv: &[String]) -> ExitCode {
    let args = match parse_args(argv) {
        Parse::Run(a) => a,
        Parse::Help => {
            return match write_stdout(&format!("{USAGE}{HELP_BODY}")) {
                Ok(()) => ExitCode::SUCCESS,
                Err(code) => code,
            };
        }
        Parse::Error(m) => {
            diag(&format!("{USAGE}xiryu trace check: error: {m}\n"));
            return ExitCode::from(2);
        }
        Parse::Unrecognized(m) => {
            diag(&format!("{TOP_USAGE}xiryu: error: unrecognized arguments: {m}\n"));
            return ExitCode::from(2);
        }
    };
    let (Some(spec_arg), Some(trace_arg)) = (args.spec.as_deref(), args.trace.as_deref()) else {
        return fail("ERROR", "trace check: internal error (TypeError): missing SPEC or TRACE; no verdict");
    };
    if is_stdin_target(spec_arg) && is_stdin_target(trace_arg) {
        return fail("ERROR", "SPEC and TRACE cannot both point to stdin");
    }
    if let Some(map_arg) = args.map.as_deref() {
        if is_stdin_target(map_arg) && (is_stdin_target(spec_arg) || is_stdin_target(trace_arg)) {
            return fail("ERROR", "--map cannot share stdin with SPEC or TRACE");
        }
    }
    if !args.require_actions.is_empty() && args.map.is_none() {
        return fail("ERROR", "--require-action requires --map");
    }
    let spec_text = match read_input(spec_arg) {
        Ok(t) => t,
        Err(m) => return fail("ERROR", &m),
    };
    let map_text = match args.map.as_deref() {
        Some(p) => match read_input(p) {
            Ok(t) => Some(t),
            Err(m) => return fail("ERROR", &m),
        },
        None => None,
    };
    let (base_dir, source_name) = include_base_for_path(Path::new(&py_path_str(Path::new(spec_arg))));
    let trace_text = match if trace_arg == "-" { read_stdin_trace() } else { read_input(trace_arg) } {
        Ok(t) => t,
        Err(m) => return fail("ERROR", &m),
    };
    let fmt = if args.jsonl {
        Fmt::Jsonl
    } else if args.from_cex {
        Fmt::Cex
    } else {
        Fmt::Json
    };
    let opts = CheckOptions { fmt, expect_violation: args.expect_violation, check_init: !args.no_check_init };
    let source = Source { text: &spec_text, base: base_dir.as_deref(), name: source_name.as_deref() };
    let checked = match (args.domain.as_deref().map(|d| traced(d, source)), map_text.as_deref()) {
        (Some(Ok(spec)), Some(mt)) => spec.check_mapped(
            &trace_text,
            mt,
            args.map.as_deref().unwrap_or("--map"),
            &args.require_actions,
            opts,
        ),
        (Some(Ok(spec)), None) => spec.check(&trace_text, opts),
        (Some(Err(e)), _) => return super::options::finish(Err(e)),
        (None, Some(mt)) => check_trace_mapped(
            source.text,
            &trace_text,
            mt,
            args.map.as_deref().unwrap_or("--map"),
            &args.require_actions,
            source.base,
            source.name,
            opts,
        ),
        (None, None) => check_trace(source.text, &trace_text, source.base, source.name, opts),
    };
    let report = match checked {
        Ok(r) => with_trace_scope(r),
        Err(TraceError::Spec(m)) => return fail("SPEC ERROR", &m),
        Err(TraceError::Annotation(a)) => return fail("ANNOTATION ERROR", &a.to_string()),
        Err(TraceError::Error(m)) => return fail_trace(&m),
    };
    let payload = report.dumps_indented() + "\n";
    let json_out = args.json_out.as_deref();
    let domain_file = args.domain.as_deref().map(super::options::domain_file);
    let inputs: Vec<&str> = args
        .spec
        .iter()
        .chain(&args.trace)
        .chain(&args.map)
        .chain(&domain_file)
        .map(String::as_str)
        .collect();
    if let Err(m) = super::options::keep_inputs(&[("--json-out", json_out)], &inputs) {
        return fail("ERROR", &m);
    }
    let stdout_text = if args.json {
        if let Some(path) = json_out.filter(|p| *p != "-") {
            if let Err(m) = write_json_out(path, &payload) {
                return fail("ERROR", &m);
            }
        }
        report.dumps_compact() + "\n"
    } else if json_out == Some("-") {
        payload
    } else {
        if let Some(path) = json_out {
            if let Err(m) = write_json_out(path, &payload) {
                return fail("ERROR", &m);
            }
        }
        format_text_report(&report)
    };
    if let Err(code) = write_stdout(&stdout_text) {
        return code;
    }
    let code = match report.get("exit_code") {
        Some(Out::Int(c)) => *c as u8,
        _ => 2,
    };
    ExitCode::from(code)
}

fn domain_expr_count(spec: &Spec) -> usize {
    spec.decls
        .iter()
        .filter(|d| d.kind != DeclKind::Bool)
        .map(|d| {
            let n = d.values.len();
            1 + n * n.saturating_sub(1) / 2
        })
        .sum()
}

fn cli_err_msg(e: super::tools::CliErr) -> String {
    match e {
        super::tools::CliErr::Msg(m) | super::tools::CliErr::Spec(m) => m,
    }
}

fn conf_err_to_refine(e: crate::conformance::ConfErr) -> TraceRefineError {
    match e {
        crate::conformance::ConfErr::Annotation(m) => TraceRefineError::Annotation(m),
        crate::conformance::ConfErr::Cli(super::tools::CliErr::Spec(m)) => TraceRefineError::Spec(m),
        crate::conformance::ConfErr::Cli(super::tools::CliErr::Msg(m)) => TraceRefineError::Error(m),
        crate::conformance::ConfErr::Msg(m)
        | crate::conformance::ConfErr::Limit(_, m)
        | crate::conformance::ConfErr::Unsupported(m) => TraceRefineError::Error(m),
    }
}

fn init_solver_config() -> Result<SolverConfig, TraceRefineError> {
    let cadical = find_cadical().map_err(|e| TraceRefineError::Error(cli_err_msg(e)))?;
    let kernel = find_kernel("XIRYU_KERNEL", "xiryu-kernel")
        .map_err(|e| TraceRefineError::Error(cli_err_msg(e)))?;
    verify_kernel_protocol(&kernel).map_err(|e| TraceRefineError::Error(e.message().to_owned()))?;
    let threads = std::thread::available_parallelism().map_or(1, |n| n.get().min(16));
    Ok(SolverConfig {
        cadical,
        kernel,
        threads,
        skip_protocol_check: true,
        cancel: None,
        parent_cancel: None,
    })
}

fn is_trace_cert_name(name: &str) -> bool {
    let Some(rest) = name.strip_prefix("trace") else { return false };
    let Some((digits, ext)) = rest.split_once('.') else { return false };
    matches!(ext, "cnf" | "drat") && !digits.is_empty() && digits.bytes().all(|b| b.is_ascii_digit())
}

fn resolve_path_for_compare(path: &Path) -> PathBuf {
    if let Ok(c) = fs::canonicalize(path) {
        return c;
    }
    let start = std::path::absolute(path).unwrap_or_else(|_| path.to_path_buf());
    let mut queue: std::collections::VecDeque<PathBuf> = start
        .components()
        .map(|c| PathBuf::from(c.as_os_str()))
        .collect();
    let mut resolved = PathBuf::new();
    let mut hops = 0usize;
    while let Some(comp) = queue.pop_front() {
        let s = comp.as_os_str();
        if s == "." {
            continue;
        }
        if s == ".." {
            if resolved.parent().is_some() {
                resolved.pop();
            }
            continue;
        }
        resolved.push(&comp);
        if hops < 40 {
            if let Ok(meta) = fs::symlink_metadata(&resolved) {
                if meta.file_type().is_symlink() {
                    if let Ok(target) = fs::read_link(&resolved) {
                        hops += 1;
                        if target.is_absolute() {
                            resolved.clear();
                        } else {
                            resolved.pop();
                        }
                        let mut prefix: Vec<PathBuf> = target
                            .components()
                            .map(|c| PathBuf::from(c.as_os_str()))
                            .collect();
                        while let Some(pc) = prefix.pop() {
                            queue.push_front(pc);
                        }
                        continue;
                    }
                }
            }
        }
        if let Ok(c) = fs::canonicalize(&resolved) {
            resolved = c;
        }
    }
    resolved
}

fn create_exclusive_temp(dir: &Path, label: &str, bytes: &[u8]) -> Result<PathBuf, TraceRefineError> {
    use std::sync::atomic::{AtomicU64, Ordering};
    static SEQ: AtomicU64 = AtomicU64::new(0);
    let pid = std::process::id();
    for _ in 0..64 {
        let n = SEQ.fetch_add(1, Ordering::Relaxed);
        let candidate = dir.join(format!(".{label}.tmp.{pid}.{n}"));
        match fs::OpenOptions::new().write(true).create_new(true).open(&candidate) {
            Ok(mut file) => {
                if let Err(e) = file.write_all(bytes).and_then(|()| file.flush()) {
                    drop(file);
                    let _ = fs::remove_file(&candidate);
                    return Err(TraceRefineError::Error(format!(
                        "cannot write certificate to {}: {}",
                        dir.display(),
                        py_strerror(&e)
                    )));
                }
                return Ok(candidate);
            }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => {
                return Err(TraceRefineError::Error(format!(
                    "cannot write certificate to {}: {}",
                    dir.display(),
                    py_strerror(&e)
                )));
            }
        }
    }
    Err(TraceRefineError::Error(format!(
        "cannot allocate unique temporary certificate file in {}",
        dir.display()
    )))
}

fn pick_backup_path(dir: &Path, label: &str) -> Result<PathBuf, TraceRefineError> {
    use std::sync::atomic::{AtomicU64, Ordering};
    static BAK_SEQ: AtomicU64 = AtomicU64::new(0);
    let pid = std::process::id();
    for _ in 0..64 {
        let n = BAK_SEQ.fetch_add(1, Ordering::Relaxed);
        let candidate = dir.join(format!(".{label}.bak.{pid}.{n}"));
        if fs::symlink_metadata(&candidate).is_err() {
            return Ok(candidate);
        }
    }
    Err(TraceRefineError::Error(format!(
        "cannot allocate unique backup path in {}",
        dir.display()
    )))
}

struct HostSpecLoader;

impl SpecLoader for HostSpecLoader {
    fn load_spec(
        &self,
        spec_text: &str,
        base_dir: Option<&Path>,
        source_name: Option<&str>,
        domain: Option<&str>,
        spec_path: Option<&Path>,
    ) -> Result<LoadedSpec, TraceRefineError> {
        if let Some(dom) = domain {
            let schema = load_decl_schema("trace refine", dom).map_err(conf_err_to_refine)?;
            let src_label = spec_path
                .map(|p| py_path_str(p))
                .or_else(|| source_name.map(str::to_owned));
            let source = Source {
                text: spec_text,
                base: base_dir,
                name: src_label.as_deref(),
            };
            let (decl, xry) = translate_decl(&schema, source, TvScope::IncludeTransitions)
                .map_err(conf_err_to_refine)?;
            let spec = parse_xry_spec(&xry).map_err(TraceRefineError::Spec)?;
            let sem = xiryu_decl_semantics::build_semantics(&decl)
                .map_err(|e| TraceRefineError::Spec(e.message))?;
            let (sem, _) = crate::decl::sem_object_to_tv(&sem).map_err(TraceRefineError::Error)?;
            let cfg = init_solver_config()?;
            let tv = validate_translation_for(&cfg, &sem, &spec, TvScope::IncludeTransitions)
                .map_err(|e| TraceRefineError::Error(e.message().to_owned()))?;
            let label = src_label.as_deref().unwrap_or("<spec>");
            if let Some(why) = tv.failure(label, &schema.name) {
                return Err(TraceRefineError::Error(why));
            }
            if spec.mode == Mode::Bmc && spec.steps == 0 {
                return Err(TraceRefineError::Error(format!(
                    "trace refine --domain: {label} has `steps 0`, so its translation validation does not \
                     cover the step relation a trace needs; use `steps >= 1` (no verdict)"
                )));
            }
            let names = Names::domain(&decl, &spec).map_err(conf_err_to_refine)?;
            let dec = domain_expr_count(&spec);
            Ok(LoadedSpec {
                spec,
                names,
                domain: Some(dom.to_owned()),
                domain_expr_count: dec,
            })
        } else {
            let resolved = resolve_includes(spec_text, "include", true, base_dir, source_name)
                .map_err(|e| TraceRefineError::Spec(e.message))?;
            let xry_lines: Vec<XryLine<'_>> = resolved
                .iter()
                .map(|sl| XryLine {
                    text: sl.text.as_str(),
                    file: sl.file.as_deref(),
                    line_no: sl.line_no,
                })
                .collect();
            let spec = parse_xry_resolved(&xry_lines).map_err(TraceRefineError::Spec)?;
            read_xry_annotations(spec_text, base_dir, source_name, &spec)
                .map_err(|e| TraceRefineError::Annotation(e.to_string()))?;
            let names = Names::xry(&spec);
            let dec = domain_expr_count(&spec);
            Ok(LoadedSpec {
                spec,
                names,
                domain: None,
                domain_expr_count: dec,
            })
        }
    }
}

struct HostKernelCertifier {
    cfg: RefCell<Option<SolverConfig>>,
}

impl HostKernelCertifier {
    fn new() -> Self {
        Self { cfg: RefCell::new(None) }
    }

    fn config(&self) -> Result<SolverConfig, TraceRefineError> {
        if let Some(cfg) = self.cfg.borrow().as_ref() {
            return Ok(cfg.clone());
        }
        let cfg = init_solver_config()?;
        *self.cfg.borrow_mut() = Some(cfg.clone());
        Ok(cfg)
    }
}

impl KernelCertifier for HostKernelCertifier {
    fn check_sat(&self, cnf: &crate::cnf::CompiledCnf) -> Result<KernelSatResult, TraceRefineError> {
        let cfg = self.config()?;
        let (outcome, _) = solve_and_certify_capturing(&cfg, cnf)
            .map_err(|e| TraceRefineError::Error(e.message().to_owned()))?;
        match outcome {
            // `validated_model` returns 1-indexed `vals[v]`; Spec contract is 0-indexed `assignment[v - 1]`.
            SolveOutcome::Sat(vals) => {
                if vals.len() < cnf.num_vars + 1 {
                    return Err(TraceRefineError::Error(
                        "trace refine: CaDiCaL returned a truncated SAT model".to_owned(),
                    ));
                }
                Ok(KernelSatResult::Sat(vals[1..=cnf.num_vars].to_vec()))
            }
            SolveOutcome::Unsat(_) => Ok(KernelSatResult::Unsat),
            SolveOutcome::Rejected(detail) => Err(TraceRefineError::Error(format!(
                "trace refine: xiryu-kernel rejected proof for explainable prefix: {detail}"
            ))),
        }
    }

    fn certify_unsat(&self, cnf: &crate::cnf::CompiledCnf) -> Result<KernelCertResult, TraceRefineError> {
        let cfg = self.config()?;
        let (outcome, artifact) = solve_and_certify_capturing(&cfg, cnf)
            .map_err(|e| TraceRefineError::Error(e.message().to_owned()))?;
        match outcome {
            SolveOutcome::Sat(_) => Err(TraceRefineError::Error(
                "trace refine: the certificate CNF is satisfiable although the belief set is empty \
                 (encoder/checker disagreement; no certificate, no verdict)"
                    .to_owned(),
            )),
            SolveOutcome::Unsat(_) => {
                let Some(art) = artifact else {
                    return Err(TraceRefineError::Error(
                        "trace refine: internal error: missing DRAT artifact after kernel acceptance".to_owned(),
                    ));
                };
                Ok(KernelCertResult::Accepted {
                    cnf_bytes: art.cnf_bytes,
                    drat_bytes: art.drat_bytes,
                })
            }
            SolveOutcome::Rejected(detail) => Ok(KernelCertResult::Rejected { detail }),
        }
    }
}

#[cfg(unix)]
fn file_id(path: &Path) -> Option<(u64, u64)> {
    use std::os::unix::fs::MetadataExt;
    fs::metadata(path).ok().map(|m| (m.dev(), m.ino()))
}

#[cfg(not(unix))]
fn file_id(_path: &Path) -> Option<(u64, u64)> {
    None
}

fn norm_json_out_for_check(raw: &str) -> Option<String> {
    if raw == "-" {
        return None;
    }
    let n = py_path_str(Path::new(raw));
    // `options::keep_files` treats literal "-" as stdout for `--json-out`, and trailing slashes
    // like `./-/` fail `is_file()` on Unix even though `write_json_out` normalizes them to `-`.
    Some(if n == "-" { "./-".to_owned() } else { n })
}

struct HostReportSink {
    protected: RefCell<Vec<PathBuf>>,
    protected_ids: RefCell<std::collections::HashSet<(u64, u64)>>,
    raw_inputs: RefCell<Vec<String>>,
    /// Track `--json-out` separately from input `protected`/`protected_ids` so a second
    /// `check_output_path` call from inside `engine.run` never self-collides, while
    /// `--emit-certificate` still refuses to overwrite `--json-out`.
    reserved_json_out: RefCell<Option<(PathBuf, Option<(u64, u64)>)>>,
}

impl HostReportSink {
    fn new() -> Self {
        Self {
            protected: RefCell::new(Vec::new()),
            protected_ids: RefCell::new(std::collections::HashSet::new()),
            raw_inputs: RefCell::new(Vec::new()),
            reserved_json_out: RefCell::new(None),
        }
    }

    fn check_not_protected(&self, target: &Path, label: &str) -> Result<(), TraceRefineError> {
        let norm_str = py_path_str(target);
        let norm = Path::new(&norm_str);
        let raw_inputs = self.raw_inputs.borrow();
        let refs: Vec<&str> = raw_inputs.iter().map(String::as_str).collect();
        super::options::keep_inputs(
            &[(
                if label == "--emit-certificate" { "--emit-certificate" } else { "--json-out" },
                Some(norm_str.as_str()),
            )],
            &refs,
        )
        .map_err(TraceRefineError::Error)?;
        let resolved = resolve_path_for_compare(norm);
        let id = file_id(norm);
        if self.protected.borrow().iter().any(|p| p == &resolved)
            || (label == "--emit-certificate"
                && self
                    .reserved_json_out
                    .borrow()
                    .as_ref()
                    .is_some_and(|(jp, jid)| jp == &resolved || (id.is_some() && *jid == id)))
        {
            return Err(TraceRefineError::Error(format!(
                "refusing to overwrite protected path via {label}: {}",
                target.display()
            )));
        }
        if let Some(id) = id {
            if self.protected_ids.borrow().contains(&id) {
                return Err(TraceRefineError::Error(format!(
                    "refusing to overwrite protected file (hardlink/alias) via {label}: {}",
                    target.display()
                )));
            }
        }
        Ok(())
    }

    fn write_certificates_with<F>(
        &self,
        certs: &[PendingCertificate],
        mut rename_fn: F,
    ) -> Result<Vec<(PathBuf, PathBuf)>, TraceRefineError>
    where
        F: FnMut(&Path, &Path) -> std::io::Result<()>,
    {
        if certs.is_empty() {
            return Ok(Vec::new());
        }
        // 1. Preflight every destination (path + file-id/hardlink identity) before creating dirs or temps.
        let mut seen_dests: std::collections::HashSet<PathBuf> = std::collections::HashSet::new();
        let mut seen_ids: std::collections::HashSet<(u64, u64)> = std::collections::HashSet::new();
        let mut planned: Vec<(PathBuf, PathBuf)> = Vec::with_capacity(certs.len());
        for cert in certs {
            let cnf_path = cert.out_dir.join(format!("{}.cnf", cert.stem));
            let drat_path = cert.out_dir.join(format!("{}.drat", cert.stem));
            self.check_not_protected(&cnf_path, "--emit-certificate")?;
            self.check_not_protected(&drat_path, "--emit-certificate")?;
            for dest in [&cnf_path, &drat_path] {
                if dest.is_dir() {
                    return Err(TraceRefineError::Error(format!(
                        "cannot write certificate to {}: destination is a directory",
                        dest.display()
                    )));
                }
                let resolved = resolve_path_for_compare(dest);
                if !seen_dests.insert(resolved) {
                    return Err(TraceRefineError::Error(format!(
                        "duplicate certificate destination in batch: {}",
                        dest.display()
                    )));
                }
                if let Some(id) = file_id(dest) {
                    if !seen_ids.insert(id) {
                        return Err(TraceRefineError::Error(format!(
                            "duplicate certificate file identity (hardlink) in batch: {}",
                            dest.display()
                        )));
                    }
                }
            }
            planned.push((cnf_path, drat_path));
        }

        // 2. Ensure directories exist and re-verify destinations (in case symlinks appeared).
        for (cert, (cnf_path, drat_path)) in certs.iter().zip(&planned) {
            fs::create_dir_all(&cert.out_dir).map_err(|e| {
                TraceRefineError::Error(format!(
                    "cannot write certificate to {}: {}",
                    cert.out_dir.display(),
                    py_strerror(&e)
                ))
            })?;
            self.check_not_protected(cnf_path, "--emit-certificate")?;
            self.check_not_protected(drat_path, "--emit-certificate")?;
        }

        // 3. Stage the entire batch into exclusive `create_new(true)` temp files.
        let mut staged: Vec<(PathBuf, PathBuf)> = Vec::with_capacity(certs.len());
        let cleanup_staged = |items: &[(PathBuf, PathBuf)]| {
            for (c, d) in items {
                let _ = fs::remove_file(c);
                let _ = fs::remove_file(d);
            }
        };
        for cert in certs {
            let cnf_tmp = match create_exclusive_temp(&cert.out_dir, &format!("{}.cnf", cert.stem), &cert.cnf_bytes) {
                Ok(p) => p,
                Err(e) => {
                    cleanup_staged(&staged);
                    return Err(e);
                }
            };
            let drat_tmp = match create_exclusive_temp(&cert.out_dir, &format!("{}.drat", cert.stem), &cert.drat_bytes) {
                Ok(p) => p,
                Err(e) => {
                    let _ = fs::remove_file(&cnf_tmp);
                    cleanup_staged(&staged);
                    return Err(e);
                }
            };
            staged.push((cnf_tmp, drat_tmp));
        }

        // 4. Publish every file with per-file backup and full batch rollback (surfacing recovery errors).
        struct PublishedFile {
            dest: PathBuf,
            backup: Option<PathBuf>,
        }
        let mut published_files: Vec<PublishedFile> = Vec::with_capacity(certs.len() * 2);
        let rollback = |items: Vec<PublishedFile>, remaining_staged: &[(PathBuf, PathBuf)], rfn: &mut F| -> Vec<String> {
            let mut rec_errs = Vec::new();
            for pf in items.into_iter().rev() {
                if let Err(e) = fs::remove_file(&pf.dest) {
                    if e.kind() != std::io::ErrorKind::NotFound {
                        rec_errs.push(format!("remove {}: {}", pf.dest.display(), py_strerror(&e)));
                    }
                }
                if let Some(bak) = pf.backup {
                    if let Err(e) = rfn(&bak, &pf.dest) {
                        rec_errs.push(format!(
                            "restore {} from {}: {}",
                            pf.dest.display(),
                            bak.display(),
                            py_strerror(&e)
                        ));
                    }
                }
            }
            cleanup_staged(remaining_staged);
            rec_errs
        };
        let format_pub_err = |out_dir: &Path, cause: &str, rec_errs: Vec<String>| -> TraceRefineError {
            if rec_errs.is_empty() {
                TraceRefineError::Error(format!(
                    "cannot write certificate to {}: {cause}",
                    out_dir.display()
                ))
            } else {
                TraceRefineError::Error(format!(
                    "cannot write certificate to {}: {cause} (rollback errors: {})",
                    out_dir.display(),
                    rec_errs.join("; ")
                ))
            }
        };

        for idx in 0..certs.len() {
            let out_dir = &certs[idx].out_dir;
            let stem = &certs[idx].stem;
            let (cnf_path, drat_path) = (&planned[idx].0, &planned[idx].1);
            let (cnf_tmp, drat_tmp) = (staged[idx].0.clone(), staged[idx].1.clone());
            for (kind, dest, tmp) in [("cnf", cnf_path, cnf_tmp), ("drat", drat_path, drat_tmp)] {
                let backup = if fs::symlink_metadata(dest).is_ok() {
                    let bak = match pick_backup_path(out_dir, &format!("{stem}.{kind}")) {
                        Ok(p) => p,
                        Err(e) => {
                            let rec = rollback(published_files, &staged[idx..], &mut rename_fn);
                            return Err(format_pub_err(out_dir, e.message(), rec));
                        }
                    };
                    if let Err(e) = rename_fn(dest, &bak) {
                        let rec = rollback(published_files, &staged[idx..], &mut rename_fn);
                        return Err(format_pub_err(out_dir, &py_strerror(&e), rec));
                    }
                    Some(bak)
                } else {
                    None
                };
                if let Err(e) = rename_fn(&tmp, dest) {
                    let mut rec = Vec::new();
                    if let Some(bak) = &backup {
                        if let Err(re) = rename_fn(bak, dest) {
                            rec.push(format!(
                                "restore {} from {}: {}",
                                dest.display(),
                                bak.display(),
                                py_strerror(&re)
                            ));
                        }
                    }
                    let _ = fs::remove_file(&tmp);
                    rec.extend(rollback(published_files, &staged[idx..], &mut rename_fn));
                    return Err(format_pub_err(out_dir, &py_strerror(&e), rec));
                }
                published_files.push(PublishedFile {
                    dest: dest.clone(),
                    backup,
                });
            }
        }

        // 5. All renames succeeded: delete temporary backups.
        for pf in published_files {
            if let Some(bak) = pf.backup {
                let _ = fs::remove_file(&bak);
            }
        }
        Ok(planned)
    }
}

impl ReportSink for HostReportSink {
    fn check_output_path(
        &self,
        json_out: Option<&str>,
        certificate_dir: Option<&Path>,
        inputs: &[&str],
    ) -> Result<(), TraceRefineError> {
        // Stdout is strictly the raw literal "-"; `./-` is a file path written via `py_path_str`!
        let norm_json = json_out.and_then(norm_json_out_for_check);
        let norm_json_ref = norm_json.as_deref();
        // Union with previously registered inputs so a narrower follow-up call from the engine
        // never drops resolved named/directory domain inputs registered by the CLI host.
        // Normalize input paths via `py_path_str` to match `read_input`.
        let mut raw = self.raw_inputs.borrow().clone();
        let mut has_stdin_input = false;
        for s in inputs {
            if s.is_empty() {
                continue;
            }
            if is_stdin_target(s) {
                has_stdin_input = true;
                continue;
            }
            let ns = py_path_str(Path::new(s));
            if !raw.iter().any(|e| e == &ns) {
                raw.push(ns);
            }
        }
        let raw_refs: Vec<&str> = raw.iter().map(String::as_str).collect();
        super::options::keep_inputs(&[("--json-out", norm_json_ref)], &raw_refs)
            .map_err(TraceRefineError::Error)?;
        let mut protected = self.protected.borrow().clone();
        let mut protected_ids = self.protected_ids.borrow().clone();
        if norm_json_ref.is_some() || certificate_dir.is_some() {
            if has_stdin_input {
                if let Some(id) = stdin_file_id().map_err(|e| TraceRefineError::Error(e.message))? {
                    protected_ids.insert(id);
                }
            }
            for p in &collect_recursive_inputs(&raw) {
                let rp = resolve_path_for_compare(p);
                if !protected.contains(&rp) {
                    protected.push(rp);
                }
                if let Some(id) = file_id(p) {
                    protected_ids.insert(id);
                }
            }
        } else {
            for s in &raw {
                let p = Path::new(s);
                let rp = resolve_path_for_compare(p);
                if !protected.contains(&rp) {
                    protected.push(rp);
                }
                if let Some(id) = file_id(p) {
                    protected_ids.insert(id);
                }
            }
        }
        let mut reserved_json = self.reserved_json_out.borrow().clone();
        if let Some(out) = norm_json_ref {
            let out_path = Path::new(out);
            let target = resolve_path_for_compare(out_path);
            let out_id = file_id(out_path);
            if protected.iter().any(|p| p == &target)
                || out_id.is_some_and(|id| protected_ids.contains(&id))
            {
                return Err(TraceRefineError::Error(format!(
                    "--json-out would overwrite the input {}",
                    printable(out)
                )));
            }
            if let Some(cert_dir) = certificate_dir {
                let cert_resolved = resolve_path_for_compare(cert_dir);
                let name = target.file_name().and_then(|n| n.to_str()).unwrap_or("");
                if target.parent() == Some(cert_resolved.as_path()) && is_trace_cert_name(name) {
                    return Err(TraceRefineError::Error(format!(
                        "--json-out {out} would overwrite a certificate file in --emit-certificate {}",
                        cert_dir.display()
                    )));
                }
            }
            reserved_json = Some((target, out_id));
        }
        if let Some(cert_dir) = certificate_dir {
            let cert_resolved = resolve_path_for_compare(cert_dir);
            let cert_id = file_id(cert_dir);
            if protected.iter().any(|p| p == &cert_resolved)
                || cert_id.is_some_and(|id| protected_ids.contains(&id))
                || reserved_json
                    .as_ref()
                    .is_some_and(|(jp, jid)| jp == &cert_resolved || (cert_id.is_some() && *jid == cert_id))
            {
                return Err(TraceRefineError::Error(format!(
                    "--emit-certificate {} collides with a protected input or --json-out path",
                    cert_dir.display()
                )));
            }
        }
        *self.raw_inputs.borrow_mut() = raw;
        *self.protected.borrow_mut() = protected;
        *self.protected_ids.borrow_mut() = protected_ids;
        *self.reserved_json_out.borrow_mut() = reserved_json;
        Ok(())
    }

    fn write_certificate(
        &self,
        out_dir: &Path,
        stem: &str,
        cnf_bytes: &[u8],
        drat_bytes: &[u8],
    ) -> Result<(PathBuf, PathBuf), TraceRefineError> {
        let mut published = self.write_certificates(&[PendingCertificate {
            out_dir: out_dir.to_path_buf(),
            stem: stem.to_owned(),
            cnf_bytes: cnf_bytes.to_vec(),
            drat_bytes: drat_bytes.to_vec(),
        }])?;
        published
            .pop()
            .ok_or_else(|| TraceRefineError::Error("internal error: empty certificate batch".to_owned()))
    }

    fn write_certificates(
        &self,
        certs: &[PendingCertificate],
    ) -> Result<Vec<(PathBuf, PathBuf)>, TraceRefineError> {
        self.write_certificates_with(certs, |from, to| fs::rename(from, to))
    }

    fn write_json_file(&self, path: &str, payload: &str) -> Result<(), TraceRefineError> {
        write_json_out(path, payload).map_err(TraceRefineError::Error)
    }

    fn write_stdout(&self, text: &str) -> Result<(), TraceRefineError> {
        let mut out = std::io::stdout().lock();
        out.write_all(text.as_bytes()).and_then(|()| out.flush()).map_err(|e| {
            let detail = match e.raw_os_error() {
                Some(n) => format!("[Errno {n}] {}", py_strerror(&e)),
                None => py_strerror(&e),
            };
            TraceRefineError::Error(format!("aborted ({}: {}); no verdict", os_error_class(&e), one_line(&detail)))
        })
    }
}

fn trace_refine_err_to_concurrent(e: TraceRefineError) -> ConcurrentError {
    match e {
        TraceRefineError::Spec(m) => ConcurrentError::Spec(m),
        TraceRefineError::Annotation(m) => ConcurrentError::Annotation(m),
        TraceRefineError::Obs(m) => ConcurrentError::Obs(m),
        TraceRefineError::Usage(m) => ConcurrentError::Usage(m),
        TraceRefineError::Error(m) => ConcurrentError::Error(m),
    }
}

struct HostConcurrentSpecLoader;

impl ConcurrentSpecLoader for HostConcurrentSpecLoader {
    fn load_spec(
        &self,
        spec_text: &str,
        base_dir: Option<&Path>,
        source_name: Option<&str>,
    ) -> Result<LoadedConcurrentSpec, ConcurrentError> {
        let resolved = resolve_includes(spec_text, "include", true, base_dir, source_name)
            .map_err(|e| ConcurrentError::Spec(e.message))?;
        let xry_lines: Vec<XryLine<'_>> = resolved
            .iter()
            .map(|sl| XryLine {
                text: sl.text.as_str(),
                file: sl.file.as_deref(),
                line_no: sl.line_no,
            })
            .collect();
        let (spec, action_frames) =
            parse_xry_resolved_with_frames(&xry_lines).map_err(ConcurrentError::Spec)?;
        if !spec.maps.is_empty() {
            return Err(ConcurrentError::Spec(maps_unsupported_message("trace refine --concurrent")));
        }
        read_xry_annotations(spec_text, base_dir, source_name, &spec)
            .map_err(|e| ConcurrentError::Annotation(e.to_string()))?;
        let names = Names::xry(&spec);
        // Raw `.xry` has 0 leading domain-emitted rules (`trace_concurrent_spec::LoadedConcurrentSpec`).
        Ok(LoadedConcurrentSpec {
            spec,
            names,
            domain_expr_count: 0,
            action_frames,
        })
    }
}

struct HostConcurrentKernelCertifier {
    inner: HostKernelCertifier,
}

impl HostConcurrentKernelCertifier {
    fn new() -> Self {
        Self { inner: HostKernelCertifier::new() }
    }
}

impl ConcurrentKernelCertifier for HostConcurrentKernelCertifier {
    fn check_sat(&self, cnf: &crate::cnf::CompiledCnf) -> Result<ConcurrentSatResult, ConcurrentError> {
        match self.inner.check_sat(cnf).map_err(trace_refine_err_to_concurrent)? {
            KernelSatResult::Sat(vals) => Ok(ConcurrentSatResult::Sat(vals)),
            KernelSatResult::Unsat => Ok(ConcurrentSatResult::Unsat),
        }
    }

    fn certify_unsat(&self, cnf: &crate::cnf::CompiledCnf) -> Result<ConcurrentCertResult, ConcurrentError> {
        let cfg = self.inner.config().map_err(trace_refine_err_to_concurrent)?;
        let (outcome, artifact) = solve_and_certify_capturing(&cfg, cnf)
            .map_err(|e| ConcurrentError::Error(e.message().to_owned()))?;
        match outcome {
            SolveOutcome::Sat(_) => Err(ConcurrentError::Error(
                "trace refine: the certificate CNF is satisfiable although the history is non-linearizable \
                 (encoder/checker disagreement; no certificate, no verdict)"
                    .to_owned(),
            )),
            SolveOutcome::Unsat(_) => {
                let Some(art) = artifact else {
                    return Err(ConcurrentError::Error(
                        "trace refine: internal error: missing DRAT artifact after kernel acceptance".to_owned(),
                    ));
                };
                Ok(ConcurrentCertResult::Accepted {
                    cnf_bytes: art.cnf_bytes,
                    drat_bytes: art.drat_bytes,
                })
            }
            SolveOutcome::Rejected(detail) => Ok(ConcurrentCertResult::Rejected { detail }),
        }
    }
}

struct HostConcurrentReportSink {
    inner: HostReportSink,
}

impl HostConcurrentReportSink {
    fn new() -> Self {
        Self { inner: HostReportSink::new() }
    }
}

impl ConcurrentReportSink for HostConcurrentReportSink {
    fn check_output_path(
        &self,
        json_out: Option<&str>,
        certificate_dir: Option<&Path>,
        inputs: &[&str],
    ) -> Result<(), ConcurrentError> {
        self.inner
            .check_output_path(json_out, certificate_dir, inputs)
            .map_err(trace_refine_err_to_concurrent)
    }

    fn write_certificate(
        &self,
        out_dir: &Path,
        stem: &str,
        cnf_bytes: &[u8],
        drat_bytes: &[u8],
    ) -> Result<(PathBuf, PathBuf), ConcurrentError> {
        self.inner
            .write_certificate(out_dir, stem, cnf_bytes, drat_bytes)
            .map_err(trace_refine_err_to_concurrent)
    }

    fn write_certificates(
        &self,
        certs: &[ConcurrentPendingCertificate],
    ) -> Result<Vec<(PathBuf, PathBuf)>, ConcurrentError> {
        let converted: Vec<PendingCertificate> = certs
            .iter()
            .map(|c| PendingCertificate {
                out_dir: c.out_dir.clone(),
                stem: c.stem.clone(),
                cnf_bytes: c.cnf_bytes.clone(),
                drat_bytes: c.drat_bytes.clone(),
            })
            .collect();
        self.inner
            .write_certificates(&converted)
            .map_err(trace_refine_err_to_concurrent)
    }

    fn write_json_file(&self, path: &str, payload: &str) -> Result<(), ConcurrentError> {
        self.inner
            .write_json_file(path, payload)
            .map_err(trace_refine_err_to_concurrent)
    }

    fn write_stdout(&self, text: &str) -> Result<(), ConcurrentError> {
        self.inner
            .write_stdout(text)
            .map_err(trace_refine_err_to_concurrent)
    }
}

fn run_trace_refine_concurrent(engine: &DefaultConcurrentTraceEngine, args: ConcurrentCliArgs) -> ExitCode {
    let stdin_count = [args.spec.as_str(), args.obs.as_str()]
        .into_iter()
        .chain(args.traces.iter().map(String::as_str))
        .filter(|a| is_stdin_target(a))
        .count();
    if stdin_count > 1 {
        return fail("ERROR", "at most one of SPEC, OBS and TRACE may read stdin");
    }
    if is_stdin_target(&args.spec) || is_stdin_target(&args.obs) {
        return fail("ERROR", "SPEC and OBS must be files (only TRACE may be '-')");
    }

    let sink = HostConcurrentReportSink::new();
    let mut input_refs: Vec<&str> = Vec::with_capacity(args.traces.len() + 2);
    input_refs.push(&args.spec);
    input_refs.push(&args.obs);
    for t in &args.traces {
        input_refs.push(t);
    }
    let cert_dir = args.certificate_dir.as_deref().map(PathBuf::from);
    if let Err(e) = sink.check_output_path(
        args.json_out.as_deref(),
        cert_dir.as_deref(),
        &input_refs,
    ) {
        return fail(e.tag(), e.message());
    }

    let spec_text = match read_input(&args.spec) {
        Ok(t) => t,
        Err(m) => return fail("ERROR", &m),
    };
    let obs_text = match read_input(&args.obs) {
        Ok(t) => t,
        Err(m) => return fail("ERROR", &m),
    };
    let mut histories: Vec<HistoryInput> = Vec::with_capacity(args.traces.len());
    for ta in &args.traces {
        if ta == "-" {
            match read_stdin_trace() {
                Ok(text) => histories.push(HistoryInput { name: "<stdin>".to_owned(), text }),
                Err(m) => return fail("ERROR", &m),
            }
        } else {
            match read_input(ta) {
                Ok(text) => histories.push(HistoryInput { name: ta.clone(), text }),
                Err(m) => return fail("ERROR", &m),
            }
        }
    }

    let spec_path = PathBuf::from(py_path_str(Path::new(&args.spec)));
    let (base_dir, source_name) = include_base_for_path(&spec_path);
    let req = ConcurrentRequest {
        spec_arg: args.spec,
        spec_text,
        base_dir,
        source_name,
        obs_arg: args.obs,
        obs_text,
        histories,
        jsonl: args.jsonl,
        json_out: args.json_out.clone(),
        check_init: args.check_init,
        require_action_coverage: args.require_action_coverage,
        certificate_dir: cert_dir,
        strict_obs: args.strict_obs,
        json_compact: args.json_compact,
        work_budget: MAX_LIN_WORK,
        cert_clause_limit: MAX_CERT_CLAUSES,
    };

    let loader = HostConcurrentSpecLoader;
    let certifier = HostConcurrentKernelCertifier::new();
    let report = match engine.run(&req, &loader, &certifier, &sink) {
        Ok(r) => r,
        Err(ConcurrentError::Spec(m)) => return fail("SPEC ERROR", &m),
        Err(ConcurrentError::Annotation(m)) => return fail("ANNOTATION ERROR", &m),
        Err(e) => return fail(e.tag(), e.message()),
    };

    let payload = engine.render_json(&report, false) + "\n";
    let stdout_text = if args.json_compact {
        if let Some(path) = args.json_out.as_deref().filter(|p| *p != "-") {
            if let Err(e) = sink.write_json_file(path, &payload) {
                return fail(e.tag(), e.message());
            }
        }
        engine.render_json(&report, true) + "\n"
    } else if args.json_out.as_deref() == Some("-") {
        payload
    } else {
        if let Some(path) = args.json_out.as_deref() {
            if let Err(e) = sink.write_json_file(path, &payload) {
                return fail(e.tag(), e.message());
            }
        }
        engine.format_text_report(&report)
    };
    if let Err(e) = sink.write_stdout(&stdout_text) {
        return fail(e.tag(), e.message());
    }
    ExitCode::from(report.exit_code)
}

fn is_trace_help_prefix(s: &str) -> bool {
    s == "-h" || (s.starts_with("--h") && "--help".starts_with(s))
}

/// Native `xiryu trace` group help and usage errors matching CPython 3.13 argparse for `{check,refine,attest}`.
pub fn cmd_trace_group(raw_args: &[String]) -> ExitCode {
    let argv = raw_args.get(1..).unwrap_or(&[]);
    let mut extras: Vec<String> = Vec::new();
    let mut subcmd: Option<(String, usize)> = None;
    let mut i = 0usize;
    while i < argv.len() {
        let a = argv[i].as_str();
        if a == "--" {
            if let Some(tok) = argv.get(i + 1) {
                subcmd = Some((tok.clone(), i + 2));
            }
            break;
        }
        if a.starts_with('-') && a.len() > 1 {
            if let Some(rest) = a.strip_prefix("-h") {
                if rest.is_empty() {
                    return match write_stdout(&format!("{TRACE_USAGE}{TRACE_HELP_BODY}")) {
                        Ok(()) => ExitCode::SUCCESS,
                        Err(code) => code,
                    };
                }
                if rest.starts_with('=') || rest.starts_with('-') {
                    let ex = rest.strip_prefix('=').unwrap_or(rest);
                    diag(&format!(
                        "{TRACE_USAGE}xiryu trace: error: argument -h/--help: ignored explicit argument {}\n",
                        py_repr(ex)
                    ));
                    return ExitCode::from(2);
                }
                return match write_stdout(&format!("{TRACE_USAGE}{TRACE_HELP_BODY}")) {
                    Ok(()) => ExitCode::SUCCESS,
                    Err(code) => code,
                };
            }
            if let Some((head, ex)) = a.split_once('=') {
                if is_trace_help_prefix(head) {
                    diag(&format!(
                        "{TRACE_USAGE}xiryu trace: error: argument -h/--help: ignored explicit argument {}\n",
                        py_repr(ex)
                    ));
                    return ExitCode::from(2);
                }
            } else if is_trace_help_prefix(a) {
                return match write_stdout(&format!("{TRACE_USAGE}{TRACE_HELP_BODY}")) {
                    Ok(()) => ExitCode::SUCCESS,
                    Err(code) => code,
                };
            }
            if is_negative_number(a) || a.contains(' ') {
                subcmd = Some((a.to_owned(), i + 1));
                break;
            }
            extras.push(a.to_owned());
            i += 1;
            continue;
        }
        subcmd = Some((a.to_owned(), i + 1));
        break;
    }

    let Some((cmd, rest_idx)) = subcmd else {
        diag(&format!("{TRACE_USAGE}xiryu trace: error: the following arguments are required: trace_cmd\n"));
        return ExitCode::from(2);
    };
    let rest = &argv[rest_idx..];
    if !extras.is_empty() {
        // Match CPython 3.13 argparse: run the valid subcommand parser first so its help or
        // argument errors (e.g. missing SPEC, OBS, TRACE) win before reporting parent extras.
        match cmd.as_str() {
            "check" => match parse_args(rest) {
                Parse::Help => {
                    return match write_stdout(&format!("{USAGE}{HELP_BODY}")) {
                        Ok(()) => ExitCode::SUCCESS,
                        Err(code) => code,
                    };
                }
                Parse::Error(m) => {
                    diag(&format!("{USAGE}xiryu trace check: error: {m}\n"));
                    return ExitCode::from(2);
                }
                Parse::Unrecognized(u) => {
                    extras.push(u);
                }
                Parse::Run(_) => {}
            },
            "refine" => match DefaultConcurrentTraceEngine.classify_dispatch(rest) {
                ConcurrentDispatch::Help => {
                    return match write_stdout(&format!("{REFINE_USAGE}{REFINE_HELP_BODY}")) {
                        Ok(()) => ExitCode::SUCCESS,
                        Err(code) => code,
                    };
                }
                ConcurrentDispatch::Error(m) => {
                    if !matches!(
                        m.as_str(),
                        "trace refine --concurrent does not support --domain"
                            | "trace refine --concurrent does not support --check-properties"
                    ) {
                        diag(&format!("{REFINE_USAGE}xiryu trace refine: error: {m}\n"));
                        return ExitCode::from(2);
                    }
                    // Defer semantic `--concurrent` conflicts until after parent unrecognized extras.
                }
                ConcurrentDispatch::Unrecognized(u) => {
                    extras.push(u);
                }
                ConcurrentDispatch::Concurrent(_) | ConcurrentDispatch::Serial(_) => {}
            },
            "attest" => match DefaultSourceAttestEngine.classify_dispatch(rest) {
                AttestDispatchDecision::Help => {
                    return match write_stdout(&format!("{ATTEST_USAGE}{ATTEST_HELP_BODY}")) {
                        Ok(()) => ExitCode::SUCCESS,
                        Err(code) => code,
                    };
                }
                AttestDispatchDecision::Error(m) => {
                    diag(&format!("{ATTEST_USAGE}xiryu trace attest: error: {m}\n"));
                    return ExitCode::from(2);
                }
                AttestDispatchDecision::Unrecognized(u) => {
                    extras.push(u);
                }
                AttestDispatchDecision::Run(_) => {}
            },
            _ => {}
        }
        if matches!(cmd.as_str(), "check" | "refine" | "attest") {
            diag(&format!("{REFINE_TOP_USAGE}xiryu: error: unrecognized arguments: {}\n", extras.join(" ")));
            return ExitCode::from(2);
        }
    }
    match cmd.as_str() {
        "check" => cmd_trace_check(rest),
        "refine" => cmd_trace_refine(raw_args, rest),
        "attest" => cmd_trace_attest(rest),
        other => {
            diag(&format!(
                "{TRACE_USAGE}xiryu trace: error: argument trace_cmd: invalid choice: {} (choose from check, refine, attest)\n",
                py_repr(other)
            ));
            ExitCode::from(2)
        }
    }
}

/// `xiryu trace refine ARGS` (`raw_args`: full argv starting with `trace`; `argv`: words after `refine`).
/// Both serial and `--concurrent` runs execute natively (`DefaultTraceRefineEngine` / `DefaultConcurrentTraceEngine`).
pub fn cmd_trace_refine(_raw_args: &[String], argv: &[String]) -> ExitCode {
    let conc_engine = DefaultConcurrentTraceEngine;
    let args = match conc_engine.classify_dispatch(argv) {
        ConcurrentDispatch::Concurrent(a) => return run_trace_refine_concurrent(&conc_engine, a),
        ConcurrentDispatch::Serial(a) => crate::trace_refine_spec::CliArgs {
            spec: a.spec,
            obs: a.obs,
            traces: a.traces,
            jsonl: a.jsonl,
            json_out: a.json_out,
            check_init: a.check_init,
            require_action_coverage: a.require_action_coverage,
            domain: a.domain,
            certificate_dir: a.certificate_dir,
            strict_obs: a.strict_obs,
            check_properties: a.check_properties,
            json_compact: a.json_compact,
            concurrent: false,
        },
        ConcurrentDispatch::Help => {
            return match write_stdout(&format!("{REFINE_USAGE}{REFINE_HELP_BODY}")) {
                Ok(()) => ExitCode::SUCCESS,
                Err(code) => code,
            };
        }
        ConcurrentDispatch::Error(m) => {
            if matches!(
                m.as_str(),
                "trace refine --concurrent does not support --domain"
                    | "trace refine --concurrent does not support --check-properties"
            ) {
                return fail("ERROR", &m);
            }
            diag(&format!("{REFINE_USAGE}xiryu trace refine: error: {m}\n"));
            return ExitCode::from(2);
        }
        ConcurrentDispatch::Unrecognized(m) => {
            diag(&format!("{REFINE_TOP_USAGE}xiryu: error: unrecognized arguments: {m}\n"));
            return ExitCode::from(2);
        }
    };
    let engine = DefaultTraceRefineEngine;

    let stdin_count = [args.spec.as_str(), args.obs.as_str()]
        .into_iter()
        .chain(args.traces.iter().map(String::as_str))
        .filter(|a| is_stdin_target(a))
        .count();
    if stdin_count > 1 {
        return fail("ERROR", "at most one of SPEC, OBS and TRACE may read stdin");
    }
    if is_stdin_target(&args.spec) || is_stdin_target(&args.obs) {
        return fail("ERROR", "SPEC and OBS must be files (only TRACE may be '-')");
    }

    let sink = HostReportSink::new();
    let domain_file = args.domain.as_deref().map(super::options::domain_file);
    let mut input_refs: Vec<&str> = Vec::with_capacity(args.traces.len() + 3);
    input_refs.push(&args.spec);
    input_refs.push(&args.obs);
    for t in &args.traces {
        input_refs.push(t);
    }
    if let Some(df) = domain_file.as_deref().filter(|s| !s.is_empty()) {
        input_refs.push(df);
    }
    let cert_dir = args.certificate_dir.as_deref().map(PathBuf::from);
    if let Err(e) = sink.check_output_path(args.json_out.as_deref(), cert_dir.as_deref(), &input_refs) {
        return fail(e.tag(), e.message());
    }

    let spec_text = match read_input(&args.spec) {
        Ok(t) => t,
        Err(m) => return fail("ERROR", &m),
    };
    let obs_text = match read_input(&args.obs) {
        Ok(t) => t,
        Err(m) => return fail("ERROR", &m),
    };
    let mut traces: Vec<TraceInput> = Vec::with_capacity(args.traces.len());
    for ta in &args.traces {
        if ta == "-" {
            match read_stdin_trace() {
                Ok(text) => traces.push(TraceInput { name: "<stdin>".to_owned(), text }),
                Err(m) => return fail("ERROR", &m),
            }
        } else {
            match read_input(ta) {
                Ok(text) => traces.push(TraceInput { name: ta.clone(), text }),
                Err(m) => return fail("ERROR", &m),
            }
        }
    }

    let spec_path = PathBuf::from(py_path_str(Path::new(&args.spec)));
    let (base_dir, source_name) = include_base_for_path(&spec_path);
    let req = RefineRequest {
        spec_arg: args.spec,
        spec_text,
        base_dir,
        source_name,
        spec_path: Some(spec_path),
        obs_arg: args.obs,
        obs_text,
        traces,
        jsonl: args.jsonl,
        json_out: args.json_out.clone(),
        check_init: args.check_init,
        require_action_coverage: args.require_action_coverage,
        domain: args.domain,
        certificate_dir: cert_dir,
        strict_obs: args.strict_obs,
        check_properties: args.check_properties,
        json_compact: args.json_compact,
        reach_budget: MAX_REACH_WORK,
    };

    let loader = HostSpecLoader;
    let certifier = HostKernelCertifier::new();
    let report = match engine.run(&req, &loader, &certifier, &sink) {
        Ok(r) => r,
        Err(TraceRefineError::Spec(m)) => return fail("SPEC ERROR", &m),
        Err(TraceRefineError::Annotation(m)) => return fail("ANNOTATION ERROR", &m),
        Err(e) => return fail(e.tag(), e.message()),
    };

    let payload = engine.render_json(&report, false) + "\n";
    let stdout_text = if args.json_compact {
        if let Some(path) = args.json_out.as_deref().filter(|p| *p != "-") {
            if let Err(e) = sink.write_json_file(path, &payload) {
                return fail(e.tag(), e.message());
            }
        }
        engine.render_json(&report, true) + "\n"
    } else if args.json_out.as_deref() == Some("-") {
        payload
    } else {
        if let Some(path) = args.json_out.as_deref() {
            if let Err(e) = sink.write_json_file(path, &payload) {
                return fail(e.tag(), e.message());
            }
        }
        engine.format_text_report(&report)
    };
    if let Err(e) = sink.write_stdout(&stdout_text) {
        return fail(e.tag(), e.message());
    }
    ExitCode::from(report.exit_code)
}

// ------------------------------------------------------------------ `xiryu trace attest` (Issue #457 Step 2)

fn norm_input_for_check(raw: &str) -> String {
    let n = py_path_str(Path::new(raw));
    if n == "-" {
        "./-".to_owned()
    } else {
        n
    }
}

/// File identity `(dev, ino)` of an open Unix file descriptor when it refers to a regular file.
/// Uses `fstat` on a cloned descriptor rather than `stat("/dev/stdin")`, which returns `S_IFCHR`
/// on macOS devfs even when fd 0 is redirected from a regular file.
#[cfg(unix)]
fn fd_file_id(fd: std::os::fd::BorrowedFd<'_>) -> Result<Option<(u64, u64)>, AttestError> {
    use std::fs::File;
    use std::os::unix::fs::MetadataExt;
    let dup = fd.try_clone_to_owned().map_err(|e| {
        AttestError::new(format!(
            "cannot inspect stdin file identity for --json-out overwrite check: {}",
            py_strerror(&e)
        ))
    })?;
    let m = File::from(dup).metadata().map_err(|e| {
        AttestError::new(format!(
            "cannot inspect stdin file identity for --json-out overwrite check: {}",
            py_strerror(&e)
        ))
    })?;
    Ok(m.file_type().is_file().then(|| (m.dev(), m.ino())))
}

/// File identity `(dev, ino)` of fd 0 when stdin is redirected from a regular file.
/// Fails closed (`Err`) on Unix if fd 0 metadata cannot be inspected.
#[cfg(unix)]
fn stdin_file_id() -> Result<Option<(u64, u64)>, AttestError> {
    use std::os::fd::AsFd;
    fd_file_id(std::io::stdin().as_fd())
}

#[cfg(not(unix))]
fn stdin_file_id() -> Result<Option<(u64, u64)>, AttestError> {
    Ok(None)
}

/// Expand `inputs` recursively over `include` / `extends` directives.
/// Matches `xiryu_decl_ir::expr::resolve_includes`: depth 0 resolves relative to the raw
/// top-level path's parent (deduped by `(raw_parent, canon)` so distinct symlinks to the
/// same spec both protect their own sibling includes); nested includes (`depth >= 1`)
/// resolve relative to the canonicalized included file's parent.
fn collect_recursive_inputs(initial: &[String]) -> Vec<PathBuf> {
    let mut files: Vec<PathBuf> = initial.iter().map(PathBuf::from).collect();
    let mut queue: Vec<(PathBuf, usize)> = files.iter().map(|p| (p.clone(), 0)).collect();
    let mut seen_d0: std::collections::HashSet<(PathBuf, PathBuf)> = std::collections::HashSet::new();
    let mut seen_nested: std::collections::HashSet<PathBuf> = std::collections::HashSet::new();
    let mut next = 0;
    while let Some((mut file, depth)) = queue.get(next).cloned() {
        if file.is_dir() {
            file.push("domain.toml");
            files.push(file.clone());
        }
        next += 1;
        if let Ok(canon) = fs::canonicalize(&file) {
            if !canon.is_file() {
                continue;
            }
            let children = if depth == 0 {
                let raw_parent = std::path::absolute(&file)
                    .ok()
                    .and_then(|a| a.parent().map(Path::to_path_buf))
                    .unwrap_or_else(|| file.parent().unwrap_or(Path::new("")).to_path_buf());
                if !seen_d0.insert((raw_parent, canon.clone())) {
                    continue;
                }
                let mut c = super::options::named_files(&file);
                if canon != file {
                    // TOML `extends` resolves relative to canonical parent (`schema.rs`).
                    c.extend(super::options::named_files(&canon));
                }
                c
            } else {
                if !seen_nested.insert(canon.clone()) {
                    continue;
                }
                super::options::named_files(&canon)
            };
            for child in children {
                files.push(child.clone());
                queue.push((child, depth + 1));
            }
        }
    }
    files
}

struct HostCoverageReader;

impl CoverageReader for HostCoverageReader {
    fn read_lcov(&self, arg: &str) -> Result<LcovInput, AttestError> {
        if arg == "-" {
            let text = read_stdin_what("lcov").map_err(AttestError::new)?;
            Ok(LcovInput {
                name: "<stdin>".to_owned(),
                text,
            })
        } else {
            let text = read_input(arg).map_err(AttestError::new)?;
            Ok(LcovInput {
                name: arg.to_owned(),
                text,
            })
        }
    }
}

struct HostSourceFs;

impl SourceFs for HostSourceFs {
    fn is_dir(&self, path: &Path) -> bool {
        path.is_dir()
    }

    fn canonicalize(&self, path: &Path) -> Result<PathBuf, AttestError> {
        Ok(resolve_path_for_compare(path))
    }

    fn read_bytes(&self, path: &Path) -> Result<Vec<u8>, AttestError> {
        let shown = py_path_str(path);
        fs::read(&shown)
            .map_err(|e| AttestError::new(format!("cannot read {shown}: {}", py_strerror(&e))))
    }

    fn read_stdin_utf8(&self, what: &str) -> Result<String, AttestError> {
        read_stdin_what(what).map_err(AttestError::new)
    }

    fn include_base(&self, spec_path: &Path) -> (Option<PathBuf>, Option<String>) {
        include_base_for_path(Path::new(&py_path_str(spec_path)))
    }
}

struct HostAttestSink {
    inner: HostReportSink,
}

impl HostAttestSink {
    fn new() -> Self {
        Self {
            inner: HostReportSink::new(),
        }
    }
}

impl AttestSink for HostAttestSink {
    fn check_output_path(
        &self,
        json_out: Option<&str>,
        inputs: &[&str],
    ) -> Result<(), AttestError> {
        let norm_json = json_out.and_then(norm_json_out_for_check);
        let norm_json_ref = norm_json.as_deref();
        let mut raw = self.inner.raw_inputs.borrow().clone();
        let mut protected = self.inner.protected.borrow().clone();
        let mut protected_ids = self.inner.protected_ids.borrow().clone();
        let mut has_stdin_input = false;
        for s in inputs {
            if s.is_empty() {
                continue;
            }
            if is_stdin_target(s) {
                has_stdin_input = true;
                continue;
            }
            let ns = norm_input_for_check(s);
            if !raw.iter().any(|e| e == &ns) {
                raw.push(ns);
            }
        }
        let Some(out) = norm_json_ref else {
            // No file output requested (`None` or literal `"-"` stdout): record raw inputs only
            // without re-reading files or walking `include` / `extends` directives.
            *self.inner.raw_inputs.borrow_mut() = raw;
            return Ok(());
        };
        if has_stdin_input {
            if let Some(id) = stdin_file_id()? {
                protected_ids.insert(id);
            }
        }
        let expanded = collect_recursive_inputs(&raw);
        for p in &expanded {
            let rp = resolve_path_for_compare(p);
            if !protected.contains(&rp) {
                protected.push(rp);
            }
            if let Some(id) = file_id(p) {
                protected_ids.insert(id);
            }
        }
        let raw_refs: Vec<&str> = raw.iter().map(String::as_str).collect();
        super::options::keep_inputs(&[("--json-out", Some(out))], &raw_refs)
            .map_err(AttestError::new)?;
        let out_path = Path::new(out);
        let target = resolve_path_for_compare(out_path);
        if protected.iter().any(|p| p == &target) {
            return Err(AttestError::new(format!(
                "--json-out would overwrite the input {}",
                printable(out)
            )));
        }
        if let Some(id) = file_id(out_path) {
            if protected_ids.contains(&id) {
                return Err(AttestError::new(format!(
                    "--json-out would overwrite the input {}",
                    printable(out)
                )));
            }
        }
        *self.inner.raw_inputs.borrow_mut() = raw;
        *self.inner.protected.borrow_mut() = protected;
        *self.inner.protected_ids.borrow_mut() = protected_ids;
        Ok(())
    }

    fn write_json_file(&self, path: &str, payload: &str) -> Result<(), AttestError> {
        self.inner
            .write_json_file(path, payload)
            .map_err(|e| AttestError::new(e.message().to_owned()))
    }

    fn write_stdout(&self, text: &str) -> Result<(), AttestError> {
        self.inner
            .write_stdout(text)
            .map_err(|e| AttestError::new(e.message().to_owned()))
    }
}

fn attest_parse_outcome(val: Option<&PyVal>, step_idx: usize, ctx: &str) -> Result<Outcome, String> {
    match val {
        None => Ok(Outcome::Applied),
        Some(PyVal::Null) => Err(format!(
            "{ctx}: step {step_idx} `outcome` must be a string ('applied', 'rejected', or 'error'), not null"
        )),
        Some(PyVal::Str(s)) => match s.as_str() {
            "applied" => Ok(Outcome::Applied),
            "rejected" => Ok(Outcome::Rejected),
            "error" => Ok(Outcome::Error),
            other => Err(format!(
                "{ctx}: step {step_idx} invalid `outcome` '{other}' (expected applied, rejected, or error)"
            )),
        },
        Some(other) => Err(format!(
            "{ctx}: step {step_idx} `outcome` must be a string, got {}",
            other.type_name()
        )),
    }
}

fn attest_parse_step_action(
    val: Option<&PyVal>,
    step_idx: usize,
    ctx: &str,
) -> Result<Option<String>, String> {
    match val {
        None | Some(PyVal::Null) => Ok(None),
        Some(PyVal::Str(s)) => {
            if step_idx == 0 {
                return Err(format!("{ctx}: step 0 must not specify an `action`"));
            }
            Ok(Some(s.clone()))
        }
        Some(other) => Err(format!(
            "{ctx}: step {step_idx} `action` must be a string or null, got {}",
            other.type_name()
        )),
    }
}

fn attest_validate_step(
    items: &mut Vec<(String, PyVal)>,
    step_idx: usize,
    ctx: &str,
) -> Result<(PyVal, RawStepSummary), String> {
    let mut extra: Vec<&str> = items
        .iter()
        .map(|(k, _)| k.as_str())
        .filter(|k| !matches!(*k, "state" | "action" | "outcome"))
        .collect();
    if !extra.is_empty() {
        extra.sort_by_cached_key(|s| code_points(s));
        return Err(format!(
            "{ctx}: step {step_idx} unknown key(s) {}",
            extra.join(", ")
        ));
    }
    let action = attest_parse_step_action(
        items.iter().find(|(k, _)| k == "action").map(|(_, v)| v),
        step_idx,
        ctx,
    )?;
    let outcome = attest_parse_outcome(
        items.iter().find(|(k, _)| k == "outcome").map(|(_, v)| v),
        step_idx,
        ctx,
    )?;
    if step_idx == 0 && outcome != Outcome::Applied {
        return Err(format!("{ctx}: step 0 must have outcome 'applied'"));
    }
    if outcome == Outcome::Rejected && action.is_none() {
        return Err(format!(
            "{ctx}: step {step_idx} with `outcome: \"rejected\"` must name an `action`"
        ));
    }
    let Some(pos) = items.iter().position(|(k, _)| k == "state") else {
        return Err(format!("{ctx}: step {step_idx} must include a `state` key"));
    };
    let (_, state) = items.swap_remove(pos);
    Ok((state, RawStepSummary { action, outcome }))
}

fn attest_resolve_jpath<'a>(root: &'a PyVal, path: &JPath) -> Option<&'a PyVal> {
    let mut cur = root;
    for seg in &path.segs {
        cur = match (seg, cur) {
            (Seg::Key(k), PyVal::Dict(_)) => cur.get(k)?,
            (Seg::Index(i), PyVal::List(xs)) => xs.get(*i)?,
            _ => return None,
        };
    }
    Some(cur)
}

fn attest_partition_label(trace_name: &str, key: &PyVal) -> String {
    let mut ks = String::new();
    match key {
        PyVal::Str(s) => write_json_str(s, &mut ks),
        PyVal::Int(n) => ks.push_str(&int_str(n)),
        _ => {}
    }
    format!("{trace_name}[{ks}]")
}

fn parse_attest_input_traces(
    spec: &LoadedSpec,
    obs_text: &str,
    obs_name: &str,
    traces: &[TraceInput],
    jsonl: bool,
) -> Result<Vec<ParsedTraceSummary>, AttestError> {
    let _obs = Obs::load(obs_text, obs_name, &spec.names)
        .map_err(|e| AttestError::new(cli_err_msg(match e {
            ConfErr::Cli(c) => c,
            ConfErr::Msg(m) | ConfErr::Limit(_, m) | ConfErr::Unsupported(m) | ConfErr::Annotation(m) => {
                super::tools::CliErr::Msg(m)
            }
        })))?;
    let doc = parse_toml(obs_text).map_err(|e| AttestError::new(format!("{obs_name}: {e}")))?;
    let partition_by: Option<(String, JPath)> = match doc.get("partition_by").and_then(TomlVal::as_str) {
        Some(src) => match expr::parse(src, &format!("{obs_name} partition_by"), Allow::default())
            .map_err(AttestError::new)? {
            Expr::Path(p) if p.root == Root::Cur && !p.segs.is_empty() => Some((src.to_owned(), p)),
            _ => {
                return Err(AttestError::new(format!(
                    "{obs_name}: `partition_by` must be a `$.field...` path (not `$` itself)"
                )));
            }
        },
        None => None,
    };

    let conf_msg = |e: ConfErr| match e {
        ConfErr::Msg(m) | ConfErr::Limit(_, m) | ConfErr::Unsupported(m) | ConfErr::Annotation(m) => m,
        ConfErr::Cli(c) => c.line(),
    };
    let mut out = Vec::new();
    for input in traces {
        let raw_steps: Vec<(PyVal, RawStepSummary)> = if jsonl {
            let non_empty: Vec<(usize, &str)> = input
                .text
                .split('\n')
                .enumerate()
                .map(|(i, raw)| (i + 1, raw.strip_suffix('\r').unwrap_or(raw)))
                .filter(|(_, raw)| !py_strip(raw).is_empty())
                .collect();
            if non_empty.is_empty() {
                return Err(AttestError::new("trace JSONL: empty trace"));
            }
            let mut steps = Vec::with_capacity(non_empty.len());
            for (ln_no, raw) in non_empty {
                let ctx = format!("trace JSONL line {ln_no}");
                let mut obj = strict_json(raw, &ctx).map_err(|e| AttestError::new(conf_msg(e)))?;
                let PyVal::Dict(items) = &mut obj else {
                    return Err(AttestError::new(format!("{ctx}: line must be a JSON object")));
                };
                let step_idx = steps.len();
                steps.push(attest_validate_step(items, step_idx, &ctx).map_err(AttestError::new)?);
            }
            steps
        } else {
            let mut doc =
                strict_json(&input.text, "trace JSON").map_err(|e| AttestError::new(conf_msg(e)))?;
            let PyVal::Dict(top) = &mut doc else {
                return Err(AttestError::new(
                    "trace JSON: top-level value must be an object",
                ));
            };
            let mut extra: Vec<&str> = top
                .iter()
                .map(|(k, _)| k.as_str())
                .filter(|k| *k != "steps")
                .collect();
            if !extra.is_empty() {
                extra.sort_by_cached_key(|s| code_points(s));
                return Err(AttestError::new(format!(
                    "trace JSON: unknown top-level key(s) {}",
                    extra.join(", ")
                )));
            }
            let Some(steps_pos) = top.iter().position(|(k, _)| k == "steps") else {
                return Err(AttestError::new(
                    "trace JSON: `steps` must be a non-empty list",
                ));
            };
            let (_, mut steps_val) = top.swap_remove(steps_pos);
            let PyVal::List(items_raw) = &mut steps_val else {
                return Err(AttestError::new(
                    "trace JSON: `steps` must be a non-empty list",
                ));
            };
            let items_raw = std::mem::take(items_raw);
            if items_raw.is_empty() {
                return Err(AttestError::new(
                    "trace JSON: trace must contain at least 1 step",
                ));
            }
            let mut steps = Vec::with_capacity(items_raw.len());
            for (idx, mut item) in items_raw.into_iter().enumerate() {
                let PyVal::Dict(items) = &mut item else {
                    return Err(AttestError::new(format!(
                        "trace JSON: step {idx} must be an object"
                    )));
                };
                steps.push(
                    attest_validate_step(items, idx, "trace JSON").map_err(AttestError::new)?,
                );
            }
            steps
        };

        let Some((expr_str, jpath)) = partition_by.as_ref() else {
            out.push(ParsedTraceSummary {
                name: input.name.clone(),
                steps: raw_steps.into_iter().map(|(_, s)| s).collect(),
            });
            continue;
        };

        #[derive(Clone, Copy, PartialEq, Eq)]
        enum PKind {
            Str,
            Int,
        }
        #[derive(Clone, PartialEq, Eq, Hash)]
        enum PKey {
            Str(String),
            Int(String),
        }
        let mut file_kind: Option<PKind> = None;
        let mut group_idx: std::collections::HashMap<PKey, usize> = std::collections::HashMap::new();
        let mut groups: Vec<(String, Vec<RawStepSummary>)> = Vec::new();
        for (idx, (state, summary)) in raw_steps.into_iter().enumerate() {
            let Some(val) = attest_resolve_jpath(&state, jpath) else {
                return Err(AttestError::new(format!(
                    "{} step {idx}: partition_by path {expr_str} is undefined",
                    input.name
                )));
            };
            let (kind, pkey) = match val {
                PyVal::Str(s) => (PKind::Str, PKey::Str(s.clone())),
                PyVal::Int(n) => (PKind::Int, PKey::Int(int_str(n))),
                other => {
                    return Err(AttestError::new(format!(
                        "{} step {idx}: partition_by path {expr_str} must be str or int (got {})",
                        input.name,
                        other.type_name()
                    )));
                }
            };
            match file_kind {
                None => file_kind = Some(kind),
                Some(prev) if prev != kind => {
                    return Err(AttestError::new(format!(
                        "{} step {idx}: mixed partition_by key types for {expr_str}",
                        input.name
                    )));
                }
                _ => {}
            }
            if let Some(&gi) = group_idx.get(&pkey) {
                groups[gi].1.push(summary);
            } else {
                let label = attest_partition_label(&input.name, val);
                let gi = groups.len();
                group_idx.insert(pkey, gi);
                groups.push((label, vec![summary]));
            }
        }
        for (name, steps) in groups {
            out.push(ParsedTraceSummary { name, steps });
        }
    }
    Ok(out)
}

struct HostAttestRefinePort {
    last_tag: RefCell<&'static str>,
}

impl HostAttestRefinePort {
    fn new() -> Self {
        Self {
            last_tag: RefCell::new("ERROR"),
        }
    }

    fn record_err(&self, e: TraceRefineError) -> AttestError {
        *self.last_tag.borrow_mut() = e.tag();
        AttestError::new(e.message().to_owned())
    }

    fn error_tag(&self) -> &'static str {
        *self.last_tag.borrow()
    }
}

impl TraceRefinePort for HostAttestRefinePort {
    fn load_spec(
        &self,
        spec_text: &str,
        base_dir: Option<&Path>,
        source_name: Option<&str>,
    ) -> Result<LoadedSpec, AttestError> {
        *self.last_tag.borrow_mut() = "ERROR";
        HostSpecLoader
            .load_spec(spec_text, base_dir, source_name, None, None)
            .map_err(|e| self.record_err(e))
    }

    fn read_annotations(
        &self,
        spec: &LoadedSpec,
        spec_text: &str,
        base_dir: Option<&Path>,
        source_name: Option<&str>,
    ) -> Result<SpecAnnotations, AttestError> {
        *self.last_tag.borrow_mut() = "ERROR";
        read_xry_annotations(spec_text, base_dir, source_name, &spec.spec).map_err(|e| {
            *self.last_tag.borrow_mut() = "ANNOTATION ERROR";
            AttestError::new(e.to_string())
        })
    }

    fn parse_input_traces(
        &self,
        spec: &LoadedSpec,
        obs_text: &str,
        obs_name: &str,
        traces: &[TraceInput],
        jsonl: bool,
    ) -> Result<Vec<ParsedTraceSummary>, AttestError> {
        *self.last_tag.borrow_mut() = "ERROR";
        parse_attest_input_traces(spec, obs_text, obs_name, traces, jsonl)
    }

    fn refine(
        &self,
        call: &TraceRefineCall,
    ) -> Result<crate::trace_refine_spec::TraceRefineReport, AttestError> {
        *self.last_tag.borrow_mut() = "ERROR";
        let req = RefineRequest {
            spec_arg: call.source_name.clone().unwrap_or_default(),
            spec_text: call.spec_text.clone(),
            base_dir: call.base_dir.clone(),
            source_name: call.source_name.clone(),
            spec_path: None,
            obs_arg: call.obs_name.clone(),
            obs_text: call.obs_text.clone(),
            traces: call.traces.clone(),
            jsonl: call.jsonl,
            json_out: None,
            check_init: call.check_init,
            require_action_coverage: false,
            domain: None,
            certificate_dir: None,
            strict_obs: false,
            check_properties: false,
            json_compact: false,
            reach_budget: MAX_REACH_WORK,
        };
        let loader = HostSpecLoader;
        let certifier = HostKernelCertifier::new();
        let sink = HostReportSink::new();
        DefaultTraceRefineEngine
            .run(&req, &loader, &certifier, &sink)
            .map_err(|e| self.record_err(e))
    }
}

/// `xiryu trace attest ARGS` (`argv`: words after `attest`).
/// Runs natively via `DefaultSourceAttestEngine` (Issue #457 Step 2).
pub fn cmd_trace_attest(argv: &[String]) -> ExitCode {
    let engine = DefaultSourceAttestEngine;
    let args = match engine.classify_dispatch(argv) {
        AttestDispatchDecision::Run(a) => a,
        AttestDispatchDecision::Help => {
            return match write_stdout(&format!("{ATTEST_USAGE}{ATTEST_HELP_BODY}")) {
                Ok(()) => ExitCode::SUCCESS,
                Err(code) => code,
            };
        }
        AttestDispatchDecision::Error(m) => {
            diag(&format!("{ATTEST_USAGE}xiryu trace attest: error: {m}\n"));
            return ExitCode::from(2);
        }
        AttestDispatchDecision::Unrecognized(m) => {
            diag(&format!("{REFINE_TOP_USAGE}xiryu: error: unrecognized arguments: {m}\n"));
            return ExitCode::from(2);
        }
    };

    let stdin_count = [args.spec.as_str(), args.obs.as_str()]
        .into_iter()
        .chain(args.traces.iter().map(String::as_str))
        .chain(args.lcovs.iter().map(String::as_str))
        .filter(|a| is_stdin_target(a))
        .count();
    if stdin_count > 1 {
        return fail("ERROR", "at most one of SPEC, OBS, TRACE and --lcov may read stdin");
    }
    if is_stdin_target(&args.spec) || is_stdin_target(&args.obs) {
        return fail("ERROR", "SPEC and OBS must be files (only TRACE or --lcov may be '-')");
    }

    let coverage = HostCoverageReader;
    let fs = HostSourceFs;
    let refine_port = HostAttestRefinePort::new();
    let sink = HostAttestSink::new();
    match engine.run_cli(&args, &coverage, &fs, &refine_port, &sink) {
        Ok(code) => ExitCode::from(code),
        Err(e) => fail(refine_port.error_tag(), &e.message),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(line: &[&str]) -> String {
        let argv: Vec<String> = line.iter().map(|s| (*s).to_owned()).collect();
        match parse_args(&argv) {
            Parse::Run(a) => format!("run {:?} {:?} {:?}", a.spec, a.trace, a.json_out),
            Parse::Help => "help".into(),
            Parse::Error(m) => format!("error {m}"),
            Parse::Unrecognized(m) => format!("unrecognized {m}"),
        }
    }

    /// Outcomes from CPython 3.13.5 argparse (`xiryu-forge/delegate.py trace check ...`).
    #[test]
    fn argparse_outcomes() {
        assert_eq!(p(&["s", "t"]), "run Some(\"s\") Some(\"t\") None");
        assert_eq!(p(&["--he"]), "help");
        assert_eq!(p(&["-hx"]), "help");
        assert_eq!(p(&["--bogus", "--help"]), "help");
        assert_eq!(p(&["--help=x"]), "error argument -h/--help: ignored explicit argument 'x'");
        assert_eq!(p(&["--json-out", "--help"]), "error argument --json-out: expected one argument");
        assert_eq!(p(&["--", "--help"]), "error the following arguments are required: TRACE");
        assert_eq!(p(&[]), "error the following arguments are required: SPEC, TRACE");
        assert_eq!(p(&["s", "t", "extra"]), "unrecognized extra");
        assert_eq!(p(&["--json-out", "st.json", "--bogus"]), "error the following arguments are required: SPEC, TRACE");
        assert_eq!(p(&["s", "--bogus"]), "error the following arguments are required: TRACE");
        assert_eq!(p(&["--js", "s", "t"]), "error ambiguous option: --js could match --jsonl, --json-out, --json");
        assert_eq!(p(&["--from-cex", "--jsonl", "s", "t"]), "error argument --jsonl: not allowed with argument --from-cex");
        assert_eq!(p(&["--from-cex", "--map", "m.toml", "s", "t"]), "error argument --map: not allowed with argument --from-cex");
        assert_eq!(p(&["--map", "m.toml", "--from-cex", "s", "t"]), "error argument --from-cex: not allowed with argument --map");
        assert_eq!(p(&["--map", "m.toml", "--jsonl", "s", "t"]), "run Some(\"s\") Some(\"t\") None");
        assert_eq!(
            p(&["--map", "m.toml", "--require-action", "a", "--require-action", "b", "s", "t"]),
            "run Some(\"s\") Some(\"t\") None"
        );
        assert_eq!(
            p(&["--require-action", "--help"]),
            "error argument --require-action: expected one argument"
        );
        assert_eq!(p(&["--json-out=", "s", "t"]), "run Some(\"s\") Some(\"t\") Some(\"\")");
        assert_eq!(p(&["s", "--json", "t"]), "run Some(\"s\") Some(\"t\") None");
        assert_eq!(p(&["a", "--", "b"]), "run Some(\"a\") Some(\"b\") None");
        assert_eq!(p(&["-1", "-x y"]), "run Some(\"-1\") Some(\"-x y\") None");
    }

    #[test]
    fn stdin_targets() {
        assert!(is_stdin_target("-"));
        if cfg!(unix) {
            assert!(is_stdin_target("/dev/stdin"));
            assert!(is_stdin_target("/dev/../dev/fd/0"));
            assert!(is_stdin_target("/proc/123/fd/0"));
            assert!(!is_stdin_target("/proc/12a/fd/0"));
            assert!(!is_stdin_target("x.json"));
        }
    }

    #[test]
    fn host_report_sink_protects_aliases_and_rolls_back_batch() {
        let base = std::env::temp_dir().join(format!("xiryu-sink-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(&base).unwrap();
        let spec = base.join("s.xry");
        let obs = base.join("o.toml");
        let tr = base.join("t.json");
        let dom_dir = base.join("dom");
        fs::create_dir_all(&dom_dir).unwrap();
        let dom_toml = dom_dir.join("domain.toml");
        fs::write(&spec, "spec-orig").unwrap();
        fs::write(&obs, "obs-orig").unwrap();
        fs::write(&tr, "tr-orig").unwrap();
        fs::write(&dom_toml, "[domain]\nname = \"d\"\nextends = \"parent.toml\"\n").unwrap();
        let parent_toml = dom_dir.join("parent.toml");
        fs::write(&parent_toml, "parent-orig").unwrap();

        let sink = HostReportSink::new();
        let cert_dir = base.join("certs");
        let dom_dir_s = dom_dir.to_string_lossy().into_owned();
        let spec_s = spec.to_string_lossy().into_owned();
        let obs_s = obs.to_string_lossy().into_owned();
        let tr_s = tr.to_string_lossy().into_owned();
        sink.check_output_path(None, Some(&cert_dir), &[&spec_s, &obs_s, &tr_s, &dom_dir_s]).unwrap();

        // Narrower follow-up call from engine must NOT drop `dom_dir` / `parent.toml`.
        sink.check_output_path(None, Some(&cert_dir), &[&spec_s, &obs_s, &tr_s]).unwrap();
        let trailing = format!("{}/", spec.display());
        assert!(sink.check_output_path(Some(&trailing), Some(&cert_dir), &[&spec_s]).is_err());

        // Raw `./-` is a file path (NOT stdout `-`) and input `spec.xry/` normalizes to `spec.xry`.
        assert_eq!(norm_json_out_for_check("-"), None);
        assert_eq!(norm_json_out_for_check("./-").as_deref(), Some("./-"));
        assert_eq!(norm_json_out_for_check("././-").as_deref(), Some("./-"));
        assert_eq!(norm_json_out_for_check("./-/").as_deref(), Some("./-"));
        assert_eq!(norm_json_out_for_check("-/").as_deref(), Some("./-"));
        assert_eq!(norm_json_out_for_check("spec.xry/").as_deref(), Some("spec.xry"));
        let dash_file = base.join("-");
        fs::write(&dash_file, "dash-orig").unwrap();
        let dash_sink = HostReportSink::new();
        let dash_s = dash_file.to_string_lossy().into_owned();
        let spec_slash = format!("{spec_s}/");
        dash_sink.check_output_path(None, None, &[&dash_s, &spec_slash]).unwrap();
        assert!(dash_sink.check_output_path(Some(&dash_s), None, &[]).is_err());
        assert!(dash_sink.check_output_path(Some(&spec_s), None, &[]).is_err());

        // Preflight rejects directory destination without modifying existing pair 0.
        fs::create_dir_all(&cert_dir).unwrap();
        fs::write(cert_dir.join("trace0.cnf"), "old-cnf").unwrap();
        fs::write(cert_dir.join("trace0.drat"), "old-drat").unwrap();
        fs::create_dir_all(cert_dir.join("trace1.drat")).unwrap();
        let err = sink.write_certificates(&[
            PendingCertificate { out_dir: cert_dir.clone(), stem: "trace0".into(), cnf_bytes: b"new-c".to_vec(), drat_bytes: b"new-d".to_vec() },
            PendingCertificate { out_dir: cert_dir.clone(), stem: "trace1".into(), cnf_bytes: b"new-c1".to_vec(), drat_bytes: b"new-d1".to_vec() },
        ]);
        assert!(err.is_err());
        assert_eq!(fs::read_to_string(cert_dir.join("trace0.cnf")).unwrap(), "old-cnf");
        assert_eq!(fs::read_to_string(cert_dir.join("trace0.drat")).unwrap(), "old-drat");
        assert!(!cert_dir.join("trace1.cnf").exists());
        let mut names: Vec<String> = fs::read_dir(&cert_dir)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        names.sort();
        assert_eq!(names, vec!["trace0.cnf", "trace0.drat", "trace1.drat"]);

        // Exercise REAL post-publication rollback: fail on publishing trace1.drat after trace0.{cnf,drat}
        // were backed up & published and trace1.cnf was newly published.
        let rb_dir = base.join("rb");
        fs::create_dir_all(&rb_dir).unwrap();
        fs::write(rb_dir.join("trace0.cnf"), "old-cnf").unwrap();
        fs::write(rb_dir.join("trace0.drat"), "old-drat").unwrap();
        let pair_batch = [
            PendingCertificate { out_dir: rb_dir.clone(), stem: "trace0".into(), cnf_bytes: b"new-c0".to_vec(), drat_bytes: b"new-d0".to_vec() },
            PendingCertificate { out_dir: rb_dir.clone(), stem: "trace1".into(), cnf_bytes: b"new-c1".to_vec(), drat_bytes: b"new-d1".to_vec() },
        ];
        let rb_err = sink
            .write_certificates_with(&pair_batch, |from, to| {
                if to == rb_dir.join("trace1.drat") && from.file_name().is_some_and(|n| n.to_string_lossy().contains(".tmp.")) {
                    return Err(std::io::Error::new(std::io::ErrorKind::PermissionDenied, "injected failure"));
                }
                fs::rename(from, to)
            })
            .unwrap_err();
        assert!(rb_err.message().contains("injected failure"));
        assert!(!rb_err.message().contains("rollback errors:"));
        assert_eq!(fs::read_to_string(rb_dir.join("trace0.cnf")).unwrap(), "old-cnf");
        assert_eq!(fs::read_to_string(rb_dir.join("trace0.drat")).unwrap(), "old-drat");
        assert!(!rb_dir.join("trace1.cnf").exists());
        assert!(!rb_dir.join("trace1.drat").exists());
        let mut rb_names: Vec<String> = fs::read_dir(&rb_dir)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        rb_names.sort();
        assert_eq!(rb_names, vec!["trace0.cnf", "trace0.drat"]);

        // Exercise recovery-error surfacing when restoring a backup fails during rollback.
        let rec_err = sink
            .write_certificates_with(&pair_batch, |from, to| {
                if to == rb_dir.join("trace1.drat") && from.file_name().is_some_and(|n| n.to_string_lossy().contains(".tmp.")) {
                    return Err(std::io::Error::new(std::io::ErrorKind::PermissionDenied, "injected publish failure"));
                }
                if to == rb_dir.join("trace0.cnf") && from.file_name().is_some_and(|n| n.to_string_lossy().contains(".bak.")) {
                    return Err(std::io::Error::new(std::io::ErrorKind::PermissionDenied, "injected restore failure"));
                }
                fs::rename(from, to)
            })
            .unwrap_err();
        assert!(rec_err.message().contains("rollback errors:"));
        assert!(rec_err.message().contains("restore"));
        assert!(rec_err.message().contains(".bak."));

        #[cfg(unix)]
        {
            let hl_dir = base.join("hl");
            fs::create_dir_all(&hl_dir).unwrap();
            let c0 = hl_dir.join("trace0.cnf");
            let d0 = hl_dir.join("trace0.drat");
            fs::write(&c0, "shared").unwrap();
            fs::hard_link(&c0, &d0).unwrap();
            assert!(sink.write_certificates(&[PendingCertificate {
                out_dir: hl_dir.clone(), stem: "trace0".into(), cnf_bytes: b"a".to_vec(), drat_bytes: b"b".to_vec(),
            }]).is_err());
            let _ = fs::remove_file(&d0);
            let _ = fs::remove_file(&c0);
            fs::hard_link(&parent_toml, &c0).unwrap();
            assert!(sink.write_certificates(&[PendingCertificate {
                out_dir: hl_dir, stem: "trace0".into(), cnf_bytes: b"a".to_vec(), drat_bytes: b"b".to_vec(),
            }]).is_err());
        }

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn host_attest_sink_protects_aliases_recursive_includes_and_dash() {
        let base = std::env::temp_dir().join(format!("xiryu-attest-sink-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(&base).unwrap();
        let spec = base.join("main.xry");
        let inc = base.join("inc.xry");
        let lcov = base.join("c.lcov");
        let dash = base.join("-");
        fs::write(&spec, "include inc.xry\n").unwrap();
        fs::write(&inc, "mode bmc\nsteps 1\nvar x\n").unwrap();
        fs::write(&lcov, "SF:a.py\nend_of_record\n").unwrap();
        fs::write(&dash, "dash-orig").unwrap();

        let sink = HostAttestSink::new();
        let spec_s = spec.to_string_lossy().into_owned();
        let inc_s = inc.to_string_lossy().into_owned();
        let lcov_s = lcov.to_string_lossy().into_owned();
        let dash_s = dash.to_string_lossy().into_owned();
        let spec_slash = format!("{spec_s}/");
        let dash_slash = format!("{dash_s}/");

        // Literal "-" is stdout and allowed; trailing slash & included file are rejected.
        assert!(sink.check_output_path(Some("-"), &[&spec_s, &lcov_s, &dash_s]).is_ok());
        assert!(sink.check_output_path(Some(&spec_slash), &[&spec_s, &lcov_s]).is_err());
        assert!(sink.check_output_path(Some(&inc_s), &[&spec_s, &lcov_s]).is_err());
        assert!(sink.check_output_path(Some(&dash_slash), &[&dash_s, &lcov_s]).is_err());
        assert!(sink.check_output_path(Some(&lcov_s), &[&spec_s, &lcov_s]).is_err());

        #[cfg(unix)]
        {
            let sym = base.join("sym_inc.xry");
            std::os::unix::fs::symlink(&inc, &sym).unwrap();
            let sym_s = sym.to_string_lossy().into_owned();
            assert!(sink.check_output_path(Some(&sym_s), &[&spec_s, &lcov_s]).is_err());

            let hl = base.join("hl_lcov.lcov");
            fs::hard_link(&lcov, &hl).unwrap();
            let hl_s = hl.to_string_lossy().into_owned();
            assert!(sink.check_output_path(Some(&hl_s), &[&spec_s, &lcov_s]).is_err());

            let missing_in = base.join("missing_in.xry");
            let dangling = base.join("dangling.xry");
            std::os::unix::fs::symlink(&missing_in, &dangling).unwrap();
            let missing_s = missing_in.to_string_lossy().into_owned();
            let dangling_s = dangling.to_string_lossy().into_owned();
            assert!(sink.check_output_path(Some(&dangling_s), &[&missing_s]).is_err());

            // Nested include inside a symlinked included file resolves relative to canonical parent.
            let real_dir = base.join("real_dir");
            let link_dir = base.join("link_dir");
            fs::create_dir_all(&real_dir).unwrap();
            fs::create_dir_all(&link_dir).unwrap();
            let nested_target = real_dir.join("nested.xry");
            let real_mid = real_dir.join("mid.xry");
            let sym_mid = link_dir.join("sym_mid.xry");
            let top = base.join("top.xry");
            fs::write(&nested_target, "var z\n").unwrap();
            fs::write(&real_mid, "include nested.xry\n").unwrap();
            std::os::unix::fs::symlink(&real_mid, &sym_mid).unwrap();
            fs::write(&top, "include link_dir/sym_mid.xry\n").unwrap();
            let top_s = top.to_string_lossy().into_owned();
            let nested_s = nested_target.to_string_lossy().into_owned();
            assert!(sink.check_output_path(Some(&nested_s), &[&top_s]).is_err());

            // Two symlinks in different dirs pointing to the same spec both protect their own sibling include.
            let dir_a = base.join("sym_a");
            let dir_b = base.join("sym_b");
            let dir_real = base.join("sym_real");
            fs::create_dir_all(&dir_a).unwrap();
            fs::create_dir_all(&dir_b).unwrap();
            fs::create_dir_all(&dir_real).unwrap();
            let shared_spec = dir_real.join("shared.xry");
            fs::write(&shared_spec, "include sib.xry\n").unwrap();
            let sib_a = dir_a.join("sib.xry");
            let sib_b = dir_b.join("sib.xry");
            fs::write(&sib_a, "var a\n").unwrap();
            fs::write(&sib_b, "var b\n").unwrap();
            let link_a = dir_a.join("s.xry");
            let link_b = dir_b.join("s.xry");
            std::os::unix::fs::symlink(&shared_spec, &link_a).unwrap();
            std::os::unix::fs::symlink(&shared_spec, &link_b).unwrap();
            let link_a_s = link_a.to_string_lossy().into_owned();
            let link_b_s = link_b.to_string_lossy().into_owned();
            let sib_a_s = sib_a.to_string_lossy().into_owned();
            let sib_b_s = sib_b.to_string_lossy().into_owned();
            let s_two = HostAttestSink::new();
            assert!(s_two.check_output_path(Some(&sib_b_s), &[&link_a_s, &link_b_s]).is_err());
            assert!(s_two.check_output_path(Some(&sib_a_s), &[&link_a_s, &link_b_s]).is_err());

            // Symlinked TOML domain schema resolves `extends` against canonical parent (`schema.rs`).
            let toml_real_dir = base.join("toml_real");
            let toml_link_dir = base.join("toml_link");
            fs::create_dir_all(&toml_real_dir).unwrap();
            fs::create_dir_all(&toml_link_dir).unwrap();
            let toml_parent = toml_real_dir.join("parent.toml");
            let toml_child = toml_real_dir.join("child.toml");
            let toml_sym = toml_link_dir.join("sym_child.toml");
            fs::write(&toml_parent, "[domain]\nname = \"p\"\n").unwrap();
            fs::write(&toml_child, "[domain]\nname = \"c\"\nextends = \"parent.toml\"\n").unwrap();
            std::os::unix::fs::symlink(&toml_child, &toml_sym).unwrap();
            let toml_sym_s = toml_sym.to_string_lossy().into_owned();
            let toml_parent_s = toml_parent.to_string_lossy().into_owned();
            assert!(crate::cli::options::keep_inputs(&[("--json-out", Some(&toml_parent_s))], &[&toml_sym_s]).is_err());
            let s_toml = HostAttestSink::new();
            assert!(s_toml.check_output_path(Some(&toml_parent_s), &[&toml_sym_s]).is_err());

            // Second-pass source-file protection (direct, symlink, hardlink).
            let src = base.join("svc.py");
            let src_sym = base.join("svc_sym.py");
            let src_hl = base.join("svc_hl.py");
            fs::write(&src, "def f(): pass\n").unwrap();
            std::os::unix::fs::symlink(&src, &src_sym).unwrap();
            fs::hard_link(&src, &src_hl).unwrap();
            for cand in [src, src_sym, src_hl] {
                let cs = cand.to_string_lossy().into_owned();
                let s2 = HostAttestSink::new();
                s2.check_output_path(Some(&cs), &[&spec_s, &lcov_s]).unwrap();
                let src_real = base.join("svc.py").to_string_lossy().into_owned();
                assert!(s2.check_output_path(Some(&cs), &[&spec_s, &lcov_s, &src_real]).is_err());
            }
            // Repeated check_output_path for a safe output file must succeed on both passes.
            let safe_out = base.join("out.json");
            let safe_s = safe_out.to_string_lossy().into_owned();
            let src_real = base.join("svc.py").to_string_lossy().into_owned();
            let s_ok = HostAttestSink::new();
            assert!(s_ok.check_output_path(Some(&safe_s), &[&spec_s, &lcov_s]).is_ok());
            assert!(s_ok.check_output_path(Some(&safe_s), &[&spec_s, &lcov_s, &src_real]).is_ok());
            fs::write(&safe_out, "existing-report").unwrap();
            assert!(s_ok.check_output_path(Some(&safe_s), &[&spec_s, &lcov_s, &src_real]).is_ok());
        }

        let _ = fs::remove_dir_all(&base);
    }

    #[cfg(unix)]
    #[test]
    fn fd_file_id_tracks_regular_file_and_ignores_char_device() {
        use std::io::Read;
        use std::os::fd::AsFd;

        let base = std::env::temp_dir().join(format!("xiryu-fd-id-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(&base).unwrap();
        let p = base.join("sample.lcov");
        fs::write(&p, "SF:a.py\n").unwrap();

        let mut f = fs::File::open(&p).unwrap();
        let expected = file_id(&p);
        assert!(expected.is_some());
        assert_eq!(fd_file_id(f.as_fd()).unwrap(), expected);

        // Cloning fd for fstat must leave the original descriptor open and readable.
        let mut buf = String::new();
        f.read_to_string(&mut buf).unwrap();
        assert_eq!(buf, "SF:a.py\n");

        let devnull = fs::File::open("/dev/null").unwrap();
        assert_eq!(fd_file_id(devnull.as_fd()).unwrap(), None);

        let _ = fs::remove_dir_all(&base);
    }
}
