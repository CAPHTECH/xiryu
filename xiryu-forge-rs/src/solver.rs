//! Subprocess SAT solving (`cadical`) + TCB DRAT certification (`xiryu-kernel`),
//! exhaustive SAT clause model validation, and RAII temp directory management.

use std::fs;
use std::io::Write as _;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitStatus, Stdio};

use crate::mem_cap::{SpawnTracked as _, TrackedChild};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use crate::cnf::CompiledCnf;

static TEMP_SEQ: AtomicU64 = AtomicU64::new(0);
static INTERRUPTED: AtomicBool = AtomicBool::new(false);

/// Whether the native CLI received SIGINT and should unwind, drop `TempDirGuard`s, and exit by SIGINT (Issue #113).
pub fn is_interrupted() -> bool {
    INTERRUPTED.load(Ordering::Acquire)
}

/// Install an async-signal-safe SIGINT handler on Unix so native commands unwind `TempDirGuard`s
/// and kill solver children cleanly instead of leaving `xiryu-rs-*` directories behind (Issue #113).
/// Preserves an inherited `SIG_IGN` disposition (e.g. background jobs).
#[cfg(unix)]
pub fn install_sigint_handler() {
    const SIGINT: i32 = 2;
    const SIG_IGN: usize = 1;
    const SIG_ERR: usize = usize::MAX;
    extern "C" {
        fn signal(signum: i32, handler: usize) -> usize;
    }
    extern "C" fn on_sigint(_sig: i32) {
        INTERRUPTED.store(true, Ordering::Release);
    }
    let old = unsafe { signal(SIGINT, on_sigint as extern "C" fn(i32) as usize) };
    if old == SIG_IGN || old == SIG_ERR {
        if old == SIG_IGN {
            unsafe {
                signal(SIGINT, SIG_IGN);
            }
        }
    }
}

#[cfg(not(unix))]
pub fn install_sigint_handler() {}

/// If SIGINT arrived while running a native command, print the single ERROR line after all
/// `TempDirGuard`s have dropped and terminate by SIGINT so shells see 130 (matching `delegate.py`).
#[cfg(unix)]
pub fn exit_if_interrupted() {
    if !INTERRUPTED.load(Ordering::Acquire) {
        return;
    }
    const SIGINT: i32 = 2;
    const SIG_DFL: usize = 0;
    extern "C" {
        fn signal(signum: i32, handler: usize) -> usize;
        fn kill(pid: i32, sig: i32) -> i32;
    }
    let _ = std::io::stdout().flush();
    let _ = writeln!(std::io::stderr().lock(), "[xiryu] ERROR: terminated by signal {SIGINT}");
    let _ = std::io::stderr().flush();
    unsafe {
        signal(SIGINT, SIG_DFL);
        kill(std::process::id() as i32, SIGINT);
    }
}

#[cfg(not(unix))]
pub fn exit_if_interrupted() {}

/// Child wait: poll every `FAST_POLL_INTERVAL` during the first `FAST_POLL_WINDOW`, then back off
/// from 0.2 ms to the 5 ms cancellation interval.
const FAST_POLL_INTERVAL: Duration = Duration::from_micros(50);
const FAST_POLL_WINDOW: Duration = Duration::from_millis(5);

#[derive(Debug, Clone)]
pub struct SolverConfig {
    pub cadical: PathBuf,
    pub kernel: PathBuf,
    pub threads: usize,
    pub skip_protocol_check: bool,
    pub cancel: Option<Arc<AtomicBool>>,
    pub parent_cancel: Option<Arc<AtomicBool>>,
}

impl SolverConfig {
    pub fn is_cancelled(&self) -> bool {
        is_interrupted()
            || self
                .cancel
                .as_ref()
                .is_some_and(|c| c.load(Ordering::Acquire))
            || self
                .parent_cancel
                .as_ref()
                .is_some_and(|c| c.load(Ordering::Acquire))
    }
}

#[derive(Debug)]
pub enum SolveError {
    Solver(String),
    Tool(String),
}

impl SolveError {
    pub fn kind(&self) -> &'static str {
        match self {
            SolveError::Solver(_) => "solver",
            SolveError::Tool(_) => "tool",
        }
    }

    pub fn message(&self) -> &str {
        match self {
            SolveError::Solver(m) | SolveError::Tool(m) => m,
        }
    }
}

#[derive(Debug)]
pub enum SolveOutcome {
    Sat(Vec<bool>),
    Unsat(String),
    Rejected(String),
}

pub(crate) struct TempDirGuard(PathBuf);

impl TempDirGuard {
    pub(crate) fn new() -> Result<Self, SolveError> {
        if is_interrupted() {
            return Err(SolveError::Tool("verification cancelled".to_string()));
        }
        let seq = TEMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let pid = std::process::id();
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let dir = std::env::temp_dir().join(format!("xiryu-rs-{pid}-{seq}-{nanos}"));
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            fs::DirBuilder::new()
                .mode(0o700)
                .create(&dir)
                .map_err(|e| SolveError::Tool(format!("temporary file error: {e}")))?;
        }
        #[cfg(not(unix))]
        {
            fs::create_dir(&dir)
                .map_err(|e| SolveError::Tool(format!("temporary file error: {e}")))?;
        }
        Ok(Self(dir))
    }

    pub(crate) fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDirGuard {
    fn drop(&mut self) {
        let _ = fs::remove_file(self.0.join("problem.cnf"));
        let _ = fs::remove_file(self.0.join("proof.drat"));
        if fs::remove_dir(&self.0).is_err() {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
}

fn last_line(a: &str, b: &str) -> String {
    for text in [a, b] {
        if let Some(line) = text
            .trim()
            .lines()
            .rev()
            .find(|l| !l.trim().is_empty())
        {
            return line.to_string();
        }
    }
    String::new()
}

fn abnormal_msg(tool: &str, status: std::process::ExitStatus, stderr: &str) -> String {
    let how = match status.code() {
        Some(c) => format!("exited with unexpected code {c}"),
        None => {
            #[cfg(unix)]
            {
                use std::os::unix::process::ExitStatusExt;
                if let Some(sig) = status.signal() {
                    format!("was killed by signal {sig}")
                } else {
                    "terminated abnormally".to_string()
                }
            }
            #[cfg(not(unix))]
            {
                "terminated abnormally".to_string()
            }
        }
    };
    let last = last_line(stderr, "");
    if last.is_empty() {
        format!("{tool} {how}; no verdict")
    } else {
        format!("{tool} {how}: {last}; no verdict")
    }
}

#[derive(Debug)]
pub enum TtRunErr {
    NotFound(String),
    Tool(String),
}

fn is_executable_file(path: &Path) -> bool {
    if !path.is_file() {
        return false;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if let Ok(meta) = fs::metadata(path) {
            return (meta.permissions().mode() & 0o111) != 0;
        }
        return false;
    }
    #[cfg(not(unix))]
    {
        true
    }
}

fn format_exit_code(status: ExitStatus) -> String {
    status
        .code()
        .map(|c| c.to_string())
        .unwrap_or_else(|| "signal".to_string())
}

// Match Python's resolved path in stale-protocol diagnostics without changing the command.
// Windows canonicalization would introduce a verbatim path prefix.
fn stale_kernel_path(path: &Path) -> PathBuf {
    #[cfg(unix)]
    if let Ok(resolved) = path.canonicalize() {
        return resolved;
    }
    path.to_path_buf()
}

/// `cmd.output()` with stdin closed, through [`TrackedChild`] (so a cap exit kills the probe too).
fn probe_output(tool_name: &str, cmd: &mut Command) -> Result<std::process::Output, String> {
    if is_interrupted() {
        return Err("verification cancelled".to_string());
    }
    let child = TrackedChild::spawn(cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped()))
        .map_err(|e| e.to_string())?;
    let (status, stdout, stderr) =
        wait_child_cancellable_pred(tool_name, child, None, is_interrupted).map_err(|e| e.message().to_string())?;
    Ok(std::process::Output { status, stdout, stderr })
}

/// Checks `xiryu-tt --protocol` before any proof certificate is handed to it.
pub fn verify_tt_protocol(tt_bin: &Path) -> Result<(), TtRunErr> {
    if !is_executable_file(tt_bin) {
        return Err(TtRunErr::NotFound(format!(
            "kernel binary not built: {} (run `cd xiryu-kernel && cargo build`)",
            tt_bin.display()
        )));
    }
    let out = probe_output("xiryu-tt", Command::new(tt_bin).arg("--protocol"))
        .map_err(|e| TtRunErr::Tool(format!("cannot run xiryu-tt ({}): {e}", tt_bin.display())))?;
    let stdout = String::from_utf8(out.stdout).map_err(|_| {
        TtRunErr::Tool(format!(
            "xiryu-tt wrote non-UTF-8 output (exit code {})",
            format_exit_code(out.status)
        ))
    })?;
    let proto_ok = stdout == "xiryu-tt protocol 2\n"
        || (cfg!(windows) && stdout == "xiryu-tt protocol 2\r\n");
    if out.status.code() != Some(0) || !proto_ok {
        let got = stdout.trim().lines().last().unwrap_or("no protocol line");
        return Err(TtRunErr::Tool(format!(
            "kernel binary is stale or incompatible; run cd xiryu-kernel && cargo build \
             ({}: `--protocol` gave exit {} and {}, expected 'xiryu-tt protocol 2')",
            stale_kernel_path(tt_bin).display(),
            format_exit_code(out.status),
            crate::config_extract::py_repr(got)
        )));
    }
    Ok(())
}

/// Execute `xiryu-tt` on an in-memory `.xrytt` proof string via a private 0o444 snapshot.
pub fn run_tt_proof_text(
    tt_bin: &Path,
    xrytt_text: &str,
    skip_protocol_check: bool,
    cancel: Option<&AtomicBool>,
) -> Result<(String, String), TtRunErr> {
    let cancelled = || is_interrupted() || cancel.is_some_and(|c| c.load(Ordering::Acquire));
    if cancelled() {
        return Err(TtRunErr::Tool("verification cancelled".to_string()));
    }
    if skip_protocol_check {
        if !is_executable_file(tt_bin) {
            return Err(TtRunErr::NotFound(format!(
                "kernel binary not built: {} (run `cd xiryu-kernel && cargo build`)",
                tt_bin.display()
            )));
        }
    } else {
        verify_tt_protocol(tt_bin)?;
    }

    let tmp = TempDirGuard::new().map_err(|e| TtRunErr::Tool(e.message().to_string()))?;
    if cancelled() {
        return Err(TtRunErr::Tool("verification cancelled".to_string()));
    }
    let snap = tmp.path().join("proof.xrytt");
    let mut opts = fs::OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o444);
    }
    let mut file = opts
        .open(&snap)
        .map_err(|e| TtRunErr::Tool(format!("temporary file error: {e}")))?;
    file.write_all(xrytt_text.as_bytes())
        .and_then(|_| file.flush())
        .map_err(|e| TtRunErr::Tool(format!("temporary file error: {e}")))?;

    let child = TrackedChild::spawn(
        Command::new(tt_bin)
            .arg(&snap)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped()),
    )
    .map_err(|e| TtRunErr::Tool(format!("cannot run xiryu-tt ({}): {e}", tt_bin.display())))?;

    let (status, out_b, err_b) =
        wait_child_cancellable_pred("xiryu-tt", child, None, cancelled)
            .map_err(|e| TtRunErr::Tool(e.message().to_string()))?;

    let stdout = String::from_utf8(out_b).map_err(|_| {
        TtRunErr::Tool(format!(
            "xiryu-tt wrote non-UTF-8 output (exit code {})",
            format_exit_code(status)
        ))
    })?;
    let stderr = String::from_utf8(err_b).map_err(|_| {
        TtRunErr::Tool(format!(
            "xiryu-tt wrote non-UTF-8 output (exit code {})",
            format_exit_code(status)
        ))
    })?;

    match status.code() {
        Some(0) => Ok(("VERIFIED".to_string(), stdout.trim().to_string())),
        Some(1) => {
            let mut parts = Vec::new();
            let o = stdout.trim();
            let e = stderr.trim();
            if !o.is_empty() {
                parts.push(o);
            }
            if !e.is_empty() {
                parts.push(e);
            }
            Ok(("REJECTED".to_string(), parts.join("\n")))
        }
        // usage / IO / internal error (e.g. fresh-name counter overflow): no verdict
        Some(2) => {
            let last = last_line(&stderr, "");
            Err(TtRunErr::Tool(if last.is_empty() {
                "xiryu-tt stopped without a verdict (exit 2)".to_string()
            } else {
                format!("xiryu-tt stopped without a verdict (exit 2): {last}")
            }))
        }
        _ => Err(TtRunErr::Tool(abnormal_msg("xiryu-tt", status, &stderr))),
    }
}

/// Checks `xiryu-kernel --protocol` once before any UNSAT certificate is checked.
pub fn verify_kernel_protocol(kernel: &Path) -> Result<(), SolveError> {
    if !kernel.is_file() {
        return Err(SolveError::Tool(format!(
            "kernel binary not built: {} (run `cd xiryu-kernel && cargo build`)",
            kernel.display()
        )));
    }
    let out = probe_output("xiryu-kernel", Command::new(kernel).arg("--protocol"))
        .map_err(|e| SolveError::Tool(format!("cannot run xiryu-kernel ({}): {e}", kernel.display())))?;
    let stdout = String::from_utf8(out.stdout).map_err(|_| {
        SolveError::Tool(format!(
            "xiryu-kernel wrote non-UTF-8 output (exit code {})",
            format_exit_code(out.status)
        ))
    })?;
    let ker_proto_ok = stdout == "xiryu-kernel protocol 2\n"
        || (cfg!(windows) && stdout == "xiryu-kernel protocol 2\r\n");
    if out.status.code() != Some(0) || !ker_proto_ok {
        let got = stdout.trim().lines().last().unwrap_or("no protocol line");
        return Err(SolveError::Tool(format!(
            "kernel binary is stale or incompatible; run cd xiryu-kernel && cargo build \
             ({}: `--protocol` gave exit {} and {}, expected 'xiryu-kernel protocol 2')",
            stale_kernel_path(kernel).display(),
            format_exit_code(out.status),
            crate::config_extract::py_repr(got)
        )));
    }
    Ok(())
}

/// Exact mirror of `runner._validated_model`: every variable 1..=num_vars assigned once,
/// terminated by 0, and satisfies every CNF clause.
fn validated_model(stdout: &str, compiled: &CompiledCnf) -> Result<Vec<bool>, SolveError> {
    let bad = |why: String| {
        SolveError::Solver(format!("CaDiCaL answered SAT without a valid model ({why}); no verdict"))
    };
    let statuses: Vec<&str> = stdout
        .lines()
        .filter(|l| l.split_whitespace().next() == Some("s"))
        .map(|l| l.trim())
        .collect();
    if statuses != ["s SATISFIABLE"] {
        return Err(bad(format!("status lines {statuses:?}")));
    }

    let n = compiled.num_vars;
    let mut seen = vec![false; n + 1];
    let mut vals = vec![false; n + 1];
    let mut assigned_count = 0usize;
    let mut terminated = false;

    for line in stdout.lines() {
        let mut toks = line.split_whitespace();
        if toks.next() != Some("v") {
            continue;
        }
        for tok in toks {
            if terminated {
                return Err(bad("literal after the terminating 0".to_string()));
            }
            let lit: i64 = tok
                .parse()
                .map_err(|_| bad(format!("malformed literal {tok:?}")))?;
            if lit == 0 {
                terminated = true;
                continue;
            }
            let var = lit.unsigned_abs() as usize;
            if var > n {
                return Err(bad(format!("variable {var} out of range 1..{n}")));
            }
            let sign = lit > 0;
            if seen[var] {
                if vals[var] != sign {
                    return Err(bad(format!("variable {var} assigned twice with opposite values")));
                }
                return Err(bad(format!("variable {var} assigned twice")));
            }
            seen[var] = true;
            vals[var] = sign;
            assigned_count += 1;
        }
    }

    if !terminated {
        return Err(bad("value lines are not terminated by 0".to_string()));
    }
    if assigned_count != n {
        let missing = (1..=n).find(|&v| !seen[v]).unwrap_or(1);
        return Err(bad(format!(
            "{} variables unassigned, e.g. {missing}",
            n - assigned_count
        )));
    }
    for (i, clause) in compiled.clauses.iter().enumerate() {
        let ok = clause.iter().any(|&lit| {
            let v = lit.unsigned_abs() as usize;
            vals[v] == (lit > 0)
        });
        if !ok {
            return Err(bad(format!(
                "model falsifies clause {} of {}",
                i + 1,
                compiled.clauses.len()
            )));
        }
    }
    Ok(vals)
}

#[cfg(not(any(
    all(
        any(target_os = "linux", target_os = "android"),
        any(
            target_arch = "x86",
            target_arch = "x86_64",
            target_arch = "arm",
            target_arch = "aarch64",
            target_arch = "riscv64",
            target_arch = "powerpc",
            target_arch = "powerpc64",
            target_arch = "s390x",
            target_arch = "loongarch64"
        )
    ),
    target_os = "macos",
    target_os = "ios",
    target_os = "freebsd",
    target_os = "netbsd",
    target_os = "openbsd",
    target_os = "dragonfly"
)))]
fn read_pipe_bytes(pipe: Option<impl std::io::Read>) -> Vec<u8> {
    let mut buf = Vec::new();
    if let Some(mut r) = pipe {
        let _ = r.read_to_end(&mut buf);
    }
    buf
}

#[cfg(any(
    all(
        any(target_os = "linux", target_os = "android"),
        any(
            target_arch = "x86",
            target_arch = "x86_64",
            target_arch = "arm",
            target_arch = "aarch64",
            target_arch = "riscv64",
            target_arch = "powerpc",
            target_arch = "powerpc64",
            target_arch = "s390x",
            target_arch = "loongarch64"
        )
    ),
    target_os = "macos",
    target_os = "ios",
    target_os = "freebsd",
    target_os = "netbsd",
    target_os = "openbsd",
    target_os = "dragonfly"
))]
mod unix_poll {
    use std::io::{ErrorKind, Write as _};
    use std::os::unix::io::AsRawFd;
    use std::process::{ChildStderr, ChildStdin, ChildStdout, ExitStatus};
    use std::time::{Duration, Instant};

    use super::{SolveError, FAST_POLL_INTERVAL, FAST_POLL_WINDOW};
    use crate::mem_cap::TrackedChild;

    #[repr(C)]
    #[derive(Clone, Copy)]
    struct PollFd {
        fd: i32,
        events: i16,
        revents: i16,
    }

    #[cfg(any(target_os = "linux", target_os = "android"))]
    type Nfds = usize;
    #[cfg(not(any(target_os = "linux", target_os = "android")))]
    type Nfds = u32;

    const POLLIN: i16 = 0x0001;
    const POLLOUT: i16 = 0x0004;
    const POLLERR: i16 = 0x0008;
    const POLLHUP: i16 = 0x0010;
    const POLLNVAL: i16 = 0x0020;

    const F_GETFL: i32 = 3;
    const F_SETFL: i32 = 4;
    #[cfg(any(target_os = "linux", target_os = "android"))]
    const O_NONBLOCK: i32 = 0o4000;
    #[cfg(not(any(target_os = "linux", target_os = "android")))]
    const O_NONBLOCK: i32 = 0x0004;

    extern "C" {
        fn poll(fds: *mut PollFd, nfds: Nfds, timeout: i32) -> i32;
        fn fcntl(fd: i32, cmd: i32, ...) -> i32;
    }

    fn set_nonblocking(fd: i32) -> bool {
        // SAFETY: `fcntl(F_GETFL)` / `fcntl(F_SETFL)` on a valid owned pipe fd.
        unsafe {
            let flags = fcntl(fd, F_GETFL);
            if flags < 0 {
                return false;
            }
            fcntl(fd, F_SETFL, flags | O_NONBLOCK) != -1
        }
    }

    fn drain_pipe(pipe: &mut Option<impl std::io::Read>, out: &mut Vec<u8>) {
        let mut buf = [0u8; 4096];
        while let Some(r) = pipe.as_mut() {
            match r.read(&mut buf) {
                Ok(0) => {
                    *pipe = None;
                    break;
                }
                Ok(n) => out.extend_from_slice(&buf[..n]),
                Err(e) if e.kind() == ErrorKind::Interrupted => continue,
                Err(e) if e.kind() == ErrorKind::WouldBlock => break,
                Err(_) => {
                    *pipe = None;
                    break;
                }
            }
        }
    }

    fn write_stdin(
        tool_name: &str,
        pipe: &mut Option<ChildStdin>,
        data: &[u8],
        pos: &mut usize,
    ) -> Result<(), String> {
        while *pos < data.len() {
            let Some(w) = pipe.as_mut() else {
                return Ok(());
            };
            match w.write(&data[*pos..]) {
                Ok(0) => {
                    *pipe = None;
                    return Ok(());
                }
                Ok(n) => *pos += n,
                Err(e) if e.kind() == ErrorKind::Interrupted => continue,
                Err(e) if e.kind() == ErrorKind::WouldBlock => return Ok(()),
                Err(e) if e.kind() == ErrorKind::BrokenPipe => {
                    *pipe = None;
                    return Ok(());
                }
                Err(e) => {
                    *pipe = None;
                    return Err(format!("failed writing CNF to {tool_name}: {e}"));
                }
            }
        }
        *pipe = None;
        Ok(())
    }

    pub(super) fn wait_child<F>(
        tool_name: &str,
        mut child: TrackedChild,
        stdin_bytes: Option<&[u8]>,
        is_cancelled: F,
    ) -> Result<(ExitStatus, Vec<u8>, Vec<u8>), SolveError>
    where
        F: Fn() -> bool,
    {
        let mut stdout_pipe: Option<ChildStdout> = child.child_mut().stdout.take();
        let mut stderr_pipe: Option<ChildStderr> = child.child_mut().stderr.take();
        let mut stdin_pipe: Option<ChildStdin> = child.child_mut().stdin.take();

        let in_data = stdin_bytes.unwrap_or(&[]);
        if in_data.is_empty() {
            stdin_pipe = None;
        }

        let mut nb_ok = true;
        if let Some(ref p) = stdin_pipe {
            nb_ok &= set_nonblocking(p.as_raw_fd());
        }
        if let Some(ref p) = stdout_pipe {
            nb_ok &= set_nonblocking(p.as_raw_fd());
        }
        if let Some(ref p) = stderr_pipe {
            nb_ok &= set_nonblocking(p.as_raw_fd());
        }
        if !nb_ok {
            let _ = child.kill();
            let _ = child.wait();
            return Err(SolveError::Tool(format!(
                "failed configuring non-blocking pipes for {tool_name}"
            )));
        }

        let mut stdin_pos = 0usize;
        let mut stdin_err: Result<(), String> = Ok(());
        if stdin_pipe.is_some() {
            if let Err(msg) = write_stdin(tool_name, &mut stdin_pipe, in_data, &mut stdin_pos) {
                stdin_err = Err(msg);
            }
        }

        let mut out_res = Vec::new();
        let mut err_res = Vec::new();
        let mut exited = false;
        let mut cancelled = false;

        // Multiplex pipe I/O with poll(2) in the calling thread: zero helper threads spawned per
        // child and immediate wakeup when the child closes its pipes on exit.
        while stdin_pipe.is_some() || stdout_pipe.is_some() || stderr_pipe.is_some() {
            if is_cancelled() {
                let _ = child.kill();
                cancelled = true;
                break;
            }
            let mut fds = [PollFd { fd: -1, events: 0, revents: 0 }; 3];
            let mut tags = [0u8; 3];
            let mut nfds = 0usize;
            if let Some(ref p) = stdin_pipe {
                fds[nfds] = PollFd { fd: p.as_raw_fd(), events: POLLOUT, revents: 0 };
                tags[nfds] = 0;
                nfds += 1;
            }
            if let Some(ref p) = stdout_pipe {
                fds[nfds] = PollFd { fd: p.as_raw_fd(), events: POLLIN, revents: 0 };
                tags[nfds] = 1;
                nfds += 1;
            }
            if let Some(ref p) = stderr_pipe {
                fds[nfds] = PollFd { fd: p.as_raw_fd(), events: POLLIN, revents: 0 };
                tags[nfds] = 2;
                nfds += 1;
            }

            // SAFETY: `fds[..nfds]` contains valid open file descriptors for the duration of `poll`.
            let r = unsafe { poll(fds.as_mut_ptr(), nfds as Nfds, 2) };
            if r < 0 {
                let e = std::io::Error::last_os_error();
                if e.kind() == ErrorKind::Interrupted {
                    continue;
                }
                let _ = child.kill();
                stdin_err = Err(format!("failed waiting on {tool_name}: {e}"));
                break;
            }
            if r == 0 {
                match child.has_exited() {
                    Ok(true) => {
                        drain_pipe(&mut stdout_pipe, &mut out_res);
                        drain_pipe(&mut stderr_pipe, &mut err_res);
                        stdin_pipe = None;
                        exited = true;
                        break;
                    }
                    Ok(false) => continue,
                    Err(e) => {
                        let _ = child.kill();
                        stdin_err = Err(format!("failed waiting on {tool_name}: {e}"));
                        break;
                    }
                }
            }
            for i in 0..nfds {
                let rev = fds[i].revents;
                if rev == 0 {
                    continue;
                }
                match tags[i] {
                    0 => {
                        if (rev & POLLOUT) != 0 {
                            if let Err(msg) = write_stdin(tool_name, &mut stdin_pipe, in_data, &mut stdin_pos) {
                                if stdin_err.is_ok() {
                                    stdin_err = Err(msg);
                                }
                            }
                        } else if (rev & (POLLERR | POLLHUP | POLLNVAL)) != 0 {
                            stdin_pipe = None;
                        }
                    }
                    1 => drain_pipe(&mut stdout_pipe, &mut out_res),
                    _ => drain_pipe(&mut stderr_pipe, &mut err_res),
                }
            }
        }
        drop(stdin_pipe);
        drop(stdout_pipe);
        drop(stderr_pipe);

        if !exited && !cancelled && stdin_err.is_ok() {
            let started = Instant::now();
            let mut delay = Duration::from_micros(200);
            let mut yields = 0u8;
            loop {
                if is_cancelled() {
                    let _ = child.kill();
                    cancelled = true;
                    break;
                }
                match child.has_exited() {
                    Ok(true) => {
                        exited = true;
                        break;
                    }
                    Ok(false) => {
                        if yields < 2 {
                            yields += 1;
                            std::thread::yield_now();
                        } else if started.elapsed() < FAST_POLL_WINDOW {
                            std::thread::sleep(FAST_POLL_INTERVAL);
                        } else {
                            std::thread::sleep(delay);
                            delay = (delay * 2).min(Duration::from_millis(5));
                        }
                    }
                    Err(e) => {
                        let _ = child.kill();
                        stdin_err = Err(format!("failed waiting on {tool_name}: {e}"));
                        break;
                    }
                }
            }
        }

        let status = child.wait();
        if cancelled || is_cancelled() {
            return Err(SolveError::Tool(format!("{tool_name} cancelled")));
        }
        if let Err(msg) = stdin_err {
            return Err(SolveError::Tool(msg));
        }
        match status {
            Ok(st) if exited => Ok((st, out_res, err_res)),
            Ok(_) => Err(SolveError::Tool(format!("{tool_name} interrupted"))),
            Err(e) => Err(SolveError::Tool(format!("failed waiting on {tool_name}: {e}"))),
        }
    }
}

fn wait_child_cancellable_pred<F>(
    tool_name: &str,
    child: TrackedChild,
    stdin_bytes: Option<&[u8]>,
    is_cancelled: F,
) -> Result<(ExitStatus, Vec<u8>, Vec<u8>), SolveError>
where
    F: Fn() -> bool,
{
    #[cfg(any(
        all(
            any(target_os = "linux", target_os = "android"),
            any(
                target_arch = "x86",
                target_arch = "x86_64",
                target_arch = "arm",
                target_arch = "aarch64",
                target_arch = "riscv64",
                target_arch = "powerpc",
                target_arch = "powerpc64",
                target_arch = "s390x",
                target_arch = "loongarch64"
            )
        ),
        target_os = "macos",
        target_os = "ios",
        target_os = "freebsd",
        target_os = "netbsd",
        target_os = "openbsd",
        target_os = "dragonfly"
    ))]
    {
        unix_poll::wait_child(tool_name, child, stdin_bytes, is_cancelled)
    }

    #[cfg(not(any(
        all(
            any(target_os = "linux", target_os = "android"),
            any(
                target_arch = "x86",
                target_arch = "x86_64",
                target_arch = "arm",
                target_arch = "aarch64",
                target_arch = "riscv64",
                target_arch = "powerpc",
                target_arch = "powerpc64",
                target_arch = "s390x",
                target_arch = "loongarch64"
            )
        ),
        target_os = "macos",
        target_os = "ios",
        target_os = "freebsd",
        target_os = "netbsd",
        target_os = "openbsd",
        target_os = "dragonfly"
    )))]
    {
        let mut child = child;
        // The child is registered for the memory-cap exit (mem_cap.rs) from `spawn` on. Its exit is observed
        // without reaping it; `TrackedChild::wait` frees the registry slot and only then reaps.
        let stdout_pipe = child.child_mut().stdout.take();
        let stderr_pipe = child.child_mut().stderr.take();
        let stdin_pipe = child.child_mut().stdin.take();

        let (exited, out_res, err_res, stdin_err) = std::thread::scope(|s| {
            let h_in = stdin_pipe.map(|mut w| {
                s.spawn(move || -> std::io::Result<()> {
                    if let Some(bytes) = stdin_bytes {
                        if let Err(e) = w.write_all(bytes) {
                            if e.kind() != std::io::ErrorKind::BrokenPipe {
                                return Err(e);
                            }
                        }
                    }
                    Ok(())
                })
            });
            let h_out = s.spawn(move || read_pipe_bytes(stdout_pipe));
            let h_err = s.spawn(move || read_pipe_bytes(stderr_pipe));

            // Most SAT and proof checks of 1-step obligations finish within a few
            // milliseconds. Poll at a short fixed interval for the first
            // `FAST_POLL_WINDOW` so a finished child is noticed promptly, then back
            // off to the same 5 ms cancellation interval for long-running children.
            let started = std::time::Instant::now();
            let mut delay = Duration::from_micros(200);
            loop {
                if is_cancelled() {
                    let _ = child.kill();
                    return (
                        false,
                        h_out.join().unwrap_or_default(),
                        h_err.join().unwrap_or_default(),
                        Ok(()),
                    );
                }
                match child.has_exited() {
                    Ok(true) => break,
                    Ok(false) => {
                        if started.elapsed() < FAST_POLL_WINDOW {
                            std::thread::sleep(FAST_POLL_INTERVAL);
                        } else {
                            std::thread::sleep(delay);
                            delay = (delay * 2).min(Duration::from_millis(5));
                        }
                    }
                    Err(e) => {
                        let _ = child.kill();
                        let _ = h_out.join();
                        let _ = h_err.join();
                        return (
                            false,
                            Vec::new(),
                            Vec::new(),
                            Err(format!("failed waiting on {tool_name}: {e}")),
                        );
                    }
                }
            }
            let stdin_status = match h_in {
                Some(h) => match h.join() {
                    Ok(Ok(())) => Ok(()),
                    Ok(Err(e)) => Err(format!("failed writing CNF to {tool_name}: {e}")),
                    Err(_) => Err(format!("failed writing CNF to {tool_name}")),
                },
                None => Ok(()),
            };
            let out_b = h_out.join().unwrap_or_default();
            let err_b = h_err.join().unwrap_or_default();
            (true, out_b, err_b, stdin_status)
        });
        // Reap (a killed child ends at once); the slot is freed first.
        let status = child.wait();

        if is_cancelled() {
            return Err(SolveError::Tool(format!("{tool_name} cancelled")));
        }
        if let Err(msg) = stdin_err {
            return Err(SolveError::Tool(msg));
        }
        match status {
            Ok(st) if exited => Ok((st, out_res, err_res)),
            Ok(_) => Err(SolveError::Tool(format!("{tool_name} interrupted"))),
            Err(e) => Err(SolveError::Tool(format!("failed waiting on {tool_name}: {e}"))),
        }
    }
}

fn wait_child_cancellable(
    tool_name: &str,
    child: TrackedChild,
    stdin_bytes: Option<&[u8]>,
    cfg: &SolverConfig,
) -> Result<(ExitStatus, Vec<u8>, Vec<u8>), SolveError> {
    wait_child_cancellable_pred(tool_name, child, stdin_bytes, || cfg.is_cancelled())
}

/// Verified UNSAT obligation artifacts returned when capturing proof bundles.
#[derive(Debug, Clone)]
pub struct UnsatArtifact {
    pub cnf_bytes: Vec<u8>,
    pub drat_bytes: Vec<u8>,
    pub detail: String,
}

fn verify_drat_path_with_kernel<F>(
    kernel: &Path,
    cnf_bytes: &[u8],
    drat_path: &Path,
    is_cancelled: F,
) -> Result<Result<String, String>, SolveError>
where
    F: Fn() -> bool,
{
    let child = Command::new(kernel)
        .arg("-")
        .arg(drat_path)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn_tracked()
        .map_err(|e| {
            SolveError::Tool(format!(
                "cannot run xiryu-kernel ({}): {e}",
                kernel.display()
            ))
        })?;

    let (k_status, k_out_b, k_err_b) =
        wait_child_cancellable_pred("xiryu-kernel", child, Some(cnf_bytes), is_cancelled)?;
    let k_stdout = String::from_utf8(k_out_b).map_err(|_| {
        SolveError::Tool(format!(
            "xiryu-kernel wrote non-UTF-8 output (exit code {})",
            format_exit_code(k_status)
        ))
    })?;
    let k_stderr = String::from_utf8(k_err_b).map_err(|_| {
        SolveError::Tool(format!(
            "xiryu-kernel wrote non-UTF-8 output (exit code {})",
            format_exit_code(k_status)
        ))
    })?;

    match k_status.code() {
        Some(0) => {
            let trimmed = k_stdout.trim();
            let verified = trimmed.lines().any(|l| {
                let t = l.trim();
                t == "VERIFIED (UNSAT)" || t == "VERIFIED"
            });
            if !verified {
                Ok(Err(
                    "xiryu-kernel exited 0 without VERIFIED confirmation".to_string(),
                ))
            } else {
                Ok(Ok(trimmed.to_string()))
            }
        }
        Some(1) | Some(2) => Ok(Err(k_stderr.trim().to_string())),
        _ => Err(SolveError::Tool(abnormal_msg(
            "xiryu-kernel",
            k_status,
            &k_stderr,
        ))),
    }
}

/// Re-verify a saved CNF + DRAT proof pair using `xiryu-kernel` only (no SAT solver).
/// Returns `Ok(Ok(detail))` for VERIFIED, `Ok(Err(reason))` for REJECTED (exit 1/2),
/// and `Err(SolveError::Tool(_))` for kernel invocation or abnormal-exit errors.
pub fn verify_drat_with_kernel(
    kernel: &Path,
    cnf_bytes: &[u8],
    drat_bytes: &[u8],
) -> Result<Result<String, String>, SolveError> {
    let tmp = TempDirGuard::new()?;
    let drat_path = tmp.path().join("proof.drat");
    fs::write(&drat_path, drat_bytes)
        .map_err(|e| SolveError::Tool(format!("temporary file error: {e}")))?;
    verify_drat_path_with_kernel(kernel, cnf_bytes, &drat_path, is_interrupted)
}

pub fn solve_and_certify(cfg: &SolverConfig, compiled: &CompiledCnf) -> Result<SolveOutcome, SolveError> {
    let (outcome, _) = solve_and_certify_inner(cfg, compiled, false)?;
    Ok(outcome)
}

pub fn solve_and_certify_capturing(
    cfg: &SolverConfig,
    compiled: &CompiledCnf,
) -> Result<(SolveOutcome, Option<UnsatArtifact>), SolveError> {
    solve_and_certify_inner(cfg, compiled, true)
}

fn solve_and_certify_inner(
    cfg: &SolverConfig,
    compiled: &CompiledCnf,
    capture_unsat: bool,
) -> Result<(SolveOutcome, Option<UnsatArtifact>), SolveError> {
    if cfg.is_cancelled() {
        return Err(SolveError::Tool("verification cancelled".to_string()));
    }
    let data = compiled.to_dimacs_bytes();
    let tmp = TempDirGuard::new()?;
    if cfg.is_cancelled() {
        return Err(SolveError::Tool("verification cancelled".to_string()));
    }
    let cnf_path = tmp.path().join("problem.cnf");
    let drat_path = tmp.path().join("proof.drat");
    fs::write(&cnf_path, &data).map_err(|e| SolveError::Tool(format!("temporary file error: {e}")))?;

    // Suppress CaDiCaL's per-query statistics while retaining status, model and proof.
    // Keep an explicit override and the existing argv for solver wrappers.
    let quiet = std::env::var_os("CADICAL_QUIET").unwrap_or_else(|| "1".into());
    let cad_child = Command::new(&cfg.cadical)
        .env("CADICAL_QUIET", quiet)
        .arg("--no-binary")
        .arg(&cnf_path)
        .arg(&drat_path)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn_tracked()
        .map_err(|e| {
            SolveError::Solver(format!(
                "cannot run CaDiCaL ({}): {e}",
                cfg.cadical.display()
            ))
        })?;
    let (cad_status, cad_out_b, cad_err_b) =
        wait_child_cancellable("CaDiCaL", cad_child, None, cfg)?;

    let cad_stdout = String::from_utf8(cad_out_b).map_err(|_| {
        SolveError::Solver(format!(
            "CaDiCaL wrote non-UTF-8 output (exit code {})",
            format_exit_code(cad_status)
        ))
    })?;
    let cad_stderr = String::from_utf8(cad_err_b).map_err(|_| {
        SolveError::Solver(format!(
            "CaDiCaL wrote non-UTF-8 output (exit code {})",
            format_exit_code(cad_status)
        ))
    })?;

    match cad_status.code() {
        Some(10) => {
            let vals = validated_model(&cad_stdout, compiled)?;
            Ok((SolveOutcome::Sat(vals), None))
        }
        Some(20) => {
            if cfg.is_cancelled() {
                return Err(SolveError::Tool("verification cancelled".to_string()));
            }
            if !drat_path.is_file() {
                return Err(SolveError::Solver(
                    "CaDiCaL answered UNSAT but wrote no proof file; no verdict".to_string(),
                ));
            }
            let kernel_res = verify_drat_path_with_kernel(&cfg.kernel, &data, &drat_path, || {
                cfg.is_cancelled()
            })?;
            match kernel_res {
                Ok(detail) => {
                    let artifact = if capture_unsat {
                        let drat_bytes = fs::read(&drat_path).map_err(|e| {
                            SolveError::Tool(format!("cannot read CaDiCaL DRAT proof: {e}"))
                        })?;
                        Some(UnsatArtifact {
                            cnf_bytes: data,
                            drat_bytes,
                            detail: detail.clone(),
                        })
                    } else {
                        None
                    };
                    Ok((SolveOutcome::Unsat(detail), artifact))
                }
                Err(reason) => Ok((SolveOutcome::Rejected(reason), None)),
            }
        }
        Some(c) => {
            let msg = last_line(&cad_stderr, &cad_stdout);
            if msg.is_empty() {
                Err(SolveError::Solver(format!("CaDiCaL exited with code {c}")))
            } else {
                Err(SolveError::Solver(format!("CaDiCaL exited with code {c}: {msg}")))
            }
        }
        None => Err(SolveError::Solver(abnormal_msg(
            "CaDiCaL",
            cad_status,
            &cad_stderr,
        ))),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_cnf() -> CompiledCnf {
        CompiledCnf {
            steps: 0,
            num_atoms: 2,
            num_vars: 2,
            clauses: vec![vec![1, 2], vec![-1, 2]],
            loop_vars: Vec::new(),
        }
    }

    #[cfg(unix)]
    #[test]
    fn cancellation_while_waiting_discards_output() {
        let child = Command::new("sleep")
            .arg("10")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn_tracked()
            .unwrap();
        let pid = child.key().unwrap();
        let polls = std::cell::Cell::new(0);
        let result = wait_child_cancellable_pred("fixture", child, None, || {
            // The child is registered for the memory-cap exit while it runs.
            if polls.get() < 8 {
                assert!(crate::mem_cap::is_tracked(pid));
            }
            polls.set(polls.get() + 1);
            polls.get() >= 8
        });
        assert!(matches!(result, Err(SolveError::Tool(m)) if m == "fixture cancelled"));
        assert!(!crate::mem_cap::is_tracked(pid));
    }

    #[cfg(unix)]
    #[test]
    fn poll_handles_large_stdin_stdout_and_early_exit_without_deadlock() {
        // Larger than Linux/macOS default 64 KiB pipe buffer so POLLOUT + POLLIN must interleave.
        let payload = vec![b'x'; 256 * 1024];
        let child = Command::new("cat")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn_tracked()
            .unwrap();
        let (st, out, err) = wait_child_cancellable_pred("cat", child, Some(&payload), || false).unwrap();
        assert!(st.success());
        assert_eq!(out.len(), payload.len());
        assert_eq!(out, payload);
        assert!(err.is_empty());

        // Child exits immediately without reading stdin: BrokenPipe must be ignored cleanly.
        let child2 = Command::new("true")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn_tracked()
            .unwrap();
        let (st2, out2, err2) = wait_child_cancellable_pred("true", child2, Some(&payload), || false).unwrap();
        assert!(st2.success());
        assert!(out2.is_empty());
        assert!(err2.is_empty());
    }

    #[test]
    fn validated_model_checks_all_conditions() {
        let cnf = sample_cnf();
        let ok = validated_model("s SATISFIABLE\nv 1 2 0\n", &cnf).unwrap();
        assert_eq!(ok[1], true);
        assert_eq!(ok[2], true);

        assert!(validated_model("s SATISFIABLE\n", &cnf).is_err());
        assert!(validated_model("s SATISFIABLE\nv 1 -1 2 0\n", &cnf).is_err());
        assert!(validated_model("s SATISFIABLE\nv 1 -2 0\n", &cnf).is_err());
        assert!(validated_model("s SATISFIABLE\nv 1 0\n", &cnf).is_err());
        assert!(validated_model("s SATISFIABLE\nv 1 2 3 0\n", &cnf).is_err());
    }

    /// xiryu-tt exit codes: 0 VERIFIED, 1 REJECTED, 2 no verdict (usage / IO / internal error
    /// such as the fresh-name counter overflow) -> ERROR with the kernel's message, never a
    /// REJECTED proof; any other code -> ERROR as well.
    #[cfg(unix)]
    #[test]
    fn tt_exit_codes_map_to_verdict_or_error() {
        let dir = std::env::temp_dir().join(format!("xiryu-solver-tt-exit-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let fake = |name: &str, body: &str| {
            let p = dir.join(name);
            crate::solver::write_test_script(&p, body);
            p
        };
        let run = |p: &Path| run_tt_proof_text(p, "(def a Nat Zero)", true, None);

        let ok = fake("ok.sh", "#!/bin/sh\necho 'QED [a]'\nexit 0\n");
        assert_eq!(run(&ok).unwrap().0, "VERIFIED");
        let rej = fake("rej.sh", "#!/bin/sh\necho 'REJECTED [a]: no' >&2\nexit 1\n");
        assert_eq!(run(&rej).unwrap().0, "REJECTED");
        let ovf = fake(
            "ovf.sh",
            "#!/bin/sh\necho 'ERROR: internal error: fresh-name counter overflow (no verdict)' >&2\nexit 2\n",
        );
        match run(&ovf) {
            Err(TtRunErr::Tool(m)) => assert_eq!(
                m,
                "xiryu-tt stopped without a verdict (exit 2): ERROR: internal error: fresh-name counter overflow (no verdict)"
            ),
            other => panic!("exit 2 must be an ERROR without a verdict, got {other:?}"),
        }
        let quiet2 = fake("quiet2.sh", "#!/bin/sh\nexit 2\n");
        match run(&quiet2) {
            Err(TtRunErr::Tool(m)) => assert_eq!(m, "xiryu-tt stopped without a verdict (exit 2)"),
            other => panic!("{other:?}"),
        }
        let e3 = fake("e3.sh", "#!/bin/sh\necho boom >&2\nexit 3\n");
        match run(&e3) {
            Err(TtRunErr::Tool(m)) => assert!(m.contains("unexpected code 3"), "{m}"),
            other => panic!("{other:?}"),
        }
        let _ = fs::remove_dir_all(&dir);
    }
}

/// Test helper: write an executable script without ever holding a writable fd to it in this process.
/// A writable fd held here can be inherited by a child that another test thread is forking at that
/// moment (between fork and exec), and exec of the script then fails with ETXTBSY ("Text file busy").
/// `sh` writes and closes the file in its own process instead.
#[cfg(all(test, unix))]
pub(crate) fn write_test_script(path: &std::path::Path, body: &str) {
    use std::io::Write as _;
    use std::process::{Command, Stdio};
    let mut child = Command::new("sh")
        .arg("-c")
        .arg("cat > \"$1\" && chmod 755 \"$1\"")
        .arg("sh")
        .arg(path)
        .stdin(Stdio::piped())
        .spawn()
        .expect("spawn sh to write a test script");
    child.stdin.take().unwrap().write_all(body.as_bytes()).unwrap();
    assert!(child.wait().unwrap().success(), "writing test script {}", path.display());
}
