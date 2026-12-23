//! Kernel32 Job Object calls declared directly (kernel32 is linked by `std`), so no crate (e.g.
//! `windows-sys`) is added. Layouts follow the Win32 SDK definitions of
//! JOBOBJECT_EXTENDED_LIMIT_INFORMATION for 64-bit and 32-bit targets.
use std::os::windows::io::AsRawHandle;
use std::process::Child;
use std::sync::atomic::{AtomicUsize, Ordering};

type Handle = *mut core::ffi::c_void;
const JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS: i32 = 9;
const JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: u32 = 0x2000;

#[repr(C)]
#[derive(Default)]
struct BasicLimitInformation {
    per_process_user_time_limit: i64,
    per_job_user_time_limit: i64,
    limit_flags: u32,
    minimum_working_set_size: usize,
    maximum_working_set_size: usize,
    active_process_limit: u32,
    affinity: usize,
    priority_class: u32,
    scheduling_class: u32,
}

#[repr(C)]
#[derive(Default)]
struct IoCounters {
    read_operation_count: u64,
    write_operation_count: u64,
    other_operation_count: u64,
    read_transfer_count: u64,
    write_transfer_count: u64,
    other_transfer_count: u64,
}

#[repr(C)]
#[derive(Default)]
struct ExtendedLimitInformation {
    basic_limit_information: BasicLimitInformation,
    io_info: IoCounters,
    process_memory_limit: usize,
    job_memory_limit: usize,
    peak_process_memory_used: usize,
    peak_job_memory_used: usize,
}

#[link(name = "kernel32")]
extern "system" {
    fn CreateJobObjectW(attrs: *mut core::ffi::c_void, name: *const u16) -> Handle;
    fn SetInformationJobObject(job: Handle, class: i32, info: *mut core::ffi::c_void, len: u32) -> i32;
    fn AssignProcessToJobObject(job: Handle, process: Handle) -> i32;
    fn GetCurrentProcess() -> Handle;
    fn TerminateJobObject(job: Handle, code: u32) -> i32;
    fn CloseHandle(h: Handle) -> i32;
    fn SetConsoleCtrlHandler(handler: Option<unsafe extern "system" fn(u32) -> i32>, add: i32) -> i32;
}

const CTRL_C_EVENT: u32 = 0;
const CTRL_BREAK_EVENT: u32 = 1;

/// Ctrl-C / Ctrl-Break reach every process on the console, the child included. This process
/// ignores them while it waits, so the child can finish its own cleanup before it exits and
/// the job is closed. (A handler routine, unlike `SetConsoleCtrlHandler(NULL, TRUE)`, is not
/// inherited by the child.)
unsafe extern "system" fn ignore_ctrl_c(event: u32) -> i32 {
    i32::from(event == CTRL_C_EVENT || event == CTRL_BREAK_EVENT)
}

pub fn ignore_console_interrupts() {
    unsafe {
        SetConsoleCtrlHandler(Some(ignore_ctrl_c), 1);
    }
}

/// A job that ends its processes when it is closed: when this is dropped, or by the OS when this process exits for
/// any reason.
pub struct Job(Handle);

impl Job {
    /// A job with `child` and every process it starts from now on. Best effort, not a guarantee: if the job cannot be
    /// created or configured, or the child cannot be assigned (e.g. this process runs in a job that does not allow
    /// it), there is none, so a forced kill of this process (`taskkill /F`) can leave the child running. There is no
    /// fallback: a forced termination cannot be intercepted to kill the child. Processes that the child starts before
    /// the assignment (right after spawn) are not in the job.
    pub fn of(child: &Child) -> Option<Job> {
        Job::with(child.as_raw_handle() as Handle)
    }

    fn with(process: Handle) -> Option<Job> {
        // SAFETY: plain system calls on a handle made here and the handle of a process that is not yet reaped.
        unsafe {
            let handle = CreateJobObjectW(core::ptr::null_mut(), core::ptr::null());
            if handle.is_null() {
                return None;
            }
            let job = Job(handle);
            let mut info = ExtendedLimitInformation::default();
            info.basic_limit_information.limit_flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = SetInformationJobObject(
                job.0,
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                &mut info as *mut ExtendedLimitInformation as *mut core::ffi::c_void,
                core::mem::size_of::<ExtendedLimitInformation>() as u32,
            );
            (ok != 0 && AssignProcessToJobObject(job.0, process) != 0).then_some(job)
        }
    }

    pub fn handle(&self) -> usize {
        self.0 as usize
    }
}

impl Drop for Job {
    fn drop(&mut self) {
        // SAFETY: the handle is owned here and closed once.
        unsafe {
            CloseHandle(self.0);
        }
    }
}

/// End every process of a job. The caller keeps the handle open.
pub fn terminate(job: usize) {
    // SAFETY: a plain system call.
    unsafe {
        TerminateJobObject(job as Handle, 1);
    }
}

/// The job of this process; 0 for none.
static OWN: AtomicUsize = AtomicUsize::new(0);

/// Put this process in a job of its own. Every program that it starts joins the job from its first moment. The OS
/// closes the job when this process ends, by force too, and ends what is still in it. Best effort, as `Job::of`.
pub fn contain() {
    // SAFETY: the pseudo-handle of this process is always valid.
    if let Some(job) = Job::with(unsafe { GetCurrentProcess() }) {
        OWN.store(job.handle(), Ordering::SeqCst);
        std::mem::forget(job);
    }
}

/// At a normal end, a program that outlives its command on purpose (a server that an LLM command started) stays.
pub fn release() {
    let job = OWN.load(Ordering::SeqCst);
    if job != 0 {
        let mut info = ExtendedLimitInformation::default();
        // SAFETY: a plain system call on the handle that `contain` keeps open.
        unsafe {
            SetInformationJobObject(
                job as Handle,
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                &mut info as *mut ExtendedLimitInformation as *mut core::ffi::c_void,
                core::mem::size_of::<ExtendedLimitInformation>() as u32,
            );
        }
    }
}
