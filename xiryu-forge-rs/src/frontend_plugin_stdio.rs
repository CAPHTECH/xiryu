//! Real stdio adapter and host wiring helpers for the zero-dependency
//! `xiryu-frontend/v1` external DSFL plugin protocol (Issue #426).
//!
//! Zero external crate dependencies. Reuses `std::process::Command`,
//! `xiryu_decl_ir::toml::parse_toml`, `crate::solver::TempDirGuard`,
//! `crate::ending`, `crate::frontend_plugin_impl::DefaultFrontendPluginEngine`,
//! and `crate::frontend_plugin_spec`.
//!
//! Plugins run **unsandboxed**; every subprocess spawn emits the sanitized
//! warning line from [`FrontendPluginEngine::unsandboxed_warning`] to stderr.

use std::collections::HashMap;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitCode, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use xiryu_decl_ir::schema::load_declarative_schema_from_source;
use xiryu_decl_ir::toml::{parse_toml, TomlVal};
use xiryu_decl_ir::{DeclErrorKind, DeclarativeSchema};

use crate::cnf::{Mode, Val};
use crate::decl::DEFAULT_EXPLICIT_MAX_STATES;
use crate::evidence::{self, DeclTvEvidence};
use crate::frontend_plugin_impl::DefaultFrontendPluginEngine;
use crate::frontend_plugin_spec::{
    FrontendPluginEngine, FrontendPluginError, PluginCommand, PluginLimits, PluginRole,
    PluginRunner, PluginRunnerOutput, Tier1PluginConfig, Tier1PluginResult, Tier2PluginConfig,
    Tier2PluginResult, DEFAULT_MAX_DIAGNOSTIC_CHARS, FRONTEND_PLUGIN_PROTOCOL,
};
use crate::json::Json;
use crate::meta_common::printable;
use crate::solver::{SolverConfig, TempDirGuard};
use crate::tv::TvScope;
use crate::verify::{verify_spec, VerifyOutput};

const REAP_TIMEOUT: Duration = Duration::from_secs(5);
const DRAIN_GRACE: Duration = Duration::from_millis(500);

/// Parsed `xiryu-frontend/v1` plugin manifest loaded from a TOML file.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PluginManifest {
    Tier1 {
        config: Tier1PluginConfig,
        manifest_dir: Option<PathBuf>,
    },
    Tier2 {
        config: Tier2PluginConfig,
        manifest_dir: Option<PathBuf>,
    },
}

impl PluginManifest {
    pub fn manifest_dir(&self) -> Option<&Path> {
        match self {
            PluginManifest::Tier1 { manifest_dir, .. }
            | PluginManifest::Tier2 { manifest_dir, .. } => manifest_dir.as_deref(),
        }
    }

    pub fn is_tier2(&self) -> bool {
        matches!(self, PluginManifest::Tier2 { .. })
    }

    pub fn mode_label(&self) -> &'static str {
        match self {
            PluginManifest::Tier1 { .. } => "tier1",
            PluginManifest::Tier2 { .. } => "tier2",
        }
    }
}

fn absolute_dir(dir: &Path) -> PathBuf {
    if dir.is_absolute() {
        return dir.to_path_buf();
    }
    match std::env::current_dir() {
        Ok(cwd) if dir == Path::new(".") || dir.as_os_str().is_empty() => cwd,
        Ok(cwd) => cwd.join(dir),
        Err(_) => dir.to_path_buf(),
    }
}

fn manifest_dir_of(path: &Path) -> Option<PathBuf> {
    let parent = path.parent()?;
    let dir = if parent.as_os_str().is_empty() {
        Path::new(".")
    } else {
        parent
    };
    Some(absolute_dir(dir))
}

fn require_string_array(
    table: &TomlVal,
    key: &str,
    ctx: &str,
) -> Result<Vec<String>, FrontendPluginError> {
    let Some(val) = table.get(key) else {
        return Err(FrontendPluginError::InvalidConfig {
            detail: format!("{ctx}: missing required `{key}` array"),
        });
    };
    let Some(items) = val.as_array() else {
        return Err(FrontendPluginError::InvalidConfig {
            detail: format!("{ctx}: `{key}` must be an array of non-empty strings"),
        });
    };
    if items.is_empty() {
        return Err(FrontendPluginError::InvalidConfig {
            detail: format!("{ctx}: `{key}` must not be empty"),
        });
    }
    let mut out = Vec::with_capacity(items.len());
    for item in items {
        let Some(s) = item.as_str() else {
            return Err(FrontendPluginError::InvalidConfig {
                detail: format!("{ctx}: `{key}` entries must be strings"),
            });
        };
        if s.is_empty() {
            return Err(FrontendPluginError::InvalidConfig {
                detail: format!("{ctx}: `{key}` entries must be non-empty"),
            });
        }
        out.push(s.to_string());
    }
    Ok(out)
}

fn parse_pos_u64(table: &TomlVal, key: &str) -> Result<Option<u64>, FrontendPluginError> {
    let Some(val) = table.get(key) else {
        return Ok(None);
    };
    let Some(n) = val.as_int() else {
        return Err(FrontendPluginError::InvalidConfig {
            detail: format!("plugin manifest [limits].{key} must be a positive integer"),
        });
    };
    if n <= 0 {
        return Err(FrontendPluginError::InvalidConfig {
            detail: format!("plugin manifest [limits].{key} must be > 0 (got {n})"),
        });
    }
    Ok(Some(n as u64))
}

fn parse_pos_usize(table: &TomlVal, key: &str) -> Result<Option<usize>, FrontendPluginError> {
    let Some(n) = parse_pos_u64(table, key)? else {
        return Ok(None);
    };
    let v = usize::try_from(n).map_err(|_| FrontendPluginError::InvalidConfig {
        detail: format!("plugin manifest [limits].{key} overflows platform usize"),
    })?;
    Ok(Some(v))
}

fn reject_unknown_keys(
    table: &TomlVal,
    allowed: &[&str],
    ctx: &str,
) -> Result<(), FrontendPluginError> {
    let Some(entries) = table.as_table() else {
        return Err(FrontendPluginError::InvalidConfig {
            detail: format!("{ctx} must be a TOML table"),
        });
    };
    for (k, _) in entries {
        if !allowed.contains(&k.as_str()) {
            return Err(FrontendPluginError::InvalidConfig {
                detail: format!("{ctx}: unknown key `{}`", printable(k)),
            });
        }
    }
    Ok(())
}

/// Load and strictly validate a `xiryu-frontend/v1` TOML manifest file.
pub fn load_manifest(path: &Path) -> Result<PluginManifest, FrontendPluginError> {
    let raw = std::fs::read_to_string(path).map_err(|e| FrontendPluginError::InvalidConfig {
        detail: format!(
            "cannot read plugin manifest {}: {}",
            printable(&path.to_string_lossy()),
            printable(&e.to_string())
        ),
    })?;
    let doc = parse_toml(&raw).map_err(|e| FrontendPluginError::InvalidConfig {
        detail: format!(
            "invalid TOML in plugin manifest {}: {}",
            printable(&path.to_string_lossy()),
            printable(&e.msg)
        ),
    })?;
    reject_unknown_keys(&doc, &["plugin", "limits"], "plugin manifest")?;

    let plugin_tbl = doc
        .get("plugin")
        .ok_or_else(|| FrontendPluginError::InvalidConfig {
            detail: "plugin manifest missing required [plugin] table".to_string(),
        })?;

    let protocol = plugin_tbl
        .get("protocol")
        .and_then(TomlVal::as_str)
        .ok_or_else(|| FrontendPluginError::InvalidConfig {
            detail: "plugin manifest [plugin].protocol must be a string".to_string(),
        })?;
    if protocol != FRONTEND_PLUGIN_PROTOCOL {
        return Err(FrontendPluginError::InvalidConfig {
            detail: format!(
                "plugin manifest [plugin].protocol expected {:?}, got {:?}",
                FRONTEND_PLUGIN_PROTOCOL,
                printable(protocol)
            ),
        });
    }

    let mode = plugin_tbl
        .get("mode")
        .and_then(TomlVal::as_str)
        .ok_or_else(|| FrontendPluginError::InvalidConfig {
            detail: "plugin manifest [plugin].mode must be \"tier1\" or \"tier2\"".to_string(),
        })?;

    let mut limits = PluginLimits::default();
    if let Some(lim_tbl) = doc.get("limits") {
        reject_unknown_keys(
            lim_tbl,
            &[
                "timeout_ms",
                "max_stdout_bytes",
                "max_stderr_bytes",
                "max_json_depth",
                "max_json_nodes",
                "max_diagnostic_chars",
            ],
            "plugin manifest [limits]",
        )?;
        if let Some(v) = parse_pos_u64(lim_tbl, "timeout_ms")? {
            limits.timeout_ms = v;
        }
        if let Some(v) = parse_pos_usize(lim_tbl, "max_stdout_bytes")? {
            limits.max_stdout_bytes = v;
        }
        if let Some(v) = parse_pos_usize(lim_tbl, "max_stderr_bytes")? {
            limits.max_stderr_bytes = v;
        }
        if let Some(v) = parse_pos_usize(lim_tbl, "max_json_depth")? {
            limits.max_json_depth = v;
        }
        if let Some(v) = parse_pos_usize(lim_tbl, "max_json_nodes")? {
            limits.max_json_nodes = v;
        }
        if let Some(v) = parse_pos_usize(lim_tbl, "max_diagnostic_chars")? {
            limits.max_diagnostic_chars = v;
        }
    }

    let manifest_dir = manifest_dir_of(path);
    match mode {
        "tier1" => {
            reject_unknown_keys(
                plugin_tbl,
                &["protocol", "mode", "command"],
                "plugin manifest [plugin] (tier1)",
            )?;
            let argv = require_string_array(plugin_tbl, "command", "[plugin]")?;
            Ok(PluginManifest::Tier1 {
                config: Tier1PluginConfig {
                    command: PluginCommand { argv },
                    limits,
                },
                manifest_dir,
            })
        }
        "tier2" => {
            reject_unknown_keys(
                plugin_tbl,
                &["protocol", "mode", "domain", "translator", "reference"],
                "plugin manifest [plugin] (tier2)",
            )?;
            let domain_name = plugin_tbl
                .get("domain")
                .and_then(TomlVal::as_str)
                .filter(|s| !s.is_empty())
                .ok_or_else(|| FrontendPluginError::InvalidConfig {
                    detail: "plugin manifest [plugin].domain must be a non-empty string"
                        .to_string(),
                })?
                .to_string();
            let translator_argv = require_string_array(plugin_tbl, "translator", "[plugin]")?;
            let reference_argv = require_string_array(plugin_tbl, "reference", "[plugin]")?;
            if translator_argv == reference_argv {
                return Err(FrontendPluginError::InvalidConfig {
                    detail: "tier2 translator and reference commands must have distinct argv lists"
                        .to_string(),
                });
            }
            Ok(PluginManifest::Tier2 {
                config: Tier2PluginConfig {
                    domain_name,
                    translator: PluginCommand {
                        argv: translator_argv,
                    },
                    reference: PluginCommand {
                        argv: reference_argv,
                    },
                    limits,
                },
                manifest_dir,
            })
        }
        other => Err(FrontendPluginError::InvalidConfig {
            detail: format!(
                "plugin manifest [plugin].mode expected \"tier1\" or \"tier2\", got {:?}",
                printable(other)
            ),
        }),
    }
}

/// Real stdio implementation of [`PluginRunner`] (`[Q10]`, `[Q11]`).
#[derive(Debug, Clone)]
pub struct StdioPluginRunner {
    working_dir: Option<PathBuf>,
    emit_warnings_to_stderr: bool,
}

impl StdioPluginRunner {
    /// Create a runner that emits the unsandboxed warning to stderr before every spawn.
    pub fn new(working_dir: Option<PathBuf>) -> Self {
        Self {
            working_dir,
            emit_warnings_to_stderr: true,
        }
    }

    /// Create a runner that suppresses automatic stderr warning emission (for callers that
    /// capture and emit `result.warnings` themselves).
    pub fn silent(working_dir: Option<PathBuf>) -> Self {
        Self {
            working_dir,
            emit_warnings_to_stderr: false,
        }
    }
}

fn resolve_program(argv0: &str, working_dir: Option<&Path>) -> PathBuf {
    let p = Path::new(argv0);
    if p.is_relative() && (argv0.contains('/') || argv0.contains('\\')) {
        if let Some(dir) = working_dir {
            let base = absolute_dir(dir);
            let rel = p.strip_prefix("./").unwrap_or(p);
            return base.join(rel);
        }
    }
    p.to_path_buf()
}

fn spawn_bounded_reader(
    mut stream: impl Read + Send + 'static,
    max_bytes: usize,
    truncated: Arc<AtomicBool>,
    buf: Arc<Mutex<Vec<u8>>>,
    read_err: Arc<Mutex<Option<String>>>,
) -> std::thread::JoinHandle<()> {
    std::thread::spawn(move || {
        let mut chunk = [0u8; 16384];
        let mut total = 0usize;
        loop {
            match stream.read(&mut chunk) {
                Ok(0) => break,
                Ok(n) => {
                    let remaining = max_bytes.saturating_sub(total);
                    if n > remaining {
                        if remaining > 0 {
                            if let Ok(mut b) = buf.lock() {
                                b.extend_from_slice(&chunk[..remaining]);
                            }
                        }
                        truncated.store(true, Ordering::Release);
                        break;
                    }
                    if let Ok(mut b) = buf.lock() {
                        b.extend_from_slice(&chunk[..n]);
                    }
                    total += n;
                }
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(e) => {
                    let msg = e.to_string();
                    if let Ok(mut slot) = read_err.lock() {
                        if slot.is_none() {
                            *slot = Some(msg);
                        }
                    }
                    break;
                }
            }
        }
    })
}

fn wait_reap(child: &mut Child, limit: Duration) -> Option<std::process::ExitStatus> {
    let end = Instant::now() + limit;
    let mut pause = Duration::from_micros(200);
    loop {
        match child.try_wait() {
            Ok(Some(st)) => return Some(st),
            Ok(None) if Instant::now() < end => std::thread::sleep(pause),
            _ => return None,
        }
        pause = (pause * 2).min(Duration::from_millis(10));
    }
}

fn wait_thread_bounded(handle: std::thread::JoinHandle<()>, limit: Duration) -> Option<std::thread::JoinHandle<()>> {
    let end = Instant::now() + limit;
    let mut pause = Duration::from_micros(200);
    while !handle.is_finished() && Instant::now() < end {
        std::thread::sleep(pause);
        pause = (pause * 2).min(Duration::from_millis(5));
    }
    if handle.is_finished() {
        let _ = handle.join();
        None
    } else {
        Some(handle)
    }
}

impl PluginRunner for StdioPluginRunner {
    fn run(
        &mut self,
        role: PluginRole,
        cmd_desc: &PluginCommand,
        request_json: &str,
        limits: &PluginLimits,
    ) -> Result<PluginRunnerOutput, FrontendPluginError> {
        if cmd_desc.argv.is_empty() || cmd_desc.argv[0].is_empty() {
            return Err(FrontendPluginError::InvalidConfig {
                detail: format!("{} command argv must be non-empty", role.as_str()),
            });
        }
        if crate::ending::signal() != 0 {
            return Err(FrontendPluginError::Io {
                detail: "terminated by signal before plugin launch".to_string(),
            });
        }

        if self.emit_warnings_to_stderr {
            let warn = DefaultFrontendPluginEngine.unsandboxed_warning_with_limit(
                role,
                &cmd_desc.argv,
                limits.max_diagnostic_chars,
            );
            let _ = writeln!(std::io::stderr(), "{warn}");
        }

        let files = TempDirGuard::new().map_err(|e| FrontendPluginError::Io {
            detail: printable(e.message()),
        })?;
        let program = resolve_program(&cmd_desc.argv[0], self.working_dir.as_deref());
        let mut cmd = Command::new(&program);
        cmd.args(&cmd_desc.argv[1..])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .env("TMPDIR", files.path());
        if cfg!(windows) {
            cmd.env("TEMP", files.path()).env("TMP", files.path());
        }
        if let Some(dir) = &self.working_dir {
            cmd.current_dir(dir);
        }
        group::separate(&mut cmd);

        let started =
            crate::ending::while_starting(|| cmd.spawn().map(|p| (group::tie(&p), p)));
        let (mut tie, mut child) = started.map_err(|e| FrontendPluginError::Io {
            detail: format!(
                "cannot start {} plugin {}: {}",
                role.as_str(),
                printable(&cmd_desc.argv[0]),
                printable(&e.to_string())
            ),
        })?;

        let (Some(mut stdin), Some(stdout), Some(stderr)) = (
            child.stdin.take(),
            child.stdout.take(),
            child.stderr.take(),
        ) else {
            group::kill(&mut child, &mut tie);
            let _ = wait_reap(&mut child, REAP_TIMEOUT);
            group::release();
            return Err(FrontendPluginError::Io {
                detail: "internal error: plugin subprocess has no stdio pipes".to_string(),
            });
        };

        let req_bytes = request_json.as_bytes().to_vec();
        let write_result: Arc<Mutex<Option<Result<(), String>>>> = Arc::new(Mutex::new(None));
        let write_result_tx = Arc::clone(&write_result);
        let writer_handle = std::thread::spawn(move || {
            let res = stdin
                .write_all(&req_bytes)
                .and_then(|()| stdin.flush())
                .map_err(|e| e.to_string());
            drop(stdin);
            if let Ok(mut slot) = write_result_tx.lock() {
                *slot = Some(res);
            }
        });

        let stdout_buf = Arc::new(Mutex::new(Vec::new()));
        let stderr_buf = Arc::new(Mutex::new(Vec::new()));
        let stdout_trunc = Arc::new(AtomicBool::new(false));
        let stderr_trunc = Arc::new(AtomicBool::new(false));
        let stdout_read_err = Arc::new(Mutex::new(None));
        let stderr_read_err = Arc::new(Mutex::new(None));

        let out_handle = spawn_bounded_reader(
            stdout,
            limits.max_stdout_bytes,
            Arc::clone(&stdout_trunc),
            Arc::clone(&stdout_buf),
            Arc::clone(&stdout_read_err),
        );
        let err_handle = spawn_bounded_reader(
            stderr,
            limits.max_stderr_bytes,
            Arc::clone(&stderr_trunc),
            Arc::clone(&stderr_buf),
            Arc::clone(&stderr_read_err),
        );

        let deadline = Instant::now() + Duration::from_millis(limits.timeout_ms);
        let mut timed_out = false;
        let mut interrupted = false;
        let mut status: Option<std::process::ExitStatus> = None;
        let mut killed = false;
        let mut pause = Duration::from_micros(250);

        loop {
            if crate::ending::signal() != 0 {
                interrupted = true;
                break;
            }
            if stdout_trunc.load(Ordering::Acquire) || stderr_trunc.load(Ordering::Acquire) {
                break;
            }
            match child.try_wait() {
                Ok(Some(st)) => match decide_poll_step(true, Instant::now(), deadline, pause) {
                    PollDecision::Completed => {
                        status = Some(st);
                        break;
                    }
                    PollDecision::TimedOut => {
                        status = Some(st);
                        timed_out = true;
                        break;
                    }
                    PollDecision::Sleep(_) => unreachable!("exited process never sleeps"),
                },
                Ok(None) => match decide_poll_step(false, Instant::now(), deadline, pause) {
                    PollDecision::TimedOut => {
                        timed_out = true;
                        break;
                    }
                    PollDecision::Sleep(delay) => {
                        std::thread::sleep(delay);
                        pause = (pause * 2).min(Duration::from_millis(10));
                    }
                    PollDecision::Completed => unreachable!("running process cannot be completed"),
                },
                Err(e) => {
                    group::kill(&mut child, &mut tie);
                    let _ = wait_reap(&mut child, REAP_TIMEOUT);
                    group::release();
                    return Err(FrontendPluginError::Io {
                        detail: format!("failed waiting for {} plugin: {}", role.as_str(), printable(&e.to_string())),
                    });
                }
            }
        }

        let needs_kill = timed_out
            || interrupted
            || stdout_trunc.load(Ordering::Acquire)
            || stderr_trunc.load(Ordering::Acquire);
        if needs_kill {
            group::kill(&mut child, &mut tie);
            killed = true;
            if status.is_none() {
                status = wait_reap(&mut child, REAP_TIMEOUT);
            }
        }

        let mut stdout_drain_incomplete = false;
        let mut stderr_drain_incomplete = false;
        let mut stdin_delivery_incomplete = false;
        let out_rem = wait_thread_bounded(out_handle, DRAIN_GRACE);
        let err_rem = wait_thread_bounded(err_handle, DRAIN_GRACE);
        let writer_rem = wait_thread_bounded(writer_handle, DRAIN_GRACE);
        if (out_rem.is_some() || err_rem.is_some() || writer_rem.is_some()) && !killed {
            // Grandchild kept stdin/stdout/stderr open after leader exited; terminate the process group.
            stdout_drain_incomplete = out_rem.is_some();
            stderr_drain_incomplete = err_rem.is_some();
            stdin_delivery_incomplete = writer_rem.is_some();
            group::kill(&mut child, &mut tie);
            killed = true;
            if let Some(h) = out_rem {
                let _ = wait_thread_bounded(h, DRAIN_GRACE);
            }
            if let Some(h) = err_rem {
                let _ = wait_thread_bounded(h, DRAIN_GRACE);
            }
            if let Some(h) = writer_rem {
                let _ = wait_thread_bounded(h, DRAIN_GRACE);
            }
        } else if !killed {
            // Release Unix group handle cleanly once child, readers, and writer have finished.
            group::release();
        }
        if killed {
            if status.is_none() {
                status = wait_reap(&mut child, REAP_TIMEOUT);
            }
            group::release();
        }
        let _ = files;

        if interrupted {
            return Err(FrontendPluginError::Io {
                detail: "terminated by signal".to_string(),
            });
        }

        let stdout_truncated = stdout_trunc.load(Ordering::Acquire);
        let stderr_truncated = stderr_trunc.load(Ordering::Acquire);
        if !timed_out
            && !stdout_truncated
            && !stderr_truncated
            && (stdout_drain_incomplete || stderr_drain_incomplete)
        {
            let which = match (stdout_drain_incomplete, stderr_drain_incomplete) {
                (true, true) => "stdout and stderr",
                (true, false) => "stdout",
                (false, true) => "stderr",
                (false, false) => unreachable!(),
            };
            return Err(FrontendPluginError::Io {
                detail: format!(
                    "{} plugin {} did not close cleanly before drain timeout",
                    role.as_str(),
                    which
                ),
            });
        }
        if !timed_out && !stdout_truncated && !stderr_truncated {
            for (stream_name, err_slot) in [
                ("stdout", &stdout_read_err),
                ("stderr", &stderr_read_err),
            ] {
                if let Some(msg) = err_slot.lock().ok().and_then(|mut slot| slot.take()) {
                    return Err(FrontendPluginError::Io {
                        detail: format!(
                            "failed reading {} plugin {}: {}",
                            role.as_str(),
                            stream_name,
                            printable(&msg)
                        ),
                    });
                }
            }
        }
        if !timed_out
            && !stdout_truncated
            && !stderr_truncated
            && status.is_some_and(|s| s.success())
        {
            if stdin_delivery_incomplete {
                return Err(FrontendPluginError::Io {
                    detail: format!(
                        "{} plugin request delivery did not finish cleanly",
                        role.as_str()
                    ),
                });
            }
            match write_result.lock().ok().and_then(|mut slot| slot.take()) {
                Some(Ok(())) => {}
                Some(Err(msg)) => {
                    return Err(FrontendPluginError::Io {
                        detail: format!(
                            "failed writing request to {} plugin stdin: {}",
                            role.as_str(),
                            printable(&msg)
                        ),
                    });
                }
                None => {
                    return Err(FrontendPluginError::Io {
                        detail: format!(
                            "failed writing request to {} plugin stdin: {}",
                            role.as_str(),
                            printable("writer thread did not complete")
                        ),
                    });
                }
            }
        }
        let stdout_bytes = stdout_buf.lock().map(|b| b.clone()).unwrap_or_default();
        let stderr_bytes = stderr_buf.lock().map(|b| b.clone()).unwrap_or_default();
        let reaped = status.is_some();
        let exit_code = if timed_out || stdout_truncated || stderr_truncated {
            None
        } else {
            status.map(group::code)
        };

        Ok(PluginRunnerOutput {
            stdout: stdout_bytes,
            stderr: stderr_bytes,
            exit_code,
            timed_out,
            stdout_truncated,
            stderr_truncated,
            reaped,
        })
    }
}

#[cfg(unix)]
mod group {
    use std::os::unix::process::{CommandExt, ExitStatusExt};
    use std::process::{Child, Command, ExitStatus};

    const SIGKILL: i32 = 9;
    extern "C" {
        fn setsid() -> i32;
        #[link_name = "kill"]
        fn send_signal(pid: i32, sig: i32) -> i32;
    }

    pub fn separate(cmd: &mut Command) {
        // SAFETY: setsid is async-signal-safe and touches no Rust memory.
        unsafe {
            cmd.pre_exec(|| {
                if setsid() < 0 {
                    Err(std::io::Error::last_os_error())
                } else {
                    Ok(())
                }
            });
        }
    }

    pub type Tie = ();

    pub fn tie(child: &Child) -> Tie {
        crate::ending::set_group(child.id() as i32);
    }

    pub fn release() {
        crate::ending::set_group(0);
    }

    pub fn kill(child: &mut Child, _tie: &mut Tie) {
        // SAFETY: signals the process group created via setsid.
        unsafe {
            send_signal(-(child.id() as i32), SIGKILL);
        }
    }

    pub fn code(status: ExitStatus) -> i32 {
        status.code().unwrap_or_else(|| -status.signal().unwrap_or(1))
    }
}

#[cfg(windows)]
mod group {
    use std::os::windows::process::CommandExt;
    use std::process::{Child, Command, ExitStatus, Stdio};

    use crate::win_job::Job;

    const CREATE_NEW_PROCESS_GROUP: u32 = 0x200;

    pub fn separate(cmd: &mut Command) {
        cmd.creation_flags(CREATE_NEW_PROCESS_GROUP);
    }

    pub type Tie = Option<Job>;

    pub fn tie(child: &Child) -> Tie {
        let job = Job::of(child);
        if crate::ending::signal() != 0 {
            if let Some(ref j) = job {
                crate::win_job::terminate(j.handle());
            }
        }
        job
    }

    pub fn release() {}

    pub fn kill(child: &mut Child, tie: &mut Tie) {
        if tie.take().is_some() {
            return;
        }
        let tool = std::env::var_os("SystemRoot").map_or_else(
            || "taskkill".into(),
            |r| {
                std::path::PathBuf::from(r)
                    .join("System32")
                    .join("taskkill.exe")
            },
        );
        let _ = Command::new(tool)
            .args(["/F", "/T", "/PID", &child.id().to_string()])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
        let _ = child.kill();
    }

    pub fn code(status: ExitStatus) -> i32 {
        status.code().unwrap_or(1)
    }
}

/// Temporary directory holding compiled Tier 1 `schema.toml` and `spec.dsl` files.
pub struct CompiledTier1Files {
    _guard: TempDirGuard,
    pub schema_path: PathBuf,
    pub dsl_path: PathBuf,
    pub result: Tier1PluginResult,
}

/// Run a Tier 1 plugin manifest against `(source, source_name)` and write `schema.toml` +
/// `spec.dsl` into a `TempDirGuard`.
pub fn compile_tier1_manifest(
    manifest: &PluginManifest,
    source: &str,
    source_name: &str,
) -> Result<CompiledTier1Files, FrontendPluginError> {
    let PluginManifest::Tier1 {
        config,
        manifest_dir,
    } = manifest
    else {
        return Err(FrontendPluginError::TierConflict {
            detail: "expected Tier 1 plugin manifest".to_string(),
        });
    };
    let mut runner = StdioPluginRunner::new(manifest_dir.clone());
    let result = DefaultFrontendPluginEngine.compile_tier1(&mut runner, config, source, source_name)?;
    let guard = TempDirGuard::new().map_err(|e| FrontendPluginError::Io {
        detail: printable(e.message()),
    })?;
    let schema_path = guard.path().join("schema.toml");
    let dsl_path = guard.path().join("spec.dsl");
    std::fs::write(&schema_path, result.schema_toml.as_bytes()).map_err(|e| {
        FrontendPluginError::Io {
            detail: printable(&e.to_string()),
        }
    })?;
    std::fs::write(&dsl_path, result.dsl_text.as_bytes()).map_err(|e| FrontendPluginError::Io {
        detail: printable(&e.to_string()),
    })?;
    Ok(CompiledTier1Files {
        _guard: guard,
        schema_path,
        dsl_path,
        result,
    })
}

struct StageTrackingRunner {
    inner: StdioPluginRunner,
    reference_invoked: bool,
}

impl PluginRunner for StageTrackingRunner {
    fn run(
        &mut self,
        role: PluginRole,
        cmd_desc: &PluginCommand,
        request_json: &str,
        limits: &PluginLimits,
    ) -> Result<PluginRunnerOutput, FrontendPluginError> {
        if role == PluginRole::Tier2Reference {
            self.reference_invoked = true;
        }
        self.inner.run(role, cmd_desc, request_json, limits)
    }
}

fn sanitize_diag(s: &str, max_chars: usize) -> String {
    let prefix: String = s.chars().take(max_chars).collect();
    printable(&prefix).chars().take(max_chars).collect()
}

/// Parse a Tier 2 plugin's `schema_toml` string into a [`DeclarativeSchema`].
pub(crate) fn load_schema_from_toml(
    schema_toml: &str,
) -> Result<DeclarativeSchema, FrontendPluginError> {
    let guard = TempDirGuard::new().map_err(|e| FrontendPluginError::Io {
        detail: sanitize_diag(e.message(), DEFAULT_MAX_DIAGNOSTIC_CHARS),
    })?;
    let schema_path = guard.path().join("schema.toml");
    std::fs::write(&schema_path, schema_toml.as_bytes()).map_err(|e| FrontendPluginError::Io {
        detail: sanitize_diag(&e.to_string(), DEFAULT_MAX_DIAGNOSTIC_CHARS),
    })?;
    let schema_path_str = schema_path
        .to_str()
        .ok_or_else(|| FrontendPluginError::Io {
            detail: "non-UTF-8 temporary schema path".to_string(),
        })?;
    load_declarative_schema_from_source(schema_path_str, None, None).map_err(|e| {
        let detail = sanitize_diag(&e.message, DEFAULT_MAX_DIAGNOSTIC_CHARS);
        match e.kind {
            DeclErrorKind::Schema => FrontendPluginError::Schema { detail },
            DeclErrorKind::Limit => FrontendPluginError::Limit { detail },
            DeclErrorKind::Spec => FrontendPluginError::Spec { detail },
        }
    })
}

fn canonicalize_tier2_transition_labels(
    res: &mut Tier2PluginResult,
    source_name: &str,
) -> Result<(), FrontendPluginError> {
    let decl_labels: HashMap<String, String> = res
        .decl
        .effective_action_entries()
        .into_iter()
        .map(|(xry_name, label, _)| (xry_name, label))
        .collect();
    for tr in &mut res.sem.transitions {
        let Some(decl_label) = decl_labels.get(&tr.name) else {
            return Err(FrontendPluginError::DomainMismatch {
                domain: res.domain_name.clone(),
                source_name: source_name.to_string(),
                detail: format!(
                    "reference transition {:?} missing from translated declarative actions",
                    tr.name
                ),
            });
        };
        tr.label = decl_label.clone();
    }
    Ok(())
}

fn compile_tier2_manifest_staged(
    manifest: &PluginManifest,
    source: &str,
    source_name: &str,
    scope: TvScope,
    cfg: &SolverConfig,
) -> Result<Tier2PluginResult, (FrontendPluginError, bool, usize)> {
    let PluginManifest::Tier2 {
        config,
        manifest_dir,
    } = manifest
    else {
        return Err((
            FrontendPluginError::TierConflict {
                detail: "expected Tier 2 plugin manifest".to_string(),
            },
            false,
            0,
        ));
    };
    let mut runner = StageTrackingRunner {
        inner: StdioPluginRunner::new(manifest_dir.clone()),
        reference_invoked: false,
    };
    let mut res = DefaultFrontendPluginEngine
        .compile_and_validate_tier2_with_tv_count(&mut runner, config, source, source_name, scope, cfg)
        .map_err(|(err, obs)| (err, runner.reference_invoked, obs))?;
    if let Err(err) = canonicalize_tier2_transition_labels(&mut res, source_name) {
        return Err((err, true, res.tv_obligations));
    }
    Ok(res)
}

/// Run a Tier 2 plugin manifest against `(source, source_name)` with direct 1-step DRAT TV.
pub fn compile_tier2_manifest(
    manifest: &PluginManifest,
    source: &str,
    source_name: &str,
    scope: TvScope,
    cfg: &SolverConfig,
) -> Result<Tier2PluginResult, FrontendPluginError> {
    compile_tier2_manifest_staged(manifest, source, source_name, scope, cfg)
        .map_err(|(err, _, _)| err)
}

/// Reject `xiryu prove --frontend-plugin <manifest>` cleanly with exit code 2.
pub fn reject_prove_for_plugin(manifest_path: &Path) -> FrontendPluginError {
    FrontendPluginError::InvalidConfig {
        detail: format!(
            "`xiryu prove` does not support `--frontend-plugin` ({}); run `xiryu check --frontend-plugin` instead",
            printable(&manifest_path.to_string_lossy())
        ),
    }
}

/// Print a [`FrontendPluginError`] with repository contract prefixes and return its exit code.
pub fn print_plugin_error(err: &FrontendPluginError) -> ExitCode {
    let msg = err.to_string();
    match err {
        FrontendPluginError::KernelRejected { .. } => eprintln!("[xiryu] {msg}"),
        _ => eprintln!("[xiryu] ERROR: {msg}"),
    }
    ExitCode::from(err.exit_code())
}

pub fn tier1_assurance_line(origin: &str) -> String {
    use crate::meta_origin_impl::DefaultMetaOriginPolicy;
    use crate::meta_origin_spec::MetaOriginPolicy;
    DefaultMetaOriginPolicy.apply_origin_to_assurance("", &[origin.to_string()])
}

pub fn tier1_unmodeled_line(base_unmodeled: &str, origin: &str) -> String {
    use crate::meta_origin_impl::DefaultMetaOriginPolicy;
    use crate::meta_origin_spec::MetaOriginPolicy;
    DefaultMetaOriginPolicy.apply_origin_to_unmodeled(base_unmodeled, &[origin.to_string()])
}

pub fn tier2_plugin_assurance_line(
    domain_name: &str,
    level: crate::verified_domain_spec::Tier2Assurance,
) -> String {
    match level {
        crate::verified_domain_spec::Tier2Assurance::None => "none (not a verdict)".to_string(),
        _ => format!(
            "native_domain+tv (external Tier 2 plugin {domain_name:?}: translator returned declarative DSL parsed to .xry and a separate command supplied BSemantics; distinct commands do not prove independent implementations; 1-step DRAT TV passed; mutants run on lowered .xry without per-mutant Path B TV)"
        ),
    }
}

pub fn tier2_plugin_unmodeled_line(base_unmodeled: &str, domain_name: &str) -> String {
    let plugin_disclosure = format!(
        "correlated bugs between external Tier 2 plugin {domain_name:?} translator and reference commands or shared declarative parser (DRAT TV checks Path A == Path B on the parsed semantics, not against external runtime/specification intent)"
    );
    let base = base_unmodeled.trim();
    if base.is_empty() {
        plugin_disclosure
    } else {
        format!("{base}; {plugin_disclosure}")
    }
}

/// Print mandatory Tier 1 `[xiryu] Assurance:` and `[xiryu] Scope: ...; unmodeled:` lines.
pub fn print_tier1_disclosure(origin: &str, base_scope: &str, base_unmodeled: &str) {
    println!("[xiryu] Assurance: {}", tier1_assurance_line(origin));
    println!(
        "[xiryu] Scope: {base_scope}; unmodeled: {}",
        tier1_unmodeled_line(base_unmodeled, origin)
    );
}

/// Ensure a declarative check response JSON carries `origin` in `frontend_origins` and
/// (when evidence is present) attaches `external_frontend` + `frontend_plugin` metadata.
pub fn apply_tier1_to_decl_check_response(
    resp: &mut Json,
    origin: &str,
) -> Result<(), FrontendPluginError> {
    if let Json::Object(entries) = resp {
        if let Some((_, existing)) = entries.iter_mut().find(|(k, _)| k == "frontend_origins") {
            if let Json::Array(arr) = existing {
                if !arr.iter().any(|v| v.as_str() == Some(origin)) {
                    arr.push(Json::Str(origin.to_string()));
                }
            }
        } else {
            entries.push((
                "frontend_origins".to_string(),
                Json::Array(vec![Json::Str(origin.to_string())]),
            ));
        }
        if let Some((_, ev)) = entries.iter_mut().find(|(k, _)| k == "evidence") {
            DefaultFrontendPluginEngine.attach_tier1_evidence(ev, origin)?;
        }
    }
    Ok(())
}

fn error_kind_for(err: &FrontendPluginError) -> &'static str {
    match err {
        FrontendPluginError::Schema { .. } => "schema",
        FrontendPluginError::Spec { .. } => "spec",
        FrontendPluginError::Limit { .. } => "limit",
        FrontendPluginError::DomainMismatch { .. }
        | FrontendPluginError::TvNotApplicable { .. } => "domain_mismatch",
        FrontendPluginError::TierConflict { .. } => "tier_conflict",
        FrontendPluginError::KernelRejected { .. } => "kernel_rejected",
        _ => "tool",
    }
}

fn schema_steps_keyword(schema_toml: &str) -> String {
    if let Ok(doc) = parse_toml(schema_toml) {
        if let Some(kw) = doc
            .get("keywords")
            .and_then(|t| t.get("steps"))
            .and_then(TomlVal::as_str)
            .filter(|s| !s.is_empty())
        {
            return kw.to_string();
        }
    }
    "steps".to_string()
}

fn format_tier2_translator_trace(result: &Tier2PluginResult, out: &VerifyOutput) -> Json {
    crate::verified_domain_registry::format_translator_trace_rows(
        &result.spec.decls,
        out,
        |d, val| {
            let label = result
                .decl
                .find_decl_by_xry_name(&d.name)
                .map(|v| crate::cli::display_name(&v))
                .unwrap_or_else(|| d.name.clone());
            let jval = match val {
                Val::Bool(b) => Json::Bool(*b),
                Val::Int(n) => Json::Int(*n),
                Val::Enum(s) => Json::Str(s.clone()),
            };
            (label, jval)
        },
    )
}

use crate::verified_domain_registry::VerifyAutoStepsError;

fn verify_with_optional_auto_steps(
    cfg: &SolverConfig,
    result: &Tier2PluginResult,
    auto_steps: Option<i64>,
) -> Result<(VerifyOutput, usize, Vec<String>), VerifyAutoStepsError> {
    let mut logs = Vec::new();
    let Some(target) = auto_steps else {
        let out = verify_spec(cfg, &result.spec)
            .map_err(|e| VerifyAutoStepsError::Solver(e.message().to_string()))?;
        return Ok((out, result.spec.steps, logs));
    };
    if target < 0 {
        return Err(VerifyAutoStepsError::InvalidArgs(
            "--auto-steps must be a non-negative integer".to_string(),
        ));
    }
    if !matches!(result.spec.mode, Mode::Induction | Mode::LtlComplete) {
        return Err(VerifyAutoStepsError::InvalidArgs(
            "--auto-steps is only supported for `mode induction` and `mode ltl_complete`"
                .to_string(),
        ));
    }
    let start = if matches!(result.spec.mode, Mode::LtlComplete) {
        result.spec.steps.max(1)
    } else {
        result.spec.steps
    };
    let end = target as usize;
    if end < start {
        return Err(VerifyAutoStepsError::InvalidArgs(format!(
            "--auto-steps ({target}) must be >= starting steps ({start})"
        )));
    }
    for cur in start..=end {
        let mut spec = result.spec.clone();
        spec.steps = cur;
        let mut out = verify_spec(cfg, &spec)
            .map_err(|e| VerifyAutoStepsError::Solver(e.message().to_string()))?;
        if out.status == "VERIFIED" && matches!(spec.mode, Mode::Induction) {
            out.detail = format!("{} at steps={cur} (--auto-steps)", out.detail);
        }
        let retry = (out.status == "INCONCLUSIVE"
            || (out.status == "VACUOUS" && out.phase == "fair_run"))
            && cur < end;
        if retry {
            logs.push(format!(
                "[xiryu] steps={cur}: {} ({}), trying steps={}...",
                out.status,
                out.phase,
                cur + 1
            ));
            continue;
        }
        return Ok((out, cur, logs));
    }
    Err(VerifyAutoStepsError::InvalidArgs(
        "internal error: empty auto-steps range".to_string(),
    ))
}

fn tier2_plugin_error_status_label(err: &FrontendPluginError) -> &'static str {
    match err {
        FrontendPluginError::Spec { .. } => "SPEC ERROR",
        FrontendPluginError::DomainMismatch { .. }
        | FrontendPluginError::TvNotApplicable { .. } => "DOMAIN MISMATCH",
        FrontendPluginError::TierConflict { .. } => "TIER CONFLICT",
        FrontendPluginError::KernelRejected { .. } => "REJECTED",
        _ => "ERROR",
    }
}

fn tier2_plugin_load_error_evidence_inputs(
    err: &FrontendPluginError,
    reference_invoked: bool,
    obligations_checked: usize,
) -> (&'static str, DeclTvEvidence) {
    match err {
        // In `compile_and_validate_tier2_with_tv_count`, pre-TV `DomainMismatch` errors come from
        // `emit_xry_checked` / `parse_xry_spec` before Path B (`Tier2Reference`) is invoked;
        // `decode_tier2_semantics_output` never returns `DomainMismatch`.
        FrontendPluginError::DomainMismatch { .. } if reference_invoked => (
            "executed",
            DeclTvEvidence::Fail {
                obligations_checked,
            },
        ),
        FrontendPluginError::DomainMismatch { .. } => ("failed", DeclTvEvidence::NotRun),
        FrontendPluginError::TvNotApplicable { .. } => ("executed", DeclTvEvidence::NotApplicable),
        FrontendPluginError::KernelRejected { .. } => (
            "executed",
            DeclTvEvidence::Error {
                obligations_checked,
                kernel_rejected: true,
            },
        ),
        FrontendPluginError::Solver { .. } => (
            "executed",
            DeclTvEvidence::Error {
                obligations_checked,
                kernel_rejected: false,
            },
        ),
        _ => ("failed", DeclTvEvidence::NotRun),
    }
}

/// Construct fail-closed `xiryu-evidence/v1` for a Tier 1 external stdio plugin failure.
pub(crate) fn tier1_failure_evidence(
    origin: Option<&str>,
    parse_status: &'static str,
    spec_sha256: Option<&str>,
    status_label: &str,
) -> Json {
    let mut ev = evidence::decl_evidence(
        parse_status,
        &DeclTvEvidence::NotRun,
        false,
        None,
        None,
        None,
        false,
        false,
        &crate::evidence::ExplicitOutcome::NotRun,
    );
    let fail_status = if status_label == "VERIFIED" {
        "ERROR"
    } else {
        status_label
    };
    evidence::attach_bridge_metadata(&mut ev, fail_status, None, None, spec_sha256, &[]);
    if let Some(orig) = origin.filter(|s| !s.is_empty()) {
        let _ = DefaultFrontendPluginEngine.attach_tier1_evidence(&mut ev, orig);
    } else if let Json::Object(ref mut entries) = ev {
        let ext_value = Json::Object(vec![
            ("present".to_string(), Json::Bool(true)),
            ("origins".to_string(), Json::Array(Vec::new())),
            ("translation_validated".to_string(), Json::Bool(false)),
            (
                "assumption".to_string(),
                Json::Str(crate::meta_origin_spec::EXTERNAL_FRONTEND_ASSUMPTION.to_string()),
            ),
        ]);
        if let Some((_, existing)) = entries.iter_mut().find(|(k, _)| k == "external_frontend") {
            *existing = ext_value;
        } else {
            entries.push(("external_frontend".to_string(), ext_value));
        }
        let assumption =
            Json::Str(crate::meta_origin_spec::EXTERNAL_FRONTEND_ASSUMPTION.to_string());
        if let Some((_, Json::Array(items))) =
            entries.iter_mut().find(|(k, _)| k == "assumptions")
        {
            if !items.contains(&assumption) {
                items.push(assumption);
            }
        }
        entries.push((
            "frontend_plugin".to_string(),
            Json::Object(vec![
                (
                    "protocol".to_string(),
                    Json::Str(FRONTEND_PLUGIN_PROTOCOL.to_string()),
                ),
                ("mode".to_string(), Json::Str("tier1".to_string())),
                ("origin".to_string(), Json::Null),
                ("sandboxed".to_string(), Json::Bool(false)),
            ]),
        ));
    }
    ev
}

/// Construct fail-closed `xiryu-evidence/v1` for a Tier 2 external stdio plugin failure.
#[allow(clippy::too_many_arguments)]
pub(crate) fn tier2_plugin_failure_evidence(
    domain_name: &str,
    parse_status: &'static str,
    tv: &DeclTvEvidence,
    cnf_executed: bool,
    solver_failed: bool,
    status_label: &str,
    spec_sha256: Option<&str>,
    explicit: &crate::evidence::ExplicitOutcome,
    spec: Option<&crate::cnf::Spec>,
    decl: Option<&xiryu_decl_ir::DeclarativeSpec>,
    verify_out: Option<&VerifyOutput>,
) -> Json {
    let mut ev = crate::verified_domain_registry::tier2_failure_evidence(
        domain_name,
        parse_status,
        tv,
        cnf_executed,
        solver_failed,
        status_label,
        spec_sha256,
        explicit,
        spec,
        decl,
        verify_out,
    );
    if let Json::Object(ref mut entries) = ev {
        let plugin_val = Json::Object(vec![
            (
                "protocol".to_string(),
                Json::Str(FRONTEND_PLUGIN_PROTOCOL.to_string()),
            ),
            ("mode".to_string(), Json::Str("tier2".to_string())),
            ("domain".to_string(), Json::Str(domain_name.to_string())),
            ("sandboxed".to_string(), Json::Bool(false)),
            ("distinct_commands".to_string(), Json::Bool(true)),
        ]);
        if let Some((_, existing)) = entries.iter_mut().find(|(k, _)| k == "frontend_plugin") {
            *existing = plugin_val;
        } else {
            entries.push(("frontend_plugin".to_string(), plugin_val));
        }
    }
    ev
}

/// Execute `xiryu check` on a Tier 2 external plugin manifest and source file.
#[allow(clippy::too_many_arguments)]
pub fn check_tier2_plugin_spec(
    cfg: &SolverConfig,
    manifest: &PluginManifest,
    source: &str,
    source_name: &str,
    auto_steps: Option<i64>,
    timeout_s: Option<f64>,
    require_reference: bool,
    include_xry: bool,
    include_evidence: bool,
) -> (bool, Json, u8) {
    let spec_sha = include_evidence.then(|| crate::sha256::sha256_hex(source.as_bytes()));
    let manifest_domain = match manifest {
        PluginManifest::Tier2 { config, .. } => config.domain_name.as_str(),
        PluginManifest::Tier1 { .. } => "frontend_plugin_tier2",
    };
    let result = match compile_tier2_manifest_staged(
        manifest,
        source,
        source_name,
        TvScope::IncludeTransitions,
        cfg,
    ) {
        Ok(r) => r,
        Err((err, reference_invoked, obligations_checked)) => {
            let code = err.exit_code();
            let mut pairs = vec![
                ("ok".into(), Json::Bool(false)),
                ("error_kind".into(), Json::Str(error_kind_for(&err).into())),
                ("exit_code".into(), Json::Int(code as i64)),
                ("frontend_plugin_mode".into(), Json::Str("tier2".into())),
                ("message".into(), Json::Str(err.to_string())),
            ];
            if include_evidence {
                let (parse_status, tv_ev) = tier2_plugin_load_error_evidence_inputs(
                    &err,
                    reference_invoked,
                    obligations_checked,
                );
                pairs.push((
                    "evidence".into(),
                    tier2_plugin_failure_evidence(
                        manifest_domain,
                        parse_status,
                        &tv_ev,
                        false,
                        false,
                        tier2_plugin_error_status_label(&err),
                        spec_sha.as_deref(),
                        &crate::evidence::ExplicitOutcome::NotRun,
                        None,
                        None,
                        None,
                    ),
                ));
            }
            return (false, Json::Object(pairs), code);
        }
    };

    let (pipe_res, final_steps, auto_steps_log) =
        match verify_with_optional_auto_steps(cfg, &result, auto_steps) {
            Ok(v) => v,
            Err(err) => {
                let (msg, cnf_executed, solver_failed) = match err {
                    VerifyAutoStepsError::InvalidArgs(m) => (m, false, false),
                    VerifyAutoStepsError::Solver(m) => (m, true, true),
                };
                let mut pairs = vec![
                    ("ok".into(), Json::Bool(false)),
                    ("error_kind".into(), Json::Str("tool".into())),
                    ("exit_code".into(), Json::Int(2)),
                    ("domain_name".into(), Json::Str(result.domain_name.clone())),
                    ("frontend_plugin_mode".into(), Json::Str("tier2".into())),
                    ("message".into(), Json::Str(msg)),
                ];
                if include_evidence {
                    pairs.push((
                        "evidence".into(),
                        tier2_plugin_failure_evidence(
                            &result.domain_name,
                            "executed",
                            &DeclTvEvidence::Pass {
                                obligations_checked: result.tv_obligations,
                            },
                            cnf_executed,
                            solver_failed,
                            "ERROR",
                            spec_sha.as_deref(),
                            &crate::evidence::ExplicitOutcome::NotRun,
                            Some(&result.spec),
                            Some(&result.decl),
                            None,
                        ),
                    ));
                }
                return (false, Json::Object(pairs), 2);
            }
        };

    let steps_kw = schema_steps_keyword(&result.schema_toml);
    let crate::verified_domain_registry::Tier2ExplicitVerdict {
        status,
        phase,
        detail,
        assurance,
        explicit_outcome,
    } = match crate::verified_domain_registry::evaluate_tier2_explicit_check(
        &pipe_res,
        result.spec.mode,
        &result.sem,
        final_steps,
        DEFAULT_EXPLICIT_MAX_STATES,
        timeout_s,
        require_reference,
        result.tv_obligations,
        &steps_kw,
    ) {
        Ok(v) => v,
        Err(msg) => {
            let mut pairs = vec![
                ("ok".into(), Json::Bool(false)),
                ("error_kind".into(), Json::Str("domain_mismatch".into())),
                ("exit_code".into(), Json::Int(2)),
                ("domain_name".into(), Json::Str(result.domain_name.clone())),
                ("frontend_plugin_mode".into(), Json::Str("tier2".into())),
                ("message".into(), Json::Str(msg)),
            ];
            if include_evidence {
                let (final_decl, final_spec, _) =
                    crate::verified_domain_registry::tier2_at_final_steps(
                        &result.decl,
                        &result.spec,
                        &result.xry_text,
                        final_steps,
                    );
                pairs.push((
                    "evidence".into(),
                    tier2_plugin_failure_evidence(
                        &result.domain_name,
                        "executed",
                        &DeclTvEvidence::Pass {
                            obligations_checked: result.tv_obligations,
                        },
                        true,
                        false,
                        "DOMAIN MISMATCH",
                        spec_sha.as_deref(),
                        &crate::evidence::ExplicitOutcome::Error,
                        Some(final_spec.as_ref()),
                        Some(final_decl.as_ref()),
                        Some(&pipe_res),
                    ),
                ));
            }
            return (false, Json::Object(pairs), 2);
        }
    };

    let (final_decl, final_spec, final_xry_text) =
        crate::verified_domain_registry::tier2_at_final_steps(
            &result.decl,
            &result.spec,
            &result.xry_text,
            final_steps,
        );

    let translator_trace = format_tier2_translator_trace(&result, &pipe_res);
    let mode_str = match result.spec.mode {
        Mode::Bmc => "bmc",
        Mode::Induction => "induction",
        Mode::Ltl => "ltl",
        Mode::LtlComplete => "ltl_complete",
    };

    let mut pairs = vec![
        ("ok".into(), Json::Bool(true)),
        ("status".into(), Json::Str(status.into())),
        ("mode".into(), Json::Str(mode_str.into())),
        ("steps".into(), Json::Int(final_steps as i64)),
        ("phase".into(), Json::Str(phase)),
        ("detail".into(), Json::Str(detail)),
        ("assurance".into(), Json::Str(assurance.key().into())),
        ("domain_name".into(), Json::Str(result.domain_name.clone())),
        ("frontend_plugin_mode".into(), Json::Str("tier2".into())),
        (
            "tv_obligations".into(),
            Json::Int(result.tv_obligations as i64),
        ),
        ("tv_status".into(), Json::Str(result.tv_status.into())),
        // Translator-side `pipe_res` traces are never labeled as independent Path B witnesses.
        ("reference_witness".into(), Json::Array(Vec::new())),
        ("translator_trace".into(), translator_trace),
        (
            "translator_trace_kind".into(),
            Json::Str(crate::cli::check_json::trace_kind(pipe_res.status, &pipe_res.phase).into()),
        ),
        (
            "auto_steps_log".into(),
            Json::Array(auto_steps_log.into_iter().map(Json::Str).collect()),
        ),
    ];
    if let Some(ls) = pipe_res.loop_start {
        pairs.push(("loop_start".into(), Json::Int(ls as i64)));
        pairs.push(("translator_loop_start".into(), Json::Int(ls as i64)));
    }
    if include_xry && matches!(status, "VERIFIED" | "VIOLATION") {
        pairs.push(("xry".into(), Json::Str(final_xry_text.into_owned())));
    }
    if include_evidence {
        let mut ev = evidence::decl_evidence(
            "executed",
            &DeclTvEvidence::Pass {
                obligations_checked: result.tv_obligations,
            },
            true,
            Some(final_spec.as_ref()),
            Some(final_decl.as_ref()),
            Some(&pipe_res),
            status == "ERROR",
            false,
            &explicit_outcome,
        );
        if let Err(err) = DefaultFrontendPluginEngine.attach_tier2_evidence(
            &mut ev,
            &result.domain_name,
            assurance,
            result.tv_obligations,
        ) {
            let code = err.exit_code();
            let err_ev = tier2_plugin_failure_evidence(
                &result.domain_name,
                "executed",
                &DeclTvEvidence::NotRun,
                false,
                false,
                tier2_plugin_error_status_label(&err),
                spec_sha.as_deref(),
                &crate::evidence::ExplicitOutcome::NotRun,
                None,
                None,
                None,
            );
            let resp = Json::Object(vec![
                ("ok".into(), Json::Bool(false)),
                ("error_kind".into(), Json::Str(error_kind_for(&err).into())),
                ("exit_code".into(), Json::Int(code as i64)),
                ("domain_name".into(), Json::Str(result.domain_name)),
                ("frontend_plugin_mode".into(), Json::Str("tier2".into())),
                ("message".into(), Json::Str(err.to_string())),
                ("evidence".into(), err_ev),
            ]);
            return (false, resp, code);
        }
        evidence::attach_bridge_metadata(
            &mut ev,
            status,
            Some(mode_str),
            Some(final_steps),
            spec_sha.as_deref(),
            &[],
        );
        pairs.push(("evidence".into(), ev));
    }

    let exit_code = match status {
        "VERIFIED" => 0,
        "VIOLATION" => 1,
        "INCONCLUSIVE" | "VACUOUS" => 3,
        "REJECTED" => 4,
        _ => 2,
    };
    (true, Json::Object(pairs), exit_code)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PollDecision {
    Completed,
    TimedOut,
    Sleep(Duration),
}

fn decide_poll_step(exited: bool, now: Instant, deadline: Instant, pause: Duration) -> PollDecision {
    if now >= deadline {
        PollDecision::TimedOut
    } else if exited {
        PollDecision::Completed
    } else {
        PollDecision::Sleep(pause.min(deadline.saturating_duration_since(now)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pre_tv_domain_mismatch_does_not_fabricate_tv_counterexample() {
        let err = FrontendPluginError::DomainMismatch {
            domain: "plug".to_string(),
            source_name: "a.kv".to_string(),
            detail: "emitted .xry rejected".to_string(),
        };

        let (parse_pre, tv_pre) = tier2_plugin_load_error_evidence_inputs(&err, false, 0);
        assert_eq!(parse_pre, "failed");
        assert!(matches!(tv_pre, DeclTvEvidence::NotRun), "{tv_pre:?}");
        let ev_pre = tier2_plugin_failure_evidence(
            "plug",
            parse_pre,
            &tv_pre,
            false,
            false,
            tier2_plugin_error_status_label(&err),
            None,
            &crate::evidence::ExplicitOutcome::NotRun,
            None,
            None,
            None,
        );
        let stage_pre = ev_pre
            .get("stages")
            .and_then(|s| s.get("dsfl_translation"))
            .expect("dsfl_translation stage");
        assert_eq!(stage_pre.get("status").and_then(Json::as_str), Some("not_run"));
        assert_eq!(stage_pre.get("evidence_kind").and_then(Json::as_str), Some("none"));
        assert_eq!(stage_pre.get("tv_status"), Some(&Json::Null));
        assert_eq!(
            ev_pre
                .get("native_domain")
                .and_then(|nd| nd.get("translation_validated"))
                .and_then(Json::as_bool),
            Some(false)
        );

        let (parse_tv, tv_fail) = tier2_plugin_load_error_evidence_inputs(&err, true, 3);
        assert_eq!(parse_tv, "executed");
        assert!(
            matches!(
                tv_fail,
                DeclTvEvidence::Fail {
                    obligations_checked: 3,
                }
            ),
            "{tv_fail:?}"
        );
        let ev_tv = tier2_plugin_failure_evidence(
            "plug",
            parse_tv,
            &tv_fail,
            false,
            false,
            tier2_plugin_error_status_label(&err),
            None,
            &crate::evidence::ExplicitOutcome::NotRun,
            None,
            None,
            None,
        );
        let stage_tv = ev_tv
            .get("stages")
            .and_then(|s| s.get("dsfl_translation"))
            .expect("dsfl_translation stage");
        assert_eq!(stage_tv.get("status").and_then(Json::as_str), Some("failed"));
        assert_eq!(
            stage_tv.get("evidence_kind").and_then(Json::as_str),
            Some("tv_counterexample")
        );
        assert_eq!(stage_tv.get("tv_status").and_then(Json::as_str), Some("FAIL"));
    }

    #[test]
    fn stage_tracking_runner_records_reference_role_only() {
        let mut runner = StageTrackingRunner {
            inner: StdioPluginRunner::new(None),
            reference_invoked: false,
        };
        assert!(!runner.reference_invoked);
        let bad_cmd = PluginCommand {
            argv: vec!["/nonexistent-xiryu-test-bin".to_string()],
        };
        let limits = PluginLimits::default();
        let _ = runner.run(PluginRole::Tier2Translator, &bad_cmd, "{}", &limits);
        assert!(
            !runner.reference_invoked,
            "Tier2Translator must not mark reference_invoked"
        );
        let _ = runner.run(PluginRole::Tier2Reference, &bad_cmd, "{}", &limits);
        assert!(
            runner.reference_invoked,
            "Tier2Reference must mark reference_invoked"
        );
    }

    #[test]
    fn decide_poll_step_covers_deadline_and_sleep_clamp() {
        let base = Instant::now();
        let deadline = base + Duration::from_millis(50);

        // exited=true, now < deadline -> Completed
        assert_eq!(
            decide_poll_step(true, base + Duration::from_millis(49), deadline, Duration::from_millis(10)),
            PollDecision::Completed
        );
        // exited=true, now == deadline -> TimedOut
        assert_eq!(
            decide_poll_step(true, deadline, deadline, Duration::from_millis(10)),
            PollDecision::TimedOut
        );
        // exited=true, now > deadline -> TimedOut
        assert_eq!(
            decide_poll_step(true, deadline + Duration::from_millis(1), deadline, Duration::from_millis(10)),
            PollDecision::TimedOut
        );
        // exited=false, remaining < pause (2ms left vs 10ms pause) -> Sleep(2ms)
        assert_eq!(
            decide_poll_step(false, base + Duration::from_millis(48), deadline, Duration::from_millis(10)),
            PollDecision::Sleep(Duration::from_millis(2))
        );
        // exited=false, remaining > pause (50ms left vs 2ms pause) -> Sleep(2ms)
        assert_eq!(
            decide_poll_step(false, base, deadline, Duration::from_millis(2)),
            PollDecision::Sleep(Duration::from_millis(2))
        );
        // exited=false, now >= deadline -> TimedOut
        assert_eq!(
            decide_poll_step(false, deadline, deadline, Duration::from_millis(10)),
            PollDecision::TimedOut
        );
        assert_eq!(
            decide_poll_step(false, deadline + Duration::from_millis(5), deadline, Duration::from_millis(10)),
            PollDecision::TimedOut
        );
    }

    #[test]
    fn spawn_bounded_reader_retries_interrupted_and_records_read_error() {
        struct ScriptedReader {
            step: usize,
        }

        impl Read for ScriptedReader {
            fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
                let current = self.step;
                self.step += 1;
                match current {
                    0 => {
                        let data = b"chunk";
                        buf[..data.len()].copy_from_slice(data);
                        Ok(data.len())
                    }
                    1 => Err(std::io::Error::new(
                        std::io::ErrorKind::Interrupted,
                        "retry me",
                    )),
                    _ => Err(std::io::Error::other("boom")),
                }
            }
        }

        let buf = Arc::new(Mutex::new(Vec::new()));
        let truncated = Arc::new(AtomicBool::new(false));
        let read_err = Arc::new(Mutex::new(None));

        let handle = spawn_bounded_reader(
            ScriptedReader { step: 0 },
            1024,
            Arc::clone(&truncated),
            Arc::clone(&buf),
            Arc::clone(&read_err),
        );
        handle.join().expect("reader thread joins cleanly");

        assert!(!truncated.load(Ordering::Acquire));
        assert_eq!(*buf.lock().expect("buf lock"), b"chunk");
        assert_eq!(
            read_err.lock().expect("read_err lock").as_deref(),
            Some("boom")
        );
    }
}
