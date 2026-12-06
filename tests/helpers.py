"""Shared helpers for the xiryu test suite (stdlib only).

Run from the repository root:
    python3 -m unittest discover -s tests -v
Or in parallel (stdlib-only):
    python3 tests/run_tests.py

Tests that need CaDiCaL locate it via XIRYU_CADICAL or PATH (same rule as
xiryu-forge/runner.py) and are skipped with a message if it is absent.
Tests that need the Rust kernels are skipped if `cargo build` has not been run.
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CLI = REPO / "xiryu.py"
EXAMPLES = REPO / "examples"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
KERNEL_BIN = REPO / "xiryu-kernel/target/debug/xiryu-kernel"
TT_BIN = REPO / "xiryu-kernel/target/debug/xiryu-tt"

if str(REPO / "xiryu-forge") not in sys.path:
    sys.path.insert(0, str(REPO / "xiryu-forge"))


def cadical_path() -> str | None:
    """The solver the product would use (runner.find_cadical: XIRYU_CADICAL, then PATH),
    as an absolute path; None if it would report the solver missing."""
    import runner

    try:
        return runner.find_cadical()
    except runner.ToolNotFoundError:
        return None


def _executable(p: Path) -> bool:
    return p.is_file() and os.access(p, os.X_OK)


requires_cadical = unittest.skipUnless(
    cadical_path(),
    "CaDiCaL not found (set XIRYU_CADICAL or put `cadical` on PATH; "
    "Debian/Ubuntu: apt install cadical, macOS: brew install cadical)",
)
requires_kernel = unittest.skipUnless(
    _executable(KERNEL_BIN), "xiryu-kernel not built (cd xiryu-kernel && cargo build)"
)
requires_tt = unittest.skipUnless(
    _executable(TT_BIN), "xiryu-tt not built (cd xiryu-kernel && cargo build)"
)


# What each kernel answers to `--protocol` (runner.KERNEL_PROTOCOL). A fake kernel script
# must answer it too, or the runner refuses it as stale before reading any verdict.
PROTOCOL_LINES = {"KERNEL_BIN": "xiryu-kernel protocol 2", "TT_BIN": "xiryu-tt protocol 2"}


def speaks_protocol(script, attr: str = "KERNEL_BIN"):
    """`script` (a #! script, str or bytes) with a protocol answer inserted after its #! line."""
    answer = f'if [ "$1" = --protocol ]; then echo \'{PROTOCOL_LINES[attr]}\'; exit 0; fi\n'
    if isinstance(script, bytes):
        head, _, rest = script.partition(b"\n")
        return head + b"\n" + answer.encode() + rest
    head, _, rest = script.partition("\n")
    return head + "\n" + answer + rest


def run_cli(*args: str, env: dict | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
    """Run `python3 xiryu.py <args>` as a subprocess from the repo root."""
    return subprocess.run(
        [sys.executable, str(CLI), *args],
        cwd=REPO,
        env=env if env is not None else os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def result_line(stdout: str, prefix: str = "[xiryu] Result: ") -> str | None:
    for line in stdout.splitlines():
        if line.startswith(prefix):
            return line[len(prefix):]
    return None
