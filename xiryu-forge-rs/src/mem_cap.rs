//! Process-wide memory cap of the native frontend binaries `xiryu` and `xiryu-forge` (Issue #136).
//!
//! The parse-time limits (`MAX_SPEC_NODES`, `MAX_PROPERTY_CLAUSES`, the transition estimate) stop
//! most oversized specs early with a precise SPEC ERROR. This allocator is the backstop for every other
//! path: it counts the live heap bytes of the process, and an allocation that would take them over the
//! cap ends the process with exit code 2 and one line on stderr,
//! `[xiryu] ERROR: memory limit of N MiB exceeded; no verdict`, instead of an abort (exit 134). An
//! allocation the system allocator refuses below the cap ends it the same way with
//! `[xiryu] ERROR: out of memory (system allocator refused N bytes); no verdict`. The kernel and
//! `xiryu-tt` (the TCB) do not use it.
//!
//! On that exit nothing is allocated and no destructor or exit handler runs:
//! * solver children started through [`TrackedChild`] (CaDiCaL, `xiryu-kernel`, `xiryu-tt` and their
//!   `--protocol` probes) are killed first. Not covered: processes those children start (a wrapper
//!   script's real solver), a child between `spawn` and its registration, and children beyond
//!   `MAX_CHILDREN`;
//! * only the first thread over the cap runs this exit; any other thread entering it parks;
//! * temporary directories (`xiryu-rs-<pid>-*` under the temp dir) are left behind: removing them would
//!   allocate. The Python bridge sweeps those of its `xiryu-forge serve` worker; a standalone `xiryu`
//!   run leaves them for the system's temp cleanup;
//! * the stderr line is one best-effort write (non-blocking on a pipe, see `os::write_stderr`);
//! * output already written stays: the verdict printers build their whole output before writing it,
//!   but a multi-spec run keeps the results of the specs before the one that hit the cap.
//!
//! The cap is `XIRYU_MAX_MEMORY_MB` MiB (default `DEFAULT_MAX_MEMORY_MB`; `0` turns the cap off, and
//! then only a refused allocation ends the process this way). It counts the bytes requested from the
//! allocator, not the resident set: the allocator's own overhead and the stacks are not included.

use std::alloc::{GlobalAlloc, Layout, System};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering::{AcqRel, Acquire, Relaxed}};

/// Default cap in MiB. Measured on Linux, the native processes of `run_tests.py --fast` peak at 381 MiB
/// (the parse-time limit tests; 142 MiB for any other test), and the whole suite also passes with a cap of
/// 256 MiB; the cap stays well below the memory of CI runners (7 GiB and up).
pub const DEFAULT_MAX_MEMORY_MB: usize = 4096;
/// The environment variable that overrides the cap (MiB; `0` = no cap).
pub const MAX_MEMORY_ENV: &str = "XIRYU_MAX_MEMORY_MB";

static LIVE: AtomicUsize = AtomicUsize::new(0);
static CAP_MB: AtomicUsize = AtomicUsize::new(DEFAULT_MAX_MEMORY_MB);

/// The capped allocator; each binary declares `#[global_allocator] static A: CapAlloc = CapAlloc;`
/// and calls [`init`] first.
pub struct CapAlloc;

/// Reads `XIRYU_MAX_MEMORY_MB`. An invalid value is an error (the caller reports it and exits 2).
pub fn init() -> Result<(), String> {
    let Some(raw) = std::env::var_os(MAX_MEMORY_ENV) else {
        return Ok(());
    };
    let text = raw.to_string_lossy();
    let mb: usize = text
        .trim()
        .parse()
        .ok()
        .filter(|&mb: &usize| (mb as u64) <= u64::MAX >> 21)
        .ok_or_else(|| format!("{MAX_MEMORY_ENV} must be a whole number of MiB (0 for no limit), got {text:?}"))?;
    CAP_MB.store(mb, Relaxed);
    Ok(())
}

#[inline]
fn reserve(n: usize) {
    let prev = LIVE.fetch_add(n, Relaxed);
    let cap_mb = CAP_MB.load(Relaxed);
    if cap_mb != 0 && (prev as u64).saturating_add(n as u64) > (cap_mb as u64) << 20 {
        exceeded(None);
    }
}

#[inline]
fn release(n: usize) {
    LIVE.fetch_sub(n, Relaxed);
}

/// Most child processes tracked at once (one per solver thread is the usual load). A child spawned while
/// every slot is taken is not tracked: it still runs and is waited for normally, but a cap exit does not
/// kill it.
const MAX_CHILDREN: usize = 1024;

/// A slot the cap exit has claimed: its child is being killed, and the slot is never released again.
const KILLING: usize = usize::MAX;

/// Live children started through [`TrackedChild`] (CaDiCaL, `xiryu-kernel`, `xiryu-tt`): the pid on Unix,
/// the process handle on Windows; 0 marks a free slot, [`KILLING`] a slot the cap exit owns. Static and
/// lock-free, so the cap exit reads it without allocating.
///
/// The slot owns the right to signal its child. The cap exit kills a child only after it swapped the id
/// for `KILLING`; a waiter frees the slot (id to 0) only after observing the exit *without* reaping it,
/// and reaps (Unix) or closes the handle (Windows) only after that swap succeeded. So a pid or handle in
/// a slot is never reused while it is there, and the cap exit never signals a reused one. A waiter that
/// finds `KILLING` parks: the process is ending.
static CHILDREN: [AtomicUsize; MAX_CHILDREN] = [const { AtomicUsize::new(0) }; MAX_CHILDREN];

/// Set by the first thread that enters the cap exit; any other thread entering it parks.
static EXITING: AtomicBool = AtomicBool::new(false);

fn track_key(key: usize) -> Option<usize> {
    if key == 0 || key == KILLING {
        return None;
    }
    CHILDREN
        .iter()
        .position(|slot| slot.compare_exchange(0, key, AcqRel, Relaxed).is_ok())
}

/// The cap exit's side: claim `slot` (seen holding `key`) for the kill. Only the claimant may signal.
fn claim(slot: &AtomicUsize, key: usize) -> bool {
    key != 0 && key != KILLING && slot.compare_exchange(key, KILLING, AcqRel, Relaxed).is_ok()
}

/// The waiter's side: free `slot` holding `key`. `false` means the cap exit has claimed it.
fn free(slot: &AtomicUsize, key: usize) -> bool {
    slot.compare_exchange(key, 0, AcqRel, Relaxed).is_ok()
}

/// Whether this thread is the first to enter the cap exit.
fn first_to_exit(flag: &AtomicBool) -> bool {
    !flag.swap(true, AcqRel)
}

/// Blocks this thread for good, without allocating (the process is ending on another thread).
pub fn park_forever() -> ! {
    loop {
        os::sleep_long();
    }
}

/// A child process that a cap exit kills (`SIGKILL` on Unix, `TerminateProcess` on Windows) instead of
/// leaving it running. Only that process is killed, not processes it starts (a wrapper script's children
/// survive). It is registered right after `spawn` returns; a cap exit inside `spawn` itself is not covered.
pub struct TrackedChild {
    child: std::process::Child,
    slot: Option<(usize, usize)>,
    /// Whether `kill` passes on the signal that ends this process first.
    #[cfg(unix)]
    gentle: bool,
}

impl TrackedChild {
    pub fn spawn(cmd: &mut std::process::Command) -> std::io::Result<TrackedChild> {
        crate::ending::while_starting(|| TrackedChild::start(cmd))
    }

    fn start(cmd: &mut std::process::Command) -> std::io::Result<TrackedChild> {
        let child = cmd.spawn()?;
        #[cfg(windows)]
        let key = {
            use std::os::windows::io::AsRawHandle;
            child.as_raw_handle() as usize
        };
        #[cfg(not(windows))]
        let key = child.id() as usize;
        let slot = track_key(key).map(|i| (i, key));
        Ok(TrackedChild {
            child,
            slot,
            #[cfg(unix)]
            gentle: false,
        })
    }

    /// For a program that may have started others, such as an LLM command: when a signal ends this process, the child
    /// gets that signal and half a second to end them, and only then a kill. (Windows ends them with this process.)
    #[cfg_attr(not(unix), allow(unused_mut))]
    pub fn ended_gently(mut self) -> TrackedChild {
        #[cfg(unix)]
        {
            self.gentle = true;
        }
        self
    }

    #[cfg(unix)]
    pub(crate) fn is_gentle(&self) -> bool {
        self.gentle
    }

    pub fn child_mut(&mut self) -> &mut std::process::Child {
        &mut self.child
    }

    /// The registered id (pid or handle), for tests.
    pub fn key(&self) -> Option<usize> {
        self.slot.map(|(_, k)| k)
    }

    /// Whether the child has exited, without reaping it (its pid stays reserved).
    pub fn has_exited(&mut self) -> std::io::Result<bool> {
        os::has_exited(&mut self.child)
    }

    /// Kills the child (it is not reaped yet, so the pid is still its own).
    pub fn kill(&mut self) -> std::io::Result<()> {
        #[cfg(unix)]
        if self.gentle && crate::ending::signal() != 0 {
            os::signal_child(self.child.id(), crate::ending::signal());
            let until = std::time::Instant::now() + std::time::Duration::from_millis(500);
            while !self.has_exited()? && std::time::Instant::now() < until {
                std::thread::sleep(std::time::Duration::from_millis(5));
            }
        }
        self.child.kill()
    }

    /// Frees the slot, parking for good if the cap exit has claimed it; then reaping is safe.
    fn release(&mut self) {
        if let Some((i, key)) = self.slot.take() {
            if !free(&CHILDREN[i], key) {
                park_forever();
            }
        }
    }

    /// Waits for the child (after [`has_exited`](Self::has_exited) said so, this returns at once), freeing
    /// the slot first.
    pub fn wait(mut self) -> std::io::Result<std::process::ExitStatus> {
        while !self.has_exited()? {
            std::thread::sleep(std::time::Duration::from_millis(1));
        }
        self.release();
        self.child.wait()
    }
}

/// `cmd.spawn_tracked()`: [`TrackedChild::spawn`] in builder position.
pub trait SpawnTracked {
    fn spawn_tracked(&mut self) -> std::io::Result<TrackedChild>;
}

impl SpawnTracked for std::process::Command {
    fn spawn_tracked(&mut self) -> std::io::Result<TrackedChild> {
        TrackedChild::spawn(self)
    }
}

impl Drop for TrackedChild {
    fn drop(&mut self) {
        // Free the slot before `Child` closes the Windows handle (on Unix the child is not reaped here).
        self.release();
    }
}

/// Whether `key` (a pid on Unix, a handle on Windows) is tracked (for tests).
pub fn is_tracked(key: usize) -> bool {
    CHILDREN.iter().any(|s| s.load(Relaxed) == key)
}

/// Message buffer size: the longest message is 95 bytes.
pub const MESSAGE_CAP: usize = 128;

/// Writes the cap-exit message into `buf` and returns its length, without allocating. `refused` is the
/// size of an allocation the system allocator refused; `None` means the cap of `cap_mb` MiB was exceeded.
pub fn message(buf: &mut [u8; MESSAGE_CAP], refused: Option<usize>, cap_mb: usize) -> usize {
    let mut len = 0;
    let mut put = |bytes: &[u8]| {
        for &b in bytes {
            if len < buf.len() {
                buf[len] = b;
                len += 1;
            }
        }
    };
    let mut digits = [0u8; 20];
    let mut number = |mut v: usize| -> usize {
        let mut i = digits.len();
        loop {
            i -= 1;
            digits[i] = b'0' + (v % 10) as u8;
            v /= 10;
            if v == 0 {
                return i;
            }
        }
    };
    match refused {
        Some(n) => {
            let i = number(n);
            put(b"[xiryu] ERROR: out of memory (system allocator refused ");
            put(&digits[i..]);
            put(b" bytes); no verdict\n");
        }
        None => {
            let i = number(cap_mb);
            put(b"[xiryu] ERROR: memory limit of ");
            put(&digits[i..]);
            put(b" MiB exceeded; no verdict\n");
        }
    }
    len
}

/// Kills the tracked children, writes the message to stderr (one non-blocking attempt where the platform
/// allows it) and ends the process with exit code 2, without allocating and without running exit handlers
/// or DLL detach routines (another thread may hold the allocator's, stdout's or a loader lock).
#[cold]
fn exceeded(refused: Option<usize>) -> ! {
    // One exit path at a time: a second thread over the cap would race the first one's stderr flag
    // restore (a parent could keep a non-blocking pipe) and its kills.
    if !first_to_exit(&EXITING) {
        park_forever();
    }
    kill_tracked();
    let mut buf = [0u8; MESSAGE_CAP];
    let len = message(&mut buf, refused, CAP_MB.load(Relaxed));
    os::write_stderr(&buf[..len]);
    os::exit_2()
}

/// Kills every tracked child for good: a thread that waits for one parks. Only for the end of this process.
pub(crate) fn kill_tracked() {
    for slot in &CHILDREN {
        let key = slot.load(Acquire);
        if claim(slot, key) {
            os::kill_child(key);
        }
    }
}

pub(crate) use os::write_stderr;
#[cfg(windows)]
pub(crate) use os::terminate;

#[cfg(unix)]
mod os {
    extern "C" {
        fn write(fd: i32, buf: *const std::ffi::c_void, count: usize) -> isize;
        fn _exit(status: i32) -> !;
        fn kill(pid: i32, sig: i32) -> i32;
        fn isatty(fd: i32) -> i32;
        fn fcntl(fd: i32, cmd: i32, ...) -> i32;
        fn pause() -> i32;
        #[cfg(any(target_os = "linux", target_os = "android", target_os = "macos", target_os = "ios"))]
        fn waitid(idtype: u32, id: u32, infop: *mut std::ffi::c_void, options: i32) -> i32;
    }

    #[cfg(any(target_os = "linux", target_os = "android", target_os = "macos", target_os = "ios"))]
    mod wait {
        pub(super) const P_PID: u32 = 1;
        pub(super) const WNOHANG: i32 = 1;
        pub(super) const WEXITED: i32 = 4;
        #[cfg(any(target_os = "linux", target_os = "android"))]
        pub(super) const WNOWAIT: i32 = 0x0100_0000;
        #[cfg(any(target_os = "macos", target_os = "ios"))]
        pub(super) const WNOWAIT: i32 = 0x20;
    }

    /// `waitid(P_PID, pid, WEXITED | WNOHANG | WNOWAIT)`: reports an exit and leaves the child unreaped
    /// (`siginfo_t.si_signo`, its first field, stays 0 while the child runs).
    #[cfg(any(target_os = "linux", target_os = "android", target_os = "macos", target_os = "ios"))]
    pub(super) fn has_exited(child: &mut std::process::Child) -> std::io::Result<bool> {
        use wait::*;
        loop {
            let mut info = [0u64; 16]; // >= sizeof(siginfo_t): 128 on Linux, 104 on Apple
            // SAFETY: `info` is a zeroed buffer large and aligned enough for `siginfo_t`.
            let r = unsafe { waitid(P_PID, child.id(), info.as_mut_ptr().cast(), WEXITED | WNOHANG | WNOWAIT) };
            if r == 0 {
                // SAFETY: `si_signo` is the first `int` of `siginfo_t`.
                return Ok(unsafe { *info.as_ptr().cast::<i32>() } != 0);
            }
            let e = std::io::Error::last_os_error();
            if e.kind() != std::io::ErrorKind::Interrupted {
                return Err(e);
            }
        }
    }

    /// Other Unix systems: `try_wait` reaps, so the slot is freed just after the pid is released (the
    /// cap exit could then signal a reused pid in that window).
    #[cfg(not(any(target_os = "linux", target_os = "android", target_os = "macos", target_os = "ios")))]
    pub(super) fn has_exited(child: &mut std::process::Child) -> std::io::Result<bool> {
        child.try_wait().map(|s| s.is_some())
    }

    pub(super) fn sleep_long() {
        // SAFETY: plain syscall; returns only on a signal.
        unsafe {
            pause();
        }
    }

    /// `SIGKILL` is 9 on every Unix.
    const SIGKILL: i32 = 9;
    const F_GETFL: i32 = 3;
    const F_SETFL: i32 = 4;
    #[cfg(all(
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
    ))]
    const O_NONBLOCK: Option<i32> = Some(0o4000);
    #[cfg(any(
        target_os = "macos",
        target_os = "ios",
        target_os = "freebsd",
        target_os = "netbsd",
        target_os = "openbsd",
        target_os = "dragonfly"
    ))]
    const O_NONBLOCK: Option<i32> = Some(0x0004);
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
    const O_NONBLOCK: Option<i32> = None;

    pub(super) fn signal_child(pid: u32, sig: i32) {
        // SAFETY: the caller has not reaped the child, so the pid is its own.
        unsafe {
            kill(pid as i32, sig);
        }
    }

    pub(super) fn kill_child(pid: usize) {
        // SAFETY: a plain syscall. The claimed slot keeps the child unreaped (its owner never reaps it after
        // the claim), so the pid is still that child's, at worst a zombie.
        unsafe {
            kill(pid as i32, SIGKILL);
        }
    }

    /// One write attempt. A pipe or file is switched to non-blocking for that attempt (and back), so a
    /// reader that stopped draining a full pipe cannot hold the exit; the message is then lost. A terminal
    /// is left blocking: its flags are shared with the shell, and it only blocks while output is paused.
    pub(crate) fn write_stderr(bytes: &[u8]) {
        // SAFETY: plain syscalls on fd 2 and a valid buffer for its length.
        unsafe {
            let mut restore = None;
            if let Some(nonblock) = O_NONBLOCK {
                if isatty(2) == 0 {
                    let flags = fcntl(2, F_GETFL);
                    if flags >= 0 && flags & nonblock == 0 && fcntl(2, F_SETFL, flags | nonblock) == 0 {
                        restore = Some(flags);
                    }
                }
            }
            write(2, bytes.as_ptr().cast(), bytes.len());
            if let Some(flags) = restore {
                fcntl(2, F_SETFL, flags);
            }
        }
    }

    pub(super) fn exit_2() -> ! {
        // SAFETY: `_exit` ends the process at once; no exit handler runs.
        unsafe { _exit(2) }
    }
}

#[cfg(windows)]
mod os {
    use std::ffi::c_void;

    const STD_ERROR_HANDLE: u32 = -12i32 as u32;
    const FILE_TYPE_PIPE: u32 = 3;
    const PIPE_NOWAIT: u32 = 1;
    const PIPE_READMODE_MESSAGE: u32 = 2;
    const INFINITE: u32 = u32::MAX;

    #[link(name = "kernel32")]
    extern "system" {
        fn GetStdHandle(n: u32) -> *mut c_void;
        fn GetFileType(h: *mut c_void) -> u32;
        fn GetNamedPipeHandleStateW(
            h: *mut c_void,
            state: *mut u32,
            instances: *mut u32,
            max_collection: *mut u32,
            timeout: *mut u32,
            user: *mut u16,
            user_len: u32,
        ) -> i32;
        fn SetNamedPipeHandleState(h: *mut c_void, mode: *const u32, max: *const u32, timeout: *const u32) -> i32;
        fn WriteFile(h: *mut c_void, buf: *const u8, n: u32, written: *mut u32, overlapped: *mut c_void) -> i32;
        fn GetCurrentProcess() -> *mut c_void;
        fn TerminateProcess(h: *mut c_void, code: u32) -> i32;
        fn Sleep(ms: u32);
    }

    pub(super) fn kill_child(handle: usize) {
        // SAFETY: the claimed slot keeps the handle open (its owner never closes it after the claim);
        // terminating a process that has already exited fails harmlessly.
        unsafe {
            TerminateProcess(handle as *mut c_void, 1);
        }
    }

    /// `try_wait` on Windows only queries the process handle; the handle stays open until `Child` drops.
    pub(super) fn has_exited(child: &mut std::process::Child) -> std::io::Result<bool> {
        child.try_wait().map(|s| s.is_some())
    }

    pub(super) fn sleep_long() {
        // SAFETY: plain Win32 call.
        unsafe { Sleep(INFINITE) }
    }

    /// One write attempt. On a pipe, the write is made in `PIPE_NOWAIT` mode, so a reader that stopped
    /// draining a full pipe cannot hold the exit (the message is then lost): the original state is read,
    /// the wait mode switched (the read mode kept), and the original state restored after the write. If
    /// the state cannot be read or switched, nothing is written rather than risk blocking.
    pub(crate) fn write_stderr(bytes: &[u8]) {
        // SAFETY: plain Win32 calls on a valid buffer; a missing handle makes the calls fail harmlessly.
        unsafe {
            let h = GetStdHandle(STD_ERROR_HANDLE);
            let mut written = 0u32;
            if GetFileType(h) != FILE_TYPE_PIPE {
                WriteFile(h, bytes.as_ptr(), bytes.len() as u32, &mut written, std::ptr::null_mut());
                return;
            }
            let null = std::ptr::null_mut();
            let mut state = 0u32;
            if GetNamedPipeHandleStateW(h, &mut state, null, null, null, std::ptr::null_mut(), 0) == 0 {
                return;
            }
            let original = state & (PIPE_READMODE_MESSAGE | PIPE_NOWAIT);
            let nowait = (original & PIPE_READMODE_MESSAGE) | PIPE_NOWAIT;
            if original != nowait && SetNamedPipeHandleState(h, &nowait, std::ptr::null(), std::ptr::null()) == 0 {
                return;
            }
            WriteFile(h, bytes.as_ptr(), bytes.len() as u32, &mut written, std::ptr::null_mut());
            if original != nowait {
                SetNamedPipeHandleState(h, &original, std::ptr::null(), std::ptr::null());
            }
        }
    }

    pub(super) fn exit_2() -> ! {
        terminate(2)
    }

    pub(crate) fn terminate(code: u32) -> ! {
        // `TerminateProcess` on the current process, not `ExitProcess`: it runs no DLL detach routine,
        // so it cannot deadlock on a loader or library lock held by a thread it stops.
        // SAFETY: plain Win32 calls; the pseudo-handle of the current process is always valid.
        unsafe {
            if TerminateProcess(GetCurrentProcess(), code) == 0 {
                std::process::abort();
            }
        }
        loop {
            std::hint::spin_loop();
        }
    }
}

#[cfg(not(any(unix, windows)))]
mod os {
    pub(super) fn kill_child(_: usize) {}

    pub(super) fn has_exited(child: &mut std::process::Child) -> std::io::Result<bool> {
        child.try_wait().map(|s| s.is_some())
    }

    pub(super) fn sleep_long() {
        std::hint::spin_loop();
    }

    pub(crate) fn write_stderr(_: &[u8]) {}

    pub(super) fn exit_2() -> ! {
        std::process::abort()
    }
}

// SAFETY: every call is forwarded to `System` with the same arguments; only the byte count is kept.
unsafe impl GlobalAlloc for CapAlloc {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        reserve(layout.size());
        let p = System.alloc(layout);
        if p.is_null() {
            exceeded(Some(layout.size()));
        }
        p
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        reserve(layout.size());
        let p = System.alloc_zeroed(layout);
        if p.is_null() {
            exceeded(Some(layout.size()));
        }
        p
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        System.dealloc(ptr, layout);
        release(layout.size());
    }

    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        let old = layout.size();
        if new_size > old {
            reserve(new_size - old);
        }
        let p = System.realloc(ptr, layout, new_size);
        if p.is_null() {
            exceeded(Some(new_size));
        }
        if new_size < old {
            release(old - new_size);
        }
        p
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn messages_name_the_cause() {
        let mut buf = [0u8; MESSAGE_CAP];
        let len = message(&mut buf, None, 4096);
        assert_eq!(&buf[..len], b"[xiryu] ERROR: memory limit of 4096 MiB exceeded; no verdict\n");
        let len = message(&mut buf, Some(37_748_736), 4096);
        assert_eq!(
            &buf[..len],
            b"[xiryu] ERROR: out of memory (system allocator refused 37748736 bytes); no verdict\n"
        );
        // The longest message fits.
        let len = message(&mut buf, Some(usize::MAX), usize::MAX);
        assert_eq!(&buf[..len], format!("[xiryu] ERROR: out of memory (system allocator refused {} bytes); no verdict\n", usize::MAX).as_bytes());
        let len = message(&mut buf, None, usize::MAX);
        assert_eq!(&buf[..len], format!("[xiryu] ERROR: memory limit of {} MiB exceeded; no verdict\n", usize::MAX).as_bytes());
    }

    #[test]
    fn the_slot_owns_the_kill_right() {
        let key = 4_000_123;
        let slot = AtomicUsize::new(key);
        // The cap exit read the id, then the waiter saw the exit and freed the slot (about to reap): the
        // cap exit must not signal that id any more.
        let seen = slot.load(Acquire);
        assert!(free(&slot, key));
        assert!(!claim(&slot, seen));
        assert_eq!(slot.load(Acquire), 0);
        // The cap exit claimed first: the waiter cannot free the slot, so it never reaps (it parks).
        slot.store(key, Relaxed);
        assert!(claim(&slot, key));
        assert_eq!(slot.load(Acquire), KILLING);
        assert!(!free(&slot, key));
        assert!(!claim(&slot, KILLING));
        assert!(!claim(&AtomicUsize::new(0), 0));
        // Registration takes a free slot and refuses the sentinel values.
        let i = track_key(key).unwrap();
        assert!(is_tracked(key));
        assert!(free(&CHILDREN[i], key));
        assert!(!is_tracked(key));
        assert_eq!(track_key(0), None);
        assert_eq!(track_key(KILLING), None);
    }

    #[test]
    fn only_the_first_thread_runs_the_exit() {
        let flag = AtomicBool::new(false);
        assert!(first_to_exit(&flag));
        assert!(!first_to_exit(&flag));
        assert!(!first_to_exit(&flag));
    }

    #[test]
    fn a_tracked_child_stays_unreaped_until_its_slot_is_freed() {
        let exe = std::env::current_exe().unwrap();
        let mut cmd = std::process::Command::new(exe);
        cmd.arg("--list").stdout(std::process::Stdio::null()).stderr(std::process::Stdio::null());
        let mut child = TrackedChild::spawn(&mut cmd).unwrap();
        let key = child.key().unwrap();
        assert!(is_tracked(key));
        while !child.has_exited().unwrap() {
            std::thread::sleep(std::time::Duration::from_millis(5));
        }
        // Exited, still registered, and (on Linux) still a zombie: the pid cannot have been reused.
        assert!(is_tracked(key));
        #[cfg(target_os = "linux")]
        assert!(std::path::Path::new(&format!("/proc/{key}")).exists());
        assert!(child.has_exited().unwrap());
        assert!(child.wait().unwrap().success());
        assert!(!is_tracked(key));
        #[cfg(target_os = "linux")]
        assert!(!std::path::Path::new(&format!("/proc/{key}")).exists());
    }
}
