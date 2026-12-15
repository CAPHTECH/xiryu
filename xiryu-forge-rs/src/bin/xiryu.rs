//! Unified native `xiryu` CLI executable (`xiryu check | meta | forge | prove | refine | structure | domain | trace ...`).

use std::process::ExitCode;

use xiryu_forge_rs::mem_cap::{self, CapAlloc};

/// The process-wide memory cap (`XIRYU_MAX_MEMORY_MB`, Issue #136): over it, exit 2 with no verdict.
#[global_allocator]
static ALLOC: CapAlloc = CapAlloc;

fn main() -> ExitCode {
    if let Err(e) = mem_cap::init() {
        eprintln!("[xiryu] ERROR: {e}");
        return ExitCode::from(2);
    }
    xiryu_forge_rs::cli::run_xiryu_cli()
}
