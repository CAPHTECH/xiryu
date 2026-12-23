//! The implementation process: an argument list without a shell, its own process group, bounded reads and a
//! deadline for every answer.
use std::io::{Read, Write};
use std::process::{Child as Process, Command, Stdio};
use std::sync::mpsc::{channel, sync_channel, Receiver, RecvTimeoutError, Sender};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use super::{short, ConfErr, MAX_LOG_DETAIL};
use crate::json::Json;
use crate::solver::TempDirGuard;
use crate::trace_json::{code_points, loads, PyVal};

const MAX_LINE_BYTES: usize = 1 << 20;
const STDERR_TAIL_BYTES: usize = 4096;
/// A child that floods stdout blocks on its own pipe instead of growing this process.
const MAX_QUEUED_LINES: usize = 8;
const MAX_DECIMAL_EXPONENT: i64 = 1000;
const GRACE: Duration = Duration::from_secs(1);

enum Line {
    Full(Vec<u8>),
    Partial(Vec<u8>),
    TooLong,
    Eof,
}

pub use group::end_if_caught;

pub struct Child {
    process: Process,
    timeout: Duration,
    requests: Option<Sender<Vec<u8>>>,
    written: Receiver<bool>,
    lines: Receiver<Line>,
    stderr: Arc<Mutex<Vec<u8>>>,
    stderr_done: Receiver<()>,
    /// What the child wrote after its last answer.
    pub trailing: Option<String>,
    killed: bool,
    tie: group::Tie,
    /// Its `TMPDIR`, removed after the process group is gone.
    _files: TempDirGuard,
    /// Dropped last: from then on a signal ends this process as usual, also while it waits to write its output.
    _armed: group::Armed,
}

fn read_lines(mut out: impl Read, send: impl Fn(Line) -> bool) {
    let mut buf: Vec<u8> = vec![];
    let mut chunk = vec![0; 65536];
    loop {
        let n = match out.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => n,
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(_) => break,
        };
        let mut rest = &chunk[..n];
        while let Some(i) = rest.iter().position(|b| *b == b'\n') {
            buf.extend(&rest[..i]);
            rest = &rest[i + 1..];
            let line = if buf.len() > MAX_LINE_BYTES { Line::TooLong } else { Line::Full(std::mem::take(&mut buf)) };
            let last = matches!(line, Line::TooLong);
            if !send(line) || last {
                return;
            }
        }
        buf.extend(rest);
        if buf.len() > MAX_LINE_BYTES {
            send(Line::TooLong);
            return;
        }
    }
    if !buf.is_empty() && !send(Line::Partial(buf)) {
        return;
    }
    send(Line::Eof);
}

impl Child {
    pub fn start(argv: &[String], timeout: f64) -> Result<Child, ConfErr> {
        let mut cmd = Command::new(&argv[0]);
        cmd.args(&argv[1..]).stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
        // Before anything exists that a signal could leave behind.
        let armed = group::Armed::new();
        let files = TempDirGuard::new().map_err(|e| ConfErr::msg(e.message()))?;
        cmd.env("TMPDIR", files.path());
        if cfg!(windows) {
            cmd.env("TEMP", files.path()).env("TMP", files.path());
        }
        group::separate(&mut cmd);
        let mut process = cmd.spawn().map_err(|e| {
            ConfErr::msg(format!("cannot start --cmd {}: {}", crate::py_text::py_repr(&argv[0]), crate::py_text::py_strerror(&e)))
        })?;
        let tie = group::tie(&process);
        let (Some(mut stdin), Some(stdout), Some(mut stderr)) = (process.stdin.take(), process.stdout.take(), process.stderr.take())
        else {
            return ConfErr::fail("internal error: the implementation has no pipes; no verdict");
        };
        // Writes leave the caller, so that a full stdin pipe still has a deadline. The thread owns the pipe:
        // it closes when the sender is dropped.
        let (requests, incoming) = channel::<Vec<u8>>();
        let (report, written) = channel();
        std::thread::spawn(move || {
            for line in incoming {
                let ok = stdin.write_all(&line).and_then(|()| stdin.flush()).is_ok();
                if report.send(ok).is_err() || !ok {
                    return;
                }
            }
        });
        let (send, lines) = sync_channel(MAX_QUEUED_LINES);
        std::thread::spawn(move || read_lines(stdout, |l| send.send(l).is_ok()));
        let tail = Arc::new(Mutex::new(vec![]));
        let (done, stderr_done) = channel();
        let shared = Arc::clone(&tail);
        std::thread::spawn(move || {
            let mut chunk = [0; 8192];
            while let Ok(n @ 1..) = stderr.read(&mut chunk) {
                if let Ok(mut t) = shared.lock() {
                    t.extend(&chunk[..n]);
                    let extra = t.len().saturating_sub(STDERR_TAIL_BYTES);
                    t.drain(..extra);
                }
            }
            let _ = done.send(());
        });
        Ok(Child {
            process,
            timeout: Duration::from_secs_f64(timeout),
            requests: Some(requests),
            written,
            lines,
            stderr: tail,
            stderr_done,
            trailing: None,
            killed: false,
            tie,
            _files: files,
            _armed: armed,
        })
    }

    fn wait(&mut self, limit: Duration) -> Option<i32> {
        let end = Instant::now() + limit;
        let mut pause = Duration::from_micros(100);
        loop {
            match self.process.try_wait() {
                Ok(Some(status)) => return Some(group::code(status)),
                Ok(None) if Instant::now() < end => std::thread::sleep(pause),
                _ => return None,
            }
            pause = (pause * 2).min(Duration::from_millis(5));
        }
    }

    pub fn stderr_tail(&mut self) -> String {
        if matches!(self.process.try_wait(), Ok(Some(_))) {
            let _ = self.stderr_done.recv_timeout(GRACE);
        }
        let bytes = self.stderr.lock().map(|t| t.clone()).unwrap_or_default();
        let text = String::from_utf8_lossy(&bytes).split_whitespace().collect::<Vec<_>>().join(" ");
        let n = text.chars().count();
        // The end of stderr is where the cause usually is.
        let shown = if n > MAX_LOG_DETAIL {
            format!("...{}", text.chars().skip(n - (MAX_LOG_DETAIL - 3)).collect::<String>())
        } else {
            text
        };
        if shown.is_empty() { shown } else { format!(" (stderr tail: {shown})") }
    }

    fn exit_note(&mut self) -> String {
        self.wait(GRACE).map_or(String::new(), |c| format!(" (exit code {c})"))
    }

    /// Send one request and read its answer, a JSON object.
    pub fn request(&mut self, msg: &Json, what: &str) -> Result<PyVal, ConfErr> {
        if group::caught() {
            return ConfErr::fail("terminated by a signal");
        }
        let sent = self.requests.as_ref().is_some_and(|r| r.send((msg.to_json_string() + "\n").into_bytes()).is_ok());
        let ok = if sent { self.written.recv_timeout(self.timeout) } else { Ok(false) };
        let limit = self.timeout.as_secs_f64();
        match ok {
            Ok(true) => {}
            Err(RecvTimeoutError::Timeout) => {
                let tail = self.stderr_tail();
                return ConfErr::fail(format!("implementation did not read {what} within {limit}s (--timeout){tail}"));
            }
            _ => {
                let note = self.exit_note() + &self.stderr_tail();
                return ConfErr::fail(format!("implementation stopped reading stdin before {what}{note}"));
            }
        }
        let partial = match self.lines.recv_timeout(self.timeout) {
            Ok(Line::Full(data)) => return answer(&data, &format!("implementation answer to {what}")),
            Err(RecvTimeoutError::Timeout) => {
                let tail = self.stderr_tail();
                return ConfErr::fail(format!("implementation did not answer {what} within {limit}s (--timeout){tail}"));
            }
            Ok(Line::TooLong) => {
                return ConfErr::fail(format!("implementation answer to {what} exceeds {MAX_LINE_BYTES} bytes"));
            }
            Ok(Line::Partial(_)) => " (an unterminated line was discarded)",
            Ok(Line::Eof) | Err(RecvTimeoutError::Disconnected) => "",
        };
        let note = self.exit_note() + &self.stderr_tail();
        ConfErr::fail(format!("implementation exited before answering {what}{partial}{note}"))
    }

    /// Close stdin and wait; the exit code, or none if the child had to be killed. Stdout carries only the
    /// protocol, so anything after the last answer is recorded.
    pub fn close(&mut self) -> Option<i32> {
        self.requests = None;
        let code = self.wait(self.timeout);
        let end = Instant::now() + GRACE;
        while let Ok(line) = self.lines.recv_timeout(end.saturating_duration_since(Instant::now())) {
            let text = |d: &[u8]| short(&String::from_utf8_lossy(&d[..d.len().min(200)]));
            let note = match line {
                Line::Eof => break,
                Line::Full(d) => format!("an unsolicited line: {}", text(&d)),
                Line::Partial(d) => format!("an unterminated line: {}", text(&d)),
                Line::TooLong => "an oversized line".to_owned(),
            };
            self.trailing.get_or_insert(note);
        }
        self.kill();
        code
    }

    fn kill(&mut self) {
        if !std::mem::replace(&mut self.killed, true) {
            self.requests = None;
            group::kill(&mut self.process, &mut self.tie);
            self.wait(Duration::from_secs(5));
            group::release();
        }
    }
}

impl Drop for Child {
    fn drop(&mut self) {
        self.kill();
    }
}

/// Parse strictly: no duplicate keys, no `NaN`, no lone surrogates, no extreme exponents.
fn answer(data: &[u8], ctx: &str) -> Result<PyVal, ConfErr> {
    let text = std::str::from_utf8(data)
        .map_err(|e| ConfErr::msg(format!("{ctx} is not UTF-8 ({})", crate::py_text::py_utf8_reason(data, &e))))?;
    let v = strict_json(text, ctx)?;
    if !matches!(v, PyVal::Dict(_)) {
        return ConfErr::fail(format!("{ctx} must be a JSON object"));
    }
    Ok(v)
}

pub fn strict_json(text: &str, ctx: &str) -> Result<PyVal, ConfErr> {
    let doc = loads(text).map_err(|e| ConfErr::Msg(e.message(ctx)))?;
    let check = |s: &str| match code_points(s).into_iter().find(|c| (0xD800..0xE000).contains(c)) {
        Some(c) => ConfErr::fail(format!("{ctx}: invalid JSON (lone surrogate \\u{c:04x} is not Unicode text)")),
        None => Ok(()),
    };
    let mut stack = vec![&doc];
    while let Some(v) = stack.pop() {
        match v {
            PyVal::Str(s) => check(s)?,
            PyVal::List(xs) => stack.extend(xs),
            PyVal::Dict(ps) => {
                for (k, v) in ps {
                    check(k)?;
                    stack.push(v);
                }
            }
            PyVal::Float(t) if !exponent_ok(t) => {
                let shown: String = t.chars().take(40).collect();
                return ConfErr::fail(format!(
                    "{ctx}: invalid JSON (number {shown} exceeds the supported exponent range (|exponent| <= {MAX_DECIMAL_EXPONENT}))"
                ));
            }
            _ => {}
        }
    }
    Ok(doc)
}

/// The exponent of the first significant digit is within the limit (always, for zero).
fn exponent_ok(text: &str) -> bool {
    let (body, exp) = text.split_once(['e', 'E']).unwrap_or((text, "0"));
    let digits = body.trim_start_matches('-');
    let (whole, frac) = digits.split_once('.').unwrap_or((digits, ""));
    let all = format!("{whole}{frac}");
    let Some(lead) = all.find(|c| c != '0') else { return true };
    exp.parse::<i64>().is_ok_and(|e| (e + whole.len() as i64 - 1 - lead as i64).abs() <= MAX_DECIMAL_EXPONENT)
}

#[cfg(unix)]
mod group {
    use std::os::unix::process::{CommandExt, ExitStatusExt};
    use std::process::{Child, Command, ExitStatus};
    use std::sync::atomic::{AtomicI32, Ordering};

    const SIGKILL: i32 = 9;
    const SIG_DFL: usize = 0;
    const SIG_IGN: usize = 1;
    extern "C" {
        fn setsid() -> i32;
        #[link_name = "kill"]
        fn send_signal(pid: i32, sig: i32) -> i32;
        fn signal(sig: i32, handler: usize) -> usize;
    }
    /// The process group to end with this process; 0 for none.
    static ACTIVE: AtomicI32 = AtomicI32::new(0);

    pub fn separate(cmd: &mut Command) {
        // SAFETY: setsid is async-signal-safe and touches no memory of this process.
        unsafe {
            cmd.pre_exec(|| if setsid() < 0 { Err(std::io::Error::last_os_error()) } else { Ok(()) });
        }
    }

    /// The signal that ends this run; 0 for none.
    static CAUGHT: AtomicI32 = AtomicI32::new(0);

    /// The child has its own session, so a terminal's Ctrl-C reaches only this process. Ending the group also ends
    /// every wait for an answer; the run then removes its files and `end_if_caught` reports the signal. A second
    /// signal ends this process at once. Only async-signal-safe calls are made here.
    extern "C" fn stop(sig: i32) {
        // In this order: `tie` sets the group first and then looks for a signal, so one of the two ends the group.
        let repeated = CAUGHT.swap(sig, Ordering::SeqCst) != 0;
        let pid = ACTIVE.load(Ordering::SeqCst);
        // SAFETY: plain system calls.
        unsafe {
            if pid > 0 {
                send_signal(-pid, SIGKILL);
            }
            if repeated {
                signal(sig, SIG_DFL);
                send_signal(std::process::id() as i32, sig);
            }
        }
    }

    pub fn caught() -> bool {
        CAUGHT.load(Ordering::SeqCst) != 0
    }

    /// Report a caught signal and die by it.
    pub fn end_if_caught() {
        use std::io::Write;
        let sig = CAUGHT.load(Ordering::SeqCst);
        if sig != 0 {
            let _ = writeln!(std::io::stderr().lock(), "[xiryu] ERROR: terminated by signal {sig}");
            // SAFETY: plain system calls.
            unsafe {
                signal(sig, SIG_DFL);
                send_signal(std::process::id() as i32, sig);
            }
        }
    }

    fn handle(handler: usize) {
        for sig in [1, 2, 15] {
            // SAFETY: the handler only makes async-signal-safe calls; an ignored signal stays ignored.
            unsafe {
                if signal(sig, handler) == SIG_IGN {
                    signal(sig, SIG_IGN);
                }
            }
        }
    }

    /// Catches the signals that end this process while a child exists. The child's `exec` resets them.
    pub struct Armed;

    impl Armed {
        pub fn new() -> Self {
            handle(stop as extern "C" fn(i32) as usize);
            Armed
        }
    }

    impl Drop for Armed {
        fn drop(&mut self) {
            // A caught signal is still to be reported by `end_if_caught`.
            if !caught() {
                handle(SIG_DFL);
            }
        }
    }

    pub type Tie = ();

    /// End the group of `child` with this process, also if a signal came while it started.
    pub fn tie(child: &Child) -> Tie {
        ACTIVE.store(child.id() as i32, Ordering::SeqCst);
        if caught() {
            // SAFETY: a signal to the group this process created.
            unsafe {
                send_signal(-(child.id() as i32), SIGKILL);
            }
        }
    }
    pub fn release() {
        ACTIVE.store(0, Ordering::SeqCst);
    }

    pub fn kill(child: &mut Child, _tie: &mut Tie) {
        // SAFETY: a signal to the group this process created.
        unsafe {
            send_signal(-(child.id() as i32), SIGKILL);
        }
    }

    /// As Python's `returncode`: a signal death is negative.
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
    pub struct Armed;

    impl Armed {
        pub fn new() -> Self {
            Armed
        }
    }

    /// Ends the child and what it started, also if this process is ended by force or the child exits first.
    pub type Tie = Option<Job>;

    pub fn tie(child: &Child) -> Tie {
        Job::of(child)
    }
    pub fn release() {}
    pub fn caught() -> bool {
        false
    }
    pub fn end_if_caught() {}
    pub fn kill(child: &mut Child, tie: &mut Tie) {
        if tie.take().is_some() {
            return;
        }
        let tool = std::env::var_os("SystemRoot")
            .map_or_else(|| "taskkill".into(), |r| std::path::PathBuf::from(r).join("System32").join("taskkill.exe"));
        let _ = Command::new(tool).args(["/F", "/T", "/PID", &child.id().to_string()])
            .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null()).status();
        let _ = child.kill();
    }
    pub fn code(status: ExitStatus) -> i32 {
        status.code().unwrap_or(1)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn numbers_outside_the_exponent_range_are_refused() {
        for (text, ok) in [("1e1000", true), ("1e1001", false), ("0e99999", true), ("0.001e1003", true), ("12.5e-1002", false)] {
            assert_eq!(strict_json(text, "x").is_ok(), ok, "{text}");
        }
        assert!(strict_json("{\"a\":\"\\ud800\"}", "x").is_err());
        assert!(strict_json("{\"a\":1,\"a\":1}", "x").is_err());
    }
}
