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
//! * tracked solver children (CaDiCaL, `xiryu-kernel`, `xiryu-tt`; see [`track_child`]) are killed
//!   first, so none keeps running after the exit;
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
use std::sync::atomic::{AtomicUsize, Ordering::Relaxed};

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

/// Most child processes tracked at once (one per solver thread is the usual load); a child spawned while
/// every slot is taken is not tracked, and outlives a cap exit as before.
const MAX_CHILDREN: usize = 1024;

/// Live solver children (CaDiCaL, `xiryu-kernel`, `xiryu-tt`): the pid on Unix, the process handle on
/// Windows; 0 marks a free slot. Static and lock-free, so the cap exit can read it without allocating.
static CHILDREN: [AtomicUsize; MAX_CHILDREN] = [const { AtomicUsize::new(0) }; MAX_CHILDREN];

/// Registration of one child in `CHILDREN`; [`ChildSlot::clear`] (or drop) removes it. Clear it as soon
/// as the child has been reaped, before its pid can be reused, and on Windows before the `Child` (which
/// owns the handle) is dropped.
pub struct ChildSlot(Option<usize>);

impl ChildSlot {
    pub fn clear(&mut self) {
        if let Some(i) = self.0.take() {
            CHILDREN[i].store(0, Relaxed);
        }
    }
}

impl Drop for ChildSlot {
    fn drop(&mut self) {
        self.clear();
    }
}

/// Tracks `child` so that a cap exit kills it (`SIGKILL` on Unix, `TerminateProcess` on Windows)
/// instead of leaving it running. Only the child itself is killed, not processes it started.
pub fn track_child(child: &std::process::Child) -> ChildSlot {
    #[cfg(windows)]
    let key = {
        use std::os::windows::io::AsRawHandle;
        child.as_raw_handle() as usize
    };
    #[cfg(not(windows))]
    let key = child.id() as usize;
    track_key(key)
}

fn track_key(key: usize) -> ChildSlot {
    if key == 0 {
        return ChildSlot(None);
    }
    for (i, slot) in CHILDREN.iter().enumerate() {
        if slot.compare_exchange(0, key, Relaxed, Relaxed).is_ok() {
            return ChildSlot(Some(i));
        }
    }
    ChildSlot(None)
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
    for slot in &CHILDREN {
        let key = slot.load(Relaxed);
        if key != 0 {
            os::kill_child(key);
        }
    }
    let mut buf = [0u8; MESSAGE_CAP];
    let len = message(&mut buf, refused, CAP_MB.load(Relaxed));
    os::write_stderr(&buf[..len]);
    os::exit_2()
}

#[cfg(unix)]
mod os {
    extern "C" {
        fn write(fd: i32, buf: *const std::ffi::c_void, count: usize) -> isize;
        fn _exit(status: i32) -> !;
        fn kill(pid: i32, sig: i32) -> i32;
        fn isatty(fd: i32) -> i32;
        fn fcntl(fd: i32, cmd: i32, ...) -> i32;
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

    pub(super) fn kill_child(pid: usize) {
        // SAFETY: a plain syscall; a pid that is already gone makes it fail harmlessly.
        unsafe {
            kill(pid as i32, SIGKILL);
        }
    }

    /// One write attempt. A pipe or file is switched to non-blocking for that attempt (and back), so a
    /// reader that stopped draining a full pipe cannot hold the exit; the message is then lost. A terminal
    /// is left blocking: its flags are shared with the shell, and it only blocks while output is paused.
    pub(super) fn write_stderr(bytes: &[u8]) {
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
    const PIPE_WAIT: u32 = 0;
    const PIPE_NOWAIT: u32 = 1;

    #[link(name = "kernel32")]
    extern "system" {
        fn GetStdHandle(n: u32) -> *mut c_void;
        fn GetFileType(h: *mut c_void) -> u32;
        fn SetNamedPipeHandleState(h: *mut c_void, mode: *const u32, max: *const u32, timeout: *const u32) -> i32;
        fn WriteFile(h: *mut c_void, buf: *const u8, n: u32, written: *mut u32, overlapped: *mut c_void) -> i32;
        fn GetCurrentProcess() -> *mut c_void;
        fn TerminateProcess(h: *mut c_void, code: u32) -> i32;
    }

    pub(super) fn kill_child(handle: usize) {
        // SAFETY: the handle belongs to a live `Child` (cleared from the registry before it is closed);
        // terminating a process that has already exited fails harmlessly.
        unsafe {
            TerminateProcess(handle as *mut c_void, 1);
        }
    }

    /// One write attempt. A pipe is switched to `PIPE_NOWAIT` for that attempt (and back), so a reader
    /// that stopped draining a full pipe cannot hold the exit; the message is then lost. If the switch is
    /// refused, the write blocks as before.
    pub(super) fn write_stderr(bytes: &[u8]) {
        // SAFETY: plain Win32 calls on a valid buffer; a missing handle makes the calls fail harmlessly.
        unsafe {
            let h = GetStdHandle(STD_ERROR_HANDLE);
            let nowait = GetFileType(h) == FILE_TYPE_PIPE
                && SetNamedPipeHandleState(h, &PIPE_NOWAIT, std::ptr::null(), std::ptr::null()) != 0;
            let mut written = 0u32;
            WriteFile(h, bytes.as_ptr(), bytes.len() as u32, &mut written, std::ptr::null_mut());
            if nowait {
                SetNamedPipeHandleState(h, &PIPE_WAIT, std::ptr::null(), std::ptr::null());
            }
        }
    }

    pub(super) fn exit_2() -> ! {
        // `TerminateProcess` on the current process, not `ExitProcess`: it runs no DLL detach routine,
        // so it cannot deadlock on a loader or library lock held by a thread it stops.
        // SAFETY: plain Win32 calls; the pseudo-handle of the current process is always valid.
        unsafe {
            if TerminateProcess(GetCurrentProcess(), 2) == 0 {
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

    pub(super) fn write_stderr(_: &[u8]) {}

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
    fn child_slots_are_freed_on_clear_and_drop() {
        let key = usize::MAX - 7;
        let mut slot = track_key(key);
        assert!(is_tracked(key));
        slot.clear();
        assert!(!is_tracked(key));
        slot.clear();
        {
            let _slot = track_key(key);
            assert!(is_tracked(key));
        }
        assert!(!is_tracked(key));
        assert!(track_key(0).0.is_none());
    }
}
