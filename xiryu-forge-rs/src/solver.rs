//! Subprocess SAT solving (`cadical`) + TCB DRAT certification (`xiryu-kernel`),
//! exhaustive SAT clause model validation, and RAII temp directory management.

use std::fs;
use std::io::Write as _;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::cnf::CompiledCnf;

static TEMP_SEQ: AtomicU64 = AtomicU64::new(0);

#[derive(Debug, Clone)]
pub struct SolverConfig {
    pub cadical: PathBuf,
    pub kernel: PathBuf,
    pub threads: usize,
    pub skip_protocol_check: bool,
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

struct TempDirGuard(PathBuf);

impl TempDirGuard {
    fn new() -> Result<Self, SolveError> {
        let seq = TEMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let pid = std::process::id();
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let dir = std::env::temp_dir().join(format!("xiryu-rs-{pid}-{seq}-{nanos}"));
        fs::create_dir(&dir).map_err(|e| SolveError::Tool(format!("temporary file error: {e}")))?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = fs::set_permissions(&dir, fs::Permissions::from_mode(0o700));
        }
        Ok(Self(dir))
    }

    fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDirGuard {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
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

/// Checks `xiryu-kernel --protocol` once before any UNSAT certificate is checked.
pub fn verify_kernel_protocol(kernel: &Path) -> Result<(), SolveError> {
    if !kernel.is_file() {
        return Err(SolveError::Tool(format!(
            "kernel binary not built: {} (run `cd xiryu-kernel && cargo build`)",
            kernel.display()
        )));
    }
    let out = Command::new(kernel)
        .arg("--protocol")
        .stdin(Stdio::null())
        .output()
        .map_err(|e| SolveError::Tool(format!("cannot run xiryu-kernel ({}): {e}", kernel.display())))?;
    let stdout = String::from_utf8(out.stdout).map_err(|_| {
        SolveError::Tool(format!(
            "xiryu-kernel wrote non-UTF-8 output (exit code {:?})",
            out.status.code()
        ))
    })?;
    if out.status.code() != Some(0) || stdout != "xiryu-kernel protocol 2\n" {
        let got = stdout.trim().lines().last().unwrap_or("no protocol line");
        return Err(SolveError::Tool(format!(
            "kernel binary is stale or incompatible; run cd xiryu-kernel && cargo build \
             ({}: `--protocol` gave exit {:?} and {:?}, expected \"xiryu-kernel protocol 2\\n\")",
            kernel.display(),
            out.status.code(),
            got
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

pub fn solve_and_certify(cfg: &SolverConfig, compiled: &CompiledCnf) -> Result<SolveOutcome, SolveError> {
    let data = compiled.to_dimacs_bytes();
    let tmp = TempDirGuard::new()?;
    let cnf_path = tmp.path().join("problem.cnf");
    let drat_path = tmp.path().join("proof.drat");
    fs::write(&cnf_path, &data).map_err(|e| SolveError::Tool(format!("temporary file error: {e}")))?;

    let cad_out = Command::new(&cfg.cadical)
        .arg("--no-binary")
        .arg(&cnf_path)
        .arg(&drat_path)
        .stdin(Stdio::null())
        .output()
        .map_err(|e| {
            SolveError::Solver(format!(
                "cannot run CaDiCaL ({}): {e}",
                cfg.cadical.display()
            ))
        })?;

    let cad_stdout = String::from_utf8(cad_out.stdout).map_err(|_| {
        SolveError::Solver(format!(
            "CaDiCaL wrote non-UTF-8 output (exit code {:?})",
            cad_out.status.code()
        ))
    })?;
    let cad_stderr = String::from_utf8(cad_out.stderr).map_err(|_| {
        SolveError::Solver(format!(
            "CaDiCaL wrote non-UTF-8 output (exit code {:?})",
            cad_out.status.code()
        ))
    })?;

    match cad_out.status.code() {
        Some(10) => {
            let vals = validated_model(&cad_stdout, compiled)?;
            Ok(SolveOutcome::Sat(vals))
        }
        Some(20) => {
            if !drat_path.is_file() {
                return Err(SolveError::Solver(
                    "CaDiCaL answered UNSAT but wrote no proof file; no verdict".to_string(),
                ));
            }
            let mut child = Command::new(&cfg.kernel)
                .arg("-")
                .arg(&drat_path)
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped())
                .spawn()
                .map_err(|e| {
                    SolveError::Tool(format!(
                        "cannot run xiryu-kernel ({}): {e}",
                        cfg.kernel.display()
                    ))
                })?;

            if let Some(mut stdin) = child.stdin.take() {
                if let Err(e) = stdin.write_all(&data) {
                    if e.kind() != std::io::ErrorKind::BrokenPipe {
                        return Err(SolveError::Tool(format!(
                            "failed writing CNF to xiryu-kernel: {e}"
                        )));
                    }
                }
            }
            let k_out = child.wait_with_output().map_err(|e| {
                SolveError::Tool(format!("failed waiting on xiryu-kernel: {e}"))
            })?;
            let k_stdout = String::from_utf8(k_out.stdout).map_err(|_| {
                SolveError::Tool(format!(
                    "xiryu-kernel wrote non-UTF-8 output (exit code {:?})",
                    k_out.status.code()
                ))
            })?;
            let k_stderr = String::from_utf8(k_out.stderr).map_err(|_| {
                SolveError::Tool(format!(
                    "xiryu-kernel wrote non-UTF-8 output (exit code {:?})",
                    k_out.status.code()
                ))
            })?;

            match k_out.status.code() {
                Some(0) => Ok(SolveOutcome::Unsat(k_stdout.trim().to_string())),
                Some(1) | Some(2) => Ok(SolveOutcome::Rejected(k_stderr.trim().to_string())),
                _ => Err(SolveError::Tool(abnormal_msg(
                    "xiryu-kernel",
                    k_out.status,
                    &k_stderr,
                ))),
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
            cad_out.status,
            &cad_stderr,
        ))),
    }
}
