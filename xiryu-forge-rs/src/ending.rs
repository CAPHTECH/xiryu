//! An early end by a signal (Unix: SIGHUP, SIGINT, SIGTERM) or by Ctrl-C / Ctrl-Break (Windows): what this process
//! started is ended and its temporary folders are removed before it ends.
//!
//! The command gets [`GRACE`] to notice the signal and to clean up by itself. A command that does not look, such as a
//! long search, is then ended from another thread. A forced end (`kill -9`, `taskkill /F`) runs none of this: see
//! `win_job::contain` for Windows. On Unix the started programs then stay.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicI32, Ordering::SeqCst};
use std::sync::{Mutex, PoisonError, RwLock};
use std::time::{Duration, Instant};

use crate::mem_cap;

const GRACE: Duration = Duration::from_secs(1);

/// The first signal that ends this process; 0 for none. 2 on Windows.
static SIGNAL: AtomicI32 = AtomicI32::new(0);
static ENDING: AtomicBool = AtomicBool::new(false);
/// Read while a program starts and is registered. The end takes it for good, so that it misses none.
static STARTING: RwLock<()> = RwLock::new(());
/// The temporary folders that exist. The end takes this for good too.
static FOLDERS: Mutex<Vec<PathBuf>> = Mutex::new(Vec::new());

/// The signal that ends this process; 0 for none.
pub fn signal() -> i32 {
    SIGNAL.load(SeqCst)
}

pub(crate) fn while_starting<T>(start: impl FnOnce() -> T) -> T {
    let _starting = STARTING.read().unwrap_or_else(PoisonError::into_inner);
    start()
}

pub(crate) fn make_folder(path: &Path, make: impl FnOnce(&Path) -> std::io::Result<()>) -> std::io::Result<()> {
    let mut folders = FOLDERS.lock().unwrap_or_else(PoisonError::into_inner);
    make(path)?;
    folders.push(path.to_owned());
    Ok(())
}

pub(crate) fn forget_folder(path: &Path) {
    FOLDERS.lock().unwrap_or_else(PoisonError::into_inner).retain(|p| p != path);
}

/// Ends this process if a signal asks for it. Called when the command has cleaned up.
pub fn exit_if_interrupted() {
    if signal() != 0 {
        use std::io::Write;
        let _ = std::io::stdout().flush();
        end();
    }
}

fn end() -> ! {
    if ENDING.swap(true, SeqCst) {
        mem_cap::park_forever();
    }
    let _starting = STARTING.write().unwrap_or_else(PoisonError::into_inner);
    mem_cap::kill_tracked();
    let folders = FOLDERS.lock().unwrap_or_else(PoisonError::into_inner);
    // A program that was just killed can still hold a file for a moment.
    let until = Instant::now() + Duration::from_secs(1);
    for folder in folders.iter() {
        while std::fs::remove_dir_all(folder).is_err() && folder.exists() && Instant::now() < until {
            std::thread::sleep(Duration::from_millis(10));
        }
    }
    os::end(signal())
}

pub use os::{install, listen};
#[cfg(unix)]
pub(crate) use os::set_group;

#[cfg(unix)]
mod os {
    use super::{mem_cap, AtomicI32, SeqCst, GRACE, SIGNAL};
    use std::io::Read as _;
    use std::os::fd::IntoRawFd as _;

    const SIG_DFL: usize = 0;
    const SIG_IGN: usize = 1;
    extern "C" {
        fn signal(sig: i32, handler: usize) -> usize;
        fn kill(pid: i32, sig: i32) -> i32;
        fn write(fd: i32, data: *const std::ffi::c_void, size: usize) -> isize;
    }

    /// Wakes the thread that ends this process; negative before `install`.
    static WAKE: AtomicI32 = AtomicI32::new(-1);

    /// A process group that a signal ends at once; 0 for none. Its own session keeps a terminal's Ctrl-C away from it.
    static GROUP: AtomicI32 = AtomicI32::new(0);

    pub(crate) fn set_group(pid: i32) {
        // In this order: a signal either finds the group or is found here.
        GROUP.store(pid, SeqCst);
        if super::signal() != 0 {
            end_group();
        }
    }

    fn end_group() {
        let pid = GROUP.load(SeqCst);
        if pid > 0 {
            // SAFETY: a signal to a group that this process created and has not released.
            unsafe {
                kill(-pid, 9);
            }
        }
    }

    // Async-signal-safe: atomics, kill(2) and write(2) only.
    extern "C" fn on_signal(sig: i32) {
        if SIGNAL.compare_exchange(0, sig, SeqCst, SeqCst).is_ok() {
            end_group();
            // SAFETY: one byte to a pipe that is never closed.
            unsafe {
                write(WAKE.load(SeqCst), [0u8].as_ptr().cast(), 1);
            }
        }
    }

    /// Handle the signals from now on. For the native `xiryu` process only.
    pub fn install() {
        let Ok((mut woken, wake)) = std::io::pipe() else { return };
        let ender = std::thread::Builder::new().name("ending".into()).spawn(move || {
            if woken.read_exact(&mut [0]).is_ok() {
                std::thread::sleep(GRACE);
                super::end();
            }
        });
        if ender.is_ok() {
            WAKE.store(wake.into_raw_fd(), SeqCst);
            listen();
        }
    }

    /// Go back to these handlers after another part had its own. A signal that this process ignores (a background
    /// job, `nohup`) stays ignored.
    pub fn listen() {
        let handler = if WAKE.load(SeqCst) < 0 { SIG_DFL } else { on_signal as extern "C" fn(i32) as usize };
        for sig in [1, 2, 15] {
            // SAFETY: the handler makes async-signal-safe calls only.
            unsafe {
                if signal(sig, handler) == SIG_IGN {
                    signal(sig, SIG_IGN);
                }
            }
        }
    }

    pub(super) fn end(sig: i32) -> ! {
        mem_cap::write_stderr(format!("[xiryu] ERROR: terminated by signal {sig}\n").as_bytes());
        // SAFETY: plain system calls.
        unsafe {
            signal(sig, SIG_DFL);
            kill(std::process::id() as i32, sig);
        }
        mem_cap::park_forever()
    }
}

#[cfg(windows)]
mod os {
    use super::{mem_cap, AtomicBool, SeqCst, GRACE, SIGNAL};

    #[link(name = "kernel32")]
    extern "system" {
        fn SetConsoleCtrlHandler(handler: Option<unsafe extern "system" fn(u32) -> i32>, add: i32) -> i32;
    }

    const STATUS_CONTROL_C_EXIT: u32 = 0xC000_013A;
    static INSTALLED: AtomicBool = AtomicBool::new(false);

    /// Windows calls this on a thread of its own. A closed console, a logoff and a shutdown come here too; they
    /// leave about five seconds.
    unsafe extern "system" fn on_event(_: u32) -> i32 {
        if SIGNAL.swap(2, SeqCst) == 0 {
            crate::conformance::stop_child();
            std::thread::sleep(GRACE);
            super::end();
        }
        1
    }

    pub fn install() {
        crate::win_job::contain();
        if !INSTALLED.swap(true, SeqCst) {
            // SAFETY: the handler stays valid as long as the process.
            unsafe {
                SetConsoleCtrlHandler(Some(on_event), 1);
            }
        }
    }

    pub fn listen() {}

    pub(super) fn end(_: i32) -> ! {
        mem_cap::write_stderr(b"[xiryu] ERROR: interrupted\n");
        mem_cap::terminate(STATUS_CONTROL_C_EXIT)
    }
}

#[cfg(not(any(unix, windows)))]
mod os {
    pub fn install() {}
    pub fn listen() {}
    pub(super) fn end(_: i32) -> ! {
        std::process::exit(2)
    }
}

#[cfg(all(test, unix))]
mod tests {
    use std::os::unix::process::ExitStatusExt as _;
    use std::process::{Command, Stdio};
    use std::time::Duration;

    use crate::mem_cap::SpawnTracked as _;

    extern "C" {
        fn signal(sig: i32, handler: usize) -> usize;
        fn kill(pid: i32, sig: i32) -> i32;
    }

    /// Not a test by itself: the process that the test below ends. It has a program and a folder and never looks.
    #[test]
    fn busy_command() {
        let Some(ready) = std::env::var_os("XIRYU_TEST_READY") else { return };
        // SAFETY: ignoring a signal.
        unsafe { signal(1, 1) };
        super::install();
        crate::cli::tools::run_forwarding_signals(&mut Command::new("true")).unwrap();
        let _folder = crate::solver::TempDirGuard::new().unwrap();
        let child = Command::new("sleep").arg("30").stdout(Stdio::null()).stderr(Stdio::null()).spawn_tracked().unwrap();
        let part = std::path::Path::new(&ready).with_extension("part");
        std::fs::write(&part, child.key().unwrap().to_string()).unwrap();
        std::fs::rename(part, ready).unwrap();
        std::thread::sleep(Duration::from_secs(30));
    }

    #[test]
    fn a_command_that_never_looks_leaves_nothing() {
        let at = std::env::temp_dir().join(format!("xiryu-ending-{}", std::process::id()));
        std::fs::create_dir_all(at.join("tmp")).unwrap();
        let mut busy = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "ending::tests::busy_command"])
            .env("XIRYU_TEST_READY", at.join("ready")).env("TMPDIR", at.join("tmp"))
            .stdout(Stdio::null()).stderr(Stdio::null()).spawn().unwrap();
        while !at.join("ready").exists() {
            assert!(busy.try_wait().unwrap().is_none(), "ended before it was ready");
            std::thread::sleep(Duration::from_millis(5));
        }
        let program: i32 = std::fs::read_to_string(at.join("ready")).unwrap().parse().unwrap();
        let send = |sig| assert_eq!(unsafe { kill(busy.id() as i32, sig) }, 0);
        send(1);
        std::thread::sleep(super::GRACE + Duration::from_millis(300));
        // SAFETY: signal 0 only asks whether the process exists.
        assert_eq!(unsafe { kill(program, 0) }, 0, "an ignored signal ended the command");
        send(15);
        assert_eq!(busy.wait().unwrap().signal(), Some(15));
        let left: Vec<_> = std::fs::read_dir(at.join("tmp")).unwrap().collect();
        assert!(left.is_empty(), "{left:?}");
        let state = Command::new("ps").args(["-o", "stat=", "-p", &program.to_string()]).output().unwrap().stdout;
        assert!(state.is_empty() || state.starts_with(b"Z"), "the program still runs");
        std::fs::remove_dir_all(at).unwrap();
    }
}
