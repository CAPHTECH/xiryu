//! Shared std-only helpers for the integration tests (no external crates).
#![allow(dead_code)]

use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

/// Tiny deterministic PRNG (SplitMix64). Fixed seeds make every fuzz run reproducible.
pub struct Rng(u64);

impl Rng {
    pub fn new(seed: u64) -> Self {
        Rng(seed)
    }
    pub fn next_u64(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }
    /// Uniform-ish in [0, n).
    pub fn below(&mut self, n: u64) -> u64 {
        self.next_u64() % n
    }
    pub fn lit(&mut self, num_vars: u64) -> i32 {
        let v = (self.below(num_vars) + 1) as i32;
        if self.below(2) == 0 { v } else { -v }
    }
}

pub type Clause = Vec<i32>;

/// Brute-force satisfiability for small formulas (num_vars <= 20). Returns a model if SAT.
pub fn brute_force_model(num_vars: usize, clauses: &[Clause]) -> Option<u32> {
    assert!(num_vars <= 20);
    'outer: for m in 0u32..(1u32 << num_vars) {
        for c in clauses {
            if !c.iter().any(|&l| lit_true(m, l)) {
                continue 'outer;
            }
        }
        return Some(m);
    }
    None
}

pub fn lit_true(model: u32, l: i32) -> bool {
    let bit = (model >> (l.unsigned_abs() - 1)) & 1 == 1;
    if l > 0 { bit } else { !bit }
}

pub fn cnf_text(num_vars: usize, clauses: &[Clause]) -> String {
    // Same shape as xiryu-forge/runner.py::_write_cnf.
    let mut s = format!("p cnf {} {}\n", num_vars, clauses.len());
    for c in clauses {
        for l in c {
            s.push_str(&l.to_string());
            s.push(' ');
        }
        s.push_str("0\n");
    }
    s
}

pub fn random_cnf(rng: &mut Rng, num_vars: usize, num_clauses: usize, max_len: u64) -> Vec<Clause> {
    (0..num_clauses)
        .map(|_| {
            let len = 1 + rng.below(max_len) as usize;
            (0..len).map(|_| rng.lit(num_vars as u64)).collect()
        })
        .collect()
}

static COUNTER: AtomicUsize = AtomicUsize::new(0);

/// A fresh scratch directory under the cargo target tmp dir (std only).
pub fn scratch_dir(tag: &str) -> PathBuf {
    let base = PathBuf::from(env!("CARGO_TARGET_TMPDIR"));
    let n = COUNTER.fetch_add(1, Ordering::SeqCst);
    let d = base.join(format!("{}-{}-{}", tag, std::process::id(), n));
    std::fs::create_dir_all(&d).unwrap();
    d
}

pub fn write(dir: &Path, name: &str, content: &str) -> PathBuf {
    let p = dir.join(name);
    std::fs::write(&p, content).unwrap();
    p
}

#[derive(Debug)]
pub struct Outcome {
    /// None means killed by the harness timeout (or by a signal).
    pub code: Option<i32>,
    pub timed_out: bool,
    pub stdout: String,
    pub stderr: String,
}

impl Outcome {
    pub fn accepted(&self) -> bool {
        self.code == Some(0)
    }
}

/// Run a binary with a hard wall-clock timeout; the child is killed if it overruns.
pub fn run_with_timeout(bin: &str, args: &[&Path], timeout: Duration) -> Outcome {
    run_inner(bin, args, None, timeout)
}

/// Like `run_with_timeout`, with `input` written to the child's stdin (then closed).
pub fn run_with_stdin(bin: &str, args: &[&Path], input: &[u8], timeout: Duration) -> Outcome {
    run_inner(bin, args, Some(input.to_vec()), timeout)
}

fn run_inner(bin: &str, args: &[&Path], input: Option<Vec<u8>>, timeout: Duration) -> Outcome {
    let mut child = Command::new(bin)
        .args(args)
        .stdin(if input.is_some() { Stdio::piped() } else { Stdio::null() })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn");
    let t_in = child.stdin.take().map(|mut si| {
        let data = input.unwrap_or_default();
        std::thread::spawn(move || {
            use std::io::Write;
            let _ = si.write_all(&data); // the child may exit early (broken pipe is fine)
        })
    });
    let mut so = child.stdout.take().unwrap();
    let mut se = child.stderr.take().unwrap();
    let t_out = std::thread::spawn(move || {
        let mut s = String::new();
        let _ = so.read_to_string(&mut s);
        s
    });
    let t_err = std::thread::spawn(move || {
        let mut s = String::new();
        let _ = se.read_to_string(&mut s);
        s
    });
    let start = Instant::now();
    let mut timed_out = false;
    let status = loop {
        if let Some(st) = child.try_wait().unwrap() {
            break st;
        }
        if start.elapsed() > timeout {
            timed_out = true;
            let _ = child.kill();
            break child.wait().unwrap();
        }
        std::thread::sleep(Duration::from_millis(2));
    };
    if let Some(t) = t_in {
        t.join().unwrap();
    }
    Outcome {
        code: status.code(),
        timed_out,
        stdout: t_out.join().unwrap(),
        stderr: t_err.join().unwrap(),
    }
}

pub const KERNEL: &str = env!("CARGO_BIN_EXE_xiryu-kernel");
pub const TT: &str = env!("CARGO_BIN_EXE_xiryu-tt");

fn is_executable_file(p: &Path) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::metadata(p).map(|m| m.is_file() && m.permissions().mode() & 0o111 != 0).unwrap_or(false)
    }
    #[cfg(not(unix))]
    {
        p.is_file()
    }
}

/// The selection rule of xiryu-forge/runner.py::find_cadical, as a pure function:
/// a non-empty `explicit` ($XIRYU_CADICAL) is authoritative: it is made absolute against `cwd`
/// and must be an executable regular file, else Err (no fallback to PATH). Otherwise the first
/// executable `cadical` on `path` ($PATH), or Ok(None).
pub fn select_cadical(explicit: Option<&str>, path: Option<&str>, cwd: &Path) -> Result<Option<PathBuf>, String> {
    let absolute = |p: PathBuf| if p.is_absolute() { p } else { cwd.join(p) };
    if let Some(e) = explicit.filter(|e| !e.is_empty()) {
        let p = absolute(PathBuf::from(e));
        return if is_executable_file(&p) {
            Ok(Some(p))
        } else {
            Err(format!("XIRYU_CADICAL={} is not an executable file", e))
        };
    }
    // shutil.which treats an empty PATH entry as the current directory.
    Ok(path
        .into_iter()
        .flat_map(|p| p.split(':'))
        .map(|d| absolute(Path::new(if d.is_empty() { "." } else { d }).join("cadical")))
        .find(|p| is_executable_file(p)))
}

/// Locate CaDiCaL by the product rule (`select_cadical` on $XIRYU_CADICAL, $PATH).
/// An invalid explicit $XIRYU_CADICAL or no solver at all skips (None), or panics if
/// $XIRYU_REQUIRE_CADICAL=1.
pub fn cadical() -> Option<PathBuf> {
    let explicit = std::env::var("XIRYU_CADICAL").ok();
    let path = std::env::var("PATH").ok();
    let cwd = std::env::current_dir().expect("current directory");
    let require = std::env::var("XIRYU_REQUIRE_CADICAL").as_deref() == Ok("1");
    match select_cadical(explicit.as_deref(), path.as_deref(), &cwd) {
        Ok(Some(p)) => Some(p),
        Ok(None) if require => panic!("XIRYU_REQUIRE_CADICAL=1 but no cadical binary found"),
        Err(e) if require => panic!("XIRYU_REQUIRE_CADICAL=1 but {}", e),
        Ok(None) => None,
        Err(e) => {
            eprintln!("SKIP: {}", e);
            None
        }
    }
}
