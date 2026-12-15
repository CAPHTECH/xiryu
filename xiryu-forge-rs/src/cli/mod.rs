//! Native unified `xiryu` CLI entrypoint (Phase 6C).
//! Executes core `.xry`, declarative `.toml` DSFL, `prove`, `meta`, `forge`, `domain init/list/extract/sql-extract`
//! `refine` / `structure` and `trace check` natively, while delegating custom Python DSFLs, `trace refine` /
//! `attest`, `conformance`, `guard` and `check --json`/`--json-out` to `xiryu.py` when present (coverage contract:
//! README.md "Native `xiryu` vs `python3 xiryu.py`", enforced by tests/test_cli_coverage.py).

mod decl_expr;
mod refine_cmd;
mod structure_audit;
mod trace_cmd;
pub mod agent;
pub mod domain_init;
pub mod forge;
mod help_scan;
pub mod tools;

use std::env;
use std::fs;
use std::io::Read as _;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use xiryu_decl_ir::expr::resolve_includes;

use crate::cnf::{Mode, Spec};
use crate::config_extract::{extract_config_with_warnings, SUPPORTED_FORMATS};
use crate::decl::{handle_decl_check, handle_decl_gate};
use crate::decl_meta::handle_decl_meta;
use crate::json::Json;
use crate::solver::{run_tt_proof_text, verify_kernel_protocol, SolverConfig, TtRunErr};
use crate::sql_extract::{extract_sql_migration, StdinSource, SUPPORTED_DIALECTS};
use crate::tt_bridge::handle_tt_prove;
use crate::verify::{verify_spec, VerifyOutput};
use crate::xry_meta::{handle_meta_xry, write_report_then_logs};
use crate::xry_parser::{parse_xry_resolved, XryLine};

use self::domain_init::{run_domain_init, run_domain_list};
use self::forge::{run_domain_new_declarative, run_forge, synthesize_python_domain_bundle};
use self::tools::{
    delegate_to_python, domains_dir_if_present, unknown_domain_err, find_cadical, find_kernel,
    is_declarative_domain_arg, is_python_domain_dir, print_check_result_opts,
    print_domain_check_response, resolve_schema_source_arg, templates_dir_if_present, CliErr,
    DEFAULT_FRESH_COUNT, DEFAULT_GATE_COUNT, DEFAULT_GATE_SEED, DEFAULT_REFERENCE_MEMORY_MB,
    DEFAULT_REFERENCE_TIMEOUT_S, VERSION,
};

fn take_opt_val<'a>(
    args: &'a [String],
    i: &mut usize,
    inline: Option<&'a str>,
    flag: &str,
) -> Result<&'a str, CliErr> {
    if let Some(v) = inline {
        return Ok(v);
    }
    *i += 1;
    args.get(*i)
        .map(String::as_str)
        .ok_or_else(|| CliErr::msg(format!("argument {flag}: expected one argument")))
}

fn split_flag(arg: &str) -> (&str, Option<&str>) {
    if arg.starts_with("--") {
        if let Some((k, v)) = arg.split_once('=') {
            return (k, Some(v));
        }
    }
    (arg, None)
}

fn take_opt_i64(
    args: &[String],
    i: &mut usize,
    inline: Option<&str>,
    flag: &str,
) -> Result<i64, CliErr> {
    let raw = take_opt_val(args, i, inline, flag)?;
    raw.parse::<i64>()
        .map_err(|_| CliErr::msg(format!("argument {flag}: invalid int value: {raw:?}")))
}

// refine and structure use argparse integer limits, including separators between digits.
fn take_state_i64(
    args: &[String],
    i: &mut usize,
    inline: Option<&str>,
    flag: &str,
) -> Result<i64, CliErr> {
    let raw = take_opt_val(args, i, inline, flag)?;
    let value = raw.trim();
    let digits = value.strip_prefix(['+', '-']).unwrap_or(value);
    let invalid = || CliErr::msg(format!("argument {flag}: invalid int value: {raw:?}"));
    if digits.split('_').any(|part| part.is_empty() || !part.bytes().all(|c| c.is_ascii_digit())) {
        return Err(invalid());
    }
    value.replace('_', "").parse().map_err(|_| invalid())
}

fn take_opt_f64(
    args: &[String],
    i: &mut usize,
    inline: Option<&str>,
    flag: &str,
) -> Result<f64, CliErr> {
    let raw = take_opt_val(args, i, inline, flag)?;
    raw.parse::<f64>()
        .map_err(|_| CliErr::msg(format!("argument {flag}: invalid float value: {raw:?}")))
}

/// `runner._read_input`: `cannot read {path}: {strerror}` / `... not UTF-8 text ({reason})`.
fn read_utf8_file(path: &Path) -> Result<String, CliErr> {
    let bytes = fs::read(path).map_err(|e| {
        CliErr::msg(format!("cannot read {}: {}", path.display(), crate::py_text::py_strerror(&e)))
    })?;
    String::from_utf8(bytes).map_err(|e| {
        let reason = crate::py_text::py_utf8_reason(e.as_bytes(), &e.utf8_error());
        CliErr::msg(format!("cannot read {}: not UTF-8 text ({reason})", path.display()))
    })
}

/// `runner.include_base`: (base dir, file name) for resolving `include`, or (None, None) when the
/// spec does not come from an ordinary file. Decided from the path as typed: /dev/... and
/// /proc/... count as streams even when they are redirected from a regular file.
fn include_base_for_path(path: &Path) -> (Option<PathBuf>, Option<String>) {
    if is_stream_path(path) || !path.is_file() {
        return (None, None);
    }
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .map(Path::to_path_buf)
        .or_else(|| Some(PathBuf::from(".")));
    let name = path
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_else(|| path.to_string_lossy().into_owned());
    (parent, Some(name))
}

/// `Path(os.path.abspath(path)).parts[:2]` is `("/", "dev")` or `("/", "proc")`: decided lexically
/// (`..` resolved, no symlinks). A path that starts with exactly `//` has the root `//` in Python, so
/// it is never a stream there.
fn is_stream_path(path: &Path) -> bool {
    use std::path::Component;
    if has_double_slash_root(path) {
        return false;
    }
    let Ok(abs) = std::path::absolute(path) else {
        return false;
    };
    let mut parts: Vec<&std::ffi::OsStr> = Vec::new();
    for c in abs.components() {
        match c {
            Component::Normal(x) => parts.push(x),
            Component::ParentDir => {
                parts.pop();
            }
            _ => {}
        }
    }
    matches!(parts.first().and_then(|p| p.to_str()), Some("dev" | "proc")) && abs.has_root()
}

/// POSIX keeps exactly two leading slashes (`//dev/stdin`); three or more mean `/`.
fn has_double_slash_root(path: &Path) -> bool {
    let s = path.to_string_lossy();
    cfg!(unix) && s.starts_with("//") && !s.starts_with("///")
}

/// `str(Path(path))` in Python: empty and `.` components dropped, `//` kept as a root, `.` for an
/// empty result.
fn py_path_str(path: &Path) -> String {
    if !cfg!(unix) {
        let p: PathBuf = path
            .components()
            .filter(|c| !matches!(c, std::path::Component::CurDir))
            .collect();
        return if p.as_os_str().is_empty() { ".".to_owned() } else { p.to_string_lossy().into_owned() };
    }
    let s = path.to_string_lossy();
    let (root, rest) = if has_double_slash_root(path) {
        ("//", &s[2..])
    } else if s.starts_with('/') {
        ("/", s.trim_start_matches('/'))
    } else {
        ("", &s[..])
    };
    let body: Vec<&str> = rest.split('/').filter(|p| !p.is_empty() && *p != ".").collect();
    let out = format!("{root}{}", body.join("/"));
    if out.is_empty() {
        ".".to_owned()
    } else {
        out
    }
}

/// The source label of a spec in `structure` messages (`structure_audit._load_spec_input`): the
/// file name of an ordinary file, else the path as given (`/dev/stdin`).
fn structure_source(path: &Path) -> (Option<PathBuf>, Option<String>) {
    let (base, name) = include_base_for_path(path);
    (base, Some(name.unwrap_or_else(|| py_path_str(path))))
}

/// `refine._load_spec_input`: messages name the spec by its path as given; `include` resolves
/// against its directory.
fn refine_source(path: &Path) -> (Option<PathBuf>, Option<String>) {
    let p = PathBuf::from(py_path_str(path));
    let parent = p
        .parent()
        .filter(|x| !x.as_os_str().is_empty())
        .map(Path::to_path_buf)
        .unwrap_or_else(|| PathBuf::from("."));
    (Some(parent), Some(py_path_str(path)))
}

fn parse_xry_file(path: &Path) -> Result<Spec, CliErr> {
    parse_xry_file_as(path, include_base_for_path(path))
}

fn parse_xry_file_as(path: &Path, (base_dir, source_name): (Option<PathBuf>, Option<String>)) -> Result<Spec, CliErr> {
    let text = read_utf8_file(path)?;
    let resolved = resolve_includes(
        &text,
        "include",
        true,
        base_dir.as_deref(),
        source_name.as_deref(),
    )
    .map_err(|e| CliErr::spec(e.message))?;
    let xry_lines: Vec<XryLine<'_>> = resolved
        .iter()
        .map(|sl| XryLine {
            text: sl.text.as_str(),
            file: sl.file.as_deref(),
            line_no: sl.line_no,
        })
        .collect();
    parse_xry_resolved(&xry_lines).map_err(CliErr::spec)
}

fn run_single_xry_check(
    spec_path: &Path,
    auto_steps: Option<i64>,
) -> Result<(Spec, VerifyOutput), CliErr> {
    let spec = parse_xry_file(spec_path)?;
    if let Some(target_steps) = auto_steps {
        if target_steps < 0 {
            return Err(CliErr::msg("--auto-steps must be a non-negative integer"));
        }
        if !matches!(spec.mode, Mode::LtlComplete | Mode::Induction) {
            return Err(CliErr::msg(
                "--auto-steps is only supported for `mode induction` and `mode ltl_complete`",
            ));
        }
        let start = if matches!(spec.mode, Mode::LtlComplete) {
            spec.steps.max(1)
        } else {
            spec.steps
        };
        if (target_steps as usize) < start {
            return Err(CliErr::msg(format!(
                "--auto-steps ({target_steps}) must be >= starting steps ({start})"
            )));
        }
        let cadical = find_cadical()?;
        let kernel = find_kernel("XIRYU_KERNEL", "xiryu-kernel")?;
        verify_kernel_protocol(&kernel).map_err(|e| CliErr::msg(e.message()))?;
        let cfg = SolverConfig {
            cadical,
            kernel,
            threads: 1,
            skip_protocol_check: true,
            cancel: None,
            parent_cancel: None,
        };
        let end = target_steps as usize;
        for cur in start..=end {
            let mut cur_spec = spec.clone();
            cur_spec.steps = cur;
            let mut res = verify_spec(&cfg, &cur_spec).map_err(|e| CliErr::msg(e.message()))?;
            if res.status == "VERIFIED" && matches!(spec.mode, Mode::Induction) {
                res.detail = format!("{} at steps={cur} (--auto-steps)", res.detail);
            }
            let retry = (res.status == "INCONCLUSIVE"
                || (res.status == "VACUOUS" && res.phase == "fair_run"))
                && cur < end;
            if retry {
                eprintln!(
                    "[xiryu] steps={cur}: {} ({}), trying steps={}...",
                    res.status,
                    res.phase,
                    cur + 1
                );
                continue;
            }
            return Ok((cur_spec, res));
        }
        unreachable!("loop range start..=end is non-empty");
    }

    let cadical = find_cadical()?;
    let kernel = find_kernel("XIRYU_KERNEL", "xiryu-kernel")?;
    verify_kernel_protocol(&kernel).map_err(|e| CliErr::msg(e.message()))?;
    let cfg = SolverConfig {
        cadical,
        kernel,
        threads: 1,
        skip_protocol_check: true,
        cancel: None,
        parent_cancel: None,
    };
    let res = verify_spec(&cfg, &spec).map_err(|e| CliErr::msg(e.message()))?;
    Ok((spec, res))
}

fn check_decl_specs(
    domain: &str,
    specs: &[PathBuf],
    auto_steps: Option<i64>,
    emit_xry: Option<&Path>,
    verbose: bool,
    no_cache: bool,
    reference_timeout: Option<f64>,
    reference_memory: Option<i64>,
    require_reference: bool,
    full_trace: bool,
    raw_args: &[String],
) -> ExitCode {
    if is_python_domain_dir(domain) {
        return delegate_to_python(raw_args, &format!("custom Python DSFL {domain:?}"));
    }
    if !is_declarative_domain_arg(domain) {
        return unknown_domain_err(domain).print_and_exit();
    }

    let timeout_s = reference_timeout.unwrap_or(DEFAULT_REFERENCE_TIMEOUT_S);
    if timeout_s.is_nan() || timeout_s < 0.0 {
        return CliErr::msg("--reference-timeout must be a non-negative number (not NaN)")
            .print_and_exit();
    }
    let _ = DEFAULT_REFERENCE_MEMORY_MB;

    if reference_memory.is_some() {
        eprintln!(
            "[domain] Note: --reference-memory is ignored for in-process declarative explicit search"
        );
    }
    if no_cache {
        eprintln!("[domain] Note: --no-cache has no effect on declarative (.toml) domains");
    }

    let cadical = match find_cadical() {
        Ok(p) => p,
        Err(e) => return e.print_and_exit(),
    };
    let kernel = match find_kernel("XIRYU_KERNEL", "xiryu-kernel") {
        Ok(p) => p,
        Err(e) => return e.print_and_exit(),
    };
    if let Err(e) = verify_kernel_protocol(&kernel) {
        return CliErr::msg(e.message()).print_and_exit();
    }
    let cfg = SolverConfig {
        cadical,
        kernel,
        threads: 1,
        skip_protocol_check: true,
        cancel: None,
        parent_cancel: None,
    };

    let schema_source = resolve_schema_source_arg(domain);
    let templates_dir = templates_dir_if_present().map(|p| p.to_string_lossy().into_owned());
    let multi = specs.len() > 1;
    let mut worst = 0i32;
    let mut summary: Vec<(String, String, i32)> = Vec::new();

    for sp in specs {
        let safe_path = tools::printable_str(&sp.to_string_lossy());
        if multi {
            println!("=== {safe_path} ===");
        }
        let spec_text = match read_utf8_file(sp) {
            Ok(t) => t,
            Err(e) => {
                if multi {
                    println!("[xiryu] ERROR: {}", tools::one_line(&match e { CliErr::Msg(m) | CliErr::Spec(m) => m }));
                } else {
                    let _ = e.print_and_exit();
                }
                worst = worst.max(2);
                summary.push((safe_path, "ERROR".to_string(), 2));
                continue;
            }
        };
        let (base_dir, source_name) = include_base_for_path(sp);
        let timeout_j = if timeout_s.is_finite() {
            Json::Float(timeout_s)
        } else {
            Json::Null
        };
        let mut pvec = vec![
            ("schema_source".to_string(), Json::Str(schema_source.clone())),
            ("spec_text".to_string(), Json::Str(spec_text)),
            (
                "base_dir".to_string(),
                base_dir
                    .map(|p| Json::Str(p.to_string_lossy().into_owned()))
                    .unwrap_or(Json::Null),
            ),
            (
                "source_name".to_string(),
                source_name.map(Json::Str).unwrap_or(Json::Null),
            ),
            (
                "auto_steps".to_string(),
                auto_steps.map(Json::Int).unwrap_or(Json::Null),
            ),
            (
                "require_reference".to_string(),
                Json::Bool(require_reference),
            ),
            ("reference_timeout_s".to_string(), timeout_j),
            ("include_xry".to_string(), Json::Bool(emit_xry.is_some())),
        ];
        if let Some(ref td) = templates_dir {
            pvec.push(("templates_dir".to_string(), Json::Str(td.clone())));
        }
        let payload = Json::Object(pvec);
        let (ok, resp) = handle_decl_check(&cfg, &payload);
        if !ok {
            let ekind = resp
                .get("error_kind")
                .and_then(Json::as_str)
                .unwrap_or("tool");
            let msg = resp
                .get("message")
                .and_then(Json::as_str)
                .unwrap_or("declarative check failed");
            let line = tools::one_line(msg);
            let status_label = if ekind == "spec" {
                if multi {
                    println!("[xiryu] SPEC ERROR: {line}");
                } else {
                    eprintln!("[xiryu] SPEC ERROR: {line}");
                }
                "SPEC ERROR"
            } else if ekind == "domain_mismatch" {
                if multi {
                    println!("[xiryu] ERROR: {line}");
                } else {
                    eprintln!("[xiryu] ERROR: {line}");
                }
                "DOMAIN MISMATCH"
            } else {
                if multi {
                    println!("[xiryu] ERROR: {line}");
                } else {
                    eprintln!("[xiryu] ERROR: {line}");
                }
                "ERROR"
            };
            worst = worst.max(2);
            summary.push((safe_path, status_label.to_string(), 2));
            continue;
        }

        if let Some(arr) = resp.get("auto_steps_log").and_then(Json::as_array) {
            for item in arr {
                if let Some(line) = item.as_str() {
                    eprintln!("{line}");
                }
            }
        }
        if let (Some(ep), Some(xry)) = (emit_xry, resp.get("xry").and_then(Json::as_str)) {
            if let Some(parent) = ep.parent().filter(|p| !p.as_os_str().is_empty()) {
                let _ = fs::create_dir_all(parent);
            }
            if let Err(e) = fs::write(ep, xry.as_bytes()) {
                return CliErr::msg(format!("cannot write {}: {e}", ep.display())).print_and_exit();
            }
        }
        let status = resp.get("status").and_then(Json::as_str).unwrap_or("ERROR");
        let code = print_domain_check_response(&resp, verbose, full_trace);
        worst = worst.max(code);
        summary.push((safe_path, status.to_string(), code));
    }

    if multi {
        for (safe_path, status_label, code) in summary {
            println!("[xiryu] Summary: exit {code} {status_label}: {safe_path}");
        }
    }
    ExitCode::from(worst.clamp(0, 255) as u8)
}

fn cmd_check(args: &[String], raw_args: &[String]) -> ExitCode {
    // `--json` / `--json-out` (compact xiryu-check/v1, Issue #26; with --domain
    // xiryu-domain-check/v1, Issue #36) have one producer, xiryu.py: core results attribute
    // violations with `#:` annotations through the Python trace checker, which the native binary
    // does not have. Delegating keeps both CLIs' JSON byte-identical; without Python this is the
    // documented exit 2 (`delegate_to_python`), never a partial native JSON.
    let json = args.iter().any(|a| {
        let head = split_flag(a).0;
        head == "--json" || head == "--json-out"
    });
    // A help request is answered here, also for `--json` (not by the delegated xiryu.py), so it works without a
    // checkout too. An argparse error in a `--json` line is left to xiryu.py, which also removes a stale
    // `--json-out` report then.
    match help_scan::scan(args, &help_scan::CHECK) {
        help_scan::Scan::Help => {
            println!("{}", help_scan::CHECK.usage);
            return ExitCode::SUCCESS;
        }
        help_scan::Scan::Error(m) if !json => return CliErr::msg(m).print_and_exit(),
        _ => {}
    }
    if json {
        return delegate_to_python(raw_args, "`xiryu check --json` / `--json-out`");
    }
    let mut specs: Vec<PathBuf> = Vec::new();
    let mut full_trace = false;
    let mut auto_steps: Option<i64> = None;
    let mut domain: Option<String> = None;
    let mut emit_xry: Option<PathBuf> = None;
    let mut verbose = false;
    let mut no_cache = false;
    let mut reference_timeout: Option<f64> = None;
    let mut reference_memory: Option<i64> = None;
    let mut require_reference = false;

    let mut i = 0usize;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--auto-steps" => {
                if let Some(v) = inline {
                    match v.parse::<i64>() {
                        Ok(n) => auto_steps = Some(n),
                        Err(_) => {
                            return CliErr::msg(format!(
                                "argument --auto-steps: invalid int value: {v:?}"
                            ))
                            .print_and_exit();
                        }
                    }
                } else if let Some(next) = args.get(i + 1) {
                    if next.parse::<i64>().is_ok() {
                        i += 1;
                        auto_steps = next.parse::<i64>().ok();
                    } else {
                        auto_steps = Some(32);
                    }
                } else {
                    auto_steps = Some(32);
                }
            }
            "--domain" => match take_opt_val(args, &mut i, inline, "--domain") {
                Ok(v) => domain = Some(v.to_string()),
                Err(e) => return e.print_and_exit(),
            },
            "--emit-xry" => match take_opt_val(args, &mut i, inline, "--emit-xry") {
                Ok(v) => emit_xry = Some(PathBuf::from(v)),
                Err(e) => return e.print_and_exit(),
            },
            "-v" | "--verbose" => verbose = true,
            "--no-cache" => no_cache = true,
            "--full-trace" => full_trace = true,
            "--require-reference" => require_reference = true,
            "--reference-timeout" => match take_opt_f64(args, &mut i, inline, "--reference-timeout")
            {
                Ok(v) => reference_timeout = Some(v),
                Err(e) => return e.print_and_exit(),
            },
            "--reference-memory" => match take_opt_i64(args, &mut i, inline, "--reference-memory")
            {
                Ok(v) => reference_memory = Some(v),
                Err(e) => return e.print_and_exit(),
            },
            "--" => {
                // End of options (argparse-compatible): everything after is a spec path, even
                // `-x.xry` / `--help=x.xry` (the pre-commit hook passes filenames after `--`).
                specs.extend(args[i + 1..].iter().map(PathBuf::from));
                break;
            }
            other if other.starts_with('-') => {
                return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
            }
            other => specs.push(PathBuf::from(other)),
        }
        i += 1;
    }

    if specs.is_empty() {
        return CliErr::msg("the following arguments are required: spec").print_and_exit();
    }
    if emit_xry.is_some() {
        if domain.is_none() {
            return CliErr::msg("--emit-xry requires --domain").print_and_exit();
        }
        if specs.len() > 1 {
            return CliErr::msg("--emit-xry can only be used with a single spec").print_and_exit();
        }
    }
    if domain.is_none()
        && (reference_timeout.is_some()
            || reference_memory.is_some()
            || require_reference
            || verbose
            || no_cache)
    {
        return CliErr::msg(
            "--reference-timeout / --reference-memory / --require-reference / --no-cache / --verbose require --domain",
        )
        .print_and_exit();
    }

    if let Some(ref dom) = domain {
        return check_decl_specs(
            dom,
            &specs,
            auto_steps,
            emit_xry.as_deref(),
            verbose,
            no_cache,
            reference_timeout,
            reference_memory,
            require_reference,
            full_trace,
            raw_args,
        );
    }

    if specs.len() == 1 {
        return match run_single_xry_check(&specs[0], auto_steps) {
            Ok((spec, out)) => ExitCode::from(print_check_result_opts(&spec, &out, full_trace) as u8),
            Err(e) => e.print_and_exit(),
        };
    }

    let mut worst = 0i32;
    let mut summary = Vec::new();
    for sp in &specs {
        let safe_path = tools::printable_str(&sp.to_string_lossy());
        println!("=== {safe_path} ===");
        match run_single_xry_check(sp, auto_steps) {
            Ok((spec, out)) => {
                let code = print_check_result_opts(&spec, &out, full_trace);
                worst = worst.max(code);
                summary.push((safe_path, out.status.to_string(), code));
            }
            Err(CliErr::Spec(m)) => {
                println!("[xiryu] SPEC ERROR: {}", tools::one_line(&m));
                worst = worst.max(2);
                summary.push((safe_path, "SPEC ERROR".to_string(), 2));
            }
            Err(CliErr::Msg(m)) => {
                println!("[xiryu] ERROR: {}", tools::one_line(&m));
                worst = worst.max(2);
                summary.push((safe_path, "ERROR".to_string(), 2));
            }
        }
    }
    for (safe_path, status_label, code) in summary {
        println!("[xiryu] Summary: exit {code} {status_label}: {safe_path}");
    }
    ExitCode::from(worst.clamp(0, 255) as u8)
}

fn cmd_meta(args: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::META) {
        return code;
    }
    let mut spec: Option<PathBuf> = None;
    let mut domain: Option<String> = None;
    let mut depth: Option<i64> = None;
    let mut auto_steps: Option<i64> = None;
    let mut jobs: Option<i64> = None;
    let mut strict = false;
    let mut verify_mutants_tv = false;
    let mut no_reachability = false;
    let mut check_properties = false;
    let mut traceability = false;
    let mut json_out: Option<PathBuf> = None;
    let mut check_liveness_support = false;
    let mut check_reachability = false;

    let mut i = 0usize;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--domain" => match take_opt_val(args, &mut i, inline, "--domain") {
                Ok(v) => domain = Some(v.to_string()),
                Err(e) => return e.print_and_exit(),
            },
            "--depth" => match take_opt_i64(args, &mut i, inline, "--depth") {
                Ok(v) => depth = Some(v),
                Err(e) => return e.print_and_exit(),
            },
            "--auto-steps" => {
                if let Some(v) = inline {
                    match v.parse::<i64>() {
                        Ok(n) => auto_steps = Some(n),
                        Err(_) => {
                            return CliErr::msg(format!(
                                "argument --auto-steps: invalid int value: {v:?}"
                            ))
                            .print_and_exit();
                        }
                    }
                } else if let Some(next) = args.get(i + 1) {
                    if next.parse::<i64>().is_ok() {
                        i += 1;
                        auto_steps = next.parse::<i64>().ok();
                    } else {
                        auto_steps = Some(32);
                    }
                } else {
                    auto_steps = Some(32);
                }
            }
            "--jobs" => match take_opt_i64(args, &mut i, inline, "--jobs") {
                Ok(v) => jobs = Some(v),
                Err(e) => return e.print_and_exit(),
            },
            "--strict" => strict = true,
            "--verify-mutants-tv" => verify_mutants_tv = true,
            "--no-reachability" => no_reachability = true,
            "--check-properties" | "--strengthen-properties" => check_properties = true,
            "--traceability" => traceability = true,
            "--json-out" | "--traceability-json" => {
                match take_opt_val(args, &mut i, inline, "--json-out") {
                    Ok(v) => json_out = Some(PathBuf::from(v)),
                    Err(e) => return e.print_and_exit(),
                }
            }
            "--check-liveness-support" => check_liveness_support = true,
            "--check-reachability" => check_reachability = true,
            "--" => {
                // End of options (argparse): everything after it is a positional, even `--help` (Issue #59).
                for other in &args[i + 1..] {
                    if spec.is_some() {
                        return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
                    }
                    spec = Some(PathBuf::from(other));
                }
                break;
            }
            other if other.starts_with('-') => {
                return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
            }
            other => {
                if spec.is_some() {
                    return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
                }
                spec = Some(PathBuf::from(other));
            }
        }
        i += 1;
    }

    let Some(spec_path) = spec else {
        return CliErr::msg("the following arguments are required: spec").print_and_exit();
    };

    if domain.is_none() {
        let mut bad = Vec::new();
        if auto_steps.is_some() {
            bad.push("--auto-steps");
        }
        if jobs.is_some() {
            bad.push("--jobs");
        }
        if strict {
            bad.push("--strict");
        }
        if verify_mutants_tv {
            bad.push("--verify-mutants-tv");
        }
        if no_reachability {
            bad.push("--no-reachability");
        }
        if !bad.is_empty() {
            return CliErr::msg(format!("{} require --domain", bad.join(" / "))).print_and_exit();
        }
    }

    let spec_text = match read_utf8_file(&spec_path) {
        Ok(t) => t,
        Err(e) => return e.print_and_exit(),
    };
    let (base_dir, source_name) = include_base_for_path(&spec_path);

    if let Some(ref dom) = domain {
        if is_python_domain_dir(dom) {
            return CliErr::msg(format!(
                "domain {dom:?} is a legacy Python domain; `xiryu meta --domain` supports declarative .toml DSFLs only"
            ))
            .print_and_exit();
        }
        if !is_declarative_domain_arg(dom) {
            return CliErr::msg(format!("unknown domain {dom:?}")).print_and_exit();
        }
        let cadical = match find_cadical() {
            Ok(p) => p,
            Err(e) => return e.print_and_exit(),
        };
        let kernel = match find_kernel("XIRYU_KERNEL", "xiryu-kernel") {
            Ok(p) => p,
            Err(e) => return e.print_and_exit(),
        };
        let cfg = SolverConfig {
            cadical,
            kernel,
            threads: jobs.unwrap_or(4).clamp(1, 32) as usize,
            skip_protocol_check: false,
            cancel: None,
            parent_cancel: None,
        };
        let mut pvec = vec![
            (
                "schema_source".to_string(),
                Json::Str(resolve_schema_source_arg(dom)),
            ),
            ("spec_text".to_string(), Json::Str(spec_text)),
            (
                "base_dir".to_string(),
                base_dir
                    .map(|p| Json::Str(p.to_string_lossy().into_owned()))
                    .unwrap_or(Json::Null),
            ),
            (
                "source_name".to_string(),
                source_name.map(Json::Str).unwrap_or(Json::Null),
            ),
            ("depth".to_string(), depth.map(Json::Int).unwrap_or(Json::Null)),
            (
                "auto_steps".to_string(),
                auto_steps.map(Json::Int).unwrap_or(Json::Null),
            ),
            ("jobs".to_string(), jobs.map(Json::Int).unwrap_or(Json::Null)),
            ("strict".to_string(), Json::Bool(strict)),
            (
                "verify_mutants_tv".to_string(),
                Json::Bool(verify_mutants_tv),
            ),
            ("no_reachability".to_string(), Json::Bool(no_reachability)),
            ("check_properties".to_string(), Json::Bool(check_properties)),
            ("traceability".to_string(), Json::Bool(traceability)),
            (
                "include_json_report".to_string(),
                Json::Bool(json_out.is_some()),
            ),
            (
                "check_liveness_support".to_string(),
                Json::Bool(check_liveness_support),
            ),
            (
                "check_reachability".to_string(),
                Json::Bool(check_reachability),
            ),
        ];
        if let Some(td) = templates_dir_if_present() {
            pvec.push((
                "templates_dir".to_string(),
                Json::Str(td.to_string_lossy().into_owned()),
            ));
        }
        let payload = Json::Object(pvec);
        let (ok, resp) = handle_decl_meta(&cfg, &payload);
        if !ok {
            let ekind = resp
                .get("error_kind")
                .and_then(Json::as_str)
                .unwrap_or("tool");
            let msg = resp
                .get("message")
                .and_then(Json::as_str)
                .unwrap_or("decl-meta failed");
            return if ekind == "spec" {
                CliErr::spec(msg).print_and_exit()
            } else {
                CliErr::msg(msg).print_and_exit()
            };
        }
        if let Some(arr) = resp.get("stderr_logs").and_then(Json::as_array) {
            for item in arr {
                if let Some(line) = item.as_str() {
                    eprintln!("{line}");
                }
            }
        }
        if let Err(m) = write_report_then_logs(&resp, json_out.as_deref()) {
            return CliErr::msg(m).print_and_exit();
        }
        let code = resp
            .get("exit_code")
            .and_then(Json::as_i64)
            .unwrap_or(2)
            .clamp(0, 255) as u8;
        return ExitCode::from(code);
    }

    let cadical = match find_cadical() {
        Ok(p) => p,
        Err(e) => return e.print_and_exit(),
    };
    let kernel = match find_kernel("XIRYU_KERNEL", "xiryu-kernel") {
        Ok(p) => p,
        Err(e) => return e.print_and_exit(),
    };
    let cfg = SolverConfig {
        cadical,
        kernel,
        threads: 4,
        skip_protocol_check: false,
        cancel: None,
        parent_cancel: None,
    };
    let payload = Json::Object(vec![
        ("spec_text".to_string(), Json::Str(spec_text)),
        (
            "base_dir".to_string(),
            base_dir
                .map(|p| Json::Str(p.to_string_lossy().into_owned()))
                .unwrap_or(Json::Null),
        ),
        (
            "source_name".to_string(),
            source_name.map(Json::Str).unwrap_or(Json::Null),
        ),
        ("depth".to_string(), depth.map(Json::Int).unwrap_or(Json::Null)),
        ("check_properties".to_string(), Json::Bool(check_properties)),
        ("traceability".to_string(), Json::Bool(traceability)),
        (
            "include_json_report".to_string(),
            Json::Bool(json_out.is_some()),
        ),
        (
            "check_liveness_support".to_string(),
            Json::Bool(check_liveness_support),
        ),
        (
            "check_reachability".to_string(),
            Json::Bool(check_reachability),
        ),
    ]);
    let (ok, resp) = handle_meta_xry(&cfg, &payload);
    if !ok {
        let ekind = resp
            .get("error_kind")
            .and_then(Json::as_str)
            .unwrap_or("tool");
        let msg = resp
            .get("message")
            .and_then(Json::as_str)
            .unwrap_or("meta-xry failed");
        return if ekind == "spec" {
            CliErr::spec(msg).print_and_exit()
        } else {
            CliErr::msg(msg).print_and_exit()
        };
    }
    if let Err(m) = write_report_then_logs(&resp, json_out.as_deref()) {
        return CliErr::msg(m).print_and_exit();
    }
    if resp.get("ok").and_then(Json::as_bool) == Some(true) {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}

fn cmd_forge(args: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::FORGE) {
        return code;
    }
    let mut req_path: Option<PathBuf> = None;
    let mut out_path = PathBuf::from("generated.xry");
    let mut llm_cmd = "claude -p".to_string();

    let mut i = 0usize;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "-o" | "--out" => match take_opt_val(args, &mut i, inline, "-o/--out") {
                Ok(v) => out_path = PathBuf::from(v),
                Err(e) => return e.print_and_exit(),
            },
            "--llm-cmd" => match take_opt_val(args, &mut i, inline, "--llm-cmd") {
                Ok(v) => llm_cmd = v.to_string(),
                Err(e) => return e.print_and_exit(),
            },
            "--" => {
                // End of options (argparse): everything after it is a positional, even `--help` (Issue #59).
                for other in &args[i + 1..] {
                    if req_path.is_some() {
                        return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
                    }
                    req_path = Some(PathBuf::from(other));
                }
                break;
            }
            other if other.starts_with('-') => {
                return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
            }
            other => {
                if req_path.is_some() {
                    return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
                }
                req_path = Some(PathBuf::from(other));
            }
        }
        i += 1;
    }
    let Some(req) = req_path else {
        return CliErr::msg("the following arguments are required: requirements").print_and_exit();
    };
    match run_forge(&req, &out_path, &llm_cmd) {
        Ok(code) => ExitCode::from(code.clamp(0, 255) as u8),
        Err(e) => e.print_and_exit(),
    }
}

fn cmd_prove(args: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::PROVE) {
        return code;
    }
    let mut proof_path: Option<PathBuf> = None;
    let mut bridge_kind: Option<&'static str> = None;
    let mut pair: Option<(String, String)> = None;
    let mut domain: Option<String> = None;
    let mut name: Option<String> = None;
    let mut nat_vars: Vec<Json> = Vec::new();
    let mut out_path: Option<PathBuf> = None;

    let mut i = 0usize;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--equiv" | "--implies" => {
                if inline.is_some() {
                    return CliErr::msg(format!("{flag} expects two separate formula arguments"))
                        .print_and_exit();
                }
                if bridge_kind.is_some() {
                    return CliErr::msg("argument --implies: not allowed with argument --equiv")
                        .print_and_exit();
                }
                let (Some(l), Some(r)) = (args.get(i + 1), args.get(i + 2)) else {
                    return CliErr::msg(format!("argument {flag}: expected 2 arguments"))
                        .print_and_exit();
                };
                bridge_kind = Some(if flag == "--equiv" { "equiv" } else { "implies" });
                pair = Some((l.clone(), r.clone()));
                i += 2;
            }
            "--domain" => match take_opt_val(args, &mut i, inline, "--domain") {
                Ok(v) => domain = Some(v.to_string()),
                Err(e) => return e.print_and_exit(),
            },
            "--name" => match take_opt_val(args, &mut i, inline, "--name") {
                Ok(v) => name = Some(v.to_string()),
                Err(e) => return e.print_and_exit(),
            },
            "--nat-var" => match take_opt_val(args, &mut i, inline, "--nat-var") {
                Ok(v) => nat_vars.push(Json::Str(v.to_string())),
                Err(e) => return e.print_and_exit(),
            },
            "-o" | "--out" => match take_opt_val(args, &mut i, inline, "-o/--out") {
                Ok(v) => out_path = Some(PathBuf::from(v)),
                Err(e) => return e.print_and_exit(),
            },
            "--" => {
                // End of options (argparse): everything after it is a positional, even `--help` (Issue #59).
                for other in &args[i + 1..] {
                    if proof_path.is_some() {
                        return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
                    }
                    proof_path = Some(PathBuf::from(other));
                }
                break;
            }
            other if other.starts_with('-') => {
                return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
            }
            other => {
                if proof_path.is_some() {
                    return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
                }
                proof_path = Some(PathBuf::from(other));
            }
        }
        i += 1;
    }

    if let Some(kind) = bridge_kind {
        if proof_path.is_some() {
            return CliErr::msg("cannot combine <proof.xrytt> with --equiv or --implies")
                .print_and_exit();
        }
        let (lhs, rhs) = pair.expect("pair set with bridge_kind");
        let tt_bin = match find_kernel("XIRYU_TT", "xiryu-tt") {
            Ok(p) => p,
            Err(e) => return e.print_and_exit(),
        };
        let payload = Json::Object(vec![
            ("kind".to_string(), Json::Str(kind.to_string())),
            ("lhs".to_string(), Json::Str(lhs)),
            ("rhs".to_string(), Json::Str(rhs)),
            (
                "domain".to_string(),
                domain.map(Json::Str).unwrap_or(Json::Null),
            ),
            ("name".to_string(), name.map(Json::Str).unwrap_or(Json::Null)),
            ("nat_vars".to_string(), Json::Array(nat_vars)),
            (
                "templates_dir".to_string(),
                templates_dir_if_present()
                    .map(|p| Json::Str(p.to_string_lossy().into_owned()))
                    .unwrap_or(Json::Null),
            ),
            (
                "domains_dir".to_string(),
                domains_dir_if_present()
                    .map(|p| Json::Str(p.to_string_lossy().into_owned()))
                    .unwrap_or(Json::Null),
            ),
            (
                "tt_bin".to_string(),
                Json::Str(tt_bin.to_string_lossy().into_owned()),
            ),
            ("tt_protocol_verified".to_string(), Json::Bool(false)),
        ]);
        let (ok, resp) = handle_tt_prove(&payload, None);
        if !ok {
            let msg = resp
                .get("message")
                .and_then(Json::as_str)
                .unwrap_or("prove failed");
            return CliErr::msg(msg).print_and_exit();
        }
        let status = resp
            .get("status")
            .and_then(Json::as_str)
            .unwrap_or("REJECTED");
        let detail = resp.get("detail").and_then(Json::as_str).unwrap_or("");
        let xrytt_text = resp.get("xrytt_text").and_then(Json::as_str).unwrap_or("");
        if status == "VERIFIED" {
            if let Some(op) = out_path {
                if let Some(parent) = op.parent().filter(|p| !p.as_os_str().is_empty()) {
                    let _ = fs::create_dir_all(parent);
                }
                if let Err(e) = fs::write(&op, xrytt_text.as_bytes()) {
                    return CliErr::msg(format!("cannot write {}: {e}", op.display()))
                        .print_and_exit();
                }
            }
        }
        println!("[xiryu-tt] Result: {status}");
        if !detail.is_empty() {
            println!("{detail}");
        }
        return if status == "VERIFIED" {
            ExitCode::SUCCESS
        } else {
            ExitCode::from(1)
        };
    }

    let mut bad_bridge = Vec::new();
    if domain.is_some() {
        bad_bridge.push("--domain");
    }
    if name.is_some() {
        bad_bridge.push("--name");
    }
    if !nat_vars.is_empty() {
        bad_bridge.push("--nat-var");
    }
    if out_path.is_some() {
        bad_bridge.push("-o/--out");
    }
    if !bad_bridge.is_empty() {
        return CliErr::msg(format!("{} require --equiv or --implies", bad_bridge.join(" / ")))
            .print_and_exit();
    }
    let Some(pp) = proof_path else {
        return CliErr::msg("prove requires <proof.xrytt> or --equiv / --implies").print_and_exit();
    };
    let text = match read_utf8_file(&pp) {
        Ok(t) => t,
        Err(e) => return e.print_and_exit(),
    };
    let tt_bin = match find_kernel("XIRYU_TT", "xiryu-tt") {
        Ok(p) => p,
        Err(e) => return e.print_and_exit(),
    };
    match run_tt_proof_text(&tt_bin, &text, false, None) {
        Ok((status, detail)) => {
            println!("[xiryu-tt] Result: {status}");
            if !detail.is_empty() {
                println!("{detail}");
            }
            if status == "VERIFIED" {
                ExitCode::SUCCESS
            } else {
                ExitCode::from(1)
            }
        }
        Err(TtRunErr::NotFound(m) | TtRunErr::Tool(m)) => CliErr::msg(m).print_and_exit(),
    }
}

fn cmd_domain_check(args: &[String], raw_args: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::DOMAIN_CHECK) {
        return code;
    }
    let mut name: Option<String> = None;
    let mut has_case = false;

    let mut i = 0usize;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--count" | "--seed" | "--fresh-seed" | "--fresh-count" | "--workers" => {
                if let Err(e) = take_opt_val(args, &mut i, inline, flag) {
                    return e.print_and_exit();
                }
            }
            "--case" => {
                if let Err(e) = take_opt_val(args, &mut i, inline, "--case") {
                    return e.print_and_exit();
                }
                has_case = true;
            }
            "--" => {
                // End of options (argparse): everything after it is a positional, even `--help` (Issue #59).
                for other in &args[i + 1..] {
                    if name.is_some() {
                        return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
                    }
                    name = Some(other.to_string());
                }
                break;
            }
            other if other.starts_with('-') => {
                return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
            }
            other => {
                if name.is_some() {
                    return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
                }
                name = Some(other.to_string());
            }
        }
        i += 1;
    }

    let Some(dom) = name else {
        return CliErr::msg("the following arguments are required: name").print_and_exit();
    };
    if is_python_domain_dir(&dom) {
        return delegate_to_python(raw_args, &format!("custom Python DSFL {dom:?}"));
    }
    if !is_declarative_domain_arg(&dom) {
        return unknown_domain_err(&dom).print_and_exit();
    }
    if has_case {
        return CliErr::msg("--case is not applicable to declarative (.toml) domains")
            .print_and_exit();
    }
    let cadical = match find_cadical() {
        Ok(p) => p,
        Err(e) => return e.print_and_exit(),
    };
    let kernel = match find_kernel("XIRYU_KERNEL", "xiryu-kernel") {
        Ok(p) => p,
        Err(e) => return e.print_and_exit(),
    };
    let cfg = SolverConfig {
        cadical,
        kernel,
        threads: 4,
        skip_protocol_check: false,
        cancel: None,
        parent_cancel: None,
    };
    let mut pvec = vec![(
        "schema_source".to_string(),
        Json::Str(resolve_schema_source_arg(&dom)),
    )];
    if let Some(td) = templates_dir_if_present() {
        pvec.push((
            "templates_dir".to_string(),
            Json::Str(td.to_string_lossy().into_owned()),
        ));
    }
    let payload = Json::Object(pvec);
    let (ok, resp) = handle_decl_gate(&cfg, &payload);
    if !ok {
        let msg = resp
            .get("message")
            .and_then(Json::as_str)
            .unwrap_or("declarative gate failed");
        return CliErr::msg(msg).print_and_exit();
    }
    if let Some(arr) = resp.get("logs").and_then(Json::as_array) {
        for item in arr {
            if let Some(line) = item.as_str() {
                println!("{line}");
            }
        }
    }
    if resp.get("passed").and_then(Json::as_bool) == Some(true) {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}

fn cmd_domain_verify(args: &[String], raw_args: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::DOMAIN_VERIFY) {
        return code;
    }
    let mut name: Option<String> = None;
    let mut specs: Vec<PathBuf> = Vec::new();
    let mut emit_xry: Option<PathBuf> = None;
    let mut auto_steps: Option<i64> = None;
    let mut verbose = false;
    let mut no_cache = false;
    let mut reference_timeout: Option<f64> = None;
    let mut reference_memory: Option<i64> = None;
    let mut require_reference = false;
    let mut full_trace = false;

    let mut i = 0usize;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--emit-xry" => match take_opt_val(args, &mut i, inline, "--emit-xry") {
                Ok(v) => emit_xry = Some(PathBuf::from(v)),
                Err(e) => return e.print_and_exit(),
            },
            "--auto-steps" => {
                if let Some(v) = inline {
                    match v.parse::<i64>() {
                        Ok(n) => auto_steps = Some(n),
                        Err(_) => {
                            return CliErr::msg(format!(
                                "argument --auto-steps: invalid int value: {v:?}"
                            ))
                            .print_and_exit();
                        }
                    }
                } else if let Some(next) = args.get(i + 1) {
                    if next.parse::<i64>().is_ok() {
                        i += 1;
                        auto_steps = next.parse::<i64>().ok();
                    } else {
                        auto_steps = Some(32);
                    }
                } else {
                    auto_steps = Some(32);
                }
            }
            "-v" | "--verbose" => verbose = true,
            "--no-cache" => no_cache = true,
            "--full-trace" => full_trace = true,
            "--require-reference" => require_reference = true,
            "--reference-timeout" => match take_opt_f64(args, &mut i, inline, "--reference-timeout")
            {
                Ok(v) => reference_timeout = Some(v),
                Err(e) => return e.print_and_exit(),
            },
            "--reference-memory" => match take_opt_i64(args, &mut i, inline, "--reference-memory")
            {
                Ok(v) => reference_memory = Some(v),
                Err(e) => return e.print_and_exit(),
            },
            "--" => {
                // End of options (argparse): everything after it is a positional, even `--help` (Issue #59).
                for other in &args[i + 1..] {
                    if name.is_none() {
                        name = Some(other.to_string());
                    } else {
                        specs.push(PathBuf::from(other));
                    }
                }
                break;
            }
            other if other.starts_with('-') => {
                return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
            }
            other => {
                if name.is_none() {
                    name = Some(other.to_string());
                } else {
                    specs.push(PathBuf::from(other));
                }
            }
        }
        i += 1;
    }
    let Some(dom) = name else {
        return CliErr::msg("the following arguments are required: name, spec").print_and_exit();
    };
    if specs.is_empty() {
        return CliErr::msg("the following arguments are required: spec").print_and_exit();
    }
    if emit_xry.is_some() && specs.len() > 1 {
        return CliErr::msg("--emit-xry can only be used with a single spec").print_and_exit();
    }
    check_decl_specs(
        &dom,
        &specs,
        auto_steps,
        emit_xry.as_deref(),
        verbose,
        no_cache,
        reference_timeout,
        reference_memory,
        require_reference,
        full_trace,
        raw_args,
    )
}

fn cmd_domain_init(args: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::DOMAIN_INIT) {
        return code;
    }
    let mut out: Option<PathBuf> = None;
    let mut template = "workflow".to_string();
    let mut name: Option<String> = None;
    let mut force = false;

    let mut i = 0usize;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--template" => match take_opt_val(args, &mut i, inline, "--template") {
                Ok(v) => template = v.to_string(),
                Err(e) => return e.print_and_exit(),
            },
            "--name" => match take_opt_val(args, &mut i, inline, "--name") {
                Ok(v) => name = Some(v.to_string()),
                Err(e) => return e.print_and_exit(),
            },
            "--force" => force = true,
            "--" => {
                // End of options (argparse): everything after it is a positional, even `--help` (Issue #59).
                for other in &args[i + 1..] {
                    if out.is_some() {
                        return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
                    }
                    out = Some(PathBuf::from(other));
                }
                break;
            }
            other if other.starts_with('-') => {
                return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
            }
            other => {
                if out.is_some() {
                    return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
                }
                out = Some(PathBuf::from(other));
            }
        }
        i += 1;
    }
    let Some(out_path) = out else {
        return CliErr::msg("the following arguments are required: out").print_and_exit();
    };
    match run_domain_init(&out_path, &template, name.as_deref(), force) {
        Ok(c) => ExitCode::from(c as u8),
        Err(e) => e.print_and_exit(),
    }
}

fn cmd_domain_extract(args: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::DOMAIN_EXTRACT) {
        return code;
    }
    let mut fmt_arg: Option<String> = None;
    let mut input_arg: Option<String> = None;
    let mut out_path: Option<PathBuf> = None;
    let mut max_replicas: i64 = 4;
    let mut emit_pools = false;
    let mut ignore_kinds: Vec<String> = Vec::new();

    let mut i = 0usize;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "-o" | "--output" => match take_opt_val(args, &mut i, inline, "-o/--output") {
                Ok(v) => out_path = Some(PathBuf::from(v)),
                Err(e) => return e.print_and_exit(),
            },
            "--max-replicas" => match take_opt_i64(args, &mut i, inline, "--max-replicas") {
                Ok(v) => max_replicas = v,
                Err(e) => return e.print_and_exit(),
            },
            "--emit-pools" => emit_pools = true,
            "--ignore-kind" => match take_opt_val(args, &mut i, inline, "--ignore-kind") {
                Ok(v) => ignore_kinds.push(v.to_string()),
                Err(e) => return e.print_and_exit(),
            },
            "-" => {
                if fmt_arg.is_none() {
                    fmt_arg = Some("-".to_string());
                } else if input_arg.is_none() {
                    input_arg = Some("-".to_string());
                } else {
                    return CliErr::msg("unrecognized arguments: -").print_and_exit();
                }
            }
            "--" => {
                // End of options (argparse): everything after it is a positional, even `--help` (Issue #59).
                for other in &args[i + 1..] {
                    if fmt_arg.is_none() {
                        fmt_arg = Some(other.to_string());
                    } else if input_arg.is_none() {
                        input_arg = Some(other.to_string());
                    } else {
                        return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
                    }
                }
                break;
            }
            other if other.starts_with('-') => {
                return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
            }
            other => {
                if fmt_arg.is_none() {
                    fmt_arg = Some(other.to_string());
                } else if input_arg.is_none() {
                    input_arg = Some(other.to_string());
                } else {
                    return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
                }
            }
        }
        i += 1;
    }

    let (Some(fmt), Some(input)) = (fmt_arg, input_arg) else {
        return CliErr::msg("the following arguments are required: format, input")
            .print_and_exit();
    };
    if !SUPPORTED_FORMATS.contains(&fmt.as_str()) {
        return CliErr::msg(format!(
            "argument format: invalid choice: {fmt:?} (choose from 'auto', 'compose', 'k8s', 'terraform')"
        ))
        .print_and_exit();
    }
    if max_replicas < 1 {
        return CliErr::msg(format!("--max-replicas must be >= 1, got {max_replicas}"))
            .print_and_exit();
    }

    let (text, filename) = if input == "-" {
        let mut bytes = Vec::new();
        if let Err(e) = std::io::stdin().read_to_end(&mut bytes) {
            return CliErr::msg(format!("cannot read stdin: {e}")).print_and_exit();
        }
        let s = match String::from_utf8(bytes) {
            Ok(t) => t,
            Err(_) => {
                return CliErr::msg("cannot read stdin: input is not valid UTF-8")
                    .print_and_exit();
            }
        };
        (s, "<stdin>".to_string())
    } else {
        let in_path = PathBuf::from(&input);
        let s = match read_utf8_file(&in_path) {
            Ok(t) => t,
            Err(e) => return e.print_and_exit(),
        };
        let fname = in_path
            .file_name()
            .map(|x| x.to_string_lossy().into_owned())
            .unwrap_or_default();
        (s, fname)
    };

    let (dsl_text, warnings) = match extract_config_with_warnings(
        &text,
        &fmt,
        &filename,
        max_replicas,
        emit_pools,
        &ignore_kinds,
    ) {
        Ok(res) => res,
        Err(e) => return CliErr::msg(e.0).print_and_exit(),
    };
    for w in warnings {
        eprintln!("{w}");
    }
    if let Some(op) = out_path {
        if let Some(parent) = op.parent().filter(|p| !p.as_os_str().is_empty()) {
            let _ = fs::create_dir_all(parent);
        }
        if let Err(e) = fs::write(&op, dsl_text.as_bytes()) {
            return CliErr::msg(format!("cannot write {}: {e}", op.display())).print_and_exit();
        }
        println!("[domain-extract] Wrote {}", op.display());
    } else {
        print!("{dsl_text}");
    }
    ExitCode::SUCCESS
}

fn cmd_domain_sql_extract(args: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::DOMAIN_SQL_EXTRACT) {
        return code;
    }
    let mut inputs: Vec<String> = Vec::new();
    let mut dialect: Option<String> = None;
    let mut releases_path: Option<PathBuf> = None;
    let mut allow_rollback = false;
    let mut horizon: Option<i64> = None;
    let mut checks: Vec<String> = Vec::new();
    let mut has_checks = false;
    let mut out_path: Option<PathBuf> = None;

    let mut i = 0usize;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--dialect" => match take_opt_val(args, &mut i, inline, "--dialect") {
                Ok(v) => {
                    if !SUPPORTED_DIALECTS.contains(&v) {
                        return CliErr::msg(format!(
                            "argument --dialect: invalid choice: {v:?} (choose from 'postgres', 'mysql')"
                        ))
                        .print_and_exit();
                    }
                    dialect = Some(v.to_string());
                }
                Err(e) => return e.print_and_exit(),
            },
            "--releases" => match take_opt_val(args, &mut i, inline, "--releases") {
                Ok(v) => releases_path = Some(PathBuf::from(v)),
                Err(e) => return e.print_and_exit(),
            },
            "--allow-rollback" => allow_rollback = true,
            "--horizon" => match take_opt_i64(args, &mut i, inline, "--horizon") {
                Ok(v) => horizon = Some(v),
                Err(e) => return e.print_and_exit(),
            },
            "--checks" => match take_opt_val(args, &mut i, inline, "--checks") {
                Ok(v) => {
                    has_checks = true;
                    checks.push(v.to_string());
                }
                Err(e) => return e.print_and_exit(),
            },
            "-o" | "--output" => match take_opt_val(args, &mut i, inline, "-o/--output") {
                Ok(v) => out_path = Some(PathBuf::from(v)),
                Err(e) => return e.print_and_exit(),
            },
            "-" => inputs.push("-".to_string()),
            "--" => {
                // End of options (argparse): everything after it is a positional, even `--help` (Issue #59).
                inputs.extend(args[i + 1..].iter().cloned());
                break;
            }
            other if other.starts_with('-') => {
                return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
            }
            other => inputs.push(other.to_string()),
        }
        i += 1;
    }

    if inputs.is_empty() {
        return CliErr::msg("the following arguments are required: input").print_and_exit();
    }

    let checks_opt = if has_checks {
        Some(checks.as_slice())
    } else {
        None
    };
    let sqlm_text = match extract_sql_migration(
        &inputs,
        StdinSource::ReadOsStdin,
        dialect.as_deref(),
        releases_path.as_deref(),
        allow_rollback,
        horizon,
        checks_opt,
        None,
    ) {
        Ok(s) => s,
        Err(e) => return CliErr::msg(e.0).print_and_exit(),
    };
    if let Some(op) = out_path {
        if let Some(parent) = op.parent().filter(|p| !p.as_os_str().is_empty()) {
            let _ = fs::create_dir_all(parent);
        }
        if let Err(e) = fs::write(&op, sqlm_text.as_bytes()) {
            return CliErr::msg(format!("cannot write {}: {e}", op.display())).print_and_exit();
        }
        println!("[domain-sql-extract] Wrote {}", op.display());
    } else {
        print!("{sqlm_text}");
    }
    ExitCode::SUCCESS
}

fn cmd_domain_new(args: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::DOMAIN_NEW) {
        return code;
    }
    let mut name: Option<String> = None;
    let mut req_path: Option<PathBuf> = None;
    let mut llm_cmd = "claude -p".to_string();
    let mut count: Option<i64> = None;
    let mut seed: Option<i64> = None;
    let mut fresh_seed: Option<i64> = None;
    let mut fresh_count: Option<i64> = None;
    let mut force = false;
    let mut declarative = false;
    let mut out_path: Option<PathBuf> = None;

    let mut i = 0usize;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--llm-cmd" => match take_opt_val(args, &mut i, inline, "--llm-cmd") {
                Ok(v) => llm_cmd = v.to_string(),
                Err(e) => return e.print_and_exit(),
            },
            "--count" => match take_opt_i64(args, &mut i, inline, "--count") {
                Ok(v) => count = Some(v),
                Err(e) => return e.print_and_exit(),
            },
            "--seed" => match take_opt_i64(args, &mut i, inline, "--seed") {
                Ok(v) => seed = Some(v),
                Err(e) => return e.print_and_exit(),
            },
            "--fresh-seed" => match take_opt_i64(args, &mut i, inline, "--fresh-seed") {
                Ok(v) => fresh_seed = Some(v),
                Err(e) => return e.print_and_exit(),
            },
            "--fresh-count" => match take_opt_i64(args, &mut i, inline, "--fresh-count") {
                Ok(v) => fresh_count = Some(v),
                Err(e) => return e.print_and_exit(),
            },
            "--force" => force = true,
            "--declarative" => declarative = true,
            "-o" | "--out" => match take_opt_val(args, &mut i, inline, "-o/--out") {
                Ok(v) => out_path = Some(PathBuf::from(v)),
                Err(e) => return e.print_and_exit(),
            },
            "--" => {
                // End of options (argparse): everything after it is a positional, even `--help` (Issue #59).
                for other in &args[i + 1..] {
                    if name.is_none() {
                        name = Some(other.to_string());
                    } else if req_path.is_none() {
                        req_path = Some(PathBuf::from(other));
                    } else {
                        return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
                    }
                }
                break;
            }
            other if other.starts_with('-') => {
                return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
            }
            other => {
                if name.is_none() {
                    name = Some(other.to_string());
                } else if req_path.is_none() {
                    req_path = Some(PathBuf::from(other));
                } else {
                    return CliErr::msg(format!("unrecognized arguments: {other}")).print_and_exit();
                }
            }
        }
        i += 1;
    }

    let (Some(dom_name), Some(req)) = (name, req_path) else {
        return CliErr::msg("the following arguments are required: name, requirements")
            .print_and_exit();
    };

    if declarative {
        let mut bad = Vec::new();
        if count.is_some() {
            bad.push("--count");
        }
        if seed.is_some() {
            bad.push("--seed");
        }
        if fresh_seed.is_some() {
            bad.push("--fresh-seed");
        }
        if fresh_count.is_some() {
            bad.push("--fresh-count");
        }
        if !bad.is_empty() {
            return CliErr::msg(format!("{} not supported with --declarative", bad.join(" / ")))
                .print_and_exit();
        }
        return match run_domain_new_declarative(
            &dom_name,
            &req,
            &llm_cmd,
            out_path.as_deref(),
            force,
        ) {
            Ok(code) => ExitCode::from(code.clamp(0, 255) as u8),
            Err(e) => e.print_and_exit(),
        };
    }

    if out_path.is_some() {
        return CliErr::msg("--out is only supported with --declarative").print_and_exit();
    }

    let gate_count = count.unwrap_or(DEFAULT_GATE_COUNT);
    let gate_seed = seed.unwrap_or(DEFAULT_GATE_SEED);
    let gate_fresh_count = fresh_count.or_else(|| {
        if gate_count == DEFAULT_GATE_COUNT {
            Some(DEFAULT_FRESH_COUNT)
        } else {
            None
        }
    });
    if let Err(e) = synthesize_python_domain_bundle(
        &dom_name,
        &req,
        &llm_cmd,
        gate_count,
        gate_seed,
        fresh_seed,
        gate_fresh_count,
        force,
    ) {
        return e.print_and_exit();
    }
    let mut check_args = vec![
        "domain".to_string(),
        "check".to_string(),
        dom_name,
        "--count".to_string(),
        gate_count.to_string(),
        "--seed".to_string(),
        gate_seed.to_string(),
    ];
    if let Some(fs_seed) = fresh_seed {
        check_args.push("--fresh-seed".to_string());
        check_args.push(fs_seed.to_string());
    }
    if let Some(fc) = gate_fresh_count {
        check_args.push("--fresh-count".to_string());
        check_args.push(fc.to_string());
    }
    delegate_to_python(&check_args, "the acceptance gate of a generated Python DSFL")
}

fn print_top_help() {
    println!("usage: xiryu [-h] [--version] {{check,meta,forge,prove,refine,structure,domain,trace,conformance,guard}} ...");
    println!();
    println!("xiryu (犀龍): AI-forged DSFL + Minimal Trusted Proof Kernels (DRAT & Dependent Types)");
}

fn print_top_help_err() {
    eprintln!("usage: xiryu [-h] [--version] {{check,meta,forge,prove,refine,structure,domain,trace,conformance,guard}} ...");
}

pub fn run_xiryu_cli() -> ExitCode {
    // `env::args()` panics (exit 101) on a non-UTF-8 argument; fail closed with a usage error instead.
    let mut raw_args: Vec<String> = Vec::new();
    for a in env::args_os().skip(1) {
        match a.into_string() {
            Ok(s) => raw_args.push(s),
            Err(bad) => {
                eprintln!(
                    "[xiryu] ERROR: argument {bad:?} is not valid UTF-8; the native binary accepts UTF-8 arguments only (python3 xiryu.py accepts it)"
                );
                return ExitCode::from(2);
            }
        }
    }
    run_xiryu_args(&raw_args)
}

pub fn run_xiryu_args(raw_args: &[String]) -> ExitCode {
    let Some(first) = raw_args.first().map(String::as_str) else {
        print_top_help_err();
        return ExitCode::from(2);
    };
    // Options before the subcommand, read as argparse does (`--he`, `-hx`, `--bogus --help`; Issue #59).
    match help_scan::scan(raw_args, &help_scan::TOP) {
        help_scan::Scan::Help => {
            print_top_help();
            return ExitCode::SUCCESS;
        }
        help_scan::Scan::Version => {
            println!("xiryu {VERSION}");
            return ExitCode::SUCCESS;
        }
        help_scan::Scan::Error(m) => return CliErr::msg(m).print_and_exit(),
        help_scan::Scan::None => {}
    }
    match first {
        "--version" => {
            println!("xiryu {VERSION}");
            ExitCode::SUCCESS
        }
        "check" => cmd_check(&raw_args[1..], raw_args),
        "meta" => cmd_meta(&raw_args[1..]),
        "forge" => cmd_forge(&raw_args[1..]),
        "prove" => cmd_prove(&raw_args[1..]),
        "refine" => refine_cmd::cmd_refine(&raw_args[1..]),
        "structure" => structure_audit::cmd_structure(&raw_args[1..]),
        // `trace check` is native (Issue #137 P4b), also as `trace -- check` (argparse drops that `--` before
        // the subcommand). `trace refine` / `attest`, `conformance`, `guard` and every other `trace` line (help,
        // a missing or unknown subcommand, options before it: argparse rejects or prints help for those before any
        // command runs) go to the Python checkout with the original argv; xiryu.py keeps the `trace check` usage
        // for them but no longer runs it.
        "trace" if raw_args.get(1).map(String::as_str) == Some("check") => trace_cmd::cmd_trace_check(&raw_args[2..]),
        "trace"
            if raw_args.get(1).map(String::as_str) == Some("--")
                && raw_args.get(2).map(String::as_str) == Some("check") =>
        {
            trace_cmd::cmd_trace_check(&raw_args[3..])
        }
        "trace" | "conformance" | "guard" => {
            delegate_to_python(raw_args, &format!("`xiryu {first}`"))
        }
        "domain" => {
            let Some(sub) = raw_args.get(1).map(String::as_str) else {
                eprintln!("{}", help_scan::DOMAIN.usage);
                return ExitCode::from(2);
            };
            match help_scan::scan(&raw_args[1..], &help_scan::DOMAIN) {
                help_scan::Scan::Help => {
                    println!("{}", help_scan::DOMAIN.usage);
                    return ExitCode::SUCCESS;
                }
                help_scan::Scan::Error(m) => return CliErr::msg(m).print_and_exit(),
                help_scan::Scan::None | help_scan::Scan::Version => {}
            }
            match sub {
                "list" => run_domain_list(raw_args),
                "check" => cmd_domain_check(&raw_args[2..], raw_args),
                "verify" => cmd_domain_verify(&raw_args[2..], raw_args),
                "init" => cmd_domain_init(&raw_args[2..]),
                "extract" => cmd_domain_extract(&raw_args[2..]),
                "sql-extract" => cmd_domain_sql_extract(&raw_args[2..]),
                "new" => cmd_domain_new(&raw_args[2..]),
                other => help_scan::unknown_command(
                    &raw_args[1..],
                    &help_scan::DOMAIN,
                    format!("unknown domain subcommand {other:?}"),
                ),
            }
        }
        other => help_scan::unknown_command(
            raw_args,
            &help_scan::TOP,
            format!("unknown subcommand {other:?}"),
        ),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cli_version_and_help_and_validation() {
        assert_eq!(run_xiryu_args(&["--version".to_string()]), ExitCode::SUCCESS);
        assert_eq!(run_xiryu_args(&["--help".to_string()]), ExitCode::SUCCESS);
        assert_eq!(
            run_xiryu_args(&["check".to_string()]),
            ExitCode::from(2)
        );
        assert_eq!(
            run_xiryu_args(&[
                "meta".to_string(),
                "--strict".to_string(),
                "a.xry".to_string()
            ]),
            ExitCode::from(2)
        );
        assert_eq!(
            run_xiryu_args(&[
                "prove".to_string(),
                "--domain".to_string(),
                "workflow".to_string(),
                "a.xrytt".to_string()
            ]),
            ExitCode::from(2)
        );
    }
}
