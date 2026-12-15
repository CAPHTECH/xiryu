//! Process-wide memory cap of the native frontend binaries `xiryu` and `xiryu-forge` (Issue #136).
//!
//! The parse-time limits (`MAX_SPEC_NODES`, `MAX_PROPERTY_CLAUSES`, the transition estimate) stop
//! most oversized specs early with a precise SPEC ERROR. This allocator is the backstop for every other
//! path: it counts the live heap bytes of the process, and an allocation that would take them over the
//! cap, or that the system allocator refuses, ends the process with exit code 2 and one line on
//! stderr, `[xiryu] ERROR: memory limit of N MiB exceeded; no verdict`, instead of an abort (exit
//! 134). Nothing is allocated on that path. The kernel and `xiryu-tt` (the TCB) do not use it.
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
        exceeded();
    }
}

#[inline]
fn release(n: usize) {
    LIVE.fetch_sub(n, Relaxed);
}

/// Writes the message to stderr and ends the process with exit code 2, without allocating and without
/// running exit handlers (another thread may hold the allocator's or stdout's lock).
#[cold]
fn exceeded() -> ! {
    let mut buf = [0u8; 96];
    let mut len = 0;
    let mut put = |bytes: &[u8]| {
        for &b in bytes {
            if len < buf.len() {
                buf[len] = b;
                len += 1;
            }
        }
    };
    let cap_mb = CAP_MB.load(Relaxed);
    if cap_mb == 0 {
        put(b"[xiryu] ERROR: out of memory; no verdict\n");
    } else {
        put(b"[xiryu] ERROR: memory limit of ");
        let mut digits = [0u8; 20];
        let mut i = digits.len();
        let mut v = cap_mb;
        loop {
            i -= 1;
            digits[i] = b'0' + (v % 10) as u8;
            v /= 10;
            if v == 0 {
                break;
            }
        }
        put(&digits[i..]);
        put(b" MiB exceeded; no verdict\n");
    }
    os::write_stderr(&buf[..len]);
    os::exit_2()
}

#[cfg(unix)]
mod os {
    extern "C" {
        fn write(fd: i32, buf: *const std::ffi::c_void, count: usize) -> isize;
        fn _exit(status: i32) -> !;
    }

    pub(super) fn write_stderr(mut bytes: &[u8]) {
        while !bytes.is_empty() {
            // SAFETY: `bytes` is a valid buffer for its length.
            let n = unsafe { write(2, bytes.as_ptr().cast(), bytes.len()) };
            if n <= 0 {
                return;
            }
            bytes = &bytes[n as usize..];
        }
    }

    pub(super) fn exit_2() -> ! {
        // SAFETY: `_exit` ends the process at once; nothing runs after it.
        unsafe { _exit(2) }
    }
}

#[cfg(windows)]
mod os {
    use std::ffi::c_void;

    const STD_ERROR_HANDLE: u32 = -12i32 as u32;

    #[link(name = "kernel32")]
    extern "system" {
        fn GetStdHandle(n: u32) -> *mut c_void;
        fn WriteFile(h: *mut c_void, buf: *const u8, n: u32, written: *mut u32, overlapped: *mut c_void) -> i32;
        fn ExitProcess(code: u32) -> !;
    }

    pub(super) fn write_stderr(bytes: &[u8]) {
        // SAFETY: plain Win32 calls on a valid buffer; a missing handle makes WriteFile fail harmlessly.
        unsafe {
            let h = GetStdHandle(STD_ERROR_HANDLE);
            let mut written = 0u32;
            WriteFile(h, bytes.as_ptr(), bytes.len() as u32, &mut written, std::ptr::null_mut());
        }
    }

    pub(super) fn exit_2() -> ! {
        // SAFETY: ends the process with exit code 2.
        unsafe { ExitProcess(2) }
    }
}

#[cfg(not(any(unix, windows)))]
mod os {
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
            exceeded();
        }
        p
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        reserve(layout.size());
        let p = System.alloc_zeroed(layout);
        if p.is_null() {
            exceeded();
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
            exceeded();
        }
        if new_size < old {
            release(old - new_size);
        }
        p
    }
}
