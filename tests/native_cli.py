"""Shared helpers for the native-only tests (Issue #137 Phase 1b): run the native `xiryu` binary or the
standalone `xiryu-forge` and fail, never skip, when one is not built."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
_EXE = ".exe" if os.name == "nt" else ""


def _built(name: str) -> Path:
    for profile in ("release", "debug"):
        p = REPO / "xiryu-forge-rs" / "target" / profile / f"{name}{_EXE}"
        if p.is_file() and os.access(p, os.X_OK):
            return p
    raise AssertionError(f"{name} binary not built (cd xiryu-forge-rs && cargo build --release)")


def native_xiryu() -> Path:
    return _built("xiryu")


def forge_bin() -> Path:
    explicit = os.environ.get("XIRYU_FORGE", "").strip()
    return Path(explicit) if explicit else _built("xiryu-forge")


def run_native(args, *, env_extra: dict | None = None, cwd: Path | str = REPO, stdin_bytes: bytes | None = None,
               timeout: int = 120) -> subprocess.CompletedProcess:
    """Run the native `xiryu` with `args`; stdout / stderr are decoded UTF-8 text with the bytes kept
    (`\\r\\n` stays `\\r\\n`, so a test sees exactly what the binary wrote)."""
    env = dict(os.environ)
    env.update(env_extra or {})
    p = subprocess.run([str(native_xiryu()), *map(str, args)], cwd=str(cwd), env=env, capture_output=True,
                       input=stdin_bytes if stdin_bytes is not None else b"", timeout=timeout)
    return subprocess.CompletedProcess(p.args, p.returncode, p.stdout.decode("utf-8"), p.stderr.decode("utf-8"))


def run_exe(exe, args, *, env_extra: dict | None = None, cwd: Path | str = REPO,
            timeout: int = 120) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update(env_extra or {})
    p = subprocess.run([str(exe), *map(str, args)], cwd=str(cwd), env=env, capture_output=True,
                       stdin=subprocess.DEVNULL, timeout=timeout)
    return subprocess.CompletedProcess(p.args, p.returncode, p.stdout.decode("utf-8"), p.stderr.decode("utf-8"))


__all__ = ["REPO", "forge_bin", "native_xiryu", "run_exe", "run_native", "sys"]
