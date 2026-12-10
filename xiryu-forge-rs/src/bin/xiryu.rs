//! Unified native `xiryu` CLI executable (`xiryu check | meta | forge | prove | refine | structure | domain ...`).

use std::process::ExitCode;

fn main() -> ExitCode {
    xiryu_forge_rs::cli::run_xiryu_cli()
}
