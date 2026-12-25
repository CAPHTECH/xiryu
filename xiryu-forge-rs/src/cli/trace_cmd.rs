//! `xiryu trace check` (Issue #137 P4b): the command line read as xiryu-forge/delegate.py's argparse parser reads it
//! (CPython 3.13: abbreviations, `--`, the `--jsonl` / `--from-cex` group, the order of its errors and
//! the exact usage / help text), then the check of `crate::trace_check` and its outputs.
//!
//! Exit codes: 0 CONFORMS, 1 PROPERTY_VIOLATED (flipped by `--expect-violation`), 5 INVALID_TRACE,
//! 2 for a usage, SPEC, ANNOTATION or other error (no report).

use std::fs;
use std::io::{Read as _, Write as _};
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use crate::annotations::posix_normpath;
use crate::meta_common::printable;
use crate::py_text::{py_decimal, py_isspace, py_repr, py_strerror, py_utf8_reason};
use crate::trace_check::{check_trace, check_trace_mapped, format_text_report, with_trace_scope, CheckOptions, Fmt, TraceError};
use crate::trace_json::{jprintable, Out};

use super::fired_spec::{traced, Source};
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

/// The top-level usage xiryu-forge/delegate.py prints with `unrecognized arguments`.
pub(super) const TOP_USAGE: &str = "usage: xiryu [-h] [--version] {check,domain,trace,conformance,guard} ...\n";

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

/// `_read_stdin_utf8("trace")`.
fn read_stdin_trace() -> Result<String, String> {
    let mut bytes = Vec::new();
    std::io::stdin()
        .lock()
        .read_to_end(&mut bytes)
        .map_err(|e| format!("cannot read trace from stdin: {}", py_strerror(&e)))?;
    String::from_utf8(bytes).map_err(|e| {
        let reason = py_utf8_reason(e.as_bytes(), &e.utf8_error());
        format!("cannot read trace from stdin: not UTF-8 text ({reason})")
    })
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

/// `trace refine` and `trace attest` run in Python: refuse here a report on any file that the command line names.
pub(super) fn keep_inputs(args: &[String]) -> Result<(), String> {
    let (mut out, mut inputs, mut rest) = (None, vec![], args.iter());
    while let Some(arg) = rest.next() {
        let (name, value) = super::split_flag(arg);
        // argparse accepts a shorter name while it is unique.
        if name.starts_with("--json-") && "--json-out".starts_with(name) {
            out = value.or_else(|| rest.next().map(String::as_str));
        } else if name.starts_with("--d") && "--domain".starts_with(name) {
            inputs.extend(value.or_else(|| rest.next().map(String::as_str)).map(super::options::domain_file));
        } else {
            inputs.push(value.unwrap_or(arg).to_owned());
        }
    }
    super::options::keep_inputs(&[("--json-out", out)], &inputs.iter().map(String::as_str).collect::<Vec<_>>())
}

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
}
