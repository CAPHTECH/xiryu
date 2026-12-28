//! Native unified `xiryu` CLI entrypoint (Phase 6C).
//! Executes core `.xry`, declarative `.toml` DSFL, `prove`, `meta`, `forge`, `domain init/list/extract/sql-extract`
//! `refine` / `structure`, `trace check` / `trace refine` (serial) / `trace attest`, and `conformance` natively, while delegating custom Python DSFLs,
//! `trace refine --concurrent`, and `test source` / `mutate` to `xiryu-forge/delegate.py` when present (coverage contract:
//! README.md "Native `xiryu` vs `python3 xiryu-forge/delegate.py`", enforced by tests/test_cli_coverage.py).

mod ambiguity;
mod audit_cmd;
mod capability;
mod composition;
mod conformance_cmd;
mod contract;
mod distinguish_cmd;
mod fired_spec;
mod options;
mod decl_expr;
pub(crate) use decl_expr::display_name;
mod diff;
mod judgment;
pub(crate) mod meta_obs;
mod refine_cmd;
mod structure_audit;
mod test_compose;
mod test_diagnose;
mod test_guide;
mod test_plan;
mod test_rank;
mod test_triage;
mod trace_cmd;
pub mod agent;
pub mod check_json;
pub mod domain_init;
pub mod forge;
mod guard;
mod help_scan;
pub mod tools;

use std::env;
use std::fs;
use std::io::Read as _;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use xiryu_decl_ir::expr::{resolve_includes, resolve_includes_with_deps, ResolvedDep};

use crate::cnf::{Mode, Spec};
use crate::config_extract::{extract_config_with_warnings, SUPPORTED_FORMATS};
use crate::decl::{handle_decl_check, handle_decl_gate};
use crate::decl_meta::handle_decl_meta;
use crate::json::Json;
use crate::solver::{run_tt_proof_text, verify_kernel_protocol, SolverConfig, TtRunErr};
use crate::sql_extract::{extract_sql_migration, StdinSource, SUPPORTED_DIALECTS};
use crate::tt_bridge::handle_tt_prove;
use crate::verify::{verify_spec, verify_spec_with_artifacts, VerifyOutput};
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
    parse_int_text(raw).ok_or_else(|| CliErr::msg(format!("argument {flag}: invalid int value: {raw:?}")))
}

fn parse_int_text(raw: &str) -> Option<i64> {
    let value = raw.trim();
    let digits = value.strip_prefix(['+', '-']).unwrap_or(value);
    if digits.split('_').any(|part| part.is_empty() || !part.bytes().all(|c| c.is_ascii_digit())) {
        return None;
    }
    value.replace('_', "").parse().ok()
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

fn parse_xry_file_as(
    path: &Path,
    (base_dir, source_name): (Option<PathBuf>, Option<String>),
) -> Result<Spec, CliErr> {
    let text = read_utf8_file(path)?;
    parse_xry_source(&check_json::Source {
        text: &text,
        base_dir: base_dir.as_deref(),
        name: source_name.as_deref(),
    })
}

fn parse_xry_source_with_deps(
    source: &check_json::Source<'_>,
) -> Result<(Spec, Vec<ResolvedDep>), CliErr> {
    let (resolved, deps) =
        resolve_includes_with_deps(source.text, "include", true, source.base_dir, source.name, None)
            .map_err(|e| CliErr::spec(e.message))?;
    let xry_lines: Vec<XryLine<'_>> = resolved
        .iter()
        .map(|sl| XryLine {
            text: sl.text.as_str(),
            file: sl.file.as_deref(),
            line_no: sl.line_no,
        })
        .collect();
    let spec = parse_xry_resolved(&xry_lines).map_err(CliErr::spec)?;
    Ok((spec, deps))
}

fn parse_xry_source(source: &check_json::Source<'_>) -> Result<Spec, CliErr> {
    let resolved = resolve_includes(source.text, "include", true, source.base_dir, source.name)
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

#[cfg(test)]
fn run_single_xry_check(
    source: &check_json::Source<'_>,
    auto_steps: Option<i64>,
) -> Result<(Spec, VerifyOutput), CliErr> {
    run_single_xry_check_staged(source, auto_steps).map_err(|(_, _, e)| e)
}

fn run_single_xry_check_staged(
    source: &check_json::Source<'_>,
    auto_steps: Option<i64>,
) -> Result<(Spec, VerifyOutput), (crate::evidence::XryFailStage, Option<Spec>, CliErr)> {
    use crate::evidence::XryFailStage;
    let spec = parse_xry_source(source).map_err(|e| (XryFailStage::Parsing, None, e))?;
    if let Some(target_steps) = auto_steps {
        if target_steps < 0 {
            return Err((
                XryFailStage::PreSolver,
                Some(spec),
                CliErr::msg("--auto-steps must be a non-negative integer"),
            ));
        }
        if !matches!(spec.mode, Mode::LtlComplete | Mode::Induction) {
            return Err((
                XryFailStage::PreSolver,
                Some(spec),
                CliErr::msg(
                    "--auto-steps is only supported for `mode induction` and `mode ltl_complete`",
                ),
            ));
        }
        let start = if matches!(spec.mode, Mode::LtlComplete) {
            spec.steps.max(1)
        } else {
            spec.steps
        };
        if (target_steps as usize) < start {
            return Err((
                XryFailStage::PreSolver,
                Some(spec),
                CliErr::msg(format!(
                    "--auto-steps ({target_steps}) must be >= starting steps ({start})"
                )),
            ));
        }
        let cfg = check_solver().map_err(|e| (XryFailStage::SolverSetup, Some(spec.clone()), e))?;
        let end = target_steps as usize;
        for cur in start..=end {
            let mut cur_spec = spec.clone();
            cur_spec.steps = cur;
            let mut res = verify_spec(&cfg, &cur_spec)
                .map_err(|e| (XryFailStage::Solver, Some(cur_spec.clone()), CliErr::msg(e.message())))?;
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

    let cfg = check_solver().map_err(|e| (XryFailStage::SolverSetup, Some(spec.clone()), e))?;
    let res = verify_spec(&cfg, &spec)
        .map_err(|e| (XryFailStage::Solver, Some(spec.clone()), CliErr::msg(e.message())))?;
    Ok((spec, res))
}

fn check_solver() -> Result<SolverConfig, CliErr> {
    let cadical = find_cadical()?;
    let kernel = find_kernel("XIRYU_KERNEL", "xiryu-kernel")?;
    verify_kernel_protocol(&kernel).map_err(|e| CliErr::msg(e.message()))?;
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

#[allow(clippy::too_many_arguments)]
fn check_verified_domain_specs(
    domain_name: &str,
    specs: &[PathBuf],
    auto_steps: Option<i64>,
    emit_xry: Option<&Path>,
    verbose: bool,
    no_cache: bool,
    reference_timeout: Option<f64>,
    reference_memory: Option<i64>,
    require_reference: bool,
    full_trace: bool,
    evidence: bool,
    mut output: check_json::Output,
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> ExitCode {
    if let Err(e) = output.probe() {
        return e.print_and_exit();
    }
    let timeout_s = reference_timeout.unwrap_or(DEFAULT_REFERENCE_TIMEOUT_S);
    if timeout_s.is_nan() || timeout_s < 0.0 {
        return CliErr::msg("--reference-timeout must be a non-negative number (not NaN)")
            .print_and_exit();
    }
    let _ = DEFAULT_REFERENCE_MEMORY_MB;
    if reference_memory.is_some() {
        eprintln!(
            "[domain] Note: --reference-memory is ignored for in-process native domain explicit search"
        );
    }
    if no_cache {
        eprintln!("[domain] Note: --no-cache has no effect on native verified domains");
    }
    let cfg = match check_solver() {
        Ok(c) => c,
        Err(e) => return e.print_and_exit(),
    };
    let multi = specs.len() > 1;
    let mut worst = 0i32;
    let mut summary: Vec<(String, String, i32)> = Vec::new();
    for sp in specs {
        let safe_path = tools::printable_str(&sp.to_string_lossy());
        if multi && !output.stdout {
            println!("=== {safe_path} ===");
        }
        let spec_text = match read_utf8_file(sp) {
            Ok(t) => t,
            Err(e) => {
                let msg = tools::one_line(&match e {
                    CliErr::Msg(m) | CliErr::Spec(m) => m,
                });
                let ev = evidence.then(|| {
                    crate::verified_domain_registry::tier2_failure_evidence(
                        domain_name,
                        "failed",
                        &crate::evidence::DeclTvEvidence::NotRun,
                        false,
                        false,
                        "ERROR",
                        None,
                        &crate::evidence::ExplicitOutcome::NotRun,
                        None,
                        None,
                        None,
                    )
                });
                report_domain_error(&mut output, multi, &safe_path, "ERROR", &msg, ev);
                worst = worst.max(2);
                summary.push((safe_path, "ERROR".to_string(), 2));
                continue;
            }
        };
        let (ok, resp, code) = crate::verified_domain_registry::check_verified_domain_spec(
            &cfg,
            registry,
            domain_name,
            &spec_text,
            &safe_path,
            auto_steps,
            crate::verified_domain_registry::default_max_states(),
            timeout_s.is_finite().then_some(timeout_s),
            require_reference,
            emit_xry.is_some(),
            evidence,
        );
        if !ok {
            let ekind = resp
                .get("error_kind")
                .and_then(Json::as_str)
                .unwrap_or("tool");
            let msg = resp
                .get("message")
                .and_then(Json::as_str)
                .unwrap_or("native domain check failed");
            let status_label = match ekind {
                "spec" => "SPEC ERROR",
                "annotation" => "ANNOTATION ERROR",
                "domain_mismatch" => "DOMAIN MISMATCH",
                "tier_conflict" => "TIER CONFLICT",
                "kernel_rejected" => "REJECTED",
                _ => "ERROR",
            };
            let ev = evidence.then(|| {
                resp.get("evidence").cloned().unwrap_or_else(|| {
                    let sha = crate::sha256::sha256_hex(spec_text.as_bytes());
                    crate::verified_domain_registry::tier2_failure_evidence(
                        domain_name,
                        "not_run",
                        &crate::evidence::DeclTvEvidence::NotRun,
                        false,
                        false,
                        status_label,
                        Some(&sha),
                        &crate::evidence::ExplicitOutcome::NotRun,
                        None,
                        None,
                        None,
                    )
                })
            });
            report_domain_error(
                &mut output,
                multi,
                &safe_path,
                status_label,
                &tools::one_line(msg),
                ev,
            );
            worst = worst.max(code as i32);
            summary.push((safe_path, status_label.to_string(), code as i32));
            continue;
        }
        let status = resp.get("status").and_then(Json::as_str).unwrap_or("ERROR");
        if matches!(status, "VERIFIED" | "VIOLATION") {
            if let (Some(ep), Some(xry)) = (emit_xry, resp.get("xry").and_then(Json::as_str)) {
                if let Err(e) = ep
                    .parent()
                    .map_or(Ok(()), fs::create_dir_all)
                    .and_then(|()| fs::write(ep, xry.as_bytes()))
                {
                    if !output.enabled() {
                        return CliErr::msg(format!("cannot write {}: {e}", ep.display()))
                            .print_and_exit();
                    }
                    let msg = tools::one_line(&format!(
                        "cannot write --emit-xry {}: {}",
                        ep.display(),
                        crate::py_text::py_strerror(&e)
                    ));
                    let sha = evidence.then(|| crate::sha256::sha256_hex(spec_text.as_bytes()));
                    let ev = evidence.then(|| {
                        emit_xry_export_error_evidence(&resp, sha.as_deref(), || {
                            crate::verified_domain_registry::tier2_failure_evidence(
                                domain_name,
                                "not_run",
                                &crate::evidence::DeclTvEvidence::NotRun,
                                false,
                                false,
                                "ERROR",
                                sha.as_deref(),
                                &crate::evidence::ExplicitOutcome::NotRun,
                                None,
                                None,
                                None,
                            )
                        })
                    });
                    report_domain_error(&mut output, multi, &safe_path, "ERROR", &msg, ev);
                    worst = worst.max(2);
                    summary.push((safe_path, "ERROR".to_string(), 2));
                    continue;
                }
            }
        }
        if output.enabled() {
            let mut rec = check_json::domain_record(
                &safe_path,
                status,
                &resp,
                None,
                full_trace,
                verbose,
            );
            if evidence {
                if let Some(ev) = resp.get("evidence").cloned() {
                    check_json::push_evidence(&mut rec, ev);
                }
            }
            output.records.push(rec);
        }
        let printed_code = if output.stdout {
            code as i32
        } else {
            print_domain_check_response(&resp, verbose, full_trace)
        };
        worst = worst.max(printed_code);
        summary.push((safe_path, status.to_string(), printed_code));
    }
    if multi && !output.stdout {
        for (safe_path, status_label, code) in summary {
            println!("[xiryu] Summary: exit {code} {status_label}: {safe_path}");
        }
    }
    output.finish(Some(domain_name), worst)
}

#[allow(clippy::too_many_arguments)]
fn check_mixed_auto_specs(
    specs: &[PathBuf],
    per_spec_vdom: &[Option<&str>],
    auto_steps: Option<i64>,
    verbose: bool,
    no_cache: bool,
    reference_timeout: Option<f64>,
    reference_memory: Option<i64>,
    require_reference: bool,
    full_trace: bool,
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> ExitCode {
    let timeout_s = reference_timeout.unwrap_or(DEFAULT_REFERENCE_TIMEOUT_S);
    if timeout_s.is_nan() || timeout_s < 0.0 {
        return CliErr::msg("--reference-timeout must be a non-negative number (not NaN)")
            .print_and_exit();
    }
    if reference_memory.is_some() {
        eprintln!(
            "[domain] Note: --reference-memory is ignored for in-process native domain explicit search"
        );
    }
    if no_cache {
        eprintln!("[domain] Note: --no-cache has no effect on native verified domains");
    }
    let cfg = match check_solver() {
        Ok(c) => c,
        Err(e) => return e.print_and_exit(),
    };
    let mut worst = 0i32;
    let mut summary = Vec::new();
    for (sp, vdom_opt) in specs.iter().zip(per_spec_vdom.iter()) {
        let label = tools::printable_str(&sp.to_string_lossy());
        println!("=== {label} ===");
        if let Some(domain_name) = vdom_opt {
            let spec_text = match read_utf8_file(sp) {
                Ok(t) => t,
                Err(e) => {
                    let msg = tools::one_line(&match e {
                        CliErr::Msg(m) | CliErr::Spec(m) => m,
                    });
                    println!("[xiryu] ERROR: {msg}");
                    worst = worst.max(2);
                    summary.push((label, "ERROR", 2));
                    continue;
                }
            };
            let (ok, resp, code) = crate::verified_domain_registry::check_verified_domain_spec(
                &cfg,
                registry,
                domain_name,
                &spec_text,
                &label,
                auto_steps,
                crate::verified_domain_registry::default_max_states(),
                timeout_s.is_finite().then_some(timeout_s),
                require_reference,
                false,
                false,
            );
            if !ok {
                let ekind = resp
                    .get("error_kind")
                    .and_then(Json::as_str)
                    .unwrap_or("tool");
                let msg = resp
                    .get("message")
                    .and_then(Json::as_str)
                    .unwrap_or("native domain check failed");
                let status_label = match ekind {
                    "spec" => "SPEC ERROR",
                    "annotation" => "ANNOTATION ERROR",
                    "domain_mismatch" => "DOMAIN MISMATCH",
                    "tier_conflict" => "TIER CONFLICT",
                    "kernel_rejected" => "REJECTED",
                    _ => "ERROR",
                };
                println!("[xiryu] {status_label}: {}", tools::one_line(msg));
                let rc = code as i32;
                worst = worst.max(rc);
                summary.push((label, status_label, rc));
                continue;
            }
            let status = resp
                .get("status")
                .and_then(Json::as_str)
                .unwrap_or("ERROR")
                .to_string();
            let printed_code = print_domain_check_response(&resp, verbose, full_trace);
            let status_ref: &'static str = match status.as_str() {
                "VERIFIED" => "VERIFIED",
                "VIOLATION" => "VIOLATION",
                "INCONCLUSIVE" => "INCONCLUSIVE",
                "VACUOUS" => "VACUOUS",
                "REJECTED" => "REJECTED",
                "SPEC ERROR" => "SPEC ERROR",
                _ => "ERROR",
            };
            worst = worst.max(printed_code);
            summary.push((label, status_ref, printed_code));
        } else {
            let (base, name) = include_base_for_path(sp);
            let text = read_utf8_file(sp);
            let source = check_json::Source {
                text: text.as_deref().unwrap_or_default(),
                base_dir: base.as_deref(),
                name: name.as_deref(),
            };
            let staged = match text.as_ref() {
                Ok(_) => run_single_xry_check_staged(&source, auto_steps),
                Err(e) => Err((crate::evidence::XryFailStage::Parsing, None, e.clone())),
            };
            if crate::solver::is_interrupted() {
                return ExitCode::from(130);
            }
            let status = match staged {
                Ok((spec, out)) => {
                    print_check_result_opts(&spec, &out, full_trace);
                    out.status
                }
                Err((_, _, e)) => {
                    println!("{}", e.line());
                    if matches!(e, CliErr::Spec(_)) {
                        "SPEC ERROR"
                    } else {
                        "ERROR"
                    }
                }
            };
            let code = tools::check_exit_code(status);
            worst = worst.max(code);
            summary.push((label, status, code));
        }
    }
    for (label, status, code) in summary {
        println!("[xiryu] Summary: exit {code} {status}: {label}");
    }
    ExitCode::from(worst as u8)
}

#[allow(clippy::too_many_arguments)]
fn check_frontend_plugin_specs(
    manifest_path: &Path,
    specs: &[PathBuf],
    auto_steps: Option<i64>,
    emit_xry: Option<&Path>,
    verbose: bool,
    no_cache: bool,
    reference_timeout: Option<f64>,
    reference_memory: Option<i64>,
    require_reference: bool,
    full_trace: bool,
    evidence: bool,
    mut output: check_json::Output,
) -> ExitCode {
    if let Err(e) = output.probe() {
        return e.print_and_exit();
    }
    let manifest = match crate::frontend_plugin_stdio::load_manifest(manifest_path) {
        Ok(m) => m,
        Err(err) => {
            if !output.enabled() {
                return crate::frontend_plugin_stdio::print_plugin_error(&err);
            }
            let code = err.exit_code() as i32;
            let msg = tools::one_line(&err.to_string());
            let multi = specs.len() > 1;
            for sp in specs {
                let safe_path = tools::printable_str(&sp.to_string_lossy());
                if multi && !output.stdout {
                    println!("=== {safe_path} ===");
                }
                let ev = evidence.then(|| {
                    let mut e = crate::evidence::decl_evidence(
                        "not_run",
                        &crate::evidence::DeclTvEvidence::NotRun,
                        false,
                        None,
                        None,
                        None,
                        false,
                        false,
                        &crate::evidence::ExplicitOutcome::NotRun,
                    );
                    crate::evidence::attach_bridge_metadata(&mut e, "ERROR", None, None, None, &[]);
                    e
                });
                report_domain_error(&mut output, multi, &safe_path, "ERROR", &msg, ev);
            }
            return output.finish(Some("frontend_plugin"), code);
        }
    };
    let timeout_s = reference_timeout.unwrap_or(DEFAULT_REFERENCE_TIMEOUT_S);
    if timeout_s.is_nan() || timeout_s < 0.0 {
        return CliErr::msg("--reference-timeout must be a non-negative number (not NaN)")
            .print_and_exit();
    }
    if reference_memory.is_some() {
        eprintln!(
            "[domain] Note: --reference-memory is ignored for in-process declarative explicit search"
        );
    }
    if no_cache {
        eprintln!("[domain] Note: --no-cache has no effect on frontend plugins");
    }
    let domain_label = match &manifest {
        crate::frontend_plugin_stdio::PluginManifest::Tier1 { .. } => "frontend_plugin_tier1",
        crate::frontend_plugin_stdio::PluginManifest::Tier2 { config, .. } => {
            config.domain_name.as_str()
        }
    };
    let plugin_err_ctx = match &manifest {
        crate::frontend_plugin_stdio::PluginManifest::Tier1 { .. } => Json::Null,
        crate::frontend_plugin_stdio::PluginManifest::Tier2 { config, .. } => Json::Object(vec![
            (
                "frontend_plugin_mode".to_string(),
                Json::Str("tier2".to_string()),
            ),
            (
                "domain_name".to_string(),
                Json::Str(config.domain_name.clone()),
            ),
        ]),
    };
    let cfg = match check_solver() {
        Ok(c) => c,
        Err(e) => {
            if !output.enabled() {
                return e.print_and_exit();
            }
            let msg = tools::one_line(&match e {
                CliErr::Msg(m) | CliErr::Spec(m) => m,
            });
            let multi = specs.len() > 1;
            for sp in specs {
                let safe_path = tools::printable_str(&sp.to_string_lossy());
                if multi && !output.stdout {
                    println!("=== {safe_path} ===");
                }
                let ev = evidence.then(|| match &manifest {
                    crate::frontend_plugin_stdio::PluginManifest::Tier1 { .. } => {
                        crate::frontend_plugin_stdio::tier1_failure_evidence(
                            None, "not_run", None, "ERROR",
                        )
                    }
                    crate::frontend_plugin_stdio::PluginManifest::Tier2 { config, .. } => {
                        crate::frontend_plugin_stdio::tier2_plugin_failure_evidence(
                            &config.domain_name,
                            "not_run",
                            &crate::evidence::DeclTvEvidence::NotRun,
                            false,
                            false,
                            "ERROR",
                            None,
                            &crate::evidence::ExplicitOutcome::NotRun,
                            None,
                            None,
                            None,
                        )
                    }
                });
                report_domain_error_with_context(
                    &mut output,
                    multi,
                    &safe_path,
                    "ERROR",
                    &msg,
                    &plugin_err_ctx,
                    ev,
                );
            }
            return output.finish(Some(domain_label), 2);
        }
    };
    let multi = specs.len() > 1;
    let mut worst = 0i32;
    let mut summary: Vec<(String, String, i32)> = Vec::new();
    let templates_dir = templates_dir_if_present().map(|p| p.to_string_lossy().into_owned());

    for sp in specs {
        let safe_path = tools::printable_str(&sp.to_string_lossy());
        if multi && !output.stdout {
            println!("=== {safe_path} ===");
        }
        let spec_text = match read_utf8_file(sp) {
            Ok(t) => t,
            Err(e) => {
                let msg = tools::one_line(&match e {
                    CliErr::Msg(m) | CliErr::Spec(m) => m,
                });
                let ev = evidence.then(|| match &manifest {
                    crate::frontend_plugin_stdio::PluginManifest::Tier1 { .. } => {
                        crate::frontend_plugin_stdio::tier1_failure_evidence(
                            None, "failed", None, "ERROR",
                        )
                    }
                    crate::frontend_plugin_stdio::PluginManifest::Tier2 { config, .. } => {
                        crate::frontend_plugin_stdio::tier2_plugin_failure_evidence(
                            &config.domain_name,
                            "failed",
                            &crate::evidence::DeclTvEvidence::NotRun,
                            false,
                            false,
                            "ERROR",
                            None,
                            &crate::evidence::ExplicitOutcome::NotRun,
                            None,
                            None,
                            None,
                        )
                    }
                });
                report_domain_error_with_context(
                    &mut output,
                    multi,
                    &safe_path,
                    "ERROR",
                    &msg,
                    &plugin_err_ctx,
                    ev,
                );
                worst = worst.max(2);
                summary.push((safe_path, "ERROR".to_string(), 2));
                continue;
            }
        };
        let input_sha = evidence.then(|| crate::sha256::sha256_hex(spec_text.as_bytes()));
        let (ok, mut resp, code) = match &manifest {
            crate::frontend_plugin_stdio::PluginManifest::Tier1 { .. } => {
                let compiled = match crate::frontend_plugin_stdio::compile_tier1_manifest(
                    &manifest,
                    &spec_text,
                    &safe_path,
                ) {
                    Ok(c) => c,
                    Err(err) => {
                        let code = err.exit_code();
                        let status_label = match &err {
                            crate::frontend_plugin_spec::FrontendPluginError::KernelRejected { .. } => "REJECTED",
                            crate::frontend_plugin_spec::FrontendPluginError::TierConflict { .. } => "TIER CONFLICT",
                            crate::frontend_plugin_spec::FrontendPluginError::DomainMismatch { .. }
                            | crate::frontend_plugin_spec::FrontendPluginError::TvNotApplicable { .. } => "DOMAIN MISMATCH",
                            crate::frontend_plugin_spec::FrontendPluginError::Spec { .. } => "SPEC ERROR",
                            _ => "ERROR",
                        };
                        let ev = evidence.then(|| {
                            crate::frontend_plugin_stdio::tier1_failure_evidence(
                                None,
                                "failed",
                                input_sha.as_deref(),
                                status_label,
                            )
                        });
                        report_domain_error(
                            &mut output,
                            multi,
                            &safe_path,
                            status_label,
                            &tools::one_line(&err.to_string()),
                            ev,
                        );
                        worst = worst.max(code as i32);
                        summary.push((safe_path, status_label.to_string(), code as i32));
                        continue;
                    }
                };
                let timeout_j = if timeout_s.is_finite() {
                    Json::Float(timeout_s)
                } else {
                    Json::Null
                };
                let mut pvec = vec![
                    (
                        "schema_source".to_string(),
                        Json::Str(compiled.schema_path.to_string_lossy().into_owned()),
                    ),
                    ("spec_text".to_string(), Json::Str(compiled.result.dsl_text.clone())),
                    ("base_dir".to_string(), Json::Null),
                    ("source_name".to_string(), Json::Str(safe_path.clone())),
                    (
                        "auto_steps".to_string(),
                        auto_steps.map(Json::Int).unwrap_or(Json::Null),
                    ),
                    ("require_reference".to_string(), Json::Bool(require_reference)),
                    ("reference_timeout_s".to_string(), timeout_j),
                    ("include_xry".to_string(), Json::Bool(emit_xry.is_some())),
                    ("include_evidence".to_string(), Json::Bool(evidence)),
                ];
                if let Some(ref td) = templates_dir {
                    pvec.push(("templates_dir".to_string(), Json::Str(td.clone())));
                }
                let (ok, mut resp) = handle_decl_check(&cfg, &Json::Object(pvec));
                if evidence {
                    if let Json::Object(ref mut entries) = resp {
                        if let Some((_, Json::Object(ref mut ev_entries))) =
                            entries.iter_mut().find(|(k, _)| k == "evidence")
                        {
                            if let Some(ref sha) = input_sha {
                                if let Some((_, val)) =
                                    ev_entries.iter_mut().find(|(k, _)| k == "spec_sha256")
                                {
                                    *val = Json::Str(sha.clone());
                                } else {
                                    ev_entries
                                        .push(("spec_sha256".to_string(), Json::Str(sha.clone())));
                                }
                            }
                        }
                    }
                }
                if ok {
                    if let Err(err) = crate::frontend_plugin_stdio::apply_tier1_to_decl_check_response(
                        &mut resp,
                        &compiled.result.origin,
                    ) {
                        let code = err.exit_code();
                        let ev = evidence.then(|| {
                            crate::frontend_plugin_stdio::tier1_failure_evidence(
                                Some(&compiled.result.origin),
                                "executed",
                                input_sha.as_deref(),
                                "TIER CONFLICT",
                            )
                        });
                        report_domain_error(
                            &mut output,
                            multi,
                            &safe_path,
                            "TIER CONFLICT",
                            &tools::one_line(&err.to_string()),
                            ev,
                        );
                        worst = worst.max(code as i32);
                        summary.push((safe_path, "TIER CONFLICT".to_string(), code as i32));
                        continue;
                    }
                } else if evidence {
                    let has_ev = resp.get("evidence").is_some();
                    if !has_ev {
                        let ev = crate::frontend_plugin_stdio::tier1_failure_evidence(
                            Some(&compiled.result.origin),
                            "not_run",
                            input_sha.as_deref(),
                            "ERROR",
                        );
                        if let Json::Object(ref mut entries) = resp {
                            entries.push(("evidence".to_string(), ev));
                        }
                    } else {
                        let _ = crate::frontend_plugin_stdio::apply_tier1_to_decl_check_response(
                            &mut resp,
                            &compiled.result.origin,
                        );
                        if let Json::Object(ref mut entries) = resp {
                            if let Some((_, ref mut ev)) =
                                entries.iter_mut().find(|(k, _)| k == "evidence")
                            {
                                crate::evidence::attach_bridge_metadata(
                                    ev,
                                    "ERROR",
                                    None,
                                    None,
                                    input_sha.as_deref(),
                                    &[],
                                );
                                if let Json::Object(ref mut ev_entries) = ev {
                                    if let Some((_, val)) = ev_entries
                                        .iter_mut()
                                        .find(|(k, _)| k == "kernel_certified")
                                    {
                                        *val = Json::Bool(false);
                                    }
                                    if let Some((_, val)) =
                                        ev_entries.iter_mut().find(|(k, _)| k == "scope_kind")
                                    {
                                        *val = Json::Str("no_verdict".to_string());
                                    }
                                }
                            }
                        }
                    }
                }
                let code = if !ok {
                    2
                } else {
                    match resp.get("status").and_then(Json::as_str).unwrap_or("ERROR") {
                        "VERIFIED" => 0,
                        "VIOLATION" => 1,
                        "INCONCLUSIVE" | "VACUOUS" => 3,
                        "REJECTED" => 4,
                        _ => 2,
                    }
                };
                (ok, resp, code)
            }
            crate::frontend_plugin_stdio::PluginManifest::Tier2 { .. } => {
                crate::frontend_plugin_stdio::check_tier2_plugin_spec(
                    &cfg,
                    &manifest,
                    &spec_text,
                    &safe_path,
                    auto_steps,
                    timeout_s.is_finite().then_some(timeout_s),
                    require_reference,
                    emit_xry.is_some(),
                    evidence,
                )
            }
        };
        if !ok {
            let ekind = resp
                .get("error_kind")
                .and_then(Json::as_str)
                .unwrap_or("tool");
            let msg = resp
                .get("message")
                .and_then(Json::as_str)
                .unwrap_or("frontend plugin check failed");
            let status_label = match ekind {
                "spec" => "SPEC ERROR",
                "annotation" => "ANNOTATION ERROR",
                "domain_mismatch" => "DOMAIN MISMATCH",
                "tier_conflict" => "TIER CONFLICT",
                "kernel_rejected" => "REJECTED",
                _ => "ERROR",
            };
            let ev = evidence.then(|| {
                resp.get("evidence").cloned().unwrap_or_else(|| match &manifest {
                    crate::frontend_plugin_stdio::PluginManifest::Tier1 { .. } => {
                        crate::frontend_plugin_stdio::tier1_failure_evidence(
                            None,
                            "not_run",
                            input_sha.as_deref(),
                            status_label,
                        )
                    }
                    crate::frontend_plugin_stdio::PluginManifest::Tier2 { config, .. } => {
                        crate::frontend_plugin_stdio::tier2_plugin_failure_evidence(
                            &config.domain_name,
                            "not_run",
                            &crate::evidence::DeclTvEvidence::NotRun,
                            false,
                            false,
                            status_label,
                            input_sha.as_deref(),
                            &crate::evidence::ExplicitOutcome::NotRun,
                            None,
                            None,
                            None,
                        )
                    }
                })
            });
            report_domain_error_with_context(
                &mut output,
                multi,
                &safe_path,
                status_label,
                &tools::one_line(msg),
                &plugin_err_ctx,
                ev,
            );
            worst = worst.max(code as i32);
            summary.push((safe_path, status_label.to_string(), code as i32));
            continue;
        }
        if let Some(arr) = resp.get("auto_steps_log").and_then(Json::as_array) {
            for item in arr {
                if let Some(line) = item.as_str() {
                    eprintln!("{line}");
                }
            }
        }
        let status = resp.get("status").and_then(Json::as_str).unwrap_or("ERROR");
        if matches!(status, "VERIFIED" | "VIOLATION") {
            if let (Some(ep), Some(xry)) = (emit_xry, resp.get("xry").and_then(Json::as_str)) {
                if let Err(e) = ep
                    .parent()
                    .map_or(Ok(()), fs::create_dir_all)
                    .and_then(|()| fs::write(ep, xry.as_bytes()))
                {
                    if !output.enabled() {
                        return CliErr::msg(format!("cannot write {}: {e}", ep.display()))
                            .print_and_exit();
                    }
                    let msg = tools::one_line(&format!(
                        "cannot write --emit-xry {}: {}",
                        ep.display(),
                        crate::py_text::py_strerror(&e)
                    ));
                    let ev = evidence.then(|| {
                        emit_xry_export_error_evidence(&resp, input_sha.as_deref(), || {
                            match &manifest {
                                crate::frontend_plugin_stdio::PluginManifest::Tier1 { .. } => {
                                    crate::frontend_plugin_stdio::tier1_failure_evidence(
                                        None,
                                        "not_run",
                                        input_sha.as_deref(),
                                        "ERROR",
                                    )
                                }
                                crate::frontend_plugin_stdio::PluginManifest::Tier2 {
                                    config,
                                    ..
                                } => crate::frontend_plugin_stdio::tier2_plugin_failure_evidence(
                                    &config.domain_name,
                                    "not_run",
                                    &crate::evidence::DeclTvEvidence::NotRun,
                                    false,
                                    false,
                                    "ERROR",
                                    input_sha.as_deref(),
                                    &crate::evidence::ExplicitOutcome::NotRun,
                                    None,
                                    None,
                                    None,
                                ),
                            }
                        })
                    });
                    report_domain_error_with_context(
                        &mut output,
                        multi,
                        &safe_path,
                        "ERROR",
                        &msg,
                        &plugin_err_ctx,
                        ev,
                    );
                    worst = worst.max(2);
                    summary.push((safe_path, "ERROR".to_string(), 2));
                    continue;
                }
            }
        }
        if output.enabled() {
            let mut rec = check_json::domain_record(
                &safe_path,
                status,
                &resp,
                None,
                full_trace,
                verbose,
            );
            if evidence {
                if let Some(ev) = resp.get("evidence").cloned() {
                    check_json::push_evidence(&mut rec, ev);
                }
            }
            output.records.push(rec);
        }
        let printed_code = if output.stdout {
            code as i32
        } else {
            print_domain_check_response(&resp, verbose, full_trace)
        };
        worst = worst.max(printed_code);
        summary.push((safe_path, status.to_string(), printed_code));
        let _ = &mut resp;
    }
    if multi && !output.stdout {
        for (safe_path, status_label, code) in summary {
            println!("[xiryu] Summary: exit {code} {status_label}: {safe_path}");
        }
    }
    output.finish(Some(domain_label), worst)
}

#[allow(clippy::too_many_arguments)]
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
    evidence: bool,
    mut output: check_json::Output,
    raw_args: &[String],
) -> ExitCode {
    if is_python_domain_dir(domain) {
        return delegate_to_python(raw_args, &format!("custom Python DSFL {domain:?}"));
    }
    if let Err(e) = output.probe() {
        return e.print_and_exit();
    }
    if !is_declarative_domain_arg(domain) {
        if output.enabled() {
            if domain.ends_with(".toml") {
                if let Err(e) = fs::metadata(domain) {
                    return CliErr::msg(format!(
                        "cannot read declarative schema {domain}: {}",
                        crate::py_text::py_strerror(&e)
                    ))
                    .print_and_exit();
                }
            } else if let Some(dir) = domains_dir_if_present() {
                return CliErr::msg(format!(
                    "domain {} does not exist: {}",
                    crate::py_text::py_repr(domain),
                    dir.join(domain).display()
                ))
                .print_and_exit();
            }
        }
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

    let solver = check_solver();
    if let Err(e) = &solver {
        if !output.enabled() {
            return e.print_and_exit();
        }
    }

    let schema_source = resolve_schema_source_arg(domain);
    let templates_dir = templates_dir_if_present().map(|p| p.to_string_lossy().into_owned());
    let multi = specs.len() > 1;
    let mut worst = 0i32;
    let mut summary: Vec<(String, String, i32)> = Vec::new();

    for sp in specs {
        let safe_path = tools::printable_str(&sp.to_string_lossy());
        if multi && !output.stdout {
            println!("=== {safe_path} ===");
        }
        let spec_text = match read_utf8_file(sp) {
            Ok(t) => t,
            Err(e) => {
                let msg = tools::one_line(&match e {
                    CliErr::Msg(m) | CliErr::Spec(m) => m,
                });
                let ev = evidence.then(|| {
                    let mut e = crate::evidence::decl_evidence(
                        "failed",
                        &crate::evidence::DeclTvEvidence::NotRun,
                        false,
                        None,
                        None,
                        None,
                        false,
                        false,
                        &crate::evidence::ExplicitOutcome::NotRun,
                    );
                    crate::evidence::attach_bridge_metadata(&mut e, "ERROR", None, None, None, &[]);
                    e
                });
                report_domain_error(&mut output, multi, &safe_path, "ERROR", &msg, ev);
                worst = worst.max(2);
                summary.push((safe_path, "ERROR".to_string(), 2));
                continue;
            }
        };
        let spec_sha = evidence.then(|| crate::sha256::sha256_hex(spec_text.as_bytes()));
        let cfg = match solver.as_ref() {
            Ok(cfg) => cfg,
            Err(e) => {
                let msg = tools::one_line(&match e {
                    CliErr::Msg(m) | CliErr::Spec(m) => m,
                });
                let ev = evidence.then(|| {
                    let mut e = crate::evidence::decl_evidence(
                        "not_run",
                        &crate::evidence::DeclTvEvidence::NotRun,
                        false,
                        None,
                        None,
                        None,
                        true,
                        false,
                        &crate::evidence::ExplicitOutcome::NotRun,
                    );
                    crate::evidence::attach_bridge_metadata(
                        &mut e,
                        "ERROR",
                        None,
                        None,
                        spec_sha.as_deref(),
                        &[],
                    );
                    e
                });
                report_domain_error(&mut output, multi, &safe_path, "ERROR", &msg, ev);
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
            (
                "schema_source".to_string(),
                Json::Str(schema_source.clone()),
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
            ("include_evidence".to_string(), Json::Bool(evidence)),
        ];
        if let Some(ref td) = templates_dir {
            pvec.push(("templates_dir".to_string(), Json::Str(td.clone())));
        }
        let payload = Json::Object(pvec);
        let (ok, resp) = handle_decl_check(cfg, &payload);
        if crate::solver::is_interrupted() {
            return ExitCode::from(130);
        }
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
            if output.enabled() && ekind == "schema" {
                return CliErr::msg(line).print_and_exit();
            }
            let status_label = match ekind {
                "spec" => "SPEC ERROR",
                "annotation" => "ANNOTATION ERROR",
                "domain_mismatch" => "DOMAIN MISMATCH",
                _ => "ERROR",
            };
            let ev = evidence.then(|| {
                let mut e = resp.get("evidence").cloned().unwrap_or_else(|| {
                    crate::evidence::decl_evidence(
                        "not_run",
                        &crate::evidence::DeclTvEvidence::NotRun,
                        false,
                        None,
                        None,
                        None,
                        true,
                        false,
                        &crate::evidence::ExplicitOutcome::NotRun,
                    )
                });
                crate::evidence::attach_bridge_metadata(
                    &mut e,
                    status_label,
                    None,
                    None,
                    spec_sha.as_deref(),
                    &[],
                );
                e
            });
            report_domain_error_with_context(
                &mut output,
                multi,
                &safe_path,
                status_label,
                &line,
                &resp,
                ev,
            );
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
        let status = resp.get("status").and_then(Json::as_str).unwrap_or("ERROR");
        let emit =
            emit_xry.filter(|_| !output.enabled() || matches!(status, "VERIFIED" | "VIOLATION"));
        if let (Some(ep), Some(xry)) = (emit, resp.get("xry").and_then(Json::as_str)) {
            let write = ep
                .parent()
                .map_or(Ok(()), fs::create_dir_all)
                .and_then(|()| fs::write(ep, xry.as_bytes()));
            if let Err(e) = write {
                if !output.enabled() {
                    return CliErr::msg(format!("cannot write {}: {e}", ep.display()))
                        .print_and_exit();
                }
                let msg = tools::one_line(&format!(
                    "cannot write --emit-xry {}: {}",
                    ep.display(),
                    crate::py_text::py_strerror(&e)
                ));
                let ev = evidence.then(|| {
                    let mut e = resp.get("evidence").cloned().unwrap_or_else(|| {
                        crate::evidence::decl_evidence(
                            "not_run",
                            &crate::evidence::DeclTvEvidence::NotRun,
                            false,
                            None,
                            None,
                            None,
                            true,
                            false,
                            &crate::evidence::ExplicitOutcome::NotRun,
                        )
                    });
                    crate::evidence::attach_bridge_metadata(
                        &mut e,
                        "ERROR",
                        None,
                        None,
                        spec_sha.as_deref(),
                        &[],
                    );
                    e
                });
                report_domain_error(&mut output, multi, &safe_path, "ERROR", &msg, ev);
                worst = 2;
                continue;
            }
        }
        if output.enabled() {
            let mut rec = check_json::domain_record(
                &safe_path, status, &resp, None, full_trace, verbose,
            );
            if evidence {
                if let Some(ev) = resp.get("evidence").cloned() {
                    check_json::push_evidence(&mut rec, ev);
                }
            }
            output.records.push(rec);
        }
        let code = if output.stdout {
            tools::check_exit_code(status)
        } else {
            print_domain_check_response(&resp, verbose, full_trace)
        };
        worst = worst.max(code);
        summary.push((safe_path, status.to_string(), code));
    }

    if multi && !output.stdout {
        for (safe_path, status_label, code) in summary {
            println!("[xiryu] Summary: exit {code} {status_label}: {safe_path}");
        }
    }
    output.finish(Some(domain), worst)
}

fn emit_xry_export_error_evidence(
    resp: &Json,
    spec_sha256: Option<&str>,
    fallback: impl FnOnce() -> Json,
) -> Json {
    let mut ev = resp.get("evidence").cloned().unwrap_or_else(fallback);
    crate::evidence::attach_bridge_metadata(&mut ev, "ERROR", None, None, spec_sha256, &[]);
    if let Json::Object(ref mut entries) = ev {
        if let Some((_, val)) = entries.iter_mut().find(|(k, _)| k == "kernel_certified") {
            *val = Json::Bool(false);
        } else {
            entries.push(("kernel_certified".to_string(), Json::Bool(false)));
        }
        if let Some((_, val)) = entries.iter_mut().find(|(k, _)| k == "scope_kind") {
            *val = Json::Str("no_verdict".to_string());
        } else {
            entries.push(("scope_kind".to_string(), Json::Str("no_verdict".to_string())));
        }
        if let Some((_, Json::Array(ref mut arr))) =
            entries.iter_mut().find(|(k, _)| k == "assumptions")
        {
            for extra in ["emit_xry_export_failed", "no_verdict"] {
                if !arr.iter().any(|x| x.as_str() == Some(extra)) {
                    arr.push(Json::Str(extra.to_owned()));
                }
            }
        } else {
            entries.push((
                "assumptions".to_string(),
                Json::Array(vec![
                    Json::Str("emit_xry_export_failed".to_owned()),
                    Json::Str("no_verdict".to_owned()),
                ]),
            ));
        }
    }
    ev
}

fn report_domain_error_with_context(
    output: &mut check_json::Output,
    multi: bool,
    path: &str,
    status: &str,
    msg: &str,
    resp_ctx: &Json,
    evidence: Option<Json>,
) {
    if output.enabled() {
        let mut rec = check_json::domain_record(
            path,
            status,
            resp_ctx,
            Some(msg),
            false,
            false,
        );
        if let Some(ev) = evidence {
            check_json::push_evidence(&mut rec, ev);
        }
        output.records.push(rec);
    }
    let label = if status == "SPEC ERROR" || status == "ANNOTATION ERROR" {
        status
    } else {
        "ERROR"
    };
    if !multi {
        eprintln!("[xiryu] {label}: {msg}");
    } else if !output.stdout {
        println!("[xiryu] {label}: {msg}");
    }
}

fn report_domain_error(
    output: &mut check_json::Output,
    multi: bool,
    path: &str,
    status: &str,
    msg: &str,
    evidence: Option<Json>,
) {
    report_domain_error_with_context(output, multi, path, status, msg, &Json::Null, evidence);
}

fn cmd_check_with_registry(
    args: &[String],
    raw_args: &[String],
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> ExitCode {
    let refused = |e| check_json::refused(args, e);
    match help_scan::scan(args, &help_scan::CHECK) {
        help_scan::Scan::Help => {
            println!("{}", help_scan::CHECK.usage);
            return ExitCode::SUCCESS;
        }
        help_scan::Scan::Error(m) => return refused(CliErr::msg(m)),
        _ => {}
    }
    let mut output = check_json::Output::default();
    let mut specs: Vec<PathBuf> = Vec::new();
    let mut full_trace = false;
    let mut evidence = false;
    let mut proof_bundle: Option<PathBuf> = None;
    let mut recheck_bundle = false;
    let mut manifest_sha256: Option<String> = None;
    let mut kernel_override: Option<PathBuf> = None;
    let mut auto_steps: Option<i64> = None;
    let mut domain: Option<String> = None;
    let mut frontend_plugin: Option<PathBuf> = None;
    let mut emit_xry: Option<PathBuf> = None;
    let mut verbose = false;
    let mut no_cache = false;
    let mut reference_timeout: Option<f64> = None;
    let mut reference_memory: Option<i64> = None;
    let mut require_reference = false;
    let mut audit = false;
    let mut audit_opts = audit_cmd::AuditCliOptions::default();

    let mut i = 0usize;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        if let Some(value) = inline.filter(|_| {
            matches!(
                flag,
                "--json"
                    | "--evidence"
                    | "--recheck-bundle"
                    | "--verbose"
                    | "--full-trace"
                    | "--no-cache"
                    | "--require-reference"
                    | "--audit"
                    | "--audit-structure"
                    | "--audit-meta"
                    | "--audit-strict"
            )
        }) {
            return refused(CliErr::msg(format!(
                "argument {flag}: ignored explicit argument {}",
                crate::py_text::py_repr(value)
            )));
        }
        if inline.is_none()
            && matches!(
                flag,
                "--json-out"
                    | "--proof-bundle"
                    | "--manifest-sha256"
                    | "--kernel"
                    | "--domain"
                    | "--frontend-plugin"
                    | "--emit-xry"
                    | "--reference-timeout"
                    | "--reference-memory"
                    | "--audit-req"
                    | "--audit-observe"
                    | "--audit-input-actions"
            )
            && args.get(i + 1).is_some_and(|v| {
                v.starts_with('-') && v != "-" && !help_scan::is_negative_number(v)
            })
        {
            return refused(CliErr::msg(format!(
                "argument {flag}: expected one argument"
            )));
        }
        match flag {
            "--json" => output.stdout = true,
            "--evidence" => evidence = true,
            "--audit" => audit = true,
            "--audit-req" => match take_opt_val(args, &mut i, inline, "--audit-req") {
                Ok(v) => audit_opts.req_files.push(PathBuf::from(v)),
                Err(e) => return refused(e),
            },
            "--audit-observe" => match take_opt_val(args, &mut i, inline, "--audit-observe") {
                Ok(v) => audit_opts.observe.push(v.to_string()),
                Err(e) => return refused(e),
            },
            "--audit-input-actions" => {
                match take_opt_val(args, &mut i, inline, "--audit-input-actions") {
                    Ok(v) => audit_opts.input_actions.push(v.to_string()),
                    Err(e) => return refused(e),
                }
            }
            "--audit-structure" => audit_opts.run_structure = true,
            "--audit-meta" => audit_opts.run_meta = true,
            "--audit-strict" => audit_opts.strict = true,
            "--proof-bundle" => match take_opt_val(args, &mut i, inline, "--proof-bundle") {
                Ok(v) => proof_bundle = Some(PathBuf::from(v)),
                Err(e) => return refused(e),
            },
            "--recheck-bundle" => recheck_bundle = true,
            "--manifest-sha256" => match take_opt_val(args, &mut i, inline, "--manifest-sha256") {
                Ok(v) => manifest_sha256 = Some(v.to_string()),
                Err(e) => return refused(e),
            },
            "--kernel" => match take_opt_val(args, &mut i, inline, "--kernel") {
                Ok(v) => kernel_override = Some(PathBuf::from(v)),
                Err(e) => return refused(e),
            },
            "--json-out" => match take_opt_val(args, &mut i, inline, flag) {
                Ok(v) => output.file = Some(v),
                Err(e) => return refused(e),
            },
            "--auto-steps" => {
                auto_steps = if let Some(v) = inline {
                    let Some(n) = help_scan::check_limit(v) else {
                        return refused(CliErr::msg(format!(
                            "argument --auto-steps: invalid int value: {}", crate::py_text::py_repr(v)
                        )));
                    };
                    Some(n)
                } else if let Some(n) = args.get(i + 1).and_then(|v| help_scan::check_limit(v)) {
                    i += 1;
                    Some(n)
                } else {
                    Some(32)
                };
            }
            "--domain" => match take_opt_val(args, &mut i, inline, "--domain") {
                Ok(v) => domain = Some(v.to_string()),
                Err(e) => return refused(e),
            },
            "--frontend-plugin" => match take_opt_val(args, &mut i, inline, "--frontend-plugin") {
                Ok(v) => frontend_plugin = Some(PathBuf::from(v)),
                Err(e) => return refused(e),
            },
            "--emit-xry" => match take_opt_val(args, &mut i, inline, "--emit-xry") {
                Ok(v) => emit_xry = Some(PathBuf::from(v)),
                Err(e) => return refused(e),
            },
            "-v" | "--verbose" => verbose = true,
            "--no-cache" => no_cache = true,
            "--full-trace" => full_trace = true,
            "--require-reference" => require_reference = true,
            "--reference-timeout" | "--reference-memory" => {
                let raw = match take_opt_val(args, &mut i, inline, flag) {
                    Ok(v) => v,
                    Err(e) => return refused(e),
                };
                let ty = if flag == "--reference-timeout" {
                    reference_timeout = help_scan::py_float(raw);
                    reference_timeout.is_none().then_some("float")
                } else {
                    reference_memory = help_scan::check_limit(raw);
                    reference_memory.is_none().then_some("int")
                };
                if let Some(ty) = ty {
                    return refused(CliErr::msg(format!(
                        "argument {flag}: invalid {ty} value: {}", crate::py_text::py_repr(raw)
                    )));
                }
            }
            "--" => {
                // End of options (argparse-compatible): everything after is a spec path, even
                // `-x.xry` / `--help=x.xry` (the pre-commit hook passes filenames after `--`).
                specs.extend(args[i + 1..].iter().map(PathBuf::from));
                break;
            }
            other if other.starts_with('-') && other != "-" => {
                return refused(CliErr::msg(format!("unrecognized arguments: {other}")));
            }
            other => specs.push(PathBuf::from(other)),
        }
        i += 1;
    }

    if specs.is_empty() {
        return refused(CliErr::msg("the following arguments are required: spec"));
    }
    if output.file == Some("-") {
        output.stdout = true;
        output.file = None;
    }
    let has_audit_subflag = !audit_opts.req_files.is_empty()
        || !audit_opts.observe.is_empty()
        || !audit_opts.input_actions.is_empty()
        || audit_opts.run_structure
        || audit_opts.run_meta
        || audit_opts.strict;
    if has_audit_subflag && !audit {
        return CliErr::msg(
            "--audit-req / --audit-observe / --audit-input-actions / --audit-structure / --audit-meta / --audit-strict require --audit",
        )
        .print_and_exit();
    }
    if audit {
        audit_opts.reference_timeout = reference_timeout;
        audit_opts.reference_memory = reference_memory;
        audit_opts.require_reference = require_reference;
        audit_opts.verbose = verbose;
        return audit_cmd::cmd_check_audit(
            &specs,
            domain.as_deref(),
            frontend_plugin.as_deref(),
            proof_bundle.is_some(),
            recheck_bundle,
            manifest_sha256.is_some(),
            kernel_override.is_some(),
            emit_xry.is_some(),
            auto_steps,
            full_trace,
            no_cache,
            output.stdout,
            output.file,
            evidence,
            audit_opts,
            registry,
        );
    }
    if evidence && !output.enabled() {
        return CliErr::msg("--evidence requires --json or --json-out").print_and_exit();
    }
    if proof_bundle.is_some() && recheck_bundle {
        return CliErr::msg("--proof-bundle and --recheck-bundle cannot be used together")
            .print_and_exit();
    }
    if (manifest_sha256.is_some() || kernel_override.is_some()) && !recheck_bundle {
        return CliErr::msg("--manifest-sha256 and --kernel require --recheck-bundle")
            .print_and_exit();
    }
    if (proof_bundle.is_some() || recheck_bundle)
        && (domain.is_some() || frontend_plugin.is_some() || emit_xry.is_some() || auto_steps.is_some())
    {
        return CliErr::msg(
            "--proof-bundle / --recheck-bundle do not support --domain, --frontend-plugin, --emit-xry, or --auto-steps",
        )
        .print_and_exit();
    }
    if domain.is_some() && frontend_plugin.is_some() {
        return refused(CliErr::msg("--domain and --frontend-plugin cannot be used together"));
    }
    let has_auto_vdom = domain.is_none()
        && frontend_plugin.is_none()
        && specs
            .first()
            .and_then(|sp| {
                crate::verified_domain_registry::resolve_verified_domain(
                    registry,
                    None,
                    Some(sp.as_path()),
                )
            })
            .map(|first| {
                let first_name = first.name();
                specs.iter().skip(1).all(|sp| {
                    crate::verified_domain_registry::resolve_verified_domain(
                        registry,
                        None,
                        Some(sp.as_path()),
                    )
                    .map(|v| v.name())
                        == Some(first_name)
                })
            })
            .unwrap_or(false);
    if emit_xry.is_some() {
        if domain.is_none() && frontend_plugin.is_none() && !has_auto_vdom {
            return CliErr::msg("--emit-xry requires --domain").print_and_exit();
        }
        if specs.len() > 1 {
            return CliErr::msg("--emit-xry can only be used with a single spec").print_and_exit();
        }
    }
    if domain.is_none()
        && frontend_plugin.is_none()
        && !has_auto_vdom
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
    if recheck_bundle {
        if full_trace {
            return CliErr::msg("--recheck-bundle does not support --full-trace").print_and_exit();
        }
        let Some(ref raw_sha) = manifest_sha256 else {
            return CliErr::msg("--recheck-bundle requires --manifest-sha256 HEX")
                .print_and_exit();
        };
        let expected_sha = match crate::proof_bundle::validate_sha256_hex(raw_sha) {
            Ok(h) => h,
            Err(m) => return CliErr::msg(m).print_and_exit(),
        };
        if specs.len() > 2 {
            return CliErr::msg("--recheck-bundle accepts at most BUNDLE_DIR [SPEC.xry]")
                .print_and_exit();
        }
        if let Some(json_out_path) = output.file {
            if json_out_overlaps_bundle_dir(Path::new(json_out_path), &specs[0]) {
                return CliErr::msg(
                    "--json-out PATH must not overlap --recheck-bundle BUNDLE_DIR",
                )
                .print_and_exit();
            }
        }
        return cmd_recheck_bundle(
            &specs[0],
            specs.get(1).map(PathBuf::as_path),
            &expected_sha,
            kernel_override.as_deref(),
            evidence,
            output,
        );
    }
    let given: Vec<_> = specs.iter().map(|s| s.to_string_lossy()).collect();
    let mut inputs: Vec<&str> = given.iter().map(|s| &**s).collect();
    let schema = domain.as_deref().map(options::domain_file);
    inputs.extend(schema.as_deref());
    let plugin = frontend_plugin.as_ref().map(|p| p.to_string_lossy());
    inputs.extend(plugin.as_deref());
    let emitted = emit_xry.as_ref().map(|p| p.to_string_lossy());
    if let Err(m) = options::keep_inputs(&[("--json-out", output.file), ("--emit-xry", emitted.as_deref())], &inputs) {
        return CliErr::msg(m).print_and_exit();
    }
    if let Some(ref pb_dir) = proof_bundle {
        if specs.len() > 1 {
            return CliErr::msg("--proof-bundle supports only a single spec").print_and_exit();
        }
        if let Some(json_out_path) = output.file {
            if json_out_overlaps_bundle_dir(Path::new(json_out_path), pb_dir) {
                return CliErr::msg(
                    "--json-out PATH must not overlap --proof-bundle DIR",
                )
                .print_and_exit();
            }
        }
    }
    if output.enabled() {
        for spec in &mut specs {
            *spec = PathBuf::from(py_path_str(spec));
        }
    }

    if let Some(ref manifest_path) = frontend_plugin {
        return check_frontend_plugin_specs(
            manifest_path,
            &specs,
            auto_steps,
            emit_xry.as_deref(),
            verbose,
            no_cache,
            reference_timeout,
            reference_memory,
            require_reference,
            full_trace,
            evidence,
            output,
        );
    }
    if let Some(ref dom) = domain {
        if let Some(vdom) = crate::verified_domain_registry::resolve_verified_domain(
            registry,
            Some(dom.as_str()),
            specs.first().map(PathBuf::as_path),
        ) {
            if recheck_bundle || proof_bundle.is_some() {
                return CliErr::msg("proof bundles are not supported with native VerifiedDomain specs")
                    .print_and_exit();
            }
            return check_verified_domain_specs(
                vdom.name(),
                &specs,
                auto_steps,
                emit_xry.as_deref(),
                verbose,
                no_cache,
                reference_timeout,
                reference_memory,
                require_reference,
                full_trace,
                evidence,
                output,
                registry,
            );
        }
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
            evidence,
            output,
            raw_args,
        );
    }

    let per_spec_vdom: Vec<Option<&str>> = specs
        .iter()
        .map(|sp| {
            crate::verified_domain_registry::resolve_verified_domain(registry, None, Some(sp))
                .map(|v| v.name())
        })
        .collect();
    if per_spec_vdom.iter().any(Option::is_some) {
        if recheck_bundle || proof_bundle.is_some() {
            return CliErr::msg("proof bundles are not supported with native VerifiedDomain specs")
                .print_and_exit();
        }
        let first_vdom = per_spec_vdom[0];
        let homogeneous = per_spec_vdom.iter().all(|v| *v == first_vdom);
        if homogeneous {
            let dom_name = first_vdom.expect("some spec matched a VerifiedDomain");
            return check_verified_domain_specs(
                dom_name,
                &specs,
                auto_steps,
                emit_xry.as_deref(),
                verbose,
                no_cache,
                reference_timeout,
                reference_memory,
                require_reference,
                full_trace,
                evidence,
                output,
                registry,
            );
        }
        if emit_xry.is_some() {
            return CliErr::msg(
                "--emit-xry is not supported for mixed-format batches without --domain",
            )
            .print_and_exit();
        }
        if output.enabled() {
            return refused(CliErr::msg(
                "--json / --json-out cannot mix core .xry and auto-detected domain specs in one report; pass them separately or use one format per run",
            ));
        }
        return check_mixed_auto_specs(
            &specs,
            &per_spec_vdom,
            auto_steps,
            verbose,
            no_cache,
            reference_timeout,
            reference_memory,
            require_reference,
            full_trace,
            registry,
        );
    }

    if let Some(ref pb_dir) = proof_bundle {
        return cmd_check_export_bundle(&specs[0], pb_dir, full_trace, evidence, output);
    }
    if let Err(e) = output.probe() {
        return e.print_and_exit();
    }
    let multi = specs.len() > 1;
    let mut worst = 0;
    let mut summary = Vec::new();
    let mut pending_error = None;
    for sp in &specs {
        let label = tools::printable_str(&sp.to_string_lossy());
        if multi && !output.stdout {
            println!("=== {label} ===");
        }
        let (base, name) = include_base_for_path(sp);
        let text = read_utf8_file(sp);
        let source = check_json::Source {
            text: text.as_deref().unwrap_or_default(),
            base_dir: base.as_deref(),
            name: name.as_deref(),
        };
        let staged = match text.as_ref() {
            Ok(_) => run_single_xry_check_staged(&source, auto_steps),
            Err(e) => Err((crate::evidence::XryFailStage::Parsing, None, e.clone())),
        };
        if crate::solver::is_interrupted() {
            return ExitCode::from(130);
        }
        let result = staged.as_ref().map_err(|(_, _, e)| e);
        if output.enabled() {
            let (mut rec, warning) = check_json::record(
                &label,
                result.map(|(s, v)| (s, v, source)),
                full_trace,
            );
            if evidence {
                let mut ev = match &staged {
                    Ok((s, v)) => crate::evidence::core_xry_success(s, v),
                    Err((stage, parsed_spec, _)) => {
                        crate::evidence::core_xry_error(*stage, parsed_spec.as_ref())
                    }
                };
                let spec_sha = text
                    .as_ref()
                    .ok()
                    .map(|t| crate::sha256::sha256_hex(t.as_bytes()));
                let code_refs = match (&staged, text.as_deref()) {
                    (Ok((s, _)), Ok(t)) => crate::annotations::read_xry_annotations(
                        t,
                        base.as_deref(),
                        name.as_deref(),
                        s,
                    )
                    .map(|anns| crate::evidence::extract_code_refs(&anns))
                    .unwrap_or_default(),
                    _ => Vec::new(),
                };
                let status = rec.get("status").and_then(Json::as_str).unwrap_or("ERROR");
                let mode = rec.get("mode").and_then(Json::as_str);
                let steps = rec
                    .get("steps")
                    .and_then(Json::as_i64)
                    .map(|n| n as usize);
                crate::evidence::attach_bridge_metadata(
                    &mut ev,
                    status,
                    mode,
                    steps,
                    spec_sha.as_deref(),
                    &code_refs,
                );
                check_json::push_evidence(&mut rec, ev);
            }
            if let Some(line) = warning {
                eprintln!("{line}");
            }
            output.records.push(rec);
        }
        let status = match staged {
            Ok((spec, out)) => {
                if !output.stdout {
                    print_check_result_opts(&spec, &out, full_trace);
                }
                out.status
            }
            Err((_, _, e)) => {
                let status = if matches!(e, CliErr::Spec(_)) {
                    "SPEC ERROR"
                } else {
                    "ERROR"
                };
                if !multi {
                    pending_error = Some(e);
                } else if !output.stdout {
                    println!("{}", e.line());
                }
                status
            }
        };
        let code = tools::check_exit_code(status);
        worst = worst.max(code);
        if multi && !output.stdout {
            summary.push((label, status, code));
        }
    }
    for (label, status, code) in summary {
        println!("[xiryu] Summary: exit {code} {status}: {label}");
    }
    let exit = output.finish(None, worst);
    if let Some(e) = pending_error {
        eprintln!("{}", e.line());
    }
    exit
}

fn lexical_normalized_abs(path: &Path) -> Option<PathBuf> {
    use std::path::Component;
    let abs = std::path::absolute(path).ok()?;
    let mut out = PathBuf::new();
    for c in abs.components() {
        match c {
            Component::CurDir => {}
            Component::ParentDir => {
                let _ = out.pop();
            }
            other => out.push(other.as_os_str()),
        }
    }
    Some(out)
}

fn canonical_or_resolved_ancestor(path: &Path) -> Option<PathBuf> {
    let abs = lexical_normalized_abs(path)?;
    let mut cur = abs.as_path();
    let mut suffix: Vec<&std::ffi::OsStr> = Vec::new();
    loop {
        if let Ok(mut canon) = cur.canonicalize() {
            for seg in suffix.into_iter().rev() {
                canon.push(seg);
            }
            return Some(canon);
        }
        match (cur.parent(), cur.file_name()) {
            (Some(parent), Some(name)) => {
                suffix.push(name);
                cur = parent;
            }
            _ => return Some(abs),
        }
    }
}

fn paths_overlap_either_way(a: &Path, b: &Path) -> bool {
    if a == b || a.starts_with(b) || b.starts_with(a) {
        return true;
    }
    if cfg!(any(windows, target_os = "macos")) {
        let a_ci: Vec<String> = a
            .components()
            .map(|c| c.as_os_str().to_string_lossy().to_lowercase())
            .collect();
        let b_ci: Vec<String> = b
            .components()
            .map(|c| c.as_os_str().to_string_lossy().to_lowercase())
            .collect();
        if a_ci.starts_with(&b_ci) || b_ci.starts_with(&a_ci) {
            return true;
        }
    }
    false
}

fn json_out_overlaps_bundle_dir(json_out_path: &Path, bundle_dir: &Path) -> bool {
    if bundle_dir.as_os_str().is_empty() || json_out_path.as_os_str().is_empty() {
        return true;
    }
    if let (Some(jf), Some(bd)) = (
        lexical_normalized_abs(json_out_path),
        lexical_normalized_abs(bundle_dir),
    ) {
        if paths_overlap_either_way(&jf, &bd) {
            return true;
        }
    }
    if let (Some(jf_c), Some(bd_c)) = (
        canonical_or_resolved_ancestor(json_out_path),
        canonical_or_resolved_ancestor(bundle_dir),
    ) {
        if paths_overlap_either_way(&jf_c, &bd_c) {
            return true;
        }
    }
    false
}

/// Read `sp` strictly once (safe on `/dev/stdin` / pipes / FIFOs) and return both raw bytes and UTF-8 text.
fn read_spec_bytes_and_utf8(sp: &Path) -> Result<(Vec<u8>, String), CliErr> {
    let text = read_utf8_file(sp)?;
    let bytes = text.as_bytes().to_vec();
    Ok((bytes, text))
}

fn cmd_check_export_bundle(
    sp: &Path,
    pb_dir: &Path,
    full_trace: bool,
    evidence: bool,
    mut output: check_json::Output<'_>,
) -> ExitCode {
    if let Err(e) = output.probe() {
        return e.print_and_exit();
    }
    let label = tools::printable_str(&sp.to_string_lossy());
    let (base, name) = include_base_for_path(sp);
    let mut text_opt: Option<String> = None;
    let mut export_summary: Option<crate::proof_bundle::BundleExportSummary> = None;
    let mut post_solver_export_failed: Option<VerifyOutput> = None;

    let staged = match crate::proof_bundle::validate_output_dir_ready(pb_dir) {
        Err(m) => Err((
            crate::evidence::XryFailStage::PreParse,
            None,
            CliErr::msg(m),
        )),
        Ok(()) => match read_spec_bytes_and_utf8(sp) {
            Ok((bytes, text)) => {
                text_opt = Some(text);
                let source = check_json::Source {
                    text: text_opt.as_deref().unwrap_or_default(),
                    base_dir: base.as_deref(),
                    name: name.as_deref(),
                };
                match parse_xry_source_with_deps(&source) {
                    Ok((spec, deps)) => {
                        let root_fname = name.as_deref().unwrap_or("spec.xry");
                        if spec.mode != Mode::Bmc {
                            Err((
                                crate::evidence::XryFailStage::PreSolver,
                                Some(spec),
                                CliErr::msg(
                                    "--proof-bundle is only supported for `mode bmc` specs",
                                ),
                            ))
                        } else if let Err(dep_err) =
                            crate::proof_bundle::validate_bundle_inputs_pre_solver(
                                root_fname,
                                base.as_deref(),
                                &deps,
                            )
                        {
                            Err((
                                crate::evidence::XryFailStage::PreSolver,
                                Some(spec),
                                CliErr::msg(dep_err),
                            ))
                        } else {
                            match check_solver() {
                                Ok(cfg) => match verify_spec_with_artifacts(&cfg, &spec) {
                                    Ok((out, captured)) => {
                                        if out.status == "VERIFIED" {
                                            let req = crate::proof_bundle::ExportRequest {
                                                bundle_dir: pb_dir,
                                                root_file_name: root_fname,
                                                base_dir: base.as_deref(),
                                                root_bytes: &bytes,
                                                deps: &deps,
                                                steps: spec.steps,
                                                tool_version: VERSION,
                                                obligations: &captured,
                                            };
                                            match crate::proof_bundle::export_bmc_bundle(&req) {
                                                Ok(sum) => {
                                                    export_summary = Some(sum);
                                                    Ok((spec, out))
                                                }
                                                Err(m) => {
                                                    post_solver_export_failed = Some(out);
                                                    Err((
                                                        crate::evidence::XryFailStage::Solver,
                                                        Some(spec),
                                                        CliErr::msg(m),
                                                    ))
                                                }
                                            }
                                        } else {
                                            Ok((spec, out))
                                        }
                                    }
                                    Err(e) => Err((
                                        crate::evidence::XryFailStage::Solver,
                                        Some(spec),
                                        CliErr::msg(e.message()),
                                    )),
                                },
                                Err(e) => Err((
                                    crate::evidence::XryFailStage::SolverSetup,
                                    Some(spec),
                                    e,
                                )),
                            }
                        }
                    }
                    Err(e) => Err((crate::evidence::XryFailStage::Parsing, None, e)),
                }
            }
            Err(e) => Err((crate::evidence::XryFailStage::Parsing, None, e)),
        },
    };

    if crate::solver::is_interrupted() {
        return ExitCode::from(130);
    }

    let source = check_json::Source {
        text: text_opt.as_deref().unwrap_or_default(),
        base_dir: base.as_deref(),
        name: name.as_deref(),
    };
    let result = staged.as_ref().map_err(|(_, _, e)| e);
    if output.enabled() {
        let (mut rec, warning) = check_json::record(
            &label,
            result.map(|(s, v)| (s, v, source)),
            full_trace,
        );
        if let Some(ref sum) = export_summary {
            check_json::attach_proof_bundle(&mut rec, sum);
        }
        if evidence {
            let mut ev = match (&staged, &post_solver_export_failed) {
                (Ok((s, v)), _) => crate::evidence::core_xry_success(s, v),
                (Err((_, Some(s), _)), Some(v)) => {
                    crate::evidence::core_xry_post_solver_export_error(s, v)
                }
                (Err((stage, parsed_spec, _)), None) => {
                    crate::evidence::core_xry_error(*stage, parsed_spec.as_ref())
                }
                (Err((stage, None, _)), Some(_)) => crate::evidence::core_xry_error(*stage, None),
            };
            if let Some(ref sum) = export_summary {
                crate::evidence::attach_proof_bundle_export(&mut ev, sum);
            }
            let spec_sha = text_opt
                .as_deref()
                .map(|t| crate::sha256::sha256_hex(t.as_bytes()));
            let code_refs = match (&staged, text_opt.as_deref()) {
                (Ok((s, _)), Some(t)) => crate::annotations::read_xry_annotations(
                    t,
                    base.as_deref(),
                    name.as_deref(),
                    s,
                )
                .map(|anns| crate::evidence::extract_code_refs(&anns))
                .unwrap_or_default(),
                _ => Vec::new(),
            };
            let status = rec.get("status").and_then(Json::as_str).unwrap_or("ERROR");
            let mode = rec.get("mode").and_then(Json::as_str);
            let steps = rec
                .get("steps")
                .and_then(Json::as_i64)
                .map(|n| n as usize);
            crate::evidence::attach_bridge_metadata(
                &mut ev,
                status,
                mode,
                steps,
                spec_sha.as_deref(),
                &code_refs,
            );
            check_json::push_evidence(&mut rec, ev);
        }
        if let Some(line) = warning {
            eprintln!("{line}");
        }
        output.records.push(rec);
    }

    let mut pending_error = None;
    let status = match staged {
        Ok((spec, out)) => {
            if !output.stdout {
                let extra = export_summary.as_ref().map(|sum| {
                    format!(
                        "[xiryu] Proof bundle: {} (manifest sha256: {})",
                        sum.bundle_dir, sum.manifest_sha256
                    )
                });
                tools::print_check_result_with_extra(&spec, &out, full_trace, extra.as_deref());
            }
            out.status
        }
        Err((_, _, e)) => {
            pending_error = Some(e);
            if matches!(pending_error, Some(CliErr::Spec(_))) {
                "SPEC ERROR"
            } else {
                "ERROR"
            }
        }
    };
    let code = tools::check_exit_code(status);
    let exit = output.finish(None, code);
    if let Some(e) = pending_error {
        eprintln!("{}", e.line());
    }
    exit
}

fn render_recheck_human_result(
    bundle_label: &str,
    sum: &crate::proof_bundle::RecheckSummary,
) -> String {
    let mut text = format!("[xiryu] Result: {}\n", sum.status);
    let clean_detail = tools::one_line(&sum.detail);
    if !clean_detail.is_empty() {
        text.push_str(&format!("[xiryu] Detail: {clean_detail}\n"));
    }
    if sum.status == "VERIFIED" {
        text.push_str(&format!(
            "[xiryu] Proof bundle: {bundle_label} (manifest sha256: {})\n",
            sum.manifest_sha256
        ));
    }
    let (scope, unmodeled) = check_json::recheck_scope_contract(sum.status, Some(sum.steps));
    text.push_str(&agent::scope_line(&scope, &unmodeled));
    text.push('\n');
    text
}

fn cmd_recheck_bundle(
    bundle_dir: &Path,
    live_spec_path: Option<&Path>,
    expected_sha: &str,
    kernel_override: Option<&Path>,
    evidence: bool,
    mut output: check_json::Output<'_>,
) -> ExitCode {
    if let Err(e) = output.probe() {
        return e.print_and_exit();
    }
    let bundle_label = tools::printable_str(&py_path_str(bundle_dir));
    let mut live_parse_status: &'static str = "not_run";
    let mut live_bytes_owned: Option<Vec<u8>> = None;
    let mut live_deps_owned: Option<Vec<ResolvedDep>> = None;
    let mut live_steps: usize = 0;

    let setup_err = if let Some(sp) = live_spec_path {
        match read_spec_bytes_and_utf8(sp) {
            Ok((bytes, text)) => {
                let (base, name) = include_base_for_path(sp);
                let source = check_json::Source {
                    text: &text,
                    base_dir: base.as_deref(),
                    name: name.as_deref(),
                };
                match parse_xry_source_with_deps(&source) {
                    Ok((spec, deps)) => {
                        live_parse_status = "executed";
                        let root_fname = name.as_deref().unwrap_or("spec.xry");
                        if spec.mode != Mode::Bmc {
                            Err(CliErr::msg(
                                "live spec passed to --recheck-bundle must use `mode bmc`",
                            ))
                        } else if let Err(dep_err) =
                            crate::proof_bundle::validate_bundle_inputs_pre_solver(
                                root_fname,
                                base.as_deref(),
                                &deps,
                            )
                        {
                            Err(CliErr::msg(dep_err))
                        } else {
                            live_steps = spec.steps;
                            live_bytes_owned = Some(bytes);
                            live_deps_owned = Some(deps);
                            Ok(())
                        }
                    }
                    Err(e) => {
                        live_parse_status = "failed";
                        Err(e)
                    }
                }
            }
            Err(e) => {
                live_parse_status = "failed";
                Err(e)
            }
        }
    } else {
        Ok(())
    };

    let mut kernel_stage_ran = false;
    let recheck_res = match setup_err {
        Err(e) => Err(e),
        Ok(()) => {
            let kernel_res = match kernel_override {
                Some(k) => {
                    if tools::is_executable_file(k) {
                        Ok(k.to_path_buf())
                    } else {
                        kernel_stage_ran = true;
                        Err(CliErr::msg(format!(
                            "--kernel={} is not an executable file",
                            tools::printable_str(&k.to_string_lossy())
                        )))
                    }
                }
                None => find_kernel("XIRYU_KERNEL", "xiryu-kernel").map_err(|e| {
                    kernel_stage_ran = true;
                    e
                }),
            };
            kernel_res.and_then(|kernel| {
                let live_check =
                    live_bytes_owned
                        .as_deref()
                        .map(|b| crate::proof_bundle::LiveSpecCheck {
                            root_bytes: b,
                            deps: live_deps_owned.as_deref().unwrap_or(&[]),
                            steps: live_steps,
                        });
                match crate::proof_bundle::recheck_bmc_bundle(
                    bundle_dir,
                    expected_sha,
                    &kernel,
                    live_check.as_ref(),
                ) {
                    Ok(sum) => {
                        kernel_stage_ran = true;
                        Ok(sum)
                    }
                    Err(err) => {
                        kernel_stage_ran = err.kernel_stage_ran();
                        Err(CliErr::msg(err.message()))
                    }
                }
            })
        }
    };

    if crate::solver::is_interrupted() {
        return ExitCode::from(130);
    }

    if output.enabled() {
        let mut rec = check_json::recheck_record(&bundle_label, recheck_res.as_ref());
        if evidence {
            let ev = crate::evidence::recheck_bundle_evidence(
                &bundle_label,
                expected_sha,
                live_parse_status,
                kernel_stage_ran,
                recheck_res.as_ref().ok(),
            );
            check_json::push_evidence(&mut rec, ev);
        }
        output.records.push(rec);
    }

    let mut pending_error = None;
    let code = match recheck_res {
        Ok(sum) => {
            if !output.stdout {
                print!("{}", render_recheck_human_result(&bundle_label, &sum));
            }
            tools::check_exit_code(sum.status)
        }
        Err(e) => {
            pending_error = Some(e);
            2
        }
    };
    let exit = output.finish(None, code);
    if let Some(e) = pending_error {
        eprintln!("{}", e.line());
    }
    exit
}

fn cmd_meta_with_registry(
    args: &[String],
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::META) {
        return code;
    }
    let mut spec: Option<PathBuf> = None;
    let mut domain: Option<String> = None;
    let mut frontend_plugin: Option<PathBuf> = None;
    let mut depth: Option<i64> = None;
    let mut auto_steps: Option<i64> = None;
    let mut jobs: Option<i64> = None;
    let mut strict = false;
    let mut verify_mutants_tv = false;
    let mut no_reachability = false;
    let mut check_properties = false;
    let mut obs = None;
    let mut obs_depth = None;
    let mut obs_states = None;
    let mut traceability = false;
    let mut json_out: Option<PathBuf> = None;
    let mut check_liveness_support = false;
    let mut check_reachability = false;
    let mut include_synthetic = false;

    let mut i = 0usize;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--domain" => match take_opt_val(args, &mut i, inline, "--domain") {
                Ok(v) => domain = Some(v.to_string()),
                Err(e) => return e.print_and_exit(),
            },
            "--frontend-plugin" => match take_opt_val(args, &mut i, inline, "--frontend-plugin") {
                Ok(v) => frontend_plugin = Some(PathBuf::from(v)),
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
            "--obs" => match take_opt_val(args, &mut i, inline, flag) {
                Ok(v) => obs = Some(v.to_string()),
                Err(e) => return e.print_and_exit(),
            },
            "--obs-depth" | "--obs-max-states" => match take_opt_i64(args, &mut i, inline, flag) {
                Ok(v) if flag == "--obs-depth" => obs_depth = Some(v),
                Ok(v) => obs_states = Some(v),
                Err(e) => return e.print_and_exit(),
            },
            "--traceability" => traceability = true,
            "--json-out" | "--traceability-json" => {
                match take_opt_val(args, &mut i, inline, "--json-out") {
                    Ok(v) => json_out = Some(PathBuf::from(v)),
                    Err(e) => return e.print_and_exit(),
                }
            }
            "--check-liveness-support" => check_liveness_support = true,
            "--check-reachability" => check_reachability = true,
            "--include-synthetic" => include_synthetic = true,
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

    let report = json_out.as_ref().map(|p| p.to_string_lossy());
    let model = spec_path.to_string_lossy();
    let schema = domain.as_deref().map(options::domain_file);
    let plugin = frontend_plugin.as_ref().map(|p| p.to_string_lossy());
    let inputs: Vec<&str> = [Some(&*model), schema.as_deref(), plugin.as_deref()]
        .into_iter()
        .flatten()
        .collect();
    if let Err(m) = options::keep_inputs(&[("--json-out", report.as_deref())], &inputs) {
        return CliErr::msg(m).print_and_exit();
    }
    let observation = match obs {
        Some(path) => {
            let Some(report) = json_out.as_deref() else {
                return CliErr::msg("--obs requires --json-out PATH").print_and_exit();
            };
            // Resolve symlinks before processing ".." for existing files.
            let resolve = |p: &Path| p.canonicalize().ok().or_else(|| lexical_normalized_abs(p));
            if let (Some(input), Some(output)) = (resolve(Path::new(&path)), resolve(report)) {
                if input == output {
                    return CliErr::msg("--obs and --json-out must use different files").print_and_exit();
                }
            }
            let depth = obs_depth.unwrap_or(8);
            let states = obs_states.unwrap_or(50_000);
            if !(0..=1000).contains(&depth) || !(1..=1_000_000).contains(&states) {
                return CliErr::msg("--obs-depth must be in 0..1000 and --obs-max-states in 1..1000000").print_and_exit();
            }
            Json::Object(vec![
                ("path".into(), Json::Str(path)),
                ("depth".into(), Json::Int(depth)),
                ("max_states".into(), Json::Int(states)),
                ("domain".into(), domain.clone().map(Json::Str).unwrap_or(Json::Null)),
            ])
        }
        None if obs_depth.is_some() || obs_states.is_some() => {
            return CliErr::msg("observation limits require --obs PATH").print_and_exit();
        }
        None => Json::Null,
    };

    if domain.is_some() && frontend_plugin.is_some() {
        return CliErr::msg("--domain and --frontend-plugin cannot be used together")
            .print_and_exit();
    }
    let auto_native_domain = domain.is_none()
        && frontend_plugin.is_none()
        && crate::verified_domain_registry::resolve_verified_domain(
            registry,
            None,
            Some(&spec_path),
        )
        .is_some();
    if domain.is_none() && frontend_plugin.is_none() && !auto_native_domain {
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
        if include_synthetic {
            bad.push("--include-synthetic");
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

    if let Some(ref manifest_path) = frontend_plugin {
        let manifest = match crate::frontend_plugin_stdio::load_manifest(manifest_path) {
            Ok(m) => m,
            Err(err) => return crate::frontend_plugin_stdio::print_plugin_error(&err),
        };
        let cfg = SolverConfig {
            cadical: match find_cadical() {
                Ok(p) => p,
                Err(e) => return e.print_and_exit(),
            },
            kernel: match find_kernel("XIRYU_KERNEL", "xiryu-kernel") {
                Ok(p) => p,
                Err(e) => return e.print_and_exit(),
            },
            threads: jobs.unwrap_or(4).clamp(1, 32) as usize,
            skip_protocol_check: false,
            cancel: None,
            parent_cancel: None,
        };
        let src_name = source_name.unwrap_or_else(|| spec_path.display().to_string());
        let plugin_source_name = tools::printable_str(&spec_path.to_string_lossy());
        match manifest {
            crate::frontend_plugin_stdio::PluginManifest::Tier1 { .. } => {
                let compiled = match crate::frontend_plugin_stdio::compile_tier1_manifest(
                    &manifest,
                    &spec_text,
                    &plugin_source_name,
                ) {
                    Ok(c) => c,
                    Err(err) => return crate::frontend_plugin_stdio::print_plugin_error(&err),
                };
                let mut pvec = vec![
                    (
                        "schema_source".to_string(),
                        Json::Str(compiled.schema_path.to_string_lossy().into_owned()),
                    ),
                    ("spec_text".to_string(), Json::Str(compiled.result.dsl_text.clone())),
                    ("base_dir".to_string(), Json::Null),
                    ("source_name".to_string(), Json::Str(src_name.clone())),
                    ("depth".to_string(), depth.map(Json::Int).unwrap_or(Json::Null)),
                    ("auto_steps".to_string(), auto_steps.map(Json::Int).unwrap_or(Json::Null)),
                    ("jobs".to_string(), jobs.map(Json::Int).unwrap_or(Json::Null)),
                    ("strict".to_string(), Json::Bool(strict)),
                    ("verify_mutants_tv".to_string(), Json::Bool(verify_mutants_tv)),
                    ("no_reachability".to_string(), Json::Bool(no_reachability)),
                    ("check_properties".to_string(), Json::Bool(check_properties)),
                    ("observation".into(), observation),
                    ("traceability".to_string(), Json::Bool(traceability)),
                    ("include_json_report".to_string(), Json::Bool(json_out.is_some())),
                    ("check_liveness_support".to_string(), Json::Bool(check_liveness_support)),
                    ("check_reachability".to_string(), Json::Bool(check_reachability)),
                    ("include_synthetic".to_string(), Json::Bool(include_synthetic)),
                ];
                if let Some(td) = templates_dir_if_present() {
                    pvec.push((
                        "templates_dir".to_string(),
                        Json::Str(td.to_string_lossy().into_owned()),
                    ));
                }
                let (ok, mut resp) = handle_decl_meta(&cfg, &Json::Object(pvec));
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
                    } else if ekind == "annotation" {
                        eprintln!("[xiryu] ANNOTATION ERROR: {msg}");
                        ExitCode::from(2)
                    } else {
                        CliErr::msg(msg).print_and_exit()
                    };
                }
                let origin = compiled.result.origin.clone();
                let base_status = resp
                    .get("logs")
                    .and_then(Json::as_array)
                    .and_then(|logs| {
                        logs.iter()
                            .filter_map(Json::as_str)
                            .find_map(|line| line.strip_prefix("[meta] Base spec: "))
                    })
                    .map(|rest| rest.split(" (").next().unwrap_or(rest).trim().to_string())
                    .filter(|s| !s.is_empty());
                let report_is_null = matches!(resp.get("json_report"), None | Some(Json::Null));
                let base_failed = matches!(base_status.as_deref(), Some(s) if s != "VERIFIED");
                let tier1_no_checks_log = resp
                    .get("logs")
                    .and_then(Json::as_array)
                    .and_then(|logs| {
                        logs.iter()
                            .rev()
                            .filter_map(Json::as_str)
                            .find(|s| s.starts_with("[meta] FAIL: no "))
                            .map(str::to_string)
                    });
                let tier1_no_checks_failed = !base_failed
                    && (tier1_no_checks_log.is_some()
                        || (json_out.is_some() && report_is_null));
                let resp_domain = resp
                    .get("domain")
                    .and_then(Json::as_str)
                    .map(str::to_string)
                    .or_else(|| {
                        resp.get("logs")
                            .and_then(Json::as_array)
                            .and_then(|logs| {
                                logs.iter()
                                    .filter_map(Json::as_str)
                                    .find_map(|line| line.strip_prefix("[meta] Domain: "))
                            })
                            .map(|rest| rest.split(" (").next().unwrap_or(rest).trim().to_string())
                            .filter(|s| !s.is_empty())
                    });
                let tier1_meta_error = if json_out.is_some() && tier1_no_checks_failed {
                    Some(
                        tier1_no_checks_log
                            .or_else(|| {
                                resp.get("logs")
                                    .and_then(Json::as_array)
                                    .and_then(|logs| {
                                        logs.iter()
                                            .rev()
                                            .filter_map(Json::as_str)
                                            .find(|s| s.starts_with("[meta] FAIL: "))
                                            .map(str::to_string)
                                    })
                            })
                            .or_else(|| {
                                resp.get("message")
                                    .and_then(Json::as_str)
                                    .map(str::to_string)
                            })
                            .unwrap_or_else(|| "meta produced no mutants".to_string()),
                    )
                } else {
                    None
                };
                if let Json::Object(ref mut entries) = resp {
                    if let Some((_, Json::Array(logs))) = entries.iter_mut().find(|(k, _)| k == "logs") {
                        logs.push(Json::Str(format!(
                            "[xiryu] Assurance: {}",
                            crate::frontend_plugin_stdio::tier1_assurance_line(&origin)
                        )));
                        logs.push(Json::Str(format!(
                            "[xiryu] Scope: Tier 1 external frontend plugin mutation analysis; unmodeled: {}",
                            crate::frontend_plugin_stdio::tier1_unmodeled_line(
                                "anything not lowered by the external plugin",
                                &origin,
                            )
                        )));
                    }
                    if json_out.is_some() && !entries.iter().any(|(k, _)| k == "json_report") {
                        entries.push(("json_report".to_string(), Json::Null));
                    }
                    if let Some((_, jr)) = entries.iter_mut().find(|(k, _)| k == "json_report") {
                        if json_out.is_some() && report_is_null {
                            let status = base_status.as_deref().unwrap_or("UNKNOWN");
                            let meta_status = if base_failed { "SKIPPED" } else { "FAILED" };
                            let mut obj = vec![
                                ("schema".to_string(), Json::Str("xiryu-meta/v1".to_string())),
                                (
                                    "domain".to_string(),
                                    Json::Str(
                                        resp_domain
                                            .clone()
                                            .unwrap_or_else(|| "frontend_plugin_tier1".to_string()),
                                    ),
                                ),
                                ("source".to_string(), Json::Str(src_name.clone())),
                                ("base_status".to_string(), Json::Str(status.to_string())),
                                ("meta_status".to_string(), Json::Str(meta_status.to_string())),
                            ];
                            if let Some(ref reason) = tier1_meta_error {
                                obj.push(("meta_error".to_string(), Json::Str(reason.clone())));
                            }
                            obj.extend([
                                ("assurance".to_string(), Json::Str("none".to_string())),
                                (
                                    "unmodeled".to_string(),
                                    Json::Str(crate::frontend_plugin_stdio::tier1_unmodeled_line(
                                        "anything not lowered by the external plugin",
                                        &origin,
                                    )),
                                ),
                                (
                                    "frontend_origins".to_string(),
                                    Json::Array(vec![Json::Str(origin.clone())]),
                                ),
                                ("filtered_synthetic".to_string(), Json::Int(0)),
                                ("mutants".to_string(), Json::Array(Vec::new())),
                                ("groups".to_string(), Json::Array(Vec::new())),
                            ]);
                            *jr = Json::Object(obj);
                        } else if json_out.is_some() && tier1_no_checks_failed {
                            if let Json::Object(ref mut fields) = jr {
                                let upsert =
                                    |fields: &mut Vec<(String, Json)>, key: &str, value: Json| {
                                        if let Some((_, existing)) =
                                            fields.iter_mut().find(|(k, _)| k == key)
                                        {
                                            *existing = value;
                                        } else {
                                            fields.push((key.to_string(), value));
                                        }
                                    };
                                upsert(fields, "meta_status", Json::Str("FAILED".to_string()));
                                if let Some(ref reason) = tier1_meta_error {
                                    upsert(fields, "meta_error", Json::Str(reason.clone()));
                                }
                                upsert(fields, "assurance", Json::Str("none".to_string()));
                                upsert(
                                    fields,
                                    "unmodeled",
                                    Json::Str(crate::frontend_plugin_stdio::tier1_unmodeled_line(
                                        "anything not lowered by the external plugin",
                                        &origin,
                                    )),
                                );
                            }
                        }
                        use crate::frontend_plugin_impl::DefaultFrontendPluginEngine;
                        use crate::frontend_plugin_spec::FrontendPluginEngine;
                        if let Err(err) = DefaultFrontendPluginEngine.attach_tier1_evidence(jr, &origin) {
                            return crate::frontend_plugin_stdio::print_plugin_error(&err);
                        }
                    }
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
            crate::frontend_plugin_stdio::PluginManifest::Tier2 { .. } => {
                let mut unsupported = Vec::new();
                if verify_mutants_tv {
                    unsupported.push("--verify-mutants-tv");
                }
                if auto_steps.is_some() {
                    unsupported.push("--auto-steps");
                }
                if strict {
                    unsupported.push("--strict");
                }
                if no_reachability {
                    unsupported.push("--no-reachability");
                }
                if include_synthetic {
                    unsupported.push("--include-synthetic");
                }
                if !unsupported.is_empty() {
                    return CliErr::msg(format!(
                        "{} not supported with Tier 2 --frontend-plugin",
                        unsupported.join(" / ")
                    ))
                    .print_and_exit();
                }
                let loaded = match crate::frontend_plugin_stdio::compile_tier2_manifest(
                    &manifest,
                    &spec_text,
                    &plugin_source_name,
                    crate::tv::TvScope::IncludeTransitions,
                    &cfg,
                ) {
                    Ok(r) => r,
                    Err(err) => return crate::frontend_plugin_stdio::print_plugin_error(&err),
                };
                let generated_source_name = format!("{src_name} (generated .xry)");
                let pvec = vec![
                    ("spec_text".to_string(), Json::Str(loaded.xry_text.clone())),
                    ("base_dir".to_string(), Json::Null),
                    ("source_name".to_string(), Json::Str(generated_source_name)),
                    ("depth".to_string(), depth.map(Json::Int).unwrap_or(Json::Null)),
                    ("check_properties".to_string(), Json::Bool(check_properties)),
                    ("observation".into(), observation),
                    ("traceability".to_string(), Json::Bool(traceability)),
                    ("include_json_report".to_string(), Json::Bool(json_out.is_some())),
                    ("check_liveness_support".to_string(), Json::Bool(check_liveness_support)),
                    ("check_reachability".to_string(), Json::Bool(check_reachability)),
                ];
                let (ok, mut resp) = crate::xry_meta::handle_meta_xry(&cfg, &Json::Object(pvec));
                if !ok {
                    let msg = resp
                        .get("message")
                        .and_then(Json::as_str)
                        .unwrap_or("meta failed");
                    return CliErr::msg(msg).print_and_exit();
                }
                let dname = loaded.domain_name.clone();
                let tv_obls = loaded.tv_obligations;
                let base_status = resp
                    .get("logs")
                    .and_then(Json::as_array)
                    .and_then(|logs| logs.first())
                    .and_then(Json::as_str)
                    .and_then(|line| line.strip_prefix("[meta] Base spec: "))
                    .map(str::to_string);
                let ok_meta = resp.get("ok").and_then(Json::as_bool).unwrap_or(false);
                let report_is_null = matches!(resp.get("json_report"), None | Some(Json::Null));
                let meta_no_checks_log = resp
                    .get("logs")
                    .and_then(Json::as_array)
                    .and_then(|logs| {
                        logs.iter()
                            .rev()
                            .filter_map(Json::as_str)
                            .find(|s| s.starts_with("[meta] FAIL: no "))
                    })
                    .map(str::to_string);
                let base_failed = matches!(base_status.as_deref(), Some(s) if s != "VERIFIED");
                let meta_no_checks_failed = !base_failed
                    && !ok_meta
                    && (meta_no_checks_log.is_some() || (json_out.is_some() && report_is_null));
                let meta_failure_reason = if meta_no_checks_failed {
                    Some(
                        meta_no_checks_log
                            .or_else(|| {
                                resp.get("logs")
                                    .and_then(Json::as_array)
                                    .and_then(|logs| {
                                        logs.iter()
                                            .rev()
                                            .filter_map(Json::as_str)
                                            .find(|s| !s.trim().is_empty())
                                            .map(str::to_string)
                                    })
                            })
                            .or_else(|| {
                                resp.get("message")
                                    .and_then(Json::as_str)
                                    .map(str::to_string)
                            })
                            .unwrap_or_else(|| "meta produced no mutants".to_string()),
                    )
                } else {
                    None
                };
                let assurance_level = if base_failed || meta_no_checks_failed {
                    crate::verified_domain_spec::Tier2Assurance::None
                } else {
                    crate::verified_domain_spec::Tier2Assurance::NativeDomainTv
                };
                let unmodeled_line = crate::frontend_plugin_stdio::tier2_plugin_unmodeled_line(
                    "per-mutant Path B semantics re-validation",
                    &dname,
                );
                if let Json::Object(ref mut entries) = resp {
                    if let Some((_, Json::Array(logs))) = entries.iter_mut().find(|(k, _)| k == "logs") {
                        logs.push(Json::Str(format!(
                            "[xiryu] Assurance: {}",
                            crate::frontend_plugin_stdio::tier2_plugin_assurance_line(
                                &dname,
                                assurance_level,
                            )
                        )));
                        let scope_line = if base_failed {
                            let status = base_status.as_deref().unwrap_or("UNKNOWN");
                            format!(
                                "[xiryu] Scope: Tier 2 external plugin base model passed 1-step DRAT TV ({tv_obls} obligations); mutation analysis skipped (base spec is {status}); unmodeled: {unmodeled_line}"
                            )
                        } else if let Some(ref reason) = meta_failure_reason {
                            let failure_phrase = if reason.contains("no checks executed") {
                                "mutation audit failed without executing checks"
                            } else {
                                "mutation audit failed without generating mutants"
                            };
                            format!(
                                "[xiryu] Scope: Tier 2 external plugin base model passed 1-step DRAT TV ({tv_obls} obligations); {failure_phrase} ({reason}); unmodeled: {unmodeled_line}"
                            )
                        } else {
                            format!(
                                "[xiryu] Scope: Tier 2 external plugin base model passed 1-step DRAT TV ({tv_obls} obligations); mutants run on lowered .xry without per-mutant Path B TV; unmodeled: {unmodeled_line}"
                            )
                        };
                        logs.push(Json::Str(scope_line));
                    }
                    if let Some((_, jr)) = entries.iter_mut().find(|(k, _)| k == "json_report") {
                        let upsert = |fields: &mut Vec<(String, Json)>, key: &str, value: Json| {
                            if let Some((_, existing)) = fields.iter_mut().find(|(k, _)| k == key) {
                                *existing = value;
                            } else {
                                fields.push((key.to_string(), value));
                            }
                        };
                        if json_out.is_some() && matches!(jr, Json::Null) {
                            let status = base_status.as_deref().unwrap_or("UNKNOWN");
                            let meta_status = if base_failed { "SKIPPED" } else { "FAILED" };
                            let mut obj = vec![
                                ("schema".to_string(), Json::Str("xiryu-meta/v1".to_string())),
                                ("domain".to_string(), Json::Str(dname.clone())),
                                ("source".to_string(), Json::Str(src_name)),
                                ("base_status".to_string(), Json::Str(status.to_string())),
                                ("meta_status".to_string(), Json::Str(meta_status.to_string())),
                            ];
                            if let Some(ref reason) = meta_failure_reason {
                                obj.push(("meta_error".to_string(), Json::Str(reason.clone())));
                            }
                            obj.extend([
                                (
                                    "assurance".to_string(),
                                    Json::Str(assurance_level.tag().to_string()),
                                ),
                                ("unmodeled".to_string(), Json::Str(unmodeled_line.clone())),
                                ("filtered_synthetic".to_string(), Json::Int(0)),
                                ("mutants".to_string(), Json::Array(Vec::new())),
                                ("groups".to_string(), Json::Array(Vec::new())),
                            ]);
                            *jr = Json::Object(obj);
                        } else if meta_no_checks_failed {
                            if let Json::Object(ref mut fields) = jr {
                                if !fields.iter().any(|(k, _)| k == "base_status") {
                                    fields.push((
                                        "base_status".to_string(),
                                        Json::Str(
                                            base_status.as_deref().unwrap_or("VERIFIED").to_string(),
                                        ),
                                    ));
                                }
                                upsert(fields, "meta_status", Json::Str("FAILED".to_string()));
                                if let Some(ref reason) = meta_failure_reason {
                                    upsert(fields, "meta_error", Json::Str(reason.clone()));
                                }
                                upsert(
                                    fields,
                                    "assurance",
                                    Json::Str(assurance_level.tag().to_string()),
                                );
                                upsert(fields, "unmodeled", Json::Str(unmodeled_line.clone()));
                            }
                        } else if json_out.is_some() && !base_failed && !meta_no_checks_failed {
                            if let Json::Object(ref mut fields) = jr {
                                upsert(
                                    fields,
                                    "assurance",
                                    Json::Str(assurance_level.tag().to_string()),
                                );
                                upsert(fields, "unmodeled", Json::Str(unmodeled_line.clone()));
                                upsert(
                                    fields,
                                    "tv_scope",
                                    Json::Str("base_model_only".to_string()),
                                );
                            }
                        }
                        use crate::frontend_plugin_impl::DefaultFrontendPluginEngine;
                        use crate::frontend_plugin_spec::FrontendPluginEngine;
                        if let Err(err) = DefaultFrontendPluginEngine.attach_tier2_evidence(
                            jr,
                            &dname,
                            assurance_level,
                            tv_obls,
                        ) {
                            return crate::frontend_plugin_stdio::print_plugin_error(&err);
                        }
                    }
                }
                if let Err(m) = write_report_then_logs(&resp, json_out.as_deref()) {
                    return CliErr::msg(m).print_and_exit();
                }
                let code = match base_status.as_deref() {
                    Some(status) if status != "VERIFIED" => tools::check_exit_code(status) as u8,
                    _ => if ok_meta { 0 } else { 1 },
                };
                return ExitCode::from(code);
            }
        }
    }
    if let Some(vdom) = crate::verified_domain_registry::resolve_verified_domain(
        registry,
        domain.as_deref(),
        Some(&spec_path),
    ) {
        let mut unsupported = Vec::new();
        if depth.is_some() {
            unsupported.push("--depth");
        }
        if auto_steps.is_some() {
            unsupported.push("--auto-steps");
        }
        if strict {
            unsupported.push("--strict");
        }
        if verify_mutants_tv {
            unsupported.push("--verify-mutants-tv");
        }
        if no_reachability {
            unsupported.push("--no-reachability");
        }
        if check_properties {
            unsupported.push("--check-properties");
        }
        if !matches!(observation, Json::Null) {
            unsupported.push("--obs");
        }
        if traceability {
            unsupported.push("--traceability");
        }
        if check_liveness_support {
            unsupported.push("--check-liveness-support");
        }
        if check_reachability {
            unsupported.push("--check-reachability");
        }
        if !unsupported.is_empty() {
            return CliErr::msg(format!(
                "{} not supported with native domain {:?}",
                unsupported.join(" / "),
                vdom.name()
            ))
            .print_and_exit();
        }
        let cfg = SolverConfig {
            cadical: match find_cadical() {
                Ok(p) => p,
                Err(e) => return e.print_and_exit(),
            },
            kernel: match find_kernel("XIRYU_KERNEL", "xiryu-kernel") {
                Ok(p) => p,
                Err(e) => return e.print_and_exit(),
            },
            threads: jobs.unwrap_or(4).clamp(1, 32) as usize,
            skip_protocol_check: false,
            cancel: None,
            parent_cancel: None,
        };
        let src_name = source_name.unwrap_or_else(|| spec_path.display().to_string());
        let (ok, resp) = crate::decl_meta::handle_verified_domain_meta(
            &cfg,
            registry,
            vdom.name(),
            &spec_text,
            &src_name,
            include_synthetic,
            json_out.is_some(),
        );
        if !ok {
            let msg = resp
                .get("message")
                .and_then(Json::as_str)
                .unwrap_or("native domain meta failed");
            let code = resp
                .get("exit_code")
                .and_then(Json::as_i64)
                .unwrap_or(2)
                .clamp(0, 255) as u8;
            eprintln!("[xiryu] ERROR: {msg}");
            return ExitCode::from(code);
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
            ("observation".into(), observation),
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
            (
                "include_synthetic".to_string(),
                Json::Bool(include_synthetic),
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
            } else if ekind == "annotation" {
                eprintln!("[xiryu] ANNOTATION ERROR: {msg}");
                ExitCode::from(2)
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
        threads: std::thread::available_parallelism().map_or(1, |n| n.get().min(16)),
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
        ("observation".into(), observation),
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
    if let Err(m) = options::keep_files(&[("-o", Some(&out_path.to_string_lossy()))], &[&req.to_string_lossy()]) {
        return CliErr::msg(m).print_and_exit();
    }
    match run_forge(&req, &out_path, &llm_cmd) {
        Ok(code) => ExitCode::from(code.clamp(0, 255) as u8),
        Err(e) => e.print_and_exit(),
    }
}

fn cmd_prove_with_registry(
    args: &[String],
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::PROVE) {
        return code;
    }
    let mut proof_path: Option<PathBuf> = None;
    let mut bridge_kind: Option<&'static str> = None;
    let mut pair: Option<(String, String)> = None;
    let mut domain: Option<String> = None;
    let mut frontend_plugin: Option<PathBuf> = None;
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
            "--frontend-plugin" => match take_opt_val(args, &mut i, inline, "--frontend-plugin") {
                Ok(v) => frontend_plugin = Some(PathBuf::from(v)),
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

    if let Some(ref manifest_path) = frontend_plugin {
        let err = crate::frontend_plugin_stdio::reject_prove_for_plugin(manifest_path);
        return crate::frontend_plugin_stdio::print_plugin_error(&err);
    }
    if let Some(ref dom_name) = domain {
        if crate::verified_domain_registry::resolve_verified_domain(
            registry,
            Some(dom_name),
            None,
        )
        .is_some()
        {
            if let Err(err) = crate::verified_domain_registry::reject_prove_for_verified_domain(
                registry,
                dom_name,
            ) {
                return crate::verified_domain_registry::print_verified_domain_error(&err);
            }
        }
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
        threads: std::thread::available_parallelism().map_or(1, |n| n.get().min(16)),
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
    if crate::solver::is_interrupted() {
        return ExitCode::from(130);
    }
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
    let emitted = emit_xry.as_ref().map(|p| p.to_string_lossy());
    let model = specs[0].to_string_lossy();
    if let Err(m) = options::keep_inputs(&[("--emit-xry", emitted.as_deref())], &[&*model, &options::domain_file(&dom)]) {
        return CliErr::msg(m).print_and_exit();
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
        false,
        check_json::Output::default(),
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
            "argument format: invalid choice: {fmt:?} (choose from 'auto', 'aws_iam', 'compose', 'k8s', 'k8s_rbac', 'openapi', 'terraform')"
        ))
        .print_and_exit();
    }
    if max_replicas < 1 {
        return CliErr::msg(format!("--max-replicas must be >= 1, got {max_replicas}"))
            .print_and_exit();
    }

    let output = out_path.as_ref().map(|p| p.to_string_lossy());
    if let Err(m) = options::keep_files(&[("-o", output.as_deref())], &[&input]) {
        return CliErr::msg(m).print_and_exit();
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

    let output = out_path.as_ref().map(|p| p.to_string_lossy());
    let mut read = inputs.clone();
    read.extend(releases_path.as_ref().map(|p| p.to_string_lossy().into_owned()));
    // A directory stands for its .sql files.
    for entry in inputs.iter().filter_map(|i| fs::read_dir(i).ok()).flatten().flatten() {
        let name = entry.path().to_string_lossy().into_owned();
        if name.to_ascii_lowercase().ends_with(".sql") {
            read.push(name);
        }
    }
    if let Err(m) = options::keep_files(&[("-o", output.as_deref())], &read.iter().map(String::as_str).collect::<Vec<_>>()) {
        return CliErr::msg(m).print_and_exit();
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
    use crate::audit_spec::{AuditEngine as _, DEFAULT_TOP_HELP_GROUPS};
    let text = crate::audit_impl::DefaultAuditEngine
        .format_grouped_top_help(&DEFAULT_TOP_HELP_GROUPS)
        .unwrap_or_else(|_| {
            format!(
                "{}\n\n{}\n",
                crate::audit_spec::TOP_HELP_USAGE,
                crate::audit_spec::TOP_HELP_TAGLINE
            )
        });
    print!("{text}");
}

fn print_top_help_err() {
    eprintln!("{}", crate::audit_spec::TOP_HELP_USAGE);
}

pub fn run_xiryu_cli() -> ExitCode {
    // `env::args()` panics (exit 101) on a non-UTF-8 argument; fail closed with a usage error instead.
    let mut raw_args: Vec<String> = Vec::new();
    for a in env::args_os().skip(1) {
        match a.into_string() {
            Ok(s) => raw_args.push(s),
            Err(bad) => {
                eprintln!(
                    "[xiryu] ERROR: argument {bad:?} is not valid UTF-8; the native binary accepts UTF-8 arguments only (python3 xiryu-forge/delegate.py accepts it)"
                );
                return ExitCode::from(2);
            }
        }
    }
    run_xiryu_args(&raw_args)
}

pub fn run_xiryu_args(raw_args: &[String]) -> ExitCode {
    run_xiryu_args_with_registry(
        raw_args,
        &crate::verified_domain_registry::default_verified_domain_registry(),
    )
}

/// Entrypoint accepting a custom [`DefaultVerifiedDomainRegistry`] so host crates and
/// integration tests can exercise Tier 2 `VerifiedDomain` plugins across all 8 supported
/// commands and confirm `prove --domain` rejection (Issue #423).
pub fn run_xiryu_args_with_registry(
    raw_args: &[String],
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> ExitCode {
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
        "check" => cmd_check_with_registry(&raw_args[1..], raw_args, registry),
        "meta" => cmd_meta_with_registry(&raw_args[1..], registry),
        "forge" => cmd_forge(&raw_args[1..]),
        "prove" => cmd_prove_with_registry(&raw_args[1..], registry),
        "compose" => composition::run(&raw_args[1..]),
        "diff" => diff::cmd_diff_with_registry(&raw_args[1..], registry),
        "capability" => capability::cmd_capability_with_registry(&raw_args[1..], registry),
        "ambiguity" => ambiguity::cmd_ambiguity_with_registry(&raw_args[1..], registry),
        "judgment" => judgment::cmd_judgment(&raw_args[1..]),
        "refine" => refine_cmd::cmd_refine_with_registry(&raw_args[1..], registry),
        "structure" => structure_audit::cmd_structure_with_registry(&raw_args[1..], registry),
        // `trace check` (Issue #137 P4b), serial `trace refine` (Issue #457 Step 1), and `trace attest`
        // (Issue #457 Step 2) are native, also as `trace -- check` / `trace -- refine` / `trace -- attest`
        // (argparse drops that `--` before the subcommand). `trace refine --concurrent` and every other
        // `trace` line (help, missing or unknown subcommand, options before it) go to the Python checkout
        // with the original argv.
        "trace" if raw_args.get(1).map(String::as_str) == Some("check") => trace_cmd::cmd_trace_check(&raw_args[2..]),
        "trace"
            if raw_args.get(1).map(String::as_str) == Some("--")
                && raw_args.get(2).map(String::as_str) == Some("check") =>
        {
            trace_cmd::cmd_trace_check(&raw_args[3..])
        }
        "trace" if raw_args.get(1).map(String::as_str) == Some("refine") => {
            trace_cmd::cmd_trace_refine(raw_args, &raw_args[2..])
        }
        "trace"
            if raw_args.get(1).map(String::as_str) == Some("--")
                && raw_args.get(2).map(String::as_str) == Some("refine") =>
        {
            trace_cmd::cmd_trace_refine(raw_args, &raw_args[3..])
        }
        "trace" if raw_args.get(1).map(String::as_str) == Some("attest") => {
            trace_cmd::cmd_trace_attest(&raw_args[2..])
        }
        "trace"
            if raw_args.get(1).map(String::as_str) == Some("--")
                && raw_args.get(2).map(String::as_str) == Some("attest") =>
        {
            trace_cmd::cmd_trace_attest(&raw_args[3..])
        }
        "guard" => guard::run(raw_args),
        "contract" => contract::run(&raw_args[1..]),
        "conformance" => conformance_cmd::cmd_conformance_with_registry(&raw_args[1..], registry),
        "distinguish" => distinguish_cmd::cmd_distinguish(&raw_args[1..]),
        "test" => match raw_args.get(1).map(String::as_str) {
            Some("plan") => test_plan::cmd_plan(&raw_args[2..]),
            Some("triage") => test_triage::cmd_triage(&raw_args[2..]),
            Some("diagnose") => test_diagnose::cmd_diagnose(&raw_args[2..]),
            Some("rank") => test_rank::cmd_rank(&raw_args[2..]),
            Some("source" | "mutate") => delegate_to_python(raw_args, "`xiryu test`"),
            Some("-h" | "--help") => {
                println!("{}", help_scan::TEST_USAGE);
                ExitCode::SUCCESS
            }
            tool => {
                let problem = tool.map_or("a tool is required".into(), |t| format!("invalid choice {}", crate::py_text::py_repr(t)));
                eprintln!("{}\n[xiryu] ERROR: test: {problem}", help_scan::TEST_USAGE);
                ExitCode::from(2)
            }
        },
        "trace" => {
            if let Err(m) = trace_cmd::keep_inputs(&raw_args[1..]) {
                return CliErr::msg(m).print_and_exit();
            }
            delegate_to_python(raw_args, "`xiryu trace`")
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
