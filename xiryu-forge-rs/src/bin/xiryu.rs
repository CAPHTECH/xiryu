//! Unified native `xiryu` CLI executable (`xiryu check | meta | forge | prove | refine | structure | domain | trace ...`).

use std::io::Write;
use std::process::ExitCode;

use xiryu_forge_rs::mem_cap::{self, CapAlloc};

/// The process-wide memory cap (`XIRYU_MAX_MEMORY_MB`, Issue #136): over it, exit 2 with no verdict.
#[global_allocator]
static ALLOC: CapAlloc = CapAlloc;

// The binary owns the panic hook. Let unwinding clean up command resources first.
// Like the memory cap, this preserves any results already written for earlier specs.
fn guarded(run: impl FnOnce() -> ExitCode + std::panic::UnwindSafe) -> ExitCode {
    let prev = std::panic::take_hook();
    std::panic::set_hook(Box::new(|_| {}));
    let result = std::panic::catch_unwind(run);
    std::panic::set_hook(prev);
    result.unwrap_or_else(|payload| {
        let msg = payload
            .downcast_ref::<&str>()
            .copied()
            .or_else(|| payload.downcast_ref::<String>().map(String::as_str))
            .unwrap_or("panic");
        // The panic itself may be a failed write to stderr.
        let msg = xiryu_forge_rs::cli::tools::one_line(msg);
        let _ = writeln!(std::io::stderr().lock(), "[xiryu] ERROR: internal error ({msg}); no verdict");
        ExitCode::from(2)
    })
}

fn main() -> ExitCode {
    let code = guarded(run);
    #[cfg(windows)]
    xiryu_forge_rs::win_job::release();
    code
}

fn run() -> ExitCode {
    xiryu_forge_rs::ending::install();
    if let Err(e) = mem_cap::init() {
        eprintln!("[xiryu] ERROR: {e}");
        return ExitCode::from(2);
    }
    let code = xiryu_forge_rs::cli::run_xiryu_cli();
    xiryu_forge_rs::ending::exit_if_interrupted();
    code
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Codex review of #148: a panic in the command is exit 2 with no verdict, and the panic hook is restored.
    #[test]
    fn panic_is_exit_2() {
        let code = guarded(|| panic!("boom {}", 1));
        assert_eq!(code, ExitCode::from(2));
        assert_eq!(guarded(|| panic!("static")), ExitCode::from(2));
        assert_eq!(guarded(|| ExitCode::from(1)), ExitCode::from(1));
    }
}
