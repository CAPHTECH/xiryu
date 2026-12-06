"""Domain DSL runtime, live differential acceptance gate, and independence checks.

A domain DSL package under `domains/<name>/` lowers domain-specific specs into `.xry` IR,
then verifies them via the existing trusted pipeline (`bmc_compiler` -> CaDiCaL -> `xiryu-kernel`).

Security & trust boundary:
- There is NO trusted persisted receipt (`.gate.json` is not used or trusted for authorization).
  `domain verify` and `check --domain` run the acceptance gate live in the same invocation and
  execute only the exact in-memory `translator.py` bytes validated by that gate run.
- `run_domain_gate` always tests BOTH a fixed deterministic seed and a fresh random seed per
  invocation, printing both seeds and reproducing instructions on any mismatch.
- `check_independence` performs static AST import/call checks plus a heuristic check that
  `translator.py` and `reference.py` do not share regex pattern literals.
"""
from __future__ import annotations

import ast
import atexit
import collections
import contextlib
from datetime import datetime, timezone
import hashlib
import hmac
import importlib.util
import inspect
import json
import multiprocessing as mp
import os
import pickle
import re
import secrets
import select
import shutil
import signal
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable

import domain_tv
import runner
from bmc_compiler import XrySpecError
from runner import VerifyResult, XiryuError, _read_input

DOMAINS_DIR = Path(__file__).resolve().parent.parent / "domains"
DOMAIN_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")

MIN_GATE_COUNT = 50
MIN_FRESH_COUNT = 25
DEFAULT_GATE_COUNT = 150
DEFAULT_FRESH_COUNT = 100
DEFAULT_GATE_SEED = 2026

LIVE_GATE_FIXED_COUNT = 100
LIVE_GATE_FRESH_COUNT = 50

MIN_FAULTS = 3
MIN_SEMANTIC_MUTANTS = 3
MIN_SUFFICIENCY_HITS = 3

_SNAPSHOT_FILES = ("translator.py", "reference.py", "generator.py", "faults.py")

REQUIRED_FILES = (
    "spec.md",
    "domain.json",
    "translator.py",
    "reference.py",
    "generator.py",
    "faults.py",
    "examples/manifest.json",
)
VALID_ORACLE_STATUSES = frozenset({"VERIFIED", "VIOLATION", "VACUOUS", "SPEC ERROR"})

_FORBIDDEN_REF_IMPORTS = frozenset(
    {
        "translator",
        "faults",
        "bmc_compiler",
        "runner",
        "mutator",
        "forge",
        "domain_engine",
        "domain_forge",
        "domain_tv",
    }
)
_FORBIDDEN_TRANS_IMPORTS = frozenset({"reference", "faults", "generator"})
_FORBIDDEN_CALLS = frozenset({"exec", "eval", "__import__"})
_RE_PATTERN_FUNCS = frozenset(
    {
        "re.compile",
        "re.match",
        "re.fullmatch",
        "re.search",
        "re.split",
        "re.findall",
        "re.finditer",
        "re.sub",
        "re.subn",
    }
)


class UntrustedCodeError(RuntimeError):
    """Untrusted domain code (translator/reference/generator/faults) raised a BaseException
    that is not an Exception (SystemExit, KeyboardInterrupt, GeneratorExit, ...).

    It is converted to this ordinary exception so it can never escape as the CLI's exit status.
    """


class _TerminationSignal(BaseException):
    """Raised on SIGTERM / SIGHUP so child process groups and tempdirs are cleaned up before exit."""

    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f"terminated by signal {signum}")


_ACTIVE_PARENT_PIPE_FDS: set[int] = set()
_ACTIVE_FORK_TASKS: set[tuple[int, int, str]] = set()
_ACTIVE_REF_HANDLES: set[tuple[Any, Any]] = set()
_ACTIVE_GATE_POOLS: list[Any] = []
_ACTIVE_TEMP_DIRS: set[str] = set()
# Subprocess sessions (pgid == pid) to SIGKILL on termination (hash-seed probes).
_ACTIVE_PGIDS: set[int] = set()
_TERM_SIGNALS = tuple(s for s in (getattr(signal, 'SIGTERM', None), getattr(signal, 'SIGHUP', None)) if s is not None)


def _effective_cpu_count() -> int:
    """Return usable CPU count honoring scheduler affinity (`os.process_cpu_count` / `sched_getaffinity`) and cgroup quotas."""
    if hasattr(os, "process_cpu_count"):
        raw = os.process_cpu_count()
        avail = raw if isinstance(raw, int) and raw > 0 else 1
    elif hasattr(os, "sched_getaffinity"):
        try:
            avail = len(os.sched_getaffinity(0)) or 1
        except OSError:
            avail = mp.cpu_count() or 1
    else:
        avail = mp.cpu_count() or 1

    # Honor Linux cgroup v2 (`cpu.max`) and v1 (`cpu.cfs_quota_us` / `cpu.cfs_period_us`) quotas.
    cg_rel = ""
    try:
        for line in Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines():
            parts = line.split(":", 2)
            if len(parts) == 3 and (parts[1] == "" or "cpu" in parts[1].split(",")):
                cg_rel = parts[2].strip()
                break
    except OSError:
        cg_rel = ""
    rel_sub = cg_rel.lstrip("/")
    v2_candidates = [Path("/sys/fs/cgroup") / rel_sub / "cpu.max", Path("/sys/fs/cgroup/cpu.max")]
    for p in v2_candidates:
        try:
            toks = p.read_text(encoding="utf-8").strip().split()
            if len(toks) == 2 and toks[0] != "max":
                quota, period = int(toks[0]), int(toks[1])
                if quota > 0 and period > 0:
                    avail = min(avail, max(1, quota // period))
                break
        except (OSError, ValueError):
            continue
    else:
        v1_pairs = [
            (Path("/sys/fs/cgroup/cpu") / rel_sub / "cpu.cfs_quota_us", Path("/sys/fs/cgroup/cpu") / rel_sub / "cpu.cfs_period_us"),
            (Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us"), Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")),
        ]
        for q_p, per_p in v1_pairs:
            try:
                quota = int(q_p.read_text(encoding="utf-8").strip())
                period = int(per_p.read_text(encoding="utf-8").strip())
                if quota > 0 and period > 0:
                    avail = min(avail, max(1, quota // period))
                break
            except (OSError, ValueError):
                continue
    return max(1, avail)


def _close_inherited_fds(keep_fds: Iterable[int], extra_fds: Iterable[int]) -> None:
    keep = set(keep_fds)
    for fd in extra_fds:
        if fd >= 0 and fd not in keep:
            try:
                os.close(fd)
            except OSError:
                pass


def _redirect_stdio_to_devnull(keep_fds: Iterable[int]) -> None:
    """Detach child stdin/stdout/stderr from parent pipes so SIGTERM never leaves caller pipes open."""
    keep = set(keep_fds)
    try:
        devnull = os.open(os.devnull, os.O_RDWR)
    except OSError:
        return
    try:
        for fd in (0, 1, 2):
            if fd not in keep and fd != devnull:
                try:
                    os.dup2(devnull, fd)
                except OSError:
                    pass
    finally:
        if devnull not in keep and devnull > 2:
            try:
                os.close(devnull)
            except OSError:
                pass


def _reset_child_signals() -> None:
    for sig_name in ("SIGINT", "SIGTERM", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, signal.SIG_DFL)
            except (ValueError, OSError):
                pass
    # A child forked inside `_termination_blocked()` inherits the blocked mask.
    if hasattr(signal, "pthread_sigmask") and _TERM_SIGNALS:
        try:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, _TERM_SIGNALS)
        except (ValueError, OSError):
            pass


@contextlib.contextmanager
def _termination_blocked():
    """Hold SIGTERM/SIGHUP while a child is created and registered, so the termination handler
    never runs between fork and registration (that child would be missed and orphaned)."""
    if not (hasattr(signal, "pthread_sigmask") and _TERM_SIGNALS):
        yield
        return
    old = signal.pthread_sigmask(signal.SIG_BLOCK, _TERM_SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def _terminate_gate_pool(pool: Any) -> None:
    """Terminate an mp.Pool reliably even if a worker hasn't reset SIGTERM yet or ignores it."""
    try:
        pool.terminate()
    except Exception:
        pass
    deadline = time.monotonic() + 2.0
    for w in list(getattr(pool, "_pool", ()) or ()):
        rem = max(0.0, deadline - time.monotonic())
        try:
            w.join(rem)
        except Exception:
            pass
        try:
            if w.is_alive():
                w.kill()
        except Exception:
            pass
    try:
        pool.join()
    except Exception:
        pass


def _cleanup_active_children() -> None:
    """Terminate all active forked/spawned child process groups, pools, and temp dirs."""
    for task in list(_ACTIVE_FORK_TASKS):
        _ACTIVE_FORK_TASKS.discard(task)
        _kill_fork_task(*task)
    for proc, parent_conn in list(_ACTIVE_REF_HANDLES):
        _ACTIVE_REF_HANDLES.discard((proc, parent_conn))
        try:
            fd = parent_conn.fileno()
            _ACTIVE_PARENT_PIPE_FDS.discard(fd)
        except Exception:
            pass
        try:
            pid = getattr(proc, "pid", None)
            if pid and proc.is_alive():
                try:
                    os.killpg(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except Exception:
                        pass
                proc.join(5)
        except Exception:
            pass
        try:
            parent_conn.close()
        except Exception:
            pass
    for pool in list(_ACTIVE_GATE_POOLS):
        try:
            _ACTIVE_GATE_POOLS.remove(pool)
        except ValueError:
            pass
        _terminate_gate_pool(pool)
    for tdir in list(_ACTIVE_TEMP_DIRS):
        _ACTIVE_TEMP_DIRS.discard(tdir)
        shutil.rmtree(tdir, ignore_errors=True)


atexit.register(_cleanup_active_children)


def _mkdtemp_tracked(prefix: str) -> str:
    """mkdtemp + register in `_ACTIVE_TEMP_DIRS` with no termination window in between."""
    with _termination_blocked():
        d = tempfile.mkdtemp(prefix=prefix)
        _ACTIVE_TEMP_DIRS.add(d)
    return d


@contextlib.contextmanager
def _tracked_tempdir(prefix: str):
    d = _mkdtemp_tracked(prefix)
    try:
        yield d
    finally:
        _ACTIVE_TEMP_DIRS.discard(d)
        shutil.rmtree(d, ignore_errors=True)


def _descendants() -> list[int]:
    """PIDs of every live descendant of this process (Linux /proc; empty elsewhere).

    Children in their own sessions (fork tasks, reference children, solver subprocesses started
    with a new session) are not reachable by a process-group kill of their parent, so the
    termination path walks the parent links instead."""
    me = os.getpid()
    parent_of: dict[int, int] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return []
    for d in names:
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat", "rb") as fh:
                stat_s = fh.read()
            parent_of[int(d)] = int(stat_s[stat_s.rindex(b")") + 2:].split()[1])
        except (OSError, ValueError, IndexError):
            continue
    children: dict[int, list[int]] = {}
    for pid, ppid in parent_of.items():
        children.setdefault(ppid, []).append(pid)
    out: list[int] = []
    stack = list(children.get(me, ()))
    while stack:
        pid = stack.pop()
        out.append(pid)
        stack.extend(children.get(pid, ()))
    return out


def _terminate_now(signum: int) -> None:
    """SIGTERM/SIGHUP handler body: SIGKILL every tracked child (fork tasks and reference children
    in their own sessions, probe sessions, gate pool workers), reap them, remove tracked temp dirs,
    then end this process by the same signal. Never returns and never raises."""
    global _AUDIT_DEPTH, _AUDIT_ENFORCE_DEPTH, _IN_AUDIT_HOOK
    # The signal can land inside an enforced domain-purity audit scope; the cleanup below
    # (os.scandir in rmtree, ...) must not be vetoed by that hook.
    _AUDIT_DEPTH = 0
    _AUDIT_ENFORCE_DEPTH = 0
    _IN_AUDIT_HOOK = True
    try:
        os.write(2, f"[xiryu] ERROR: terminated by signal {signum}\n".encode())
    except OSError:
        pass
    pids: list[int] = []

    def _kill_group(pid: int) -> None:
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    try:
        # Snapshot and kill the whole descendant tree before anything else: once a parent is
        # killed its children are reparented and can no longer be found by walking from here.
        for pid in _descendants():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        for pid, _r_fd, _tmp in list(_ACTIVE_FORK_TASKS):
            if pid > 0:
                _kill_group(pid)
                pids.append(pid)
        for proc, _conn in list(_ACTIVE_REF_HANDLES):
            pid = getattr(proc, "pid", None)
            if pid:
                _kill_group(pid)
                pids.append(pid)
        for pgid in list(_ACTIVE_PGIDS):
            _kill_group(pgid)
            pids.append(pgid)
        # mp.Pool's worker-handler thread replaces dead workers; stop it first (as
        # Pool._terminate_pool does) so killed workers are not replaced behind our back.
        for pool in list(_ACTIVE_GATE_POOLS):
            for attr in ("_worker_handler", "_task_handler"):
                th = getattr(pool, attr, None)
                if th is not None:
                    try:
                        th._state = "TERMINATE"
                    except Exception:
                        pass
        # Then SIGKILL every descendant (pool workers incl. replacements made meanwhile, solver
        # subprocesses, untracked stragglers) until none is left for a few rounds.
        quiet_rounds = 0
        sweep_deadline = time.monotonic() + 3.0
        while quiet_rounds < 3 and time.monotonic() < sweep_deadline:
            found = False
            for pool in list(_ACTIVE_GATE_POOLS):
                for w in list(getattr(pool, "_pool", ()) or ()):
                    pid = getattr(w, "pid", None)
                    if pid and pid not in pids:
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except OSError:
                            pass
                        pids.append(pid)
                        found = True
            for pid in _descendants():
                if pid not in pids:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
                    pids.append(pid)
                    found = True
            quiet_rounds = 0 if found else quiet_rounds + 1
            time.sleep(0.02)
        deadline = time.monotonic() + 5.0
        pending = set(pids)
        while pending and time.monotonic() < deadline:
            for pid in list(pending):
                try:
                    done, _st = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    done = pid
                except OSError:
                    done = pid
                if done:
                    pending.discard(pid)
            if pending:
                time.sleep(0.01)
        for tdir in list(_ACTIVE_TEMP_DIRS) + [t for _p, _r, t in list(_ACTIVE_FORK_TASKS) if t]:
            try:
                shutil.rmtree(tdir, ignore_errors=True)
            except BaseException:
                pass
    finally:
        try:
            signal.signal(signum, signal.SIG_DFL)
            if hasattr(signal, "pthread_sigmask"):
                signal.pthread_sigmask(signal.SIG_UNBLOCK, (signum,))
            os.kill(os.getpid(), signum)
        finally:
            os._exit(128 + signum)


@contextlib.contextmanager
def _install_termination_handlers():
    """Convert SIGTERM/SIGHUP into `_TerminationSignal` cleanly so process groups and tempdirs clean up."""
    installed: list[tuple[int, Any]] = []

    def _on_sig(signum: int, _frame: Any) -> None:
        # Do NOT raise: untrusted-code wrappers catch BaseException, so an exception could be
        # swallowed and the run would continue to a verdict (exit 0). Clean up and die instead.
        _terminate_now(signum)

    for sig_name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            prev = signal.getsignal(sig)
            if prev == signal.SIG_DFL:
                signal.signal(sig, _on_sig)
                installed.append((sig, prev))
        except (ValueError, OSError):
            pass
    # Temp files this process creates through `tempfile` (e.g. runner's solver dirs) go under one
    # tracked root, so a termination removes them even though their owners never get to clean up.
    run_root = ""
    prev_tempdir = tempfile.tempdir
    if installed:
        run_root = _mkdtemp_tracked("xiryu-domain-run-")
        tempfile.tempdir = run_root
    try:
        yield
    finally:
        if run_root:
            tempfile.tempdir = prev_tempdir
            _ACTIVE_TEMP_DIRS.discard(run_root)
            shutil.rmtree(run_root, ignore_errors=True)
        for sig, prev in reversed(installed):
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError):
                pass


def _describe_exc(e: BaseException) -> str:
    msg = " ".join(str(e).split())
    return f"{type(e).__name__}" + (f": {msg[:300]}" if msg else "")


def validate_domain_name(name: str) -> str:
    if not isinstance(name, str) or not DOMAIN_NAME_RE.fullmatch(name):
        raise XiryuError(
            f"invalid domain name {name!r}: must match ^[a-z][a-z0-9_-]{{0,63}}$"
        )
    return name


def resolve_domain_dir(name: str, domains_dir: Path = DOMAINS_DIR) -> Path:
    validate_domain_name(name)
    return domains_dir / name


def _missing_required_files(domain_dir: Path) -> list[str]:
    return [rel for rel in REQUIRED_FILES if not (domain_dir / rel).is_file()]


def _imported_roots(tree: ast.AST) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
                roots.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                roots.add(node.module.split(".")[0])
                roots.add(node.module)
            if node.level > 0 and node.module is None:
                for alias in node.names:
                    roots.add(alias.name)
    return roots


def _call_name(node: ast.Call) -> str:
    fn = node.func
    if isinstance(fn, ast.Name):
        return fn.id
    if isinstance(fn, ast.Attribute):
        parts = [fn.attr]
        cur = fn.value
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _extract_regex_literals(tree: ast.AST) -> set[str]:
    """Heuristic extraction of regex pattern strings passed to `re.*` calls."""
    str_bindings: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            tgt = node.targets[0]
            if (
                isinstance(tgt, ast.Name)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                str_bindings[tgt.id] = node.value.value

    patterns: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            cname = _call_name(node)
            if cname in _RE_PATTERN_FUNCS and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    patterns.add(arg0.value)
                elif isinstance(arg0, ast.Name) and arg0.id in str_bindings:
                    patterns.add(str_bindings[arg0.id])
    return patterns


def check_independence(domain_dir: Path, sources: dict[str, str] | None = None) -> list[str]:
    """Check independence of `reference.py` and `translator.py`.

    Performs static AST import/call checks plus a heuristic check that `translator.py`
    and `reference.py` do not share regex pattern literals.
    If `sources` maps "reference.py"/"translator.py" to source text, that exact text is
    checked instead of re-reading the files (the live gate passes its in-memory snapshot).
    """
    errors: list[str] = []
    ref_path = domain_dir / "reference.py"
    trans_path = domain_dir / "translator.py"
    parsed_trees: dict[str, ast.AST] = {}

    for label, path in (("reference.py", ref_path), ("translator.py", trans_path)):
        try:
            src = sources[label] if sources is not None else path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path))
            parsed_trees[label] = tree
        except (OSError, UnicodeDecodeError, SyntaxError) as e:
            errors.append(f"{label} could not be parsed: {e}")
            continue

        roots = _imported_roots(tree)
        forbidden = _FORBIDDEN_REF_IMPORTS if label == "reference.py" else _FORBIDDEN_TRANS_IMPORTS
        for mod in sorted(roots):
            base = mod.split(".")[0]
            if base in forbidden or mod in forbidden or mod.startswith("domains."):
                errors.append(f"{label} must not import {mod!r}")
            if label == "reference.py" and base == "importlib":
                errors.append("reference.py must not import 'importlib'")

        if label == "reference.py":
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    cname = _call_name(node)
                    if cname in _FORBIDDEN_CALLS or cname.startswith("importlib."):
                        errors.append(f"reference.py must not call {cname!r}")
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if "translator.py" in node.value:
                        errors.append("reference.py must not reference 'translator.py'")

    if "reference.py" in parsed_trees and "translator.py" in parsed_trees:
        ref_res = _extract_regex_literals(parsed_trees["reference.py"])
        trans_res = _extract_regex_literals(parsed_trees["translator.py"])
        shared = sorted(ref_res & trans_res)
        if shared:
            preview = ", ".join(repr(s) for s in shared[:3])
            errors.append(
                f"heuristic check failed: translator.py and reference.py share regex literal(s): {preview}"
            )

    return errors


def check_domain_structure(name: str, domains_dir: Path = DOMAINS_DIR) -> tuple[str, str]:
    """Static readiness check only (no trust in any cached `.gate.json`).

    Returns ('READY' | 'INVALID' | 'MISSING', reason).
    """
    domain_dir = resolve_domain_dir(name, domains_dir)
    if not domain_dir.is_dir():
        return "MISSING", f"domain directory does not exist: {domain_dir}"
    missing = _missing_required_files(domain_dir)
    if missing:
        return "INVALID", f"missing required file(s): {', '.join(missing)}"
    indep_errors = check_independence(domain_dir)
    if indep_errors:
        return "INVALID", indep_errors[0]
    _, man_errors = _load_examples_manifest(domain_dir)
    if man_errors:
        return "INVALID", man_errors[0]
    return "READY", "static checks passed; acceptance gate runs live on domain check / verify"


def list_domains(domains_dir: Path = DOMAINS_DIR) -> list[tuple[str, str, str]]:
    """Return sorted [(name, status, reason)] for every domain under `domains_dir`."""
    if not domains_dir.is_dir():
        return []
    out: list[tuple[str, str, str]] = []
    for p in sorted(domains_dir.iterdir()):
        if not p.is_dir() or p.name.startswith(".") or p.name == "__pycache__":
            continue
        if not DOMAIN_NAME_RE.fullmatch(p.name):
            out.append((p.name, "INVALID", "directory name does not match ^[a-z][a-z0-9_-]{0,63}$"))
            continue
        st, reason = check_domain_structure(p.name, domains_dir)
        out.append((p.name, st, reason))
    return out


_STDLIB_MODULES: frozenset[str] = getattr(
    sys, "stdlib_module_names", frozenset()
)
_STDLIB_PREFIXES: tuple[str, ...] = tuple(
    sorted(
        {
            p
            for p in (
                os.path.realpath(os.path.dirname(os.__file__)),
                sysconfig.get_path("stdlib") and os.path.realpath(sysconfig.get_path("stdlib")),
                sysconfig.get_path("platstdlib") and os.path.realpath(sysconfig.get_path("platstdlib")),
            )
            if p
        }
    )
)
DOMAIN_PYTHONHASHSEED = "0"
# Pure standard-library allowlist permitted for cached domain modules. Excludes all OS/filesystem/
# process/time/network/reflection modules (os, pathlib, io, sys, time, datetime, socket, subprocess,
# ctypes, importlib, tempfile, threading, multiprocessing, etc.) so cached domain code is a pure
# function of spec text (with `json` restricted to loads/dumps and `random` restricted to explicitly
# seeded `Random(seed)` instances).
_PURE_STDLIB_MODULES: frozenset[str] = frozenset(
    {
        "__future__",
        "re",
        "difflib",
        "dataclasses",
        "collections",
        "itertools",
        "functools",
        "math",
        "string",
        "typing",
        "enum",
        "heapq",
        "bisect",
        "copy",
        "fractions",
        "hashlib",
        "json",
        "random",
    }
)
_PURE_STDLIB_ALLOWED_PATHS: frozenset[str] = _PURE_STDLIB_MODULES | frozenset({"collections.abc"})
_PURE_JSON_ATTRS: frozenset[str] = frozenset({"loads", "dumps", "JSONDecodeError", "JSONDecoder", "JSONEncoder"})
_PURE_RANDOM_ATTRS: frozenset[str] = frozenset({"Random"})
_FORBIDDEN_CACHE_NAMES: frozenset[str] = frozenset(
    {
        "open",
        "exec",
        "eval",
        "compile",
        "__import__",
        "input",
        "breakpoint",
        "id",
        "globals",
        "locals",
        "vars",
        "getattr",
        "setattr",
        "delattr",
        "__builtins__",
        "__loader__",
        "__spec__",
        "__file__",
        "__cached__",
    }
)
_FORBIDDEN_CACHE_DUNDER_ATTRS: frozenset[str] = frozenset(
    {
        "__subclasses__",
        "__globals__",
        "__builtins__",
        "__import__",
        "__loader__",
        "__spec__",
        "__code__",
        "__closure__",
        "__dict__",
        "__mro__",
        "__bases__",
        "__class__",
        "__getattribute__",
        "__reduce__",
        "__reduce_ex__",
        "__file__",
    }
)
# Non-dunder attributes that reach frames/code/globals or evaluate strings (format-string field
# traversal, typing's string-annotation evaluation). Rejected on any object in cacheable domains.
_FORBIDDEN_CACHE_ATTRS: frozenset[str] = frozenset(
    {
        "gi_frame", "gi_code", "gi_yieldfrom", "cr_frame", "cr_code", "cr_await", "ag_frame", "ag_code",
        "f_globals", "f_locals", "f_builtins", "f_back", "f_code", "tb_frame", "tb_next",
        "format", "format_map", "vformat", "get_field", "Formatter",
        "get_type_hints", "ForwardRef", "_evaluate", "evaluate_forward_ref",
    }
)


def _module_public_attr_ok(modname: str, attr: str) -> bool:
    """True iff `modname.attr` is public API of an allowlisted module and not itself a module.

    Allowlisted modules re-export their own imports as attributes (`collections._sys`,
    `dataclasses.inspect.os`, `typing.sys`, ...), so allowing arbitrary attribute access on them would
    reach `os`/`sys` without an import. Public API = `__all__` when the module defines it, else
    names without a leading underscore. Allowlisted submodules (`collections.abc`) stay reachable.
    """
    if f"{modname}.{attr}" in _PURE_STDLIB_ALLOWED_PATHS:
        return True
    if attr in _FORBIDDEN_CACHE_ATTRS:
        return False
    try:
        mod = sys.modules.get(modname) or importlib.import_module(modname)
    except Exception:
        return False
    pub = getattr(mod, "__all__", None)
    if pub is not None:
        if attr not in pub:
            return False
    elif attr.startswith("_"):
        return False
    if not hasattr(mod, attr):
        return False
    return not inspect.ismodule(getattr(mod, attr))


_PURE_STDLIB_PREIMPORTED = False

_AUDIT_HOOK_INSTALLED = False
_AUDIT_DEPTH = 0
_AUDIT_ENFORCE_DEPTH = 0
_IN_AUDIT_HOOK = False
_AUDIT_ALLOWED_DIRS: tuple[str, ...] = ()
_AUDIT_VIOLATIONS: list[str] = []
_AUDIT_BLOCKED_EVENTS = frozenset(
    {
        "subprocess.Popen",
        "os.system",
        "os.posix_spawn",
        "os.exec",
        "socket.connect",
        "ctypes.dlopen",
        "os.listdir",
        "os.scandir",
        "glob.glob",
    }
)


def _preimport_pure_stdlib() -> None:
    """Eagerly import allowlisted pure stdlib modules before audited domain execution."""
    global _PURE_STDLIB_PREIMPORTED
    if _PURE_STDLIB_PREIMPORTED:
        return
    for mod_name in sorted(_PURE_STDLIB_ALLOWED_PATHS):
        __import__(mod_name)
    _PURE_STDLIB_PREIMPORTED = True


def _path_under_prefixes(real_path: str, prefixes: tuple[str, ...]) -> bool:
    for p in prefixes:
        if not p:
            continue
        if real_path == p or real_path.startswith(p + os.sep):
            return True
    return False


def _record_audit_violation(msg: str) -> None:
    if msg not in _AUDIT_VIOLATIONS and len(_AUDIT_VIOLATIONS) < 16:
        _AUDIT_VIOLATIONS.append(msg)
    if _AUDIT_ENFORCE_DEPTH > 0:
        raise UntrustedCodeError(f"domain purity violation: {msg}")


def _domain_audit_hook(event: str, args: tuple) -> None:
    global _IN_AUDIT_HOOK
    if _AUDIT_DEPTH <= 0 or _IN_AUDIT_HOOK:
        return
    _IN_AUDIT_HOOK = True
    try:
        if event == "import":
            mod_name = str(args[0]) if args else ""
            if mod_name not in _PURE_STDLIB_ALLOWED_PATHS and not mod_name.startswith("_domain_"):
                _record_audit_violation(f"imported module {mod_name!r} outside pure stdlib allowlist")
                return
            filename = args[1] if len(args) > 1 else None
            if isinstance(filename, (str, bytes)):
                try:
                    real = os.path.realpath(os.fsdecode(filename))
                except (OSError, UnicodeDecodeError):
                    _record_audit_violation(f"imported unreadable module path for {mod_name!r}")
                    return
                if real != "frozen" and not _path_under_prefixes(real, _STDLIB_PREFIXES + _AUDIT_ALLOWED_DIRS):
                    _record_audit_violation(f"imported external file {real!r}")
        elif event == "open":
            path = args[0] if args else None
            if isinstance(path, int):
                _record_audit_violation(f"opened raw file descriptor {path}")
                return
            if isinstance(path, (str, bytes, os.PathLike)):
                try:
                    raw_s = os.fsdecode(path)
                    real = os.path.realpath(raw_s)
                except (OSError, UnicodeDecodeError):
                    _record_audit_violation("opened undecodable file path")
                    return
                if not _path_under_prefixes(real, _STDLIB_PREFIXES + _AUDIT_ALLOWED_DIRS):
                    _record_audit_violation(f"opened external file {raw_s!r}")
        elif event in _AUDIT_BLOCKED_EVENTS:
            _record_audit_violation(f"executed uncacheable operation {event}")
    finally:
        _IN_AUDIT_HOOK = False


def _ensure_audit_hook() -> None:
    global _AUDIT_HOOK_INSTALLED
    if not _AUDIT_HOOK_INSTALLED:
        sys.addaudithook(_domain_audit_hook)
        _AUDIT_HOOK_INSTALLED = True


@contextlib.contextmanager
def _audit_domain_scope(allowed_dirs: tuple[str, ...] = (), *, enforce: bool = False):
    global _AUDIT_DEPTH, _AUDIT_ENFORCE_DEPTH, _AUDIT_ALLOWED_DIRS
    import builtins as _builtins

    _preimport_pure_stdlib()
    _ensure_audit_hook()
    prev_dirs = _AUDIT_ALLOWED_DIRS
    before_mods = set(sys.modules)
    if enforce:
        _AUDIT_VIOLATIONS.clear()
    _AUDIT_ALLOWED_DIRS = tuple(dict.fromkeys(prev_dirs + tuple(os.path.realpath(d) for d in allowed_dirs if d)))
    installed_import = False
    orig_import = _builtins.__import__
    if _AUDIT_DEPTH == 0:
        def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
            if _AUDIT_DEPTH > 0 and not _IN_AUDIT_HOOK:
                caller_fn = ""
                try:
                    caller_fn = sys._getframe(1).f_code.co_filename
                except (ValueError, AttributeError):
                    caller_fn = ""
                is_importlib_io = name == "_io" and caller_fn.startswith("<frozen importlib")
                if not is_importlib_io:
                    if level != 0:
                        _record_audit_violation(f"used relative import (level={level}) for {name!r}")
                    elif name not in _PURE_STDLIB_ALLOWED_PATHS and not str(name).startswith("_domain_"):
                        _record_audit_violation(f"imported module {name!r} outside pure stdlib allowlist")
                    elif name == "json" and fromlist:
                        for item in fromlist:
                            if item not in _PURE_JSON_ATTRS:
                                _record_audit_violation(f"imported disallowed json.{item}")
                    elif name == "random" and fromlist:
                        for item in fromlist:
                            if item not in _PURE_RANDOM_ATTRS:
                                _record_audit_violation(f"imported disallowed random.{item}")
            return orig_import(name, globals, locals, fromlist, level)

        _builtins.__import__ = _guarded_import
        installed_import = True
    _AUDIT_DEPTH += 1
    if enforce:
        _AUDIT_ENFORCE_DEPTH += 1
    try:
        yield
    finally:
        if enforce:
            _AUDIT_ENFORCE_DEPTH -= 1
        _AUDIT_DEPTH -= 1
        if installed_import:
            _builtins.__import__ = orig_import
        after_mods = set(sys.modules) - before_mods
        for mname in sorted(after_mods):
            mod = sys.modules.get(mname)
            mfile = getattr(mod, "__file__", None)
            if mname.startswith("_domain_"):
                if isinstance(mfile, str) and not _path_under_prefixes(os.path.realpath(mfile), _AUDIT_ALLOWED_DIRS):
                    msg = f"snapshot module {mname!r} resolved outside snapshot dir"
                    if msg not in _AUDIT_VIOLATIONS:
                        _AUDIT_VIOLATIONS.append(msg)
                continue
            if mname not in _PURE_STDLIB_ALLOWED_PATHS:
                msg = f"loaded module {mname!r} outside pure stdlib allowlist"
                if msg not in _AUDIT_VIOLATIONS:
                    _AUDIT_VIOLATIONS.append(msg)
                continue
            if isinstance(mfile, str) and not _path_under_prefixes(os.path.realpath(mfile), _STDLIB_PREFIXES + _AUDIT_ALLOWED_DIRS):
                msg = f"module {mname!r} loaded outside stdlib ({mfile})"
                if msg not in _AUDIT_VIOLATIONS:
                    _AUDIT_VIOLATIONS.append(msg)
        _AUDIT_ALLOWED_DIRS = prev_dirs
        if enforce and _AUDIT_VIOLATIONS:
            raise UntrustedCodeError(f"domain purity violation: {_AUDIT_VIOLATIONS[0]}")


def _has_explicit_nonzero_seed(call: ast.Call) -> bool:
    """Return True if a `Random(...)` call supplies an explicit non-None seed."""
    if call.args:
        a0 = call.args[0]
        if isinstance(a0, ast.Starred):
            return False
        if isinstance(a0, ast.Constant) and a0.value is None:
            return False
        return True
    for kw in call.keywords:
        if kw.arg == "x":
            if isinstance(kw.value, ast.Constant) and kw.value.value is None:
                return False
            return True
    return False


def _annotation_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()

    def mark(sub: ast.AST | None) -> None:
        if sub is None:
            return
        for ch in ast.walk(sub):
            ids.add(id(ch))

    for node in ast.walk(tree):
        if isinstance(node, ast.arg) and node.annotation is not None:
            mark(node.annotation)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.returns is not None:
            mark(node.returns)
        elif isinstance(node, ast.AnnAssign) and node.annotation is not None:
            mark(node.annotation)
    return ids


def _check_static_cacheability(sources: dict[str, str]) -> str:
    """Enforce the pure stdlib allowlist and block dynamic I/O/reflection/unseeded randomness."""
    for fname in _SNAPSHOT_FILES:
        src = sources.get(fname, "")
        try:
            tree = ast.parse(src, filename=fname)
        except SyntaxError as e:
            return f"{fname} has syntax error ({e})"

        # Annotations are exempt only when they are never evaluated (PEP 563 strings); without
        # `from __future__ import annotations` function/module annotations run at definition time.
        lazy_ann = any(
            isinstance(n, ast.ImportFrom) and n.module == "__future__" and any(a.name == "annotations" for a in n.names)
            for n in tree.body
        )
        ann_ids = _annotation_node_ids(tree) if lazy_ann else set()
        json_aliases: set[str] = set()
        random_aliases: set[str] = set()
        random_ctor_names: set[str] = set()
        approved_attr_ids: set[int] = set()
        approved_ctor_ids: set[int] = set()
        module_aliases: dict[str, str] = {}

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name not in _PURE_STDLIB_ALLOWED_PATHS:
                        return f"{fname} imports module {alias.name!r} outside pure stdlib allowlist"
                    bound = alias.asname or alias.name.split(".")[0]
                    module_aliases[bound] = alias.name if alias.asname else alias.name.split(".")[0]
                    if alias.name == "json":
                        json_aliases.add(bound)
                    elif alias.name == "random":
                        random_aliases.add(bound)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    return f"{fname} uses relative import"
                mod = node.module or ""
                if mod not in _PURE_STDLIB_ALLOWED_PATHS:
                    return f"{fname} imports module {mod!r} outside pure stdlib allowlist"
                for alias in node.names:
                    if alias.name == "*":
                        return f"{fname} uses wildcard import from {mod!r}"
                    if mod != "__future__" and not _module_public_attr_ok(mod, alias.name):
                        return f"{fname} imports non-public or module-valued name {mod}.{alias.name}"
                    if mod == "json" and alias.name not in _PURE_JSON_ATTRS:
                        return f"{fname} imports disallowed json.{alias.name} (only loads/dumps allowed)"
                    if mod == "random":
                        if alias.name not in _PURE_RANDOM_ATTRS:
                            return f"{fname} imports disallowed random.{alias.name} (only seeded Random allowed)"
                        random_ctor_names.add(alias.asname or alias.name)
            elif isinstance(node, ast.Name):
                if node.id in _FORBIDDEN_CACHE_NAMES:
                    return f"{fname} references uncacheable identifier {node.id!r}"
            elif isinstance(node, ast.Attribute):
                if node.attr in _FORBIDDEN_CACHE_DUNDER_ATTRS or node.attr in _FORBIDDEN_CACHE_ATTRS:
                    return f"{fname} accesses uncacheable attribute {node.attr!r}"
            elif isinstance(node, ast.Call):
                fn = node.func
                if isinstance(fn, ast.Attribute) and fn.attr == "seed":
                    if not _has_explicit_nonzero_seed(node):
                        return f"{fname} calls .seed() without an explicit non-None seed"
                if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                    if fn.value.id in json_aliases:
                        if fn.attr not in _PURE_JSON_ATTRS:
                            return f"{fname} calls disallowed {fn.value.id}.{fn.attr}"
                        approved_attr_ids.add(id(fn))
                    if fn.value.id in random_aliases:
                        if fn.attr != "Random":
                            return f"{fname} calls disallowed {fn.value.id}.{fn.attr} (only seeded Random(seed) allowed)"
                        if not _has_explicit_nonzero_seed(node):
                            return f"{fname} calls {fn.value.id}.Random() without an explicit non-None seed"
                        approved_attr_ids.add(id(fn))
                elif isinstance(fn, ast.Name) and fn.id in random_ctor_names:
                    if not _has_explicit_nonzero_seed(node):
                        return f"{fname} calls {fn.id}() without an explicit non-None seed"
                    approved_ctor_ids.add(id(fn))

        # Reject bare module references or unapproved attribute/ctor aliasing (outside type annotations).
        for node in ast.walk(tree):
            if id(node) in ann_ids:
                continue
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id in json_aliases and id(node) not in approved_attr_ids:
                    if node.attr not in _PURE_JSON_ATTRS:
                        return f"{fname} accesses disallowed json.{node.attr}"
                    approved_attr_ids.add(id(node))
                if node.value.id in random_aliases:
                    if node.attr != "Random":
                        return f"{fname} accesses disallowed {node.value.id}.{node.attr}"
                    if id(node) not in approved_attr_ids:
                        return f"{fname} references {node.value.id}.Random outside an explicitly seeded constructor call"
            elif isinstance(node, ast.Name):
                if node.id in random_ctor_names and id(node) not in approved_ctor_ids:
                    return f"{fname} references {node.id!r} outside an explicitly seeded constructor call"
                if isinstance(getattr(node, "ctx", None), ast.Store) and (node.id in json_aliases or node.id in random_aliases):
                    return f"{fname} reassigns allowlisted module alias {node.id!r}"
        # Reject passing bare `json` or `random` module objects anywhere except as direct Attribute base.
        parent_map: dict[int, ast.AST] = {}
        for p in ast.walk(tree):
            for ch in ast.iter_child_nodes(p):
                parent_map[id(ch)] = p
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and (node.id in json_aliases or node.id in random_aliases):
                if id(node) in ann_ids:
                    continue
                par = parent_map.get(id(node))
                if not (isinstance(par, ast.Attribute) and par.value is node):
                    return f"{fname} passes or stores module {node.id!r} as a bare object"
        # Every other module alias may only be used as `alias.<public API>` (see _module_public_attr_ok).
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Name) and node.id in module_aliases) or id(node) in ann_ids:
                continue
            par = parent_map.get(id(node))
            if not (isinstance(par, ast.Attribute) and par.value is node):
                return f"{fname} passes or stores module {node.id!r} as a bare object"
            if not _module_public_attr_ok(module_aliases[node.id], par.attr):
                return f"{fname} accesses non-public or module-valued {module_aliases[node.id]}.{par.attr}"
    return ""


def _load_module(path: Path, mod_name: str, audit_dirs: tuple[str, ...] | None = None, *, enforce_audit: bool = False):
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location(mod_name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot create module spec for {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        ctx = (
            _audit_domain_scope(audit_dirs, enforce=enforce_audit)
            if audit_dirs is not None
            else contextlib.nullcontext()
        )
        with ctx:
            spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    except BaseException as e:  # SystemExit / KeyboardInterrupt raised by untrusted module code
        sys.modules.pop(mod_name, None)
        raise UntrustedCodeError(f"{path.name}: module code raised {_describe_exc(e)}") from None
    return mod


def _load_examples_manifest(
    domain_dir: Path, preloaded_files: dict[str, bytes] | None = None
) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """Validate `examples/manifest.json` against the files in `examples/`."""
    errors: list[str] = []
    ex_dir = domain_dir / "examples"
    manifest_path = ex_dir / "manifest.json"
    try:
        if preloaded_files is not None:
            raw_bytes = preloaded_files.get("examples/manifest.json")
            if raw_bytes is None:
                raise FileNotFoundError(manifest_path)
            raw = json.loads(raw_bytes.decode("utf-8"))
        else:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        return {}, [f"cannot parse examples/manifest.json: {e}"]
    if not isinstance(raw, dict) or not raw:
        return {}, ["examples/manifest.json must be a non-empty JSON object"]

    if preloaded_files is not None:
        actual_files = {
            rel[len("examples/"):]
            for rel in preloaded_files
            if rel.startswith("examples/") and rel != "examples/manifest.json"
        }
    else:
        actual_files = {
            p.relative_to(ex_dir).as_posix()
            for p in ex_dir.rglob("*")
            if p.is_file() and p.name != "manifest.json" and "__pycache__" not in p.parts and p.name != ".DS_Store"
        }
    manifest_files: dict[str, tuple[str, str]] = {}
    for key, val in raw.items():
        expected = val.get("expected") if isinstance(val, dict) else val
        if not isinstance(expected, str) or expected not in VALID_ORACLE_STATUSES:
            errors.append(
                f"examples/manifest.json entry {key!r} has invalid expected status {expected!r}"
            )
            continue
        target = (ex_dir / key).resolve()
        try:
            rel = target.relative_to(ex_dir.resolve()).as_posix()
        except ValueError:
            errors.append(f"examples/manifest.json entry {key!r} escapes examples/")
            continue
        if preloaded_files is not None:
            ex_bytes = preloaded_files.get(f"examples/{rel}")
            if rel == "manifest.json" or ex_bytes is None:
                errors.append(f"examples/manifest.json references missing file {key!r}")
                continue
            try:
                manifest_files[rel] = (expected, ex_bytes.decode("utf-8"))
            except UnicodeDecodeError as e:
                errors.append(f"cannot decode example {key!r}: {e}")
                continue
        else:
            if rel == "manifest.json" or not target.is_file():
                errors.append(f"examples/manifest.json references missing file {key!r}")
                continue
            manifest_files[rel] = (expected, target.read_text(encoding="utf-8"))

    unlisted = sorted(actual_files - set(manifest_files))
    if unlisted:
        errors.append(f"examples/ contains files missing from manifest.json: {', '.join(unlisted)}")

    expected_set = {exp for exp, _ in manifest_files.values()}
    if "VERIFIED" not in expected_set or "VIOLATION" not in expected_set:
        errors.append("examples/manifest.json must include at least one VERIFIED and one VIOLATION example")

    return manifest_files, errors


TV_REQUIRED = "required"
TV_OPTIONAL = "optional"
_MAX_COVERAGE_TARGET = 10_000
# Largest number of domain states the gate's Side B interpreter may visit for one corpus program
# (baseline) or one position mutant of it (mutants exceeding it count as "not distinguished").
GATE_EXPLORE_MAX_STATES = 200_000
# Largest JSON text accepted from reference.semantics(). Together with domain_tv.MAX_EXPR_NODES it
# bounds the parent-side work of decoding and validating it (docs/domain-dsl.en.md section 3.1).
_MAX_SEMANTICS_JSON = 64 * 1024 * 1024
GATE_MUTANT_MAX_STATES = 20_000
# Engine-side floor of domain.json `coverage` when translation validation is required: every key's
# target must be >= min(ENGINE_COVERAGE_MIN[key], the largest value of that metric among the
# corpus programs the gate accepted). The declared targets are also the size envelope inside which
# a spec may get a translation-validation-only verdict (docs/domain-dsl.en.md section 3.1).
ENGINE_COVERAGE_MIN = {
    "bool_vars": 8,
    "int_vars": 2,
    "int_max": 4,
    "enum_vars": 2,
    "enum_values": 8,
    "horizon": 8,
    "transitions": 8,
}
# Wall-clock limit for all pool work of one gate run; past it the gate fails (exit 2). A pool worker
# killed by untrusted code (e.g. os._exit) loses its task; that is detected directly (worker set
# changed) and also fails the gate.
GATE_POOL_TIMEOUT_S = 900.0


@dataclass(frozen=True)
class DomainConfig:
    """`domains/<name>/domain.json`: the domain's declarations for the engine."""

    tv_required: bool
    coverage: dict


def _load_domain_config(
    domain_dir: Path, preloaded_files: dict[str, bytes] | None = None
) -> tuple[DomainConfig | None, list[str]]:
    """Validate `domain.json`:
    {"translation_validation": "required" | "optional",
     "coverage": {"bool_vars": N, "int_vars": N, "int_max": N, "enum_values": N, "horizon": N, "transitions": N}}
    (coverage keys optional, default 0 = no requirement)."""
    path = domain_dir / "domain.json"
    try:
        if preloaded_files is not None:
            raw_bytes = preloaded_files.get("domain.json")
            if raw_bytes is None:
                raise FileNotFoundError(path)
            raw = json.loads(raw_bytes.decode("utf-8"))
        else:
            raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        return None, [f"cannot parse domain.json: {e}"]
    if not isinstance(raw, dict):
        return None, ["domain.json must be a JSON object"]
    errors: list[str] = []
    extra = sorted(set(raw) - {"translation_validation", "coverage"})
    if extra:
        errors.append(f"domain.json has unknown key(s): {', '.join(map(str, extra))}")
    tv = raw.get("translation_validation")
    if tv not in (TV_REQUIRED, TV_OPTIONAL):
        errors.append('domain.json `translation_validation` must be "required" or "optional"')
    cov = raw.get("coverage", {})
    if not isinstance(cov, dict):
        errors.append("domain.json `coverage` must be an object")
        cov = {}
    clean: dict[str, int] = {}
    for k, v in cov.items():
        if k not in domain_tv.COVERAGE_KEYS:
            errors.append(f"domain.json coverage key {k!r} is unknown (known: {', '.join(domain_tv.COVERAGE_KEYS)})")
        elif not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= _MAX_COVERAGE_TARGET:
            errors.append(f"domain.json coverage {k!r} must be an integer in 0..{_MAX_COVERAGE_TARGET}")
        else:
            clean[k] = v
    if errors:
        return None, errors
    return DomainConfig(tv == TV_REQUIRED, {k: clean.get(k, 0) for k in domain_tv.COVERAGE_KEYS}), []


def _judge_depth(oracle: dict, pipe_status: str, pipe_depth: int | None) -> tuple[bool, str]:
    """`_judge_one`, and for an agreed VIOLATION the pipeline's shallowest violating step (when the
    pipeline gives one, see `_trace_depth`) must equal the oracle's integer `violation_depth`."""
    ok, why = _judge_one(oracle, pipe_status)
    if not ok or pipe_status != "VIOLATION" or pipe_depth is None:
        return ok, why
    ora_depth = oracle.get("violation_depth")
    if isinstance(ora_depth, int) and not isinstance(ora_depth, bool) and ora_depth != pipe_depth:
        return False, f"oracle=VIOLATION at step {ora_depth}, pipeline=VIOLATION at step {pipe_depth}"
    return ok, why


def _judge_one(oracle: dict, pipe_status: str) -> tuple[bool, str]:
    ora_status = oracle.get("status")
    if ora_status not in VALID_ORACLE_STATUSES:
        return False, f"invalid oracle status {ora_status!r}"
    if pipe_status in ("ERROR", "REJECTED", "TRANSLATOR_CRASH"):
        return False, f"pipeline={pipe_status} (oracle={ora_status})"
    if ora_status == "SPEC ERROR":
        return (pipe_status == "SPEC ERROR"), f"oracle=SPEC ERROR, pipeline={pipe_status}"
    if pipe_status == "SPEC ERROR":
        return False, f"oracle={ora_status}, pipeline=SPEC ERROR"
    if ora_status == "VACUOUS":
        return (pipe_status == "VACUOUS"), f"oracle=VACUOUS, pipeline={pipe_status}"
    if ora_status == "VIOLATION":
        return (pipe_status == "VIOLATION"), f"oracle=VIOLATION, pipeline={pipe_status}"
    if pipe_status == "VERIFIED":
        return True, "match"
    if pipe_status == "INCONCLUSIVE" and oracle.get("allow_inconclusive"):
        return True, "match (inconclusive allowed by oracle)"
    return False, f"oracle=VERIFIED, pipeline={pipe_status}"


def _call_untrusted(audit_dirs: tuple[str, ...] | None, fn, *args, enforce: bool = False, **kwargs):
    if audit_dirs is None:
        return fn(*args, **kwargs)
    with _audit_domain_scope(audit_dirs, enforce=enforce):
        return fn(*args, **kwargs)


def _worker_audit_dirs() -> tuple[str, ...] | None:
    return _WORKER_STATE.get("audit_dirs")


def _worker_audit_violation() -> str:
    return _AUDIT_VIOLATIONS[0] if _AUDIT_VIOLATIONS else ""


def _run_oracle(
    ref_mod,
    text: str,
    mutant: str | None = None,
    *,
    check_determinism: bool = False,
    audit_dirs: tuple[str, ...] | None = None,
) -> tuple[dict | None, str | None]:
    def run_once() -> tuple[dict | None, str | None, bool]:
        try:
            res = _call_untrusted(
                audit_dirs,
                (lambda: ref_mod.evaluate(text) if mutant is None else ref_mod.evaluate(text, mutant=mutant)),
            )
        except ValueError as e:
            return {"status": "SPEC ERROR", "detail": str(e)}, None, True
        except BaseException as e:  # incl. SystemExit / KeyboardInterrupt from untrusted code
            return None, f"reference.evaluate raised {_describe_exc(e)}", False
        if not isinstance(res, dict) or res.get("status") not in VALID_ORACLE_STATUSES:
            return None, f"reference.evaluate returned invalid result: {res!r}", False
        return res, None, False

    res1, err1, is_spec_err1 = run_once()
    if err1 is not None or not check_determinism:
        return res1, err1
    res2, err2, is_spec_err2 = run_once()
    if err2 is not None:
        return None, err2
    assert res1 is not None and res2 is not None
    if is_spec_err1 != is_spec_err2:
        return None, "non-deterministic reference.evaluate() (SPEC ERROR inconsistent across repeated calls)"
    sig1 = (res1.get("status"), res1.get("violation_depth"), bool(res1.get("allow_inconclusive")), res1.get("witness"))
    sig2 = (res2.get("status"), res2.get("violation_depth"), bool(res2.get("allow_inconclusive")), res2.get("witness"))
    if sig1 != sig2:
        return None, "non-deterministic reference.evaluate() output across repeated calls on identical input"
    return res1, None


def _run_pipeline_with_translator(
    trans_mod, text: str, output_transform=None
) -> tuple[str, str]:
    status, detail, _xry, _depth = _run_pipeline_full(trans_mod, text, output_transform)
    return status, detail


def _run_pipeline_with_xry(
    trans_mod, text: str, output_transform=None
) -> tuple[str, str, str | None]:
    """(pipeline status, detail, the .xry text if the pipeline verified it, else None)."""
    status, detail, xry, _depth = _run_pipeline_full(trans_mod, text, output_transform)
    return status, detail, xry


def _run_pipeline_full(
    trans_mod,
    text: str,
    output_transform=None,
    *,
    check_determinism: bool = False,
    audit_dirs: tuple[str, ...] | None = None,
) -> tuple[str, str, str | None, int | None]:
    """(pipeline status, detail, .xry text or None, shallowest violating step or None)."""
    def translate_once() -> tuple[str, Any]:
        try:
            xry_val = _call_untrusted(audit_dirs, trans_mod.translate, text)
            if output_transform is not None:
                xry_val = _call_untrusted(audit_dirs, output_transform, xry_val)
            return "ok", xry_val
        except ValueError as e:
            return "spec_error", str(e)
        except BaseException as e:  # incl. SystemExit / KeyboardInterrupt from untrusted code
            return "crash", _describe_exc(e)

    kind1, val1 = translate_once()
    if kind1 == "crash":
        return "TRANSLATOR_CRASH", val1, None, None
    if kind1 == "ok" and not isinstance(val1, str):
        return "TRANSLATOR_CRASH", f"translate returned {type(val1).__name__}, expected str", None, None
    if check_determinism:
        kind2, val2 = translate_once()
        if kind2 == "crash":
            return "TRANSLATOR_CRASH", val2, None, None
        if kind2 == "ok" and not isinstance(val2, str):
            return "TRANSLATOR_CRASH", f"translate returned {type(val2).__name__}, expected str", None, None
        if kind1 != kind2 or (kind1 == "ok" and val1 != val2):
            return (
                "TRANSLATOR_CRASH",
                "non-deterministic translator.translate() output across repeated calls on identical input",
                None,
                None,
            )
    if kind1 == "spec_error":
        return "SPEC ERROR", val1, None, None
    xry_text = val1
    try:
        res = runner.verify_text(xry_text)
        return res.status, res.detail or "", xry_text, _trace_depth(res)
    except XrySpecError as e:
        return "SPEC ERROR", str(e), None, None
    except XiryuError as e:
        return "ERROR", str(e), None, None


def _semantics_of(
    ref_mod,
    text: str,
    *,
    check_determinism: bool = False,
    audit_dirs: tuple[str, ...] | None = None,
) -> tuple[str, Any]:
    """Run `reference.semantics(text)` in-process (gate only) and validate it like the per-spec
    path does (JSON round trip, size limit, `domain_tv.parse_semantics`).
    Returns ("ok", BSemantics) | ("spec_error", message) | ("error", message)."""
    def sem_once() -> tuple[str, Any]:
        try:
            raw = _call_untrusted(audit_dirs, ref_mod.semantics, text)
        except ValueError as e:
            return "spec_error", str(e)
        except BaseException as e:  # untrusted code
            return "error", f"reference.semantics raised {_describe_exc(e)}"
        try:
            payload = json.dumps(raw, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError, RecursionError) as e:
            return "error", f"reference.semantics returned data that is not plain JSON ({_describe_exc(e)})"
        if len(payload) > _MAX_SEMANTICS_JSON:
            return "error", f"reference.semantics returned more than {_MAX_SEMANTICS_JSON // (1024 * 1024)} MiB of data"
        return "json", payload

    k1, v1 = sem_once()
    if k1 == "error":
        return k1, v1
    if check_determinism:
        k2, v2 = sem_once()
        if k2 == "error":
            return k2, v2
        if k1 != k2 or (k1 == "json" and v1 != v2):
            return "error", "non-deterministic reference.semantics() output across repeated calls on identical input"
    if k1 == "spec_error":
        return k1, v1
    try:
        return "ok", domain_tv.parse_semantics(json.loads(v1))
    except (domain_tv.SemanticsError, ValueError, TypeError, RecursionError) as e:
        return "error", f"reference.semantics returned invalid semantics ({_describe_exc(e)})"


def _check_program_semantics(
    ref_mod,
    text: str,
    oracle: dict,
    pipe_status: str,
    xry_text: str | None,
    tv_required: bool,
    *,
    check_determinism: bool = False,
    audit_dirs: tuple[str, ...] | None = None,
) -> tuple[str, str, dict | None]:
    """Gate check of one corpus program beyond the verdict comparison:
    (1) `semantics()` must accept exactly the programs `evaluate()` accepts, and the engine's
        generic explicit-state reading of it (`domain_tv.explore`) must give `evaluate()`'s verdict
        and shallowest violating depth;
    (2) the translator's `.xry` must pass translation validation against it (NOT_APPLICABLE is
        accepted only if the domain declares translation validation optional).
    Returns (category, detail, info) with category "ok" | "SEMANTICS_MISMATCH" | "SEMANTICS_ERROR"
    | "TV_FAIL"; info = {"metrics", "states", "status", "depth"} for accepted programs."""
    kind, val = _semantics_of(ref_mod, text, check_determinism=check_determinism, audit_dirs=audit_dirs)
    ora = oracle["status"]
    if kind == "error":
        return "SEMANTICS_ERROR", val, None
    if kind == "spec_error":
        if ora == "SPEC ERROR":
            return "ok", "", None
        return "SEMANTICS_MISMATCH", f"semantics() rejects the program (ValueError: {val}) but evaluate() says {ora}", None
    sem = val
    if ora == "SPEC ERROR":
        return "SEMANTICS_MISMATCH", "semantics() accepts the program but evaluate() says SPEC ERROR", None
    try:
        x = domain_tv.explore(sem, GATE_EXPLORE_MAX_STATES)
    except domain_tv.ExploreBudget as e:
        return "SEMANTICS_ERROR", f"the engine's interpreter of semantics() exceeded its budget ({e}); keep corpus programs small", None
    ora_depth = oracle.get("violation_depth") if ora == "VIOLATION" else None
    if ora == "VIOLATION" and (not isinstance(ora_depth, int) or isinstance(ora_depth, bool)):
        return (
            "SEMANTICS_ERROR",
            "evaluate() returned VIOLATION without an integer violation_depth (needed to compare the "
            "shallowest violating step with semantics())",
            None,
        )
    if x.status != ora or (ora == "VIOLATION" and x.depth != ora_depth):
        def desc(st, d):
            return f"{st} at step {d}" if st == "VIOLATION" else st
        return (
            "SEMANTICS_MISMATCH",
            f"semantics() read by the engine's explicit-state interpreter gives {desc(x.status, x.depth)} "
            f"but evaluate() gives {desc(ora, ora_depth)}",
            None,
        )
    info = {"metrics": domain_tv.size_metrics(sem), "states": x.states, "status": x.status, "depth": x.depth}
    if xry_text is not None and pipe_status != "SPEC ERROR":
        try:
            spec = runner._parse(xry_text)
            tv = domain_tv.validate_translation(sem, spec)
        except (XiryuError, XrySpecError, ValueError, KeyError, RecursionError) as e:
            return "TV_FAIL", f"translation validation could not run ({_describe_exc(e)})", info
        if tv.status == domain_tv.TV_NOT_APPLICABLE and not tv_required:
            info["tv"] = tv.status
        elif tv.status != domain_tv.TV_PASS:
            req = " (domain.json: translation_validation required)" if tv.status == domain_tv.TV_NOT_APPLICABLE else ""
            return "TV_FAIL", f"translation validation {tv.status}{req}: {tv.reason}", info
        else:
            info["tv"] = tv.status
    return "ok", "", info


_WORKER_STATE: dict[str, Any] = {}


def _init_worker(
    ref_path_str: str,
    gen_path_str: str,
    faults_path_str: str | None = None,
    audit_dir_str: str | None = None,
    worker_tmp_str: str | None = None,
):
    _reset_child_signals()
    if worker_tmp_str:
        _ACTIVE_PARENT_PIPE_FDS.clear()
        _ACTIVE_FORK_TASKS.clear()
        _ACTIVE_REF_HANDLES.clear()
        _ACTIVE_GATE_POOLS.clear()
        _ACTIVE_TEMP_DIRS.clear()
        os.environ["TMPDIR"] = worker_tmp_str
        tempfile.tempdir = worker_tmp_str
    sys.dont_write_bytecode = True
    _AUDIT_VIOLATIONS.clear()
    _WORKER_STATE.clear()
    _WORKER_STATE["trans_path"] = None
    _WORKER_STATE["trans"] = None
    audit_dirs = (audit_dir_str,) if audit_dir_str else None
    _WORKER_STATE["audit_dirs"] = () if audit_dir_str else None
    if audit_dirs is not None:
        _ensure_audit_hook()
    try:
        _WORKER_STATE["ref"] = _load_module(Path(ref_path_str), "_domain_gate_ref", audit_dirs=audit_dirs)
        _WORKER_STATE["gen"] = _load_module(Path(gen_path_str), "_domain_gate_gen", audit_dirs=audit_dirs)
        _WORKER_STATE["faults"] = (
            _load_module(Path(faults_path_str), "_domain_gate_faults", audit_dirs=audit_dirs)
            if faults_path_str is not None
            else None
        )
    except BaseException as e:  # never let untrusted module code kill/abort a pool worker
        _WORKER_STATE["init_error"] = f"loading domain modules in gate worker raised {_describe_exc(e)}"


def _worker_error(e: BaseException) -> str:
    init_err = _WORKER_STATE.get("init_error")
    return init_err or f"gate worker: untrusted domain code raised {_describe_exc(e)}"


def _get_translator(trans_path_str: str):
    if _WORKER_STATE.get("trans_path") != trans_path_str:
        mod_id = abs(hash(trans_path_str))
        trans_dir = (str(Path(trans_path_str).resolve().parent),)
        _WORKER_STATE["trans"] = _load_module(
            Path(trans_path_str), f"_domain_gate_trans_{mod_id}", audit_dirs=trans_dir
        )
        _WORKER_STATE["trans_path"] = trans_path_str
    return _WORKER_STATE["trans"]


def _worker_eval_generated(task: tuple) -> tuple[int, int, str, str, str, dict | None, str]:
    try:
        return _worker_eval_generated_impl(task)
    except BaseException as e:  # SystemExit/KeyboardInterrupt from untrusted code must not kill the worker
        return task[1], task[2], "WORKER_ERROR", "SPEC ERROR", _worker_error(e), None, _worker_audit_violation()


def _worker_eval_generated_impl(task: tuple) -> tuple[int, int, str, str, str, dict | None, str]:
    trans_path_str, seed, index = task[:3]
    tv_required = bool(task[3]) if len(task) > 3 else False
    audit_dirs = _worker_audit_dirs()
    ref_mod = _WORKER_STATE["ref"]
    gen_mod = _WORKER_STATE["gen"]
    trans_mod = _get_translator(trans_path_str)

    try:
        out1 = _call_untrusted(audit_dirs, gen_mod.generate, seed, index)
        text1 = out1[0] if isinstance(out1, tuple) else out1
        if not isinstance(text1, str):
            return seed, index, "GEN_ERROR", "SPEC ERROR", f"generator returned {type(text1).__name__}", None, _worker_audit_violation()
        out2 = _call_untrusted(audit_dirs, gen_mod.generate, seed, index)
        text2 = out2[0] if isinstance(out2, tuple) else out2
        if not isinstance(text2, str) or text2 != text1:
            return seed, index, "GEN_ERROR", "SPEC ERROR", "non-deterministic generator.generate() output across repeated calls", None, _worker_audit_violation()
        text = text1
    except BaseException as e:
        return seed, index, "GEN_ERROR", "SPEC ERROR", f"generator raised {_describe_exc(e)}", None, _worker_audit_violation()

    oracle, ref_err = _run_oracle(ref_mod, text, check_determinism=True, audit_dirs=audit_dirs)
    if ref_err is not None:
        return seed, index, "ORACLE_ERROR", "SPEC ERROR", ref_err, None, _worker_audit_violation()

    pipe_status, pipe_detail, xry_text, pipe_depth = _run_pipeline_full(
        trans_mod, text, check_determinism=True, audit_dirs=audit_dirs
    )
    if pipe_status == "TRANSLATOR_CRASH":
        return seed, index, "WORKER_ERROR", oracle["status"], pipe_detail, None, _worker_audit_violation()
    ok, why = _judge_depth(oracle, pipe_status, pipe_depth)
    if not ok:
        return seed, index, "MISMATCH", oracle["status"], why + (f" ({pipe_detail})" if pipe_detail else ""), None, _worker_audit_violation()
    cat, detail, info = _check_program_semantics(
        ref_mod, text, oracle, pipe_status, xry_text, tv_required,
        check_determinism=True, audit_dirs=audit_dirs,
    )
    return seed, index, ("match" if cat == "ok" else cat), oracle["status"], detail, info, _worker_audit_violation()


def _worker_eval_example_verdict(task: tuple) -> tuple[Any, ...]:
    """Verify one shipped example's oracle, translator pipeline, depth, and semantics/TV."""
    try:
        return _worker_eval_example_verdict_impl(task)
    except BaseException as e:
        return task[0], "WORKER_ERROR", _worker_error(e), None, None, _worker_audit_violation()


def _worker_eval_example_verdict_impl(task: tuple) -> tuple[Any, ...]:
    ex_name, expected, ex_text, trans_path_str, tv_required = task
    audit_dirs = _worker_audit_dirs()
    ref_mod = _WORKER_STATE["ref"]
    trans_mod = _get_translator(trans_path_str)
    oracle, ref_err = _run_oracle(ref_mod, ex_text, check_determinism=True, audit_dirs=audit_dirs)
    if ref_err is not None:
        return ex_name, "ORACLE_ERROR", ref_err, None, None, _worker_audit_violation()
    if oracle["status"] != expected:
        return (
            ex_name,
            "EXPECTED_MISMATCH",
            f"reference returned {oracle['status']}, expected {expected}",
            None,
            None,
            _worker_audit_violation(),
        )
    pipe_status, pipe_detail, ex_xry, ex_depth = _run_pipeline_full(
        trans_mod, ex_text, check_determinism=True, audit_dirs=audit_dirs
    )
    if pipe_status == "TRANSLATOR_CRASH":
        return ex_name, "WORKER_ERROR", pipe_detail, None, None, _worker_audit_violation()
    ok, why = _judge_depth(oracle, pipe_status, ex_depth)
    if not ok:
        return (
            ex_name,
            "MISMATCH",
            why + (f" ({pipe_detail})" if pipe_detail else ""),
            None,
            None,
            _worker_audit_violation(),
        )
    try:
        sem_out = _check_program_semantics(
            ref_mod, ex_text, oracle, pipe_status, ex_xry, tv_required,
            check_determinism=True, audit_dirs=audit_dirs,
        )
    except BaseException as e:
        sem_out = ("SEMANTICS_ERROR", _worker_error(e), None)
    return ex_name, "ok", oracle["status"], ex_text, sem_out, _worker_audit_violation()


def _worker_eval_example_semantics(task: tuple) -> tuple[str, str, dict | None]:
    """`_check_program_semantics` of one shipped example, in a pool worker (so untrusted
    semantics() code does not run in the gate's main process)."""
    try:
        ex_text, oracle, pipe_status, ex_xry, tv_required = task
        return _check_program_semantics(_WORKER_STATE["ref"], ex_text, oracle, pipe_status, ex_xry, tv_required)
    except BaseException as e:
        return "SEMANTICS_ERROR", _worker_error(e), None


def _worker_eval_fault(task: tuple) -> dict[str, Any]:
    try:
        return _worker_eval_fault_impl(task)
    except BaseException as e:
        return {
            "mismatches": 0,
            "gen_mismatches": 0,
            "ex_mismatches": 0,
            "first_detail": "",
            "error": _worker_error(e),
            "audit_violation": _worker_audit_violation(),
        }


def _worker_eval_fault_impl(task: tuple) -> dict[str, Any]:
    out_transform = None
    if len(task) == 4 and isinstance(task[1], int):
        trans_path_str, seed_i, count_i, example_items = task
        seed_batches = [(seed_i, count_i)]
        stop_early = False
    else:
        trans_path_str, fault_name, seed_batches, example_items, stop_early = task
        if fault_name is not None:
            faults_mod = _WORKER_STATE.get("faults")
            if faults_mod is not None:
                entry = faults_mod.FAULTS.get(fault_name)
                if entry is not None and callable(entry[1]):
                    out_transform = entry[1]
    audit_dirs = _worker_audit_dirs()
    ref_mod = _WORKER_STATE["ref"]
    gen_mod = _WORKER_STATE["gen"]
    trans_mod = _get_translator(trans_path_str)

    gen_mismatches = 0
    ex_mismatches = 0
    first_detail = ""

    def eval_examples() -> bool:
        nonlocal ex_mismatches, first_detail
        for ex_name, ex_text in example_items:
            oracle, ref_err = _run_oracle(ref_mod, ex_text, audit_dirs=audit_dirs)
            if ref_err is not None:
                ex_mismatches += 1
                first_detail = first_detail or f"example {ex_name}: {ref_err}"
            else:
                pipe_status, _d, _x, pipe_depth = _run_pipeline_full(
                    trans_mod, ex_text, out_transform, audit_dirs=audit_dirs
                )
                ok, why = _judge_depth(oracle, pipe_status, pipe_depth)
                if not ok:
                    ex_mismatches += 1
                    first_detail = first_detail or f"example {ex_name}: {why}"
            if stop_early and ex_mismatches > 0:
                return True
        return False

    # With early stopping, check fast examples before generated probes so common faults return at once.
    if stop_early and eval_examples():
        return {
            "mismatches": gen_mismatches + ex_mismatches,
            "gen_mismatches": gen_mismatches,
            "ex_mismatches": ex_mismatches,
            "first_detail": first_detail,
            "audit_violation": _worker_audit_violation(),
        }

    for batch in seed_batches:
        seed, start, stop = batch if len(batch) == 3 else (batch[0], 0, batch[1])
        for i in range(start, stop):
            out = _call_untrusted(audit_dirs, gen_mod.generate, seed, i)
            text = out[0] if isinstance(out, tuple) else out
            oracle, ref_err = _run_oracle(ref_mod, text, audit_dirs=audit_dirs)
            if ref_err is not None:
                gen_mismatches += 1
                first_detail = first_detail or f"seed={seed} idx={i}: {ref_err}"
            else:
                pipe_status, _d, _x, pipe_depth = _run_pipeline_full(
                    trans_mod, text, out_transform, audit_dirs=audit_dirs
                )
                ok, why = _judge_depth(oracle, pipe_status, pipe_depth)
                if not ok:
                    gen_mismatches += 1
                    first_detail = first_detail or f"seed={seed} idx={i}: {why}"
            if stop_early and gen_mismatches > 0:
                return {
                    "mismatches": gen_mismatches + ex_mismatches,
                    "gen_mismatches": gen_mismatches,
                    "ex_mismatches": ex_mismatches,
                    "first_detail": first_detail,
                    "audit_violation": _worker_audit_violation(),
                }

    if not stop_early:
        eval_examples()

    return {
        "mismatches": gen_mismatches + ex_mismatches,
        "gen_mismatches": gen_mismatches,
        "ex_mismatches": ex_mismatches,
        "first_detail": first_detail,
        "audit_violation": _worker_audit_violation(),
    }


def _worker_eval_sufficiency(
    task: tuple[str, list[tuple[int, int]], list[tuple[str, str]], dict[tuple, str], int],
) -> dict[str, Any]:
    try:
        return _worker_eval_sufficiency_impl(task)
    except BaseException as e:
        return {
            "hits": 0,
            "fixed_hits": 0,
            "fresh_hits": 0,
            "ex_hits": 0,
            "error": _worker_error(e),
            "audit_violation": _worker_audit_violation(),
        }


def _worker_eval_sufficiency_impl(
    task: tuple[str, list[tuple[int, int]], list[tuple[str, str]], dict[tuple, str], int],
) -> dict[str, Any]:
    mname, seed_batches, example_items, baseline_statuses, fixed_seed = task
    audit_dirs = _worker_audit_dirs()
    ref_mod = _WORKER_STATE["ref"]
    gen_mod = _WORKER_STATE["gen"]

    fixed_hits = 0
    fresh_hits = 0
    ex_hits = 0
    error = ""
    seen_texts: set[str] = set()

    for s, cnt in seed_batches:
        for i in range(cnt):
            base_st = baseline_statuses.get(("gen", s, i))
            if base_st is None:
                continue
            out = _call_untrusted(audit_dirs, gen_mod.generate, s, i)
            text = out[0] if isinstance(out, tuple) else out
            if text in seen_texts:
                continue
            seen_texts.add(text)
            oracle, err = _run_oracle(ref_mod, text, mutant=mname, audit_dirs=audit_dirs)
            if err is not None:
                error = error or f"{mname} on seed={s} index={i}: {err}"
                continue
            if oracle["status"] != base_st:
                if s == fixed_seed:
                    fixed_hits += 1
                else:
                    fresh_hits += 1

    for ex_name, ex_text in example_items:
        base_st = baseline_statuses.get(("ex", ex_name))
        if base_st is None:
            continue
        if ex_text in seen_texts:
            continue
        seen_texts.add(ex_text)
        oracle, err = _run_oracle(ref_mod, ex_text, mutant=mname, audit_dirs=audit_dirs)
        if err is not None:
            error = error or f"{mname} on example {ex_name}: {err}"
            continue
        if oracle["status"] != base_st:
            ex_hits += 1

    total = fixed_hits + fresh_hits + ex_hits
    return {
        "hits": total,
        "fixed_hits": fixed_hits,
        "fresh_hits": fresh_hits,
        "ex_hits": ex_hits,
        "error": error,
        "audit_violation": _worker_audit_violation(),
    }


def _worker_eval_position_mutant(task: tuple) -> dict[str, Any]:
    try:
        return _worker_eval_position_mutant_impl(task)
    except BaseException as e:
        return {"hits": 0, "error": _worker_error(e), "audit_violation": _worker_audit_violation()}


def _worker_eval_position_mutant_impl(task: tuple) -> dict[str, Any]:
    """Count corpus programs on which the position mutant (kind, pos) of semantics() changes the
    interpreted verdict or shallowest depth; stop at `need` hits. `candidates` are
    (program_id, text_or_None, baseline (status, depth)); generated programs are regenerated."""
    kind, pos, candidates, need = task
    audit_dirs = _worker_audit_dirs()
    ref_mod = _WORKER_STATE["ref"]
    gen_mod = _WORKER_STATE["gen"]
    cache = _WORKER_STATE.setdefault("sem_cache", {})
    hits = 0
    for pid, text, baseline in candidates:
        sem = cache.get(pid)
        if sem is None:
            if text is None:
                out = _call_untrusted(audit_dirs, gen_mod.generate, pid[1], pid[2])
                text = out[0] if isinstance(out, tuple) else out
            kind_s, sem = _semantics_of(ref_mod, text, audit_dirs=audit_dirs)
            if kind_s != "ok":
                return {"hits": hits, "error": f"semantics() of {pid}: {sem}", "audit_violation": _worker_audit_violation()}
            cache[pid] = sem
        mutated = domain_tv.mutate_semantics(sem, kind, pos)
        if mutated is None:
            continue
        try:
            x = domain_tv.explore(mutated, GATE_MUTANT_MAX_STATES)
        except domain_tv.ExploreBudget:
            continue
        if (x.status, x.depth) != tuple(baseline):
            hits += 1
            if hits >= need:
                break
    return {"hits": hits, "error": "", "audit_violation": _worker_audit_violation()}


def _fail_gate(
    report: dict,
    reason: str,
    failure_kind: str = "error",
    quiet: bool = False,
) -> tuple[bool, dict, None]:
    report["status"] = "FAILED"
    report["failure_kind"] = failure_kind
    report["reason"] = reason
    if not quiet:
        print(f"[domain] FAIL [{failure_kind}] ({report.get('domain', '?')}): {reason}")
    return False, report, None


_SEM_FAILURE_KIND = {
    "SEMANTICS_MISMATCH": "semantics_mismatch",
    "SEMANTICS_ERROR": "semantics_mismatch",
    "TV_FAIL": "translation_validation",
}


def _check_size_coverage(report: dict, config: DomainConfig, program_info: dict, run_map) -> str:
    """Size coverage (domain.json `coverage`): (0) if translation validation is required, every
    target is at least the engine floor min(ENGINE_COVERAGE_MIN[key], largest value exercised by
    the accepted corpus); (a) for every target, at least MIN_SUFFICIENCY_HITS accepted corpus
    programs reach it; (b) for every position below the target, the generic position mutant of
    semantics() at that position (`domain_tv.POSITION_MUTANT_KINDS`) changes the interpreted
    verdict or shallowest depth on at least MIN_SUFFICIENCY_HITS programs (transition-relation
    mutants only if the horizon target is >= 1).
    Returns "" or the failure reason; fills report["coverage"] ("exercised": the largest size of
    each metric among accepted programs; "envelope": the declared targets, i.e. the sizes inside
    which a translation-validation-only verdict may be given)."""
    cov = config.coverage
    exercised = {
        key: max((inf["metrics"][key] for _t, inf in program_info.values()), default=0)
        for key in domain_tv.COVERAGE_KEYS
    }
    report["coverage"]["exercised"] = exercised
    report["coverage"]["envelope"] = dict(cov)
    if config.tv_required:
        low = []
        for key in domain_tv.COVERAGE_KEYS:
            floor = min(ENGINE_COVERAGE_MIN[key], exercised[key])
            if cov.get(key, 0) < floor:
                low.append(f"{key} {cov.get(key, 0)} < {floor}")
        if low:
            return (
                "domain.json coverage is below the engine floor (translation_validation required; floor = "
                "min(engine minimum, largest size the corpus exercises)): " + ", ".join(low)
            )
    sizes: dict[str, dict] = {}
    short: list[str] = []
    for key in domain_tv.COVERAGE_KEYS:
        target = cov.get(key, 0)
        if target <= 0:
            continue
        n = sum(1 for _t, inf in program_info.values() if inf["metrics"][key] >= target)
        sizes[key] = {"target": target, "programs": n}
        if n < MIN_SUFFICIENCY_HITS:
            short.append(f"{key} >= {target} ({n}/{MIN_SUFFICIENCY_HITS} programs)")
    report["coverage"]["sizes"] = sizes
    if short:
        return "size coverage failed (corpus programs at the sizes declared in domain.json): " + ", ".join(short)
    tasks = []
    labels = []
    ordered = sorted(program_info.items(), key=lambda kv: kv[1][1]["states"])
    for kind, key, _desc in domain_tv.POSITION_MUTANT_KINDS:
        if kind in domain_tv.TRANSITION_MUTANT_KINDS and cov.get("horizon", 0) < 1:
            continue
        for pos in range(cov.get(key, 0)):
            cands = [
                (pid, text, (inf["status"], inf["depth"]))
                for pid, (text, inf) in ordered
                if inf["metrics"][key] > pos
            ]
            tasks.append((kind, pos, cands, MIN_SUFFICIENCY_HITS))
            labels.append(f"{kind}#{pos}")
    outs = run_map(_worker_eval_position_mutant, tasks, chunksize=1)
    positions: dict[str, int] = {}
    missed: list[str] = []
    for label, out in zip(labels, outs):
        if out.get("error"):
            return f"position mutant {label}: {out['error']}"
        positions[label] = out["hits"]
        if out["hits"] < MIN_SUFFICIENCY_HITS:
            missed.append(f"{label} ({out['hits']}/{MIN_SUFFICIENCY_HITS})")
    report["coverage"]["positions"] = positions
    if missed:
        return (
            "size coverage failed (position mutants of semantics() not distinguished by the corpus): "
            + ", ".join(missed)
        )
    return ""


def _collect_worker_audit_reasons(outs: list[Any], audit_reasons: list[str]) -> None:
    for item in outs:
        reason = ""
        if isinstance(item, dict):
            reason = item.get("audit_violation", "") or ""
        elif isinstance(item, tuple) and len(item) >= 6:
            reason = item[-1] if isinstance(item[-1], str) else ""
        if reason and reason not in audit_reasons:
            audit_reasons.append(reason)


_FAULT_CHUNK = 25


class _GatePoolTimeout(Exception):
    """The gate's pool work exceeded GATE_POOL_TIMEOUT_S, or a pool worker died."""


def _pick_fresh_seed(fixed_seed: int) -> int:
    while True:
        cand = secrets.randbits(31) | 1
        if cand != fixed_seed:
            return cand


_HASHSEED_PROBE_SEEDS = ("0", "1", "2", "3", "4", "5", "6", "7")
_PROBE_EXTRA_ROUNDS = 11
_CACHE_PROBE_BUDGET_S = 8.0
_CACHE_PROBE_OVERALL_TIMEOUT_S = 45.0
_GATE_BASELINE_BUDGET_S = 10.0

_CANON_SEM_SCRIPT_HELPER = """
def _canon_sem_json_str(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)

def _canon_sem_expr(e, depth=0):
    if depth >= 100 or not isinstance(e, list) or not e:
        return e
    op = e[0]
    if op == "not" and len(e) == 2:
        return ["not", _canon_sem_expr(e[1], depth + 1)]
    if op in ("and", "or"):
        children = [_canon_sem_expr(ch, depth + 1) for ch in e[1:]]
        children.sort(key=_canon_sem_json_str)
        return [op, *children]
    return e

def _canonical_sem_json_hash(res):
    if not isinstance(res, dict):
        return None
    try:
        raw_vars = res.get("vars")
        c_vars = []
        if isinstance(raw_vars, list):
            for v in raw_vars:
                if not isinstance(v, dict):
                    return None
                entry = {"name": v.get("name"), "kind": v.get("kind")}
                vals = v.get("values")
                if isinstance(vals, list):
                    entry["values"] = sorted(vals, key=lambda x: (type(x).__name__, str(x)))
                c_vars.append(entry)
            c_vars.sort(key=lambda x: str(x.get("name", "")))
        raw_trs = res.get("transitions")
        c_trs = []
        if isinstance(raw_trs, list):
            for t in raw_trs:
                if not isinstance(t, dict):
                    return None
                c_trs.append({"name": t.get("name"), "rel": _canon_sem_expr(t.get("rel"))})
            c_trs.sort(key=lambda x: str(x.get("name", "")))
        canon = {
            "mode": res.get("mode"),
            "horizon": res.get("horizon"),
            "vars": c_vars,
            "init": _canon_sem_expr(res.get("init")),
            "assume": _canon_sem_expr(res.get("assume")),
            "transitions": c_trs,
            "bad": _canon_sem_expr(res.get("bad")),
        }
        return hashlib.sha256(_canon_sem_json_str(canon).encode("utf-8")).hexdigest()[:16]
    except (TypeError, ValueError, RecursionError):
        return None
"""

_HASHSEED_PROBE_CODE = (
    """
import hashlib, importlib.util, json, os, pathlib, random, secrets, sys, time
sys.dont_write_bytecode = True
cfg = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
sdir = cfg["snap_dir"]
"""
    + _CANON_SEM_SCRIPT_HELPER
    + """
def atomic_write_json(path_str, obj):
    p = pathlib.Path(path_str)
    tmp = pathlib.Path(path_str + ".tmp")
    tmp.write_text(json.dumps(obj, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)

def load_mod(fname, name):
    fp = pathlib.Path(sdir) / fname
    if not fp.exists():
        return None
    sp = importlib.util.spec_from_file_location(name, str(fp))
    mod = importlib.util.module_from_spec(sp)
    sys.modules[name] = mod
    sp.loader.exec_module(mod)
    return mod

# Phase 1: exact 04804bd hashseed probe (no heap scramble, initial module load).
ref_m = load_mod("reference_snapshot.py", "_hs_ref")
trans_m = load_mod("translator_snapshot.py", "_hs_trans")
gen_m = load_mod("generator_snapshot.py", "_hs_gen")

p1_texts = [(f"example {name}", txt) for name, txt in cfg["examples"]]
gen_cache = {}
p1_seed = cfg["batches"][0][0] if cfg["batches"] else cfg["seed"]
p1_ngen = min(10, cfg["batches"][0][1]) if cfg["batches"] else min(10, cfg.get("n_gen", 0))
for i in range(p1_ngen):
    try:
        g = gen_m.generate(p1_seed, i)
        txt = g[0] if isinstance(g, tuple) else g
    except BaseException:
        continue
    if isinstance(txt, str):
        gen_cache[(p1_seed, i)] = txt
        p1_texts.append((f"generated program (seed={p1_seed}, index={i})", txt))

p1_cache = {}
p1_rows = {}

def p1_outcome(label, fn, txt):
    ck = (label, txt)
    if ck in p1_cache:
        return p1_cache[ck][0]
    if fn is None:
        p1_cache[ck] = ("absent", None)
        return "absent"
    try:
        res = fn(txt)
    except ValueError:
        p1_cache[ck] = ("ValueError", None)
        return "ValueError"
    except BaseException as err:
        en = type(err).__name__
        p1_cache[ck] = (en, None)
        return en
    if label == "evaluate" and isinstance(res, dict):
        out = [res.get("status"), res.get("violation_depth")]
        p1_cache[ck] = (out, res)
        return out
    p1_cache[ck] = ("ok", res)
    return "ok"

for key, txt in p1_texts:
    k = hashlib.sha256(txt.encode("utf-8")).hexdigest()[:16]
    p1_rows[k] = [key] + [
        p1_outcome(label, fn, txt)
        for label, fn in (("translate", trans_m.translate), ("evaluate", ref_m.evaluate),
                          ("semantics", getattr(ref_m, "semantics", None)))
    ]

atomic_write_json(cfg["p1_out"], p1_rows)
if not cfg.get("run_cache_probe"):
    sys.exit(0)

# Phase 2: cache-only extended cross-process + scrambled-heap probe (never alters gate pass/fail).
p2_out_path = cfg["p2_out"]
try:
    p2_deadline = time.monotonic() + float(cfg.get("cache_budget_s", 8.0))
    extra_rounds = int(cfg.get("extra_rounds", 0))
    mutant_witnesses = cfg.get("mutant_witnesses")
    base_xry_norm = cfg.get("base_xry_norm")
    base_sem_h = cfg.get("base_sem_h")

    class _ScrExc0(Exception):
        pass

    class _ScrExc1(Exception):
        def __init__(self, v):
            self.v = v

    class _ScrObj:
        def __init__(self, v):
            self.v = v

    class _ScrObj2:
        def __init__(self, a, b):
            self.a = a
            self.b = b

    _HEAP_KEEP = []

    def scramble_v2(rng):
        free = []
        for _ in range(rng.randint(250, 500)):
            (_HEAP_KEEP if rng.random() < 0.25 else free).append(_ScrObj(0))
        for _ in range(rng.randint(100, 220)):
            (_HEAP_KEEP if rng.random() < 0.25 else free).append((lambda: None))
        for _ in range(rng.randint(100, 220)):
            (_HEAP_KEEP if rng.random() < 0.25 else free).append(_ScrExc0())
        for _ in range(rng.randint(100, 220)):
            (_HEAP_KEEP if rng.random() < 0.25 else free).append(_ScrExc1(0))
        for _ in range(rng.randint(80, 160)):
            (_HEAP_KEEP if rng.random() < 0.25 else free).append(_ScrObj2(0, 1))
        for _ in range(rng.randint(60, 140)):
            (_HEAP_KEEP if rng.random() < 0.25 else free).append(object())
        for _ in range(rng.randint(60, 140)):
            (_HEAP_KEEP if rng.random() < 0.25 else free).append(tuple(range(rng.randint(1, 16))))
        rng.shuffle(free)
        while free:
            free.pop()
        if len(_HEAP_KEEP) > 6000:
            del _HEAP_KEEP[:2000]

    def p2_outcome(label, fn, txt, key_hash, xry_sink, sem_sink, reuse_p1=True, force_save=False):
        if reuse_p1 and (label, txt) in p1_cache:
            coarse, res = p1_cache[(label, txt)]
            if not isinstance(coarse, (str, list)) or (isinstance(coarse, str) and coarse != "ok"):
                return coarse
        else:
            if fn is None:
                return "absent"
            try:
                res = fn(txt)
            except ValueError:
                return "ValueError"
            except BaseException as err:
                return type(err).__name__
        if label == "translate" and isinstance(res, str):
            raw_h = hashlib.sha256(res.encode("utf-8")).hexdigest()[:16]
            norm_h = hashlib.sha256("\\n".join(sorted(res.splitlines())).encode("utf-8")).hexdigest()[:16]
            if xry_sink is not None and (force_save or base_xry_norm is None or base_xry_norm.get(key_hash) != norm_h):
                xry_sink[key_hash] = res
            return ["ok", raw_h, norm_h]
        if label == "evaluate" and isinstance(res, dict):
            return ["ok", res.get("status"), res.get("violation_depth")]
        if label == "semantics":
            sem_h = _canonical_sem_json_hash(res)
            if sem_h is None:
                return "SemanticsInvalid"
            if sem_sink is not None and (force_save or base_sem_h is None or base_sem_h.get(key_hash) != sem_h):
                sem_sink[key_hash] = res
            return ["ok", sem_h]
        return "ok"

    def eval_faults(faults_mod, ex_xrys, xry_sink, key_prefix):
        if faults_mod is None:
            return {}
        fdict = getattr(faults_mod, "FAULTS", None)
        if not isinstance(fdict, dict):
            return {"__bad__": [type(fdict).__name__]}
        fsig = {}
        keys = list(fdict.keys())
        str_keys = sorted(k for k in keys if isinstance(k, str))
        non_str_i = 0
        for fname in keys:
            if not isinstance(fname, str):
                fsig[f"__badkey_{non_str_i}__"] = ["unserializable_key", type(fname).__name__]
                non_str_i += 1
        for fname in str_keys:
            entry = fdict[fname]
            if not isinstance(entry, tuple) or len(entry) != 2:
                fsig[fname] = ["bad_entry", type(entry).__name__]
                continue
            _desc, inj = entry
            if callable(inj):
                tout = {}
                for ex_k, ex_xry in ex_xrys:
                    fk = f"{key_prefix}{fname}:{ex_k}"
                    try:
                        out = inj(ex_xry)
                    except ValueError:
                        tout[ex_k] = "ValueError"
                    except BaseException as err:
                        tout[ex_k] = type(err).__name__
                    else:
                        if isinstance(out, str):
                            if xry_sink is not None:
                                xry_sink[fk] = out
                            raw_h = hashlib.sha256(out.encode("utf-8")).hexdigest()[:16]
                            norm_h = hashlib.sha256("\\n".join(sorted(out.splitlines())).encode("utf-8")).hexdigest()[:16]
                            tout[ex_k] = ["ok", raw_h, norm_h]
                        else:
                            tout[ex_k] = ["bad_ret", type(out).__name__]
                fsig[fname] = ["transform", tout]
            else:
                try:
                    psha = hashlib.sha256(
                        json.dumps(inj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
                    ).hexdigest()[:16]
                    fsig[fname] = ["pairs", psha]
                except (TypeError, ValueError):
                    fsig[fname] = ["unserializable", type(inj).__name__]
        return fsig

    def eval_mutants(ref_mod, examples_list):
        muts = {}
        if mutant_witnesses is not None:
            for mname, _wk, wtxt in mutant_witnesses:
                if time.monotonic() >= p2_deadline:
                    return muts, True
                muts[mname] = p2_outcome("evaluate", lambda t, _m=mname: ref_mod.evaluate(t, mutant=_m), wtxt, "", None, None, reuse_p1=False)
        else:
            sm = getattr(ref_mod, "SEMANTIC_MUTANTS", None)
            if isinstance(sm, dict):
                for mname in sorted(sm):
                    per_ex = {}
                    for _ex_name, ex_txt in examples_list:
                        if time.monotonic() >= p2_deadline:
                            return muts, True
                        ek = hashlib.sha256(ex_txt.encode("utf-8")).hexdigest()[:16]
                        per_ex[ek] = p2_outcome("evaluate", lambda t, _m=mname: ref_mod.evaluate(t, mutant=_m), ex_txt, "", None, None, reuse_p1=False)
                    muts[str(mname)] = ["per_ex", per_ex]
        return muts, False

    faults_m = load_mod("faults_snapshot.py", "_hs_faults")
    rows = {}
    xry_map = {}
    sem_map = {}
    ex_texts = [(f"example {name}", txt) for name, txt in cfg["examples"]]
    gen_texts = []
    timed_out_p2 = False
    for s, cnt in cfg["batches"]:
        for i in range(cnt):
            if time.monotonic() >= p2_deadline:
                timed_out_p2 = True
                break
            if (s, i) in gen_cache:
                txt = gen_cache[(s, i)]
            else:
                try:
                    g = gen_m.generate(s, i)
                    txt = g[0] if isinstance(g, tuple) else g
                except BaseException:
                    continue
            if isinstance(txt, str):
                gen_texts.append((f"generated program (seed={s}, index={i})", txt))
        if timed_out_p2:
            break

    ex_xrys0_map = {}
    ex_k_set = {hashlib.sha256(txt.encode("utf-8")).hexdigest()[:16] for _nm, txt in cfg["examples"]}
    all_texts = ex_texts + gen_texts
    for key, txt in all_texts:
        if time.monotonic() >= p2_deadline:
            timed_out_p2 = True
            break
        k = hashlib.sha256(txt.encode("utf-8")).hexdigest()[:16]
        tx_tmp = {} if k in ex_k_set else None
        tx_v = p2_outcome("translate", trans_m.translate, txt, k, xry_map, None, reuse_p1=True)
        if tx_tmp is not None and ("translate", txt) in p1_cache and isinstance(p1_cache[("translate", txt)][1], str):
            ex_xrys0_map[k] = p1_cache[("translate", txt)][1]
        elif k in xry_map:
            ex_xrys0_map[k] = xry_map[k]
        ev_v = p2_outcome("evaluate", ref_m.evaluate, txt, k, None, None, reuse_p1=True)
        sm_v = p2_outcome("semantics", getattr(ref_m, "semantics", None), txt, k, None, sem_map, reuse_p1=True)
        rows[k] = [key, tx_v, ev_v, sm_v]

    ex_xrys0 = sorted(ex_xrys0_map.items())
    mutants, mut_to = (eval_mutants(ref_m, cfg["examples"]) if not timed_out_p2 else ({}, True))
    if mut_to:
        timed_out_p2 = True
    faults_sig = eval_faults(faults_m, ex_xrys0, xry_map, "flt:") if not timed_out_p2 else {}

    extra_diffs = []
    if not timed_out_p2 and extra_rounds > 0:
        rng = random.Random(secrets.randbits(64))
        for rnd in range(1, extra_rounds + 1):
            if time.monotonic() >= p2_deadline:
                timed_out_p2 = True
                break
            scramble_v2(rng)
            tr_name = f"_hs_r{rnd}_trans"
            rr_name = f"_hs_r{rnd}_ref"
            fl_name = f"_hs_r{rnd}_faults"
            tr = load_mod("translator_snapshot.py", tr_name)
            scramble_v2(rng)
            rr = load_mod("reference_snapshot.py", rr_name)
            fr = None
            if rnd == 1:
                scramble_v2(rng)
                fr = load_mod("faults_snapshot.py", fl_name)
            sub_texts = (ex_texts + gen_texts[:10]) if rnd == 1 else ex_texts
            r_ex_xrys = []
            for key, txt in sub_texts:
                if time.monotonic() >= p2_deadline:
                    timed_out_p2 = True
                    break
                k = hashlib.sha256(txt.encode("utf-8")).hexdigest()[:16]
                tx_tmp, sm_tmp = {}, {}
                r_tx = p2_outcome("translate", tr.translate, txt, k, tx_tmp, None, reuse_p1=False, force_save=True)
                r_ev = p2_outcome("evaluate", rr.evaluate, txt, k, None, None, reuse_p1=False)
                r_sm = p2_outcome("semantics", getattr(rr, "semantics", None), txt, k, None, sm_tmp, reuse_p1=False, force_save=True)
                if k in ex_k_set and k in tx_tmp:
                    r_ex_xrys.append((k, tx_tmp[k]))
                b_row = rows.get(k)
                if b_row is not None:
                    for j, lbl, r_val, src_map, dst_map in (
                        (1, "translate", r_tx, tx_tmp, xry_map),
                        (2, "evaluate", r_ev, None, None),
                        (3, "semantics", r_sm, sm_tmp, sem_map),
                    ):
                        if r_val != b_row[j]:
                            rk = f"r{rnd}:{k}"
                            if src_map is not None and k in src_map:
                                dst_map[rk] = src_map[k]
                            extra_diffs.append(["row", rnd, k, key, lbl, b_row[j], r_val, rk])
            if timed_out_p2:
                sys.modules.pop(tr_name, None)
                sys.modules.pop(rr_name, None)
                sys.modules.pop(fl_name, None)
                break
            if rnd == 1:
                r_muts, r_mut_to = eval_mutants(rr, cfg["examples"])
                if r_mut_to:
                    timed_out_p2 = True
                else:
                    for mn in sorted(set(mutants) & set(r_muts)):
                        if r_muts[mn] != mutants[mn]:
                            extra_diffs.append(["mutant", rnd, mn, mn, "evaluate", mutants[mn], r_muts[mn], ""])
                    r_flt_tmp = {}
                    r_flts = eval_faults(fr, sorted(r_ex_xrys), r_flt_tmp, f"flt:r{rnd}:")
                    for fn in sorted(set(faults_sig) & set(r_flts)):
                        if r_flts[fn] != faults_sig[fn]:
                            xry_map.update(r_flt_tmp)
                            extra_diffs.append(["fault", rnd, fn, fn, "faults", faults_sig[fn], r_flts[fn], f"r{rnd}:"])
            sys.modules.pop(tr_name, None)
            sys.modules.pop(rr_name, None)
            sys.modules.pop(fl_name, None)

    pathlib.Path(cfg["xry_out"]).write_text(json.dumps(xry_map), encoding="utf-8")
    pathlib.Path(cfg["sem_out"]).write_text(json.dumps(sem_map), encoding="utf-8")
    p2_payload = {"rows": rows, "mutants": mutants, "faults": faults_sig, "extra_diffs": extra_diffs}
    if timed_out_p2:
        p2_payload["incomplete"] = "time_budget"
    atomic_write_json(p2_out_path, p2_payload)
except BaseException as err:
    try:
        atomic_write_json(p2_out_path, {"error": f"{type(err).__name__}: {err}"})
    except BaseException:
        pass
"""
)


def _canon_sem_json_str(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _canon_sem_expr(e: Any, depth: int = 0) -> Any:
    if depth >= 100 or not isinstance(e, list) or not e:
        return e
    op = e[0]
    if op == "not" and len(e) == 2:
        return ["not", _canon_sem_expr(e[1], depth + 1)]
    if op in ("and", "or"):
        children = [_canon_sem_expr(ch, depth + 1) for ch in e[1:]]
        children.sort(key=_canon_sem_json_str)
        return [op, *children]
    return e


def _canonical_sem_json_hash(res: Any) -> str | None:
    if not isinstance(res, dict):
        return None
    try:
        raw_vars = res.get("vars")
        c_vars = []
        if isinstance(raw_vars, list):
            for v in raw_vars:
                if not isinstance(v, dict):
                    return None
                entry: dict[str, Any] = {"name": v.get("name"), "kind": v.get("kind")}
                vals = v.get("values")
                if isinstance(vals, list):
                    entry["values"] = sorted(vals, key=lambda x: (type(x).__name__, str(x)))
                c_vars.append(entry)
            c_vars.sort(key=lambda x: str(x.get("name", "")))
        raw_trs = res.get("transitions")
        c_trs = []
        if isinstance(raw_trs, list):
            for t in raw_trs:
                if not isinstance(t, dict):
                    return None
                c_trs.append({"name": t.get("name"), "rel": _canon_sem_expr(t.get("rel"))})
            c_trs.sort(key=lambda x: str(x.get("name", "")))
        canon = {
            "mode": res.get("mode"),
            "horizon": res.get("horizon"),
            "vars": c_vars,
            "init": _canon_sem_expr(res.get("init")),
            "assume": _canon_sem_expr(res.get("assume")),
            "transitions": c_trs,
            "bad": _canon_sem_expr(res.get("bad")),
        }
        return hashlib.sha256(_canon_sem_json_str(canon).encode("utf-8")).hexdigest()[:16]
    except (TypeError, ValueError, RecursionError):
        return None


def _canonicalize_sem_for_probe(sem: Any) -> Any:
    """Order variables, finite domains, and transitions by name so declaration order aligns."""
    from dataclasses import replace as _replace

    c_vars_list = []
    for v in sorted(sem.vars, key=lambda x: x.name):
        if v.kind in ("enum", "int"):
            c_vars_list.append(_replace(v, values=tuple(sorted(v.values))))
        else:
            c_vars_list.append(v)
    c_vars = tuple(c_vars_list)
    c_trs = tuple(sorted(sem.transitions, key=lambda t: t.name))
    return domain_tv.BSemantics(
        sem.horizon,
        c_vars,
        {v.name: v for v in c_vars},
        sem.init,
        sem.assume,
        c_trs,
        sem.bad,
    )


def _probe_text_key(txt: str) -> str:
    return hashlib.sha256(txt.encode("utf-8")).hexdigest()[:16]


def _probe_xry_verdict(xry_text: str, cache: dict[str, tuple[str, int | None]]) -> tuple[str, int | None]:
    raw_h = hashlib.sha256(xry_text.encode("utf-8")).hexdigest()[:16]
    if raw_h in cache:
        return cache[raw_h]
    try:
        res = runner.verify_text(xry_text)
        out = (res.status, _trace_depth(res))
    except XrySpecError:
        out = ("SPEC ERROR", None)
    except XiryuError as e:
        out = (f"ERROR:{e}", None)
    cache[raw_h] = out
    return out


def _probe_sem_positions_differ(sem_a_raw: Any, sem_b_raw: Any) -> str | None:
    """Return a concise mismatch description iff canonicalized semantics or position mutants differ."""
    sa_err = False
    sb_err = False
    try:
        sa = domain_tv.parse_semantics(sem_a_raw)
    except (domain_tv.SemanticsError, ValueError, TypeError, RecursionError):
        sa = None
        sa_err = True
    try:
        sb = domain_tv.parse_semantics(sem_b_raw)
    except (domain_tv.SemanticsError, ValueError, TypeError, RecursionError):
        sb = None
        sb_err = True
    if sa_err != sb_err:
        return "semantics validity differs"
    if sa is None or sb is None:
        return None
    csa = _canonicalize_sem_for_probe(sa)
    csb = _canonicalize_sem_for_probe(sb)
    if csa.horizon != csb.horizon:
        return f"semantics horizon {csa.horizon} vs {csb.horizon}"
    va = [(v.name, v.kind, v.values) for v in csa.vars]
    vb = [(v.name, v.kind, v.values) for v in csb.vars]
    if va != vb:
        return "semantics variables or domains differ"
    ta = [t.name for t in csa.transitions]
    tb = [t.name for t in csb.transitions]
    if ta != tb:
        return "semantics transitions differ"
    try:
        ea = domain_tv.explore(csa, GATE_EXPLORE_MAX_STATES)
        ra0: tuple[str, int | None] = (ea.status, ea.depth)
    except domain_tv.ExploreBudget:
        ra0 = ("ExploreBudget", None)
    try:
        eb = domain_tv.explore(csb, GATE_EXPLORE_MAX_STATES)
        rb0: tuple[str, int | None] = (eb.status, eb.depth)
    except domain_tv.ExploreBudget:
        rb0 = ("ExploreBudget", None)
    if ra0 != rb0:
        return f"semantics verdict {ra0} vs {rb0}"
    ma = domain_tv.size_metrics(csa)
    for kind, mkey, _desc in domain_tv.POSITION_MUTANT_KINDS:
        limit = ma.get(mkey, 0)
        for pos in range(limit):
            mut_a = domain_tv.mutate_semantics(csa, kind, pos)
            mut_b = domain_tv.mutate_semantics(csb, kind, pos)
            if (mut_a is None) != (mut_b is None):
                return f"position mutant {kind}#{pos}: applicability differs"
            if mut_a is None or mut_b is None:
                continue
            try:
                xa = domain_tv.explore(mut_a, GATE_MUTANT_MAX_STATES)
                ra: tuple[str, int | None] = (xa.status, xa.depth)
            except domain_tv.ExploreBudget:
                ra = ("ExploreBudget", None)
            try:
                xb = domain_tv.explore(mut_b, GATE_MUTANT_MAX_STATES)
                rb: tuple[str, int | None] = (xb.status, xb.depth)
            except domain_tv.ExploreBudget:
                rb = ("ExploreBudget", None)
            if ra != rb:
                return f"position mutant {kind}#{pos}: {ra} vs {rb}"
    return None


def _compute_gate_baseline_in_child(
    ref_mod: Any,
    trans_mod: Any,
    gen_mod: Any,
    faults_mod: Any,
    examples: list[tuple[str, str]],
    batches: list[tuple[int, int]],
    audit_dirs: tuple[str, ...],
    out_dir_str: str,
    budget_s: float = _GATE_BASELINE_BUDGET_S,
) -> tuple[dict[str, Any] | None, list[tuple[str, str, str]] | None, str]:
    """Evaluate the gate CLI process's loaded modules in a forked child and write xry/sem maps."""
    deadline = time.monotonic() + float(budget_s)
    rows: dict[str, list[Any]] = {}
    xry_map: dict[str, str] = {}
    sem_map: dict[str, Any] = {}
    base_xry_norm: dict[str, str] = {}
    base_sem_h: dict[str, str] = {}
    texts: list[tuple[str, str, str]] = [(f"example {nm}", tx, _probe_text_key(tx)) for nm, tx in examples]
    ex_k_set = {k for _l, _t, k in texts}

    def run_eval(fn, txt):
        try:
            res = fn(txt)
        except ValueError:
            return "ValueError", None
        except BaseException as err:
            return type(err).__name__, None
        if isinstance(res, dict):
            return ["ok", res.get("status"), res.get("violation_depth")], res
        return "ok", res

    def run_tx(txt, sink_key):
        try:
            res = trans_mod.translate(txt)
        except ValueError:
            return "ValueError"
        except BaseException as err:
            return type(err).__name__
        if isinstance(res, str):
            xry_map[sink_key] = res
            raw_h = hashlib.sha256(res.encode("utf-8")).hexdigest()[:16]
            norm_h = hashlib.sha256("\n".join(sorted(res.splitlines())).encode("utf-8")).hexdigest()[:16]
            base_xry_norm[sink_key] = norm_h
            return ["ok", raw_h, norm_h]
        return "ok"

    def run_sem(txt, sink_key):
        sem_fn = getattr(ref_mod, "semantics", None)
        if sem_fn is None:
            return "absent"
        try:
            res = sem_fn(txt)
        except ValueError:
            return "ValueError"
        except BaseException as err:
            return type(err).__name__
        sem_h = _canonical_sem_json_hash(res)
        if sem_h is None:
            return "SemanticsInvalid"
        sem_map[sink_key] = res
        base_sem_h[sink_key] = sem_h
        return ["ok", sem_h]

    with _audit_domain_scope(audit_dirs, enforce=False):
        for s, cnt in batches:
            for i in range(cnt):
                if time.monotonic() >= deadline:
                    return None, None, "gate baseline exceeded time budget"
                try:
                    g = gen_mod.generate(s, i)
                    txt = g[0] if isinstance(g, tuple) else g
                except BaseException:
                    continue
                if isinstance(txt, str):
                    texts.append((f"generated program (seed={s}, index={i})", txt, _probe_text_key(txt)))
        seen_txt: dict[str, str] = {}
        accepted: list[tuple[str, str, Any]] = []
        for label, txt, k in texts:
            if time.monotonic() >= deadline:
                return None, None, "gate baseline exceeded time budget"
            if k not in seen_txt:
                seen_txt[k] = txt
            tx_out = run_tx(txt, k)
            ev_out, _ = run_eval(ref_mod.evaluate, txt)
            sm_out = run_sem(txt, k)
            rows[k] = [label, tx_out, ev_out, sm_out]
            if isinstance(ev_out, list) and ev_out and ev_out[0] == "ok":
                accepted.append((k, txt, ev_out))

        sem_mutants = getattr(ref_mod, "SEMANTIC_MUTANTS", {})
        witnesses: list[tuple[str, str, str]] = []
        mutants_out: dict[str, Any] = {}
        candidate_accepted = accepted[:40]
        for mname in sorted(sem_mutants):
            chosen: tuple[str, str, Any] | None = None
            for k, txt, base_ev in candidate_accepted:
                if time.monotonic() >= deadline:
                    return None, None, "gate baseline exceeded time budget"
                m_out, _ = run_eval(lambda t, _m=mname: ref_mod.evaluate(t, mutant=_m), txt)
                if m_out != base_ev:
                    chosen = (k, txt, m_out)
                    break
            if chosen is None and candidate_accepted:
                if time.monotonic() >= deadline:
                    return None, None, "gate baseline exceeded time budget"
                k0, t0, _ = candidate_accepted[0]
                m_out0, _ = run_eval(lambda t, _m=mname: ref_mod.evaluate(t, mutant=_m), t0)
                chosen = (k0, t0, m_out0)
            if chosen is not None:
                witnesses.append((str(mname), chosen[0], chosen[1]))
                mutants_out[str(mname)] = chosen[2]

        ex_xrys = sorted((k, xry_map[k]) for k in ex_k_set if k in xry_map)
        fdict = getattr(faults_mod, "FAULTS", None)
        faults_sig: dict[str, Any] = {}
        if isinstance(fdict, dict):
            keys = list(fdict.keys())
            str_keys = sorted(k for k in keys if isinstance(k, str))
            non_str_i = 0
            for fname in keys:
                if not isinstance(fname, str):
                    faults_sig[f"__badkey_{non_str_i}__"] = ["unserializable_key", type(fname).__name__]
                    non_str_i += 1
            for fname in str_keys:
                entry = fdict[fname]
                if not isinstance(entry, tuple) or len(entry) != 2:
                    faults_sig[fname] = ["bad_entry", type(entry).__name__]
                    continue
                _desc, inj = entry
                if callable(inj):
                    tout: dict[str, Any] = {}
                    for ex_k, ex_xry in ex_xrys:
                        try:
                            out = inj(ex_xry)
                        except ValueError:
                            tout[ex_k] = "ValueError"
                        except BaseException as err:
                            tout[ex_k] = type(err).__name__
                        else:
                            if isinstance(out, str):
                                xry_map[f"flt:{fname}:{ex_k}"] = out
                                raw_h = hashlib.sha256(out.encode("utf-8")).hexdigest()[:16]
                                norm_h = hashlib.sha256("\n".join(sorted(out.splitlines())).encode("utf-8")).hexdigest()[:16]
                                tout[ex_k] = ["ok", raw_h, norm_h]
                            else:
                                tout[ex_k] = ["bad_ret", type(out).__name__]
                    faults_sig[fname] = ["transform", tout]
                else:
                    try:
                        psha = hashlib.sha256(
                            json.dumps(inj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
                        ).hexdigest()[:16]
                        faults_sig[fname] = ["pairs", psha]
                    except (TypeError, ValueError):
                        faults_sig[fname] = ["unserializable", type(inj).__name__]

    out_dir = Path(out_dir_str)
    xry_path = out_dir / "gate_xry.json"
    sem_path = out_dir / "gate_sem.json"
    xry_path.write_text(json.dumps(xry_map), encoding="utf-8")
    sem_path.write_text(json.dumps(sem_map), encoding="utf-8")
    baseline = {
        "rows": rows,
        "mutants": mutants_out,
        "faults": faults_sig,
        "base_xry_norm": base_xry_norm,
        "base_sem_h": base_sem_h,
        "xry_path": str(xry_path),
        "sem_path": str(sem_path),
    }
    return baseline, witnesses, ""


def _compute_gate_baseline_forked(
    ref_mod: Any,
    trans_mod: Any,
    gen_mod: Any,
    faults_mod: Any,
    examples: list[tuple[str, str]],
    batches: list[tuple[int, int]],
    audit_dirs: tuple[str, ...],
    out_dir: Path,
    timeout_s: float,
    budget_s: float = _GATE_BASELINE_BUDGET_S,
) -> tuple[dict[str, Any] | None, list[tuple[str, str, str]] | None, str]:
    """Run `_compute_gate_baseline_in_child` safely in a forked child of the gate CLI process."""
    out_dir.mkdir(exist_ok=True)
    task = _spawn_fork_task(
        _compute_gate_baseline_in_child,
        ref_mod,
        trans_mod,
        gen_mod,
        faults_mod,
        examples,
        batches,
        audit_dirs,
        str(out_dir),
        budget_s,
    )
    try:
        return _collect_fork_task(*task, timeout_s=timeout_s)
    except (XiryuError, OSError, EOFError, pickle.PickleError) as e:
        return None, None, f"gate baseline child did not finish ({e})"


def _kill_probe_proc(p: subprocess.Popen) -> None:
    if p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                p.kill()
            except Exception:
                pass
        try:
            p.wait(timeout=5)
        except Exception:
            pass
    _ACTIVE_PGIDS.discard(p.pid)


def _check_hashseed_determinism(
    snap_dir: Path,
    examples: list[tuple[str, str]],
    seed: int,
    count: int,
    *,
    extra_batches: list[tuple[int, int]] | None = None,
    gate_baseline: dict[str, Any] | None = None,
    mutant_witnesses: list[tuple[str, str, str]] | None = None,
    cache_reasons: list[str] | None = None,
    extra_rounds: int = _PROBE_EXTRA_ROUNDS,
    run_cache_probe: bool = False,
    cache_budget_s: float | None = None,
) -> tuple[str, str]:
    """Run domain code in fresh subprocesses across PYTHONHASHSEED 0..7.

    Phase 1 reproduces the exact `04804bd` cross-seed check and gates pass/fail.
    Phase 2 (only when `run_cache_probe=True`) checks extended generated specs,
    scrambled heap reloads, canonical `semantics()`, `SEMANTIC_MUTANTS`, `faults.py`,
    and `gate_baseline`; any mismatch, timeout, error, or incomplete probe only
    records `cache_reasons` (skip caching) and NEVER alters gate pass/fail.
    """
    batches = [(seed, count)] + list(extra_batches or ())
    procs: list[tuple[int, str, subprocess.Popen, Path, Path, Path, Path, Path]] = []
    probe_tmp = snap_dir / "_tmp"
    probe_tmp.mkdir(exist_ok=True)
    base_env = {k: v for k, v in os.environ.items() if k != "PYTHONHASHSEED"}
    base_env["TMPDIR"] = str(probe_tmp)
    eff_budget = _CACHE_PROBE_BUDGET_S if cache_budget_s is None else float(cache_budget_s)
    base_xry_norm = gate_baseline.get("base_xry_norm") if isinstance(gate_baseline, dict) else None
    base_sem_h = gate_baseline.get("base_sem_h") if isinstance(gate_baseline, dict) else None

    def note_incomplete(msg: str) -> None:
        if cache_reasons is not None and msg not in cache_reasons:
            cache_reasons.append(msg)

    try:
        for idx, hs in enumerate(_HASHSEED_PROBE_SEEDS):
            p1_out = probe_tmp / f"probe_p1_{idx}.json"
            p2_out = probe_tmp / f"probe_p2_{idx}.json"
            xry_out = probe_tmp / f"probe_xry_{idx}.json"
            sem_out = probe_tmp / f"probe_sem_{idx}.json"
            cfg_path = probe_tmp / f"probe_cfg_{idx}.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "snap_dir": str(snap_dir),
                        "examples": examples,
                        "seed": seed,
                        "n_gen": min(10, count),
                        "batches": batches,
                        "extra_rounds": int(extra_rounds),
                        "run_cache_probe": bool(run_cache_probe),
                        "cache_budget_s": eff_budget,
                        "mutant_witnesses": mutant_witnesses,
                        "base_xry_norm": base_xry_norm,
                        "base_sem_h": base_sem_h,
                        "p1_out": str(p1_out),
                        "p2_out": str(p2_out),
                        "xry_out": str(xry_out),
                        "sem_out": str(sem_out),
                    }
                ),
                encoding="utf-8",
            )
            env = dict(base_env, PYTHONHASHSEED=hs)
            p = subprocess.Popen(
                [sys.executable, "-c", _HASHSEED_PROBE_CODE, str(cfg_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                start_new_session=True,
            )
            procs.append((idx, hs, p, p1_out, p2_out, xry_out, sem_out, cfg_path))
            _ACTIVE_PGIDS.add(p.pid)

        p1_digests: dict[int, dict[str, Any]] = {}
        p2_digests: dict[int, dict[str, Any]] = {}
        xry_paths: dict[int, Path] = {}
        sem_paths: dict[int, Path] = {}
        seed_by_idx: dict[int, str] = {}
        overall_deadline = time.monotonic() + (_CACHE_PROBE_OVERALL_TIMEOUT_S if run_cache_probe else 30.0)

        for idx, hs, p, p1_out, p2_out, xry_out, sem_out, _cfg_path in procs:
            seed_by_idx[idx] = hs
            wait_s = max(1.0, overall_deadline - time.monotonic()) if run_cache_probe else 30.0
            try:
                out, err = p.communicate(timeout=wait_s)
            except subprocess.TimeoutExpired:
                _kill_probe_proc(p)
                try:
                    p.communicate(timeout=2)
                except Exception:
                    pass
                if run_cache_probe and p1_out.exists():
                    try:
                        p1_data = json.loads(p1_out.read_text(encoding="utf-8"))
                        if isinstance(p1_data, dict):
                            p1_digests[idx] = p1_data
                            note_incomplete(f"cache determinism probe (PYTHONHASHSEED={hs}) timed out in phase 2")
                            continue
                    except (OSError, ValueError):
                        pass
                return "structure_or_independence", f"domain hash-seed determinism probe (PYTHONHASHSEED={hs}) timed out"

            if p.returncode != 0:
                if run_cache_probe and p1_out.exists():
                    try:
                        p1_data = json.loads(p1_out.read_text(encoding="utf-8"))
                        if isinstance(p1_data, dict):
                            p1_digests[idx] = p1_data
                            note_incomplete(f"cache determinism probe (PYTHONHASHSEED={hs}) failed in phase 2 (exit {p.returncode})")
                            continue
                    except (OSError, ValueError):
                        pass
                msg = " ".join((err or out).split())[:300]
                return "structure_or_independence", f"domain code failed under PYTHONHASHSEED={hs}: {msg or f'exit {p.returncode}'}"

            if not p1_out.exists():
                if out.strip():
                    return "structure_or_independence", f"domain hash-seed determinism probe (PYTHONHASHSEED={hs}) gave no result"
                # Domain code ended the probe process itself (e.g. os._exit(0)); exact 04804bd gate handling.
                continue

            try:
                p1_parsed = json.loads(p1_out.read_text(encoding="utf-8"))
                if not isinstance(p1_parsed, dict):
                    raise ValueError("p1_out is not a JSON object")
                p1_digests[idx] = p1_parsed
            except (OSError, ValueError):
                return "structure_or_independence", f"domain hash-seed determinism probe (PYTHONHASHSEED={hs}) gave no result"

            if run_cache_probe:
                if not p2_out.exists():
                    note_incomplete(f"cache determinism probe (PYTHONHASHSEED={hs}) did not finish phase 2")
                    continue
                try:
                    p2_parsed = json.loads(p2_out.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    note_incomplete(f"cache determinism probe (PYTHONHASHSEED={hs}) produced unreadable phase 2 output")
                    continue
                if not isinstance(p2_parsed, dict) or "error" in p2_parsed:
                    err_s = p2_parsed.get("error", "malformed output") if isinstance(p2_parsed, dict) else "malformed output"
                    note_incomplete(f"cache determinism probe (PYTHONHASHSEED={hs}) errored: {err_s}")
                    continue
                if p2_parsed.get("incomplete"):
                    note_incomplete(
                        f"cache determinism probe (PYTHONHASHSEED={hs}) hit phase 2 time budget ({p2_parsed.get('incomplete')})"
                    )
                    continue
                if "rows" not in p2_parsed:
                    note_incomplete(f"cache determinism probe (PYTHONHASHSEED={hs}) returned malformed phase 2 payload")
                    continue
                p2_digests[idx] = p2_parsed
                xry_paths[idx] = xry_out
                sem_paths[idx] = sem_out

        # Phase 1 evaluation (exact 04804bd semantics — only this may fail the gate).
        p1_seen = sorted(p1_digests)
        if len(p1_seen) >= 2:
            hs0_p1 = seed_by_idx[p1_seen[0]]
            ref_rows_p1 = p1_digests[p1_seen[0]]
            for idx in p1_seen[1:]:
                hs = seed_by_idx[idx]
                rows = p1_digests[idx]
                for k in sorted(set(ref_rows_p1) & set(rows)):
                    if rows[k] != ref_rows_p1[k]:
                        a, b = ref_rows_p1[k], rows[k]
                        diff = [
                            f"{fn}: {x} vs {y}"
                            for fn, x, y in zip(("translate", "evaluate", "semantics"), a[1:], b[1:])
                            if x != y
                        ]
                        return (
                            "verdict_mismatch",
                            f"domain verdict depends on PYTHONHASHSEED on {a[0]} ({'; '.join(diff)}; "
                            f"seed={hs0_p1} vs seed={hs}; remove unordered set/dict iteration order dependencies)",
                        )

        # Phase 2 evaluation (cache-only — NEVER fails the gate).
        if not run_cache_probe:
            return "", ""

        p2_seen = sorted(p2_digests)
        if len(p2_seen) < len(_HASHSEED_PROBE_SEEDS):
            note_incomplete(
                f"cross-process determinism probe incomplete ({len(p2_seen)}/{len(_HASHSEED_PROBE_SEEDS)} probes succeeded)"
            )

        if gate_baseline is not None:
            if gate_baseline.get("xry_path"):
                xry_paths[-1] = Path(gate_baseline["xry_path"])
            if gate_baseline.get("sem_path"):
                sem_paths[-1] = Path(gate_baseline["sem_path"])
            p2_digests[-1] = gate_baseline
            seed_by_idx[-1] = "gate-cli"
            base_idx = -1
            compare_indices = p2_seen
        else:
            if len(p2_seen) < 2:
                return "", ""
            base_idx = p2_seen[0]
            compare_indices = p2_seen[1:]

        if not compare_indices:
            return "", ""

        hs0 = seed_by_idx[base_idx]
        ref_bundle = p2_digests[base_idx]
        ref_rows = ref_bundle.get("rows", {})
        ref_muts = ref_bundle.get("mutants", {})
        ref_faults = ref_bundle.get("faults", {})

        xry_cache: dict[int, dict[str, str]] = {}
        sem_cache: dict[int, dict[str, Any]] = {}
        verdict_cache: dict[str, tuple[str, int | None]] = {}

        def get_xry_map(pid_idx: int) -> dict[str, str]:
            if pid_idx not in xry_cache:
                xp = xry_paths.get(pid_idx)
                try:
                    xry_cache[pid_idx] = json.loads(xp.read_text(encoding="utf-8")) if xp and xp.exists() else {}
                except (OSError, ValueError):
                    xry_cache[pid_idx] = {}
            return xry_cache[pid_idx]

        def get_sem_map(pid_idx: int) -> dict[str, Any]:
            if pid_idx not in sem_cache:
                sp = sem_paths.get(pid_idx)
                try:
                    sem_cache[pid_idx] = json.loads(sp.read_text(encoding="utf-8")) if sp and sp.exists() else {}
                except (OSError, ValueError):
                    sem_cache[pid_idx] = {}
            return sem_cache[pid_idx]

        def describe_xry_diff(
            key_a: str, key_b: str, tx_a: Any, tx_b: Any, idx_a: int, idx_b: int, label: str = "translate"
        ) -> str | None:
            if tx_a == tx_b:
                return None
            if (
                isinstance(tx_a, list) and len(tx_a) == 3 and tx_a[0] == "ok"
                and isinstance(tx_b, list) and len(tx_b) == 3 and tx_b[0] == "ok"
            ):
                if tx_a[2] == tx_b[2]:
                    return None
                raw_a = get_xry_map(idx_a).get(key_a)
                raw_b = get_xry_map(idx_b).get(key_b)
                if raw_a is not None and raw_b is not None:
                    va = _probe_xry_verdict(raw_a, verdict_cache)
                    vb = _probe_xry_verdict(raw_b, verdict_cache)
                    if va == vb:
                        return None
                    return f"{label}: {va} vs {vb}"
                return f"{label}: hash {tx_a[1]} vs {tx_b[1]}"
            sa = "ok" if (isinstance(tx_a, list) and tx_a and tx_a[0] == "ok") else tx_a
            sb = "ok" if (isinstance(tx_b, list) and tx_b and tx_b[0] == "ok") else tx_b
            return f"{label}: {sa} vs {sb}"

        def describe_sem_diff(
            key_a: str, key_b: str, sm_a: Any, sm_b: Any, idx_a: int, idx_b: int
        ) -> str | None:
            if sm_a == sm_b:
                return None
            if (
                isinstance(sm_a, list) and len(sm_a) >= 2 and sm_a[0] == "ok"
                and isinstance(sm_b, list) and len(sm_b) >= 2 and sm_b[0] == "ok"
            ):
                raw_a = get_sem_map(idx_a).get(key_a)
                raw_b = get_sem_map(idx_b).get(key_b)
                if raw_a is not None and raw_b is not None:
                    return _probe_sem_positions_differ(raw_a, raw_b)
                return None
            sa = "ok" if (isinstance(sm_a, list) and sm_a and sm_a[0] == "ok") else sm_a
            sb = "ok" if (isinstance(sm_b, list) and sm_b and sm_b[0] == "ok") else sm_b
            return f"semantics: {sa} vs {sb}"

        def check_fault_unserializable(fdict: dict[str, Any]) -> str | None:
            for fname, fval in sorted(fdict.items()):
                if isinstance(fval, list) and fval and fval[0] in ("unserializable", "unserializable_key"):
                    return f"faults.py entry {fname!r} is not pure JSON-serializable ({fval[1]})"
            return None

        def describe_fault_diff(fn: str, fa: Any, fb: Any, idx_a: int, idx_b: int, pref_b: str = "") -> str | None:
            if (isinstance(fa, list) and fa and fa[0] in ("unserializable", "unserializable_key")) or (
                isinstance(fb, list) and fb and fb[0] in ("unserializable", "unserializable_key")
            ):
                return f"fault {fn} is not pure JSON-serializable"
            if fa == fb:
                return None
            if (
                isinstance(fa, list) and len(fa) == 2 and fa[0] == "transform"
                and isinstance(fb, list) and len(fb) == 2 and fb[0] == "transform"
                and isinstance(fa[1], dict) and isinstance(fb[1], dict)
            ):
                ta, tb = fa[1], fb[1]
                for ex_k in sorted(set(ta) & set(tb)):
                    d = describe_xry_diff(
                        f"flt:{fn}:{ex_k}", f"flt:{pref_b}{fn}:{ex_k}", ta[ex_k], tb[ex_k], idx_a, idx_b, f"fault {fn}"
                    )
                    if d:
                        return d
                if set(ta) != set(tb):
                    return f"fault {fn}: keys differ"
                return None
            return f"fault {fn}: {fa} vs {fb}"

        unser = check_fault_unserializable(ref_faults)
        if unser:
            note_incomplete(unser)
            return "", ""

        for idx in compare_indices:
            hs = seed_by_idx[idx]
            bundle = p2_digests[idx]
            rows = bundle.get("rows", {})
            for k in sorted(set(ref_rows) & set(rows)):
                a, b = ref_rows[k], rows[k]
                diff: list[str] = []
                tdiff = describe_xry_diff(k, k, a[1], b[1], base_idx, idx)
                if tdiff:
                    diff.append(tdiff)
                if a[2] != b[2]:
                    diff.append(f"evaluate: {a[2]} vs {b[2]}")
                sdiff = describe_sem_diff(k, k, a[3], b[3], base_idx, idx)
                if sdiff:
                    diff.append(sdiff)
                if diff:
                    note_incomplete(
                        f"domain verdict depends on PYTHONHASHSEED or memory layout on {a[0]} ({'; '.join(diff)}; "
                        f"seed={hs0} vs seed={hs})"
                    )
                    return "", ""
            muts = bundle.get("mutants", {})
            for mname in sorted(set(ref_muts) & set(muts)):
                if ref_muts[mname] != muts[mname]:
                    note_incomplete(
                        f"domain verdict depends on PYTHONHASHSEED or memory layout on mutant {mname} "
                        f"(evaluate: {ref_muts[mname]} vs {muts[mname]}; seed={hs0} vs seed={hs})"
                    )
                    return "", ""
            flts = bundle.get("faults", {})
            unser_b = check_fault_unserializable(flts)
            if unser_b:
                note_incomplete(unser_b)
                return "", ""
            for fname in sorted(set(ref_faults) & set(flts)):
                fdiff = describe_fault_diff(fname, ref_faults[fname], flts[fname], base_idx, idx)
                if fdiff:
                    note_incomplete(
                        f"domain verdict depends on PYTHONHASHSEED or memory layout on {fdiff} "
                        f"(seed={hs0} vs seed={hs})"
                    )
                    return "", ""

        for idx in p2_seen:
            hs = seed_by_idx[idx]
            bundle = p2_digests[idx]
            for kind_d, rnd, dkey, desc, lbl, v0, vr, rk in bundle.get("extra_diffs", []):
                if kind_d == "row":
                    if lbl == "translate":
                        msg = describe_xry_diff(dkey, rk, v0, vr, idx, idx)
                    elif lbl == "semantics":
                        msg = describe_sem_diff(dkey, rk, v0, vr, idx, idx)
                    else:
                        msg = f"evaluate: {v0} vs {vr}" if v0 != vr else None
                elif kind_d == "mutant":
                    msg = f"mutant {dkey}: {v0} vs {vr}" if v0 != vr else None
                elif kind_d == "fault":
                    msg = describe_fault_diff(dkey, v0, vr, idx, idx, pref_b=rk)
                else:
                    msg = f"{lbl}: {v0} vs {vr}"
                if msg:
                    note_incomplete(
                        f"domain verdict depends on memory layout on {desc} ({msg}; "
                        f"seed={hs} round 0 vs round {rnd})"
                    )
                    return "", ""
        return "", ""
    finally:
        for _idx, _hs, p, p1_out, p2_out, xry_out, sem_out, cfg_path in procs:
            _kill_probe_proc(p)
            for fp in (p1_out, Path(f"{p1_out}.tmp"), p2_out, Path(f"{p2_out}.tmp"), xry_out, sem_out, cfg_path):
                try:
                    fp.unlink(missing_ok=True)
                except OSError:
                    pass
        if isinstance(gate_baseline, dict):
            for kpath in ("xry_path", "sem_path"):
                p_str = gate_baseline.get(kpath)
                if p_str:
                    try:
                        Path(p_str).unlink(missing_ok=True)
                    except OSError:
                        pass


@dataclass(frozen=True)
class DomainSnapshot:
    """The exact translator/reference that passed one live gate run (in memory).

    `trans_mod` / `ref_mod` are the module objects the gate's main process loaded from the
    snapshot bytes `trans_src` / `ref_src`. The per-instance cross-check runs `trans_mod` (the
    gate's own translator object) and creates a FRESH reference module from `ref_src` inside the
    budgeted child process, so translator code that ran in the parent cannot have patched the
    reference object. `ref_mod` is not used by the cross-check.
    """

    name: str
    trans_src: str
    ref_src: str
    trans_mod: Any
    ref_mod: Any
    # domain.json `translation_validation: required`: every verdict needs a passing TV.
    tv_required: bool = False
    # domain.json `coverage` targets the gate verified (the size envelope): a spec whose size
    # metrics exceed any of them gets no translation-validation-only verdict. None: no envelope
    # is known, so no translation-validation-only verdict at all.
    size_envelope: dict | None = None
    # True when loaded from cache (enforces runtime audit allowlist on translator/reference calls).
    from_cache: bool = False


def _run_domain_gate_with_snapshot(name: str, *args, quiet: bool = False, **kwargs) -> tuple[bool, dict, DomainSnapshot | None]:
    """Run the live gate; any non-XiryuError exception or BaseException (e.g. SystemExit raised by
    untrusted domain code) becomes a FAILED gate (CLI exit 2), never an escaping exit status."""
    try:
        return _run_domain_gate_with_snapshot_impl(name, *args, quiet=quiet, **kwargs)
    except (XiryuError, _TerminationSignal):
        raise
    except BaseException as e:
        report: dict[str, Any] = {"domain": name}
        return _fail_gate(
            report,
            f"gate aborted: {_describe_exc(e)} (raised by untrusted domain code or an internal error)",
            "structure_or_independence",
            quiet,
        )


_REAL_RUN_DOMAIN_GATE_WITH_SNAPSHOT = _run_domain_gate_with_snapshot


def _run_domain_gate_with_snapshot_impl(
    name: str,
    count: int = DEFAULT_GATE_COUNT,
    seed: int = DEFAULT_GATE_SEED,
    fresh_seed: int | None = None,
    fresh_count: int | None = None,
    workers: int | None = None,
    domains_dir: Path = DOMAINS_DIR,
    quiet: bool = False,
    stop_on_first_fault_hit: bool = False,
    preloaded_files: dict[str, bytes] | None = None,
    check_cache_determinism: bool = False,
) -> tuple[bool, dict, DomainSnapshot | None]:
    domain_dir = resolve_domain_dir(name, domains_dir)
    if count < MIN_GATE_COUNT:
        raise XiryuError(f"gate --count ({count}) must be >= {MIN_GATE_COUNT}")
    eff_fresh_count = (
        fresh_count
        if fresh_count is not None
        else (DEFAULT_FRESH_COUNT if count == DEFAULT_GATE_COUNT else max(MIN_FRESH_COUNT, count // 2))
    )
    if eff_fresh_count < MIN_FRESH_COUNT:
        raise XiryuError(f"gate --fresh-count ({eff_fresh_count}) must be >= {MIN_FRESH_COUNT}")
    eff_fresh_seed = _pick_fresh_seed(seed) if fresh_seed is None else fresh_seed
    if not domain_dir.is_dir():
        raise XiryuError(f"domain {name!r} does not exist: {domain_dir}")

    runner.find_cadical()
    runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")

    report: dict[str, Any] = {
        "domain": name,
        "count": count,
        "seed": seed,
        "fresh_seed": eff_fresh_seed,
        "fresh_count": eff_fresh_count,
        "total_generated": count + eff_fresh_count,
        "examples": {},
        "verdict_counts": {},
        "sufficiency": {},
        "faults": {},
        "semantics_checked": 0,
        "tv_passed": 0,
        "coverage": {},
    }

    if preloaded_files is not None:
        missing = [rel for rel in REQUIRED_FILES if rel not in preloaded_files]
    else:
        missing = _missing_required_files(domain_dir)
    if missing:
        return _fail_gate(
            report,
            f"missing required file(s): {', '.join(missing)}",
            "structure_or_independence",
            quiet,
        )

    # Read every executable domain file ONCE. The gate (main process and pool workers) and the
    # per-instance cross-check that follows execute exactly these in-memory bytes; nothing is
    # re-read from domains/<name>/ after this point.
    sources: dict[str, str] = {}
    for fname in _SNAPSHOT_FILES:
        try:
            if preloaded_files is not None:
                sources[fname] = preloaded_files[fname].decode("utf-8")
            else:
                sources[fname] = (domain_dir / fname).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError, KeyError) as e:
            return _fail_gate(report, f"cannot read {fname}: {e}", "structure_or_independence", quiet)

    indep_errors = check_independence(domain_dir, sources)
    if indep_errors:
        return _fail_gate(report, "; ".join(indep_errors), "structure_or_independence", quiet)

    manifest_items, man_errors = _load_examples_manifest(domain_dir, preloaded_files=preloaded_files)
    if man_errors:
        return _fail_gate(report, "; ".join(man_errors), "structure_or_independence", quiet)
    config, cfg_errors = _load_domain_config(domain_dir, preloaded_files=preloaded_files)
    if cfg_errors or config is None:
        return _fail_gate(report, "; ".join(cfg_errors), "structure_or_independence", quiet)
    report["translation_validation"] = TV_REQUIRED if config.tv_required else TV_OPTIONAL

    audit_reasons: list[str] = []
    static_inelig = _check_static_cacheability(sources)
    if static_inelig:
        audit_reasons.append(static_inelig)

    with _tracked_tempdir("xiryu-domain-gate-") as tmpdir:
        try:
            return _run_gate_body_in_tmpdir(
                name, count, seed, eff_fresh_count, eff_fresh_seed, workers, quiet,
                stop_on_first_fault_hit, report, sources, manifest_items, config, audit_reasons, tmpdir,
                check_cache_determinism=check_cache_determinism,
            )
        finally:
            _ACTIVE_TEMP_DIRS.discard(tmpdir)


def _run_gate_body_in_tmpdir(
    name: str,
    count: int,
    seed: int,
    eff_fresh_count: int,
    eff_fresh_seed: int,
    workers: int | None,
    quiet: bool,
    stop_on_first_fault_hit: bool,
    report: dict[str, Any],
    sources: dict[str, str],
    manifest_items: dict[str, tuple[str, str]],
    config: DomainConfig,
    audit_reasons: list[str],
    tmpdir: str,
    *,
    check_cache_determinism: bool = False,
) -> tuple[bool, dict, DomainSnapshot | None]:
    if True:
        trans_src = sources["translator.py"]
        tmp_path = Path(tmpdir)
        snap_dir_real = str(tmp_path.resolve())
        main_audit_dirs = (snap_dir_real,)
        snap_paths: dict[str, Path] = {}
        for fname, src in sources.items():
            sp = tmp_path / f"{fname[:-3]}_snapshot.py"
            sp.write_text(src, encoding="utf-8")
            sp.chmod(0o444)
            snap_paths[fname] = sp
        snap_trans_path = snap_paths["translator.py"]
        worker_initargs = (
            str(snap_paths["reference.py"]),
            str(snap_paths["generator.py"]),
            str(snap_paths["faults.py"]),
            snap_dir_real,
        )

        _AUDIT_VIOLATIONS.clear()
        _ensure_audit_hook()
        try:
            ref_mod = _load_module(snap_paths["reference.py"], f"_domain_ref_{name}", audit_dirs=main_audit_dirs)
            trans_mod = _load_module(snap_trans_path, f"_domain_trans_{name}", audit_dirs=main_audit_dirs)
            gen_mod = _load_module(snap_paths["generator.py"], f"_domain_gen_{name}", audit_dirs=main_audit_dirs)
            faults_mod = _load_module(snap_paths["faults.py"], f"_domain_faults_{name}", audit_dirs=main_audit_dirs)
        except Exception as e:
            return _fail_gate(report, f"failed to load domain module: {e}", "structure_or_independence", quiet)
        for av in _AUDIT_VIOLATIONS:
            if av not in audit_reasons:
                audit_reasons.append(av)

        for mod_label, fn_name, mod in (
            ("reference.py", "evaluate", ref_mod),
            ("reference.py", "semantics", ref_mod),
            ("translator.py", "translate", trans_mod),
            ("generator.py", "generate", gen_mod),
        ):
            if not callable(getattr(mod, fn_name, None)):
                return _fail_gate(
                    report,
                    f"{mod_label} must define callable {fn_name}()",
                    "structure_or_independence",
                    quiet,
                )

        sig = inspect.signature(ref_mod.evaluate)
        accepts_mutant = (
            "mutant" in sig.parameters
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        )
        if not accepts_mutant:
            return _fail_gate(
                report,
                "reference.py evaluate() must accept optional keyword argument `mutant: str | None = None`",
                "structure_or_independence",
                quiet,
            )
        sem_mutants = getattr(ref_mod, "SEMANTIC_MUTANTS", None)
        if not isinstance(sem_mutants, dict) or len(sem_mutants) < MIN_SEMANTIC_MUTANTS:
            return _fail_gate(
                report,
                f"reference.py must define SEMANTIC_MUTANTS dict with at least {MIN_SEMANTIC_MUTANTS} entries",
                "structure_or_independence",
                quiet,
            )

        faults_dict = getattr(faults_mod, "FAULTS", None)
        if not isinstance(faults_dict, dict) or len(faults_dict) < MIN_FAULTS:
            return _fail_gate(
                report,
                f"faults.py must define FAULTS dict with at least {MIN_FAULTS} entries",
                "fault_maintenance",
                quiet,
            )

        seed_batches = [(seed, count), (eff_fresh_seed, eff_fresh_count)]
        sorted_examples = sorted(manifest_items.items())
        example_texts = [(ex_name, ex_text) for ex_name, (_exp, ex_text) in sorted_examples]
        worker_tmp = tmp_path / "_tmp"
        worker_tmp.mkdir(exist_ok=True)
        gate_baseline: dict[str, Any] | None = None
        mutant_witnesses: list[tuple[str, str, str]] | None = None
        if check_cache_determinism:
            gate_baseline, mutant_witnesses, gb_why = _compute_gate_baseline_forked(
                ref_mod,
                trans_mod,
                gen_mod,
                faults_mod,
                example_texts,
                seed_batches,
                main_audit_dirs,
                worker_tmp,
                timeout_s=min(15.0, GATE_POOL_TIMEOUT_S),
            )
            if gb_why and gb_why not in audit_reasons:
                audit_reasons.append(gb_why)
        hs_kind, hs_msg = _check_hashseed_determinism(
            tmp_path,
            example_texts,
            seed,
            count,
            extra_batches=[(eff_fresh_seed, eff_fresh_count)] if check_cache_determinism else None,
            gate_baseline=gate_baseline,
            mutant_witnesses=mutant_witnesses,
            cache_reasons=audit_reasons if check_cache_determinism else None,
            run_cache_probe=check_cache_determinism,
        )
        if hs_kind:
            return _fail_gate(report, hs_msg, hs_kind, quiet)

        gen_tasks = [
            (str(snap_trans_path), s, i, config.tv_required)
            for s, cnt in seed_batches
            for i in range(cnt)
        ]

        n_workers = workers if workers is not None else min(32, max(1, _effective_cpu_count()))
        with _termination_blocked():
            pool = (
                mp.Pool(
                    n_workers,
                    initializer=_init_worker,
                    initargs=worker_initargs + (str(worker_tmp),),
                )
                if n_workers > 1
                else None
            )
            if pool is not None:
                _ACTIVE_GATE_POOLS.append(pool)
        deadline = time.monotonic() + GATE_POOL_TIMEOUT_S
        pool_completed = False
        # mp.Pool silently replaces a worker that died (e.g. os._exit in domain code) and its task
        # is lost: a changed set of worker processes means a worker died.
        initial_workers = {w.pid for w in getattr(pool, "_pool", ())} if pool is not None else set()

        def run_map(fn, tasks, chunksize=None):
            # All pool work shares one wall-clock deadline; a dead worker fails the gate at once.
            if pool is None:
                return [fn(t) for t in tasks]
            async_res = pool.map_async(fn, tasks, chunksize=chunksize)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _GatePoolTimeout(f"gate worker pool did not finish within {GATE_POOL_TIMEOUT_S:g}s")
                async_res.wait(min(remaining, 0.5))
                if async_res.ready():
                    return async_res.get()
                workers_now = getattr(pool, "_pool", None)
                if workers_now is not None and (
                    {w.pid for w in workers_now} != initial_workers
                    or any(w.exitcode is not None for w in workers_now)
                ):
                    raise _GatePoolTimeout("a gate worker process died without a result")

        try:
            if pool is None:
                _init_worker(*worker_initargs)

            # 1. Baseline shipped examples differential check (in pool workers, checked BEFORE generated specs).
            baseline_statuses: dict[tuple, str] = {}
            program_info: dict[tuple, tuple[str | None, dict]] = {}
            sorted_examples = sorted(manifest_items.items())
            ex_tasks = [
                (ex_name, expected, ex_text, str(snap_trans_path), config.tv_required)
                for ex_name, (expected, ex_text) in sorted_examples
            ]
            ex_outs = run_map(_worker_eval_example_verdict, ex_tasks, chunksize=1)
            _collect_worker_audit_reasons(ex_outs, audit_reasons)
            ex_sem_results: list[tuple[str, str, tuple[str, str, dict | None]]] = []
            for (ex_name, (expected, _)), (_out_name, status, detail_or_ora, ex_text, sem_out, _av) in zip(
                sorted_examples, ex_outs
            ):
                if status in ("ORACLE_ERROR", "WORKER_ERROR"):
                    return _fail_gate(report, f"example {ex_name}: {detail_or_ora}", "structure_or_independence", quiet)
                if status in ("EXPECTED_MISMATCH", "MISMATCH"):
                    return _fail_gate(report, f"example {ex_name}: {detail_or_ora}", "verdict_mismatch", quiet)
                report["examples"][ex_name] = expected
                baseline_statuses[("ex", ex_name)] = detail_or_ora
                ex_sem_results.append((ex_name, ex_text, sem_out))
                if gate_baseline is not None:
                    gb_ev = gate_baseline.get("rows", {}).get(_probe_text_key(ex_text), [None, None, None])[2]
                    if isinstance(gb_ev, list) and gb_ev and gb_ev[0] == "ok" and gb_ev[1] != detail_or_ora:
                        why_gb = f"example {ex_name}: gate CLI evaluate={gb_ev[1]} differs from worker evaluate={detail_or_ora}"
                        if why_gb not in audit_reasons:
                            audit_reasons.append(why_gb)

            gen_results = run_map(_worker_eval_generated, gen_tasks, chunksize=1)
            _collect_worker_audit_reasons(gen_results, audit_reasons)
            gen_results.sort(key=lambda r: (0 if r[0] == seed else 1, r[1]))

            # 2. Baseline generated differential check (verdict_mismatch).
            verdict_counts: collections.Counter[str] = collections.Counter()
            # Verdict-level failures first (examples were checked above), then semantics()/TV.
            gen_results.sort(key=lambda r: 1 if r[2] in _SEM_FAILURE_KIND else 0)
            verdicts_ok = all(
                r[2] not in ("MISMATCH", "GEN_ERROR", "ORACLE_ERROR", "WORKER_ERROR") for r in gen_results
            )
            if verdicts_ok:
                for ex_name, ex_text, (cat, sdetail, sinfo) in ex_sem_results:
                    if cat != "ok":
                        return _fail_gate(report, f"example {ex_name}: {cat} {sdetail}", _SEM_FAILURE_KIND[cat], quiet)
                    if sinfo is not None:
                        program_info[("ex", ex_name)] = (ex_text, sinfo)
            for item_seed, idx, cat, ora_status, detail, sinfo, _av in gen_results:
                if cat != "match":
                    repro = f"repro: python3 xiryu.py domain check {name} --case {item_seed}:{idx}"
                    fkind = _SEM_FAILURE_KIND.get(cat) or (
                        "structure_or_independence"
                        if cat in ("GEN_ERROR", "ORACLE_ERROR", "WORKER_ERROR")
                        else "verdict_mismatch"
                    )
                    return _fail_gate(
                        report,
                        f"generated spec seed={item_seed} index={idx}: {cat} {detail} ({repro})".strip(),
                        fkind,
                        quiet,
                    )
                verdict_counts[ora_status] += 1
                baseline_statuses[("gen", item_seed, idx)] = ora_status
                if sinfo is not None:
                    program_info[("gen", item_seed, idx)] = (None, sinfo)
            report["semantics_checked"] = len(program_info)
            report["tv_passed"] = sum(1 for _t, inf in program_info.values() if inf.get("tv") == domain_tv.TV_PASS)

            report["verdict_counts"] = dict(sorted(verdict_counts.items()))
            if verdict_counts.get("VERIFIED", 0) <= 0 or verdict_counts.get("VIOLATION", 0) <= 0:
                return _fail_gate(
                    report,
                    f"generator must produce both VERIFIED and VIOLATION cases; got {dict(verdict_counts)}",
                    "corpus_insufficient",
                    quiet,
                )

            example_pairs = [(k, v[1]) for k, v in sorted_examples]
            # 3. Translator-independent corpus sufficiency check via semantic mutants on reference.py.
            sem_items = [(str(mn), str(md)) for mn, md in sem_mutants.items()]
            suff_tasks = [
                (mn, seed_batches, example_pairs, baseline_statuses, seed)
                for mn, _ in sem_items
            ]
            suff_outs = run_map(_worker_eval_sufficiency, suff_tasks, chunksize=1)
            _collect_worker_audit_reasons(suff_outs, audit_reasons)

            insufficient: list[str] = []
            for (mn, desc), sout in zip(sem_items, suff_outs):
                if sout["error"]:
                    return _fail_gate(
                        report, f"semantic mutant {mn}: {sout['error']}", "structure_or_independence", quiet
                    )
                hits = sout["hits"]
                ok_suff = hits >= MIN_SUFFICIENCY_HITS
                report["sufficiency"][mn] = {
                    "description": desc,
                    "hits": hits,
                    "fixed_hits": sout["fixed_hits"],
                    "fresh_hits": sout["fresh_hits"],
                    "ex_hits": sout["ex_hits"],
                    "sufficient": ok_suff,
                }
                if not ok_suff:
                    insufficient.append(f"{mn} ({hits}/{MIN_SUFFICIENCY_HITS})")
            if insufficient:
                return _fail_gate(
                    report,
                    f"corpus sufficiency check failed (need >= {MIN_SUFFICIENCY_HITS} verdict-changing programs per semantic mutant): "
                    + ", ".join(insufficient),
                    "corpus_insufficient",
                    quiet,
                )

            # 3b. Size coverage of semantics() / the translator (generic, from domain.json).
            cov_fail = _check_size_coverage(report, config, program_info, run_map)
            if cov_fail:
                return _fail_gate(report, cov_fail, "corpus_insufficient", quiet)

            # 4. Validate faults.py patterns / output-transforms AFTER baseline differential + sufficiency.
            # Failures here indicate faults.py maintenance issues, NEVER semantic fault detection.
            fault_specs: list[tuple[str, str, str, str | None]] = []
            for fname, entry in faults_dict.items():
                if not isinstance(entry, tuple) or len(entry) != 2:
                    return _fail_gate(
                        report,
                        f"fault {fname!r} must be (description, [(old, new), ...] | transform_fn)",
                        "fault_maintenance",
                        quiet,
                    )
                desc, injector = entry
                if callable(injector):
                    fault_specs.append((str(fname), str(desc), str(snap_trans_path), str(fname)))
                    continue
                if not isinstance(injector, (list, tuple)) or not injector:
                    return _fail_gate(
                        report, f"fault {fname!r} has empty replacements", "fault_maintenance", quiet
                    )
                mutated_src = trans_src
                for pair in injector:
                    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                        return _fail_gate(
                            report,
                            f"fault {fname!r} has malformed replacement {pair!r}",
                            "fault_maintenance",
                            quiet,
                        )
                    old, new = pair
                    if not isinstance(old, str) or not isinstance(new, str) or old == new:
                        return _fail_gate(
                            report,
                            f"fault {fname!r} replacement must change code: {pair!r}",
                            "fault_maintenance",
                            quiet,
                        )
                    occurrences = mutated_src.count(old)
                    if occurrences != 1:
                        return _fail_gate(
                            report,
                            f"fault {fname!r} pattern matched {occurrences} times in translator.py (expected 1; update faults.py or use an output-transform fault): {old!r}",
                            "fault_maintenance",
                            quiet,
                        )
                    mutated_src = mutated_src.replace(old, new, 1)
                safe_fname = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(fname))
                mutated_path = tmp_path / f"translator_{safe_fname}.py"
                mutated_path.write_text(mutated_src, encoding="utf-8")
                fault_specs.append((str(fname), str(desc), str(mutated_path), None))

            # 5. Execute fault injection across corpus + examples. Without early stopping each
            # fault's corpus is split into chunks (examples in the first) to use all workers.
            if stop_on_first_fault_hit:
                chunks = [(list(seed_batches), example_pairs)]
            else:
                step = _FAULT_CHUNK
                chunks = [
                    ([(s_, lo, min(lo + step, cnt_))], [])
                    for s_, cnt_ in seed_batches
                    for lo in range(0, cnt_, step)
                ]
                chunks[0] = (chunks[0][0], example_pairs)
            fault_tasks = [
                (mpath, out_fn_name, batches, ex_items, stop_on_first_fault_hit)
                for _, _, mpath, out_fn_name in fault_specs
                for batches, ex_items in chunks
            ]
            flat_outs = run_map(_worker_eval_fault, fault_tasks)
            _collect_worker_audit_reasons(flat_outs, audit_reasons)
            fault_outs = []
            for fi in range(len(fault_specs)):
                parts = flat_outs[fi * len(chunks):(fi + 1) * len(chunks)]
                agg: dict[str, Any] = {
                    "mismatches": sum(o.get("mismatches", 0) for o in parts),
                    "gen_mismatches": sum(o.get("gen_mismatches", 0) for o in parts),
                    "ex_mismatches": sum(o.get("ex_mismatches", 0) for o in parts),
                    "first_detail": next((o["first_detail"] for o in parts if o.get("first_detail")), ""),
                }
                err = next((o["error"] for o in parts if o.get("error")), "")
                if err:
                    agg["error"] = err
                fault_outs.append(agg)
            pool_completed = True
        except _GatePoolTimeout as e:
            return _fail_gate(
                report,
                f"{e} (e.g. domain code called os._exit or never returned); no verdict",
                "structure_or_independence",
                quiet,
            )
        finally:
            if pool is not None:
                try:
                    _ACTIVE_GATE_POOLS.remove(pool)
                except ValueError:
                    pass
                if pool_completed:
                    pool.close()
                    pool.join()
                else:
                    _terminate_gate_pool(pool)

    for (fname, _, _, _), fout in zip(fault_specs, fault_outs):
        if fout.get("error"):
            return _fail_gate(
                report, f"fault {fname}: {fout['error']}", "structure_or_independence", quiet
            )

    missed_faults: list[str] = []
    for (fname, desc, _, _), fout in zip(fault_specs, fault_outs):
        mism = fout["mismatches"]
        gen_mism = fout["gen_mismatches"]
        ex_mism = fout["ex_mismatches"]
        detected = mism > 0
        report["faults"][fname] = {
            "description": desc,
            "detected": detected,
            "mismatches": mism,
            "gen_mismatches": gen_mism,
            "ex_mismatches": ex_mism,
        }
        if not detected:
            missed_faults.append(fname)

    if missed_faults:
        return _fail_gate(
            report,
            f"fault(s) NOT detected: {', '.join(missed_faults)}",
            "fault_missed",
            quiet,
        )

    if audit_reasons:
        report["cache_ineligible_reason"] = audit_reasons[0]
    report["status"] = "PASSED"
    if not quiet:
        print(
            f"[domain] Gate PASSED: {name} "
            f"(fixed_seed={seed} n={count}, fresh_seed={eff_fresh_seed} n={eff_fresh_count}, "
            f"total_generated={count + eff_fresh_count})"
        )
        print(
            "[domain] Examples: "
            + ", ".join(f"{k}={v}" for k, v in sorted(report["examples"].items()))
        )
        print(
            "[domain] Generated verdicts (0 mismatches): "
            + ", ".join(f"{k}={v}" for k, v in sorted(report["verdict_counts"].items()))
        )
        print(
            f"[domain] semantics() vs evaluate(): {report['semantics_checked']} accepted programs agree "
            f"(verdict + shallowest depth); translation validation ({report['translation_validation']}): "
            f"{report['tv_passed']} PASS"
        )
        sizes = report["coverage"].get("sizes", {})
        if sizes:
            print(
                "[domain] Size coverage: "
                + ", ".join(f"{k}>={m['target']}: {m['programs']} programs" for k, m in sizes.items())
            )
        if "envelope" in report["coverage"]:
            print(
                "[domain] Size envelope for translation-validation-only verdicts (domain.json coverage): "
                + ", ".join(f"{k}<={v}" for k, v in report["coverage"]["envelope"].items())
                + "; largest sizes exercised: "
                + ", ".join(f"{k}={v}" for k, v in report["coverage"]["exercised"].items())
            )
        positions = report["coverage"].get("positions", {})
        if positions:
            print(
                f"[domain] Position mutants of semantics(): {len(positions)}/{len(positions)} distinguished "
                f"(>= {MIN_SUFFICIENCY_HITS} programs each)"
            )
        min_hits = min((m["hits"] for m in report["sufficiency"].values()), default=0)
        print(
            f"[domain] Corpus sufficiency: {len(report['sufficiency'])}/{len(report['sufficiency'])} "
            f"semantic mutants >= {MIN_SUFFICIENCY_HITS} hits (min_hits={min_hits})"
        )
        for mn, smeta in report["sufficiency"].items():
            print(
                f"  [sufficiency] {mn}: hits={smeta['hits']} "
                f"(fixed={smeta['fixed_hits']} fresh={smeta['fresh_hits']} ex={smeta['ex_hits']}) - {smeta['description']}"
            )
        for fname, fmeta in report["faults"].items():
            print(
                f"  [fault] {fname}: DETECTED (mismatches={fmeta['mismatches']} "
                f"gen={fmeta['gen_mismatches']} ex={fmeta['ex_mismatches']}) - {fmeta['description']}"
            )

    return True, report, DomainSnapshot(
        name, trans_src, sources["reference.py"], trans_mod, ref_mod, tv_required=config.tv_required,
        size_envelope=dict(config.coverage),
    )


def run_domain_gate(
    name: str,
    count: int = DEFAULT_GATE_COUNT,
    seed: int = DEFAULT_GATE_SEED,
    fresh_seed: int | None = None,
    fresh_count: int | None = None,
    workers: int | None = None,
    domains_dir: Path | None = None,
    quiet: bool = False,
) -> tuple[bool, dict]:
    """Run the differential + fault-injection acceptance gate on `domains/<name>/`.

    Always tests both a fixed seed and a fresh random seed per run.
    Raises XiryuError/ToolNotFoundError/ToolError on missing CaDiCaL/kernel or bad arguments.
    """
    with _install_termination_handlers():
        passed, report, _ = _run_domain_gate_with_snapshot(
            name,
            count=count,
            seed=seed,
            fresh_seed=fresh_seed,
            fresh_count=fresh_count,
            workers=workers,
            domains_dir=domains_dir if domains_dir is not None else DOMAINS_DIR,
            quiet=quiet,
            stop_on_first_fault_hit=False,
        )
        return passed, report


def check_domain_case(
    name: str, seed: int, index: int, domains_dir: Path | None = None
) -> bool:
    """Reproduce and compare a single generated `(seed, index)` case for `domains/<name>/`."""
    domain_dir = resolve_domain_dir(name, domains_dir if domains_dir is not None else DOMAINS_DIR)
    if not domain_dir.is_dir():
        raise XiryuError(f"domain {name!r} does not exist: {domain_dir}")
    missing = _missing_required_files(domain_dir)
    if missing:
        raise XiryuError(f"domain {name!r} missing file(s): {', '.join(missing)}")
    runner.find_cadical()
    runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")

    try:
        ref_mod = _load_module(domain_dir / "reference.py", f"_domain_case_ref_{name}")
        trans_mod = _load_module(domain_dir / "translator.py", f"_domain_case_trans_{name}")
        gen_mod = _load_module(domain_dir / "generator.py", f"_domain_case_gen_{name}")
        out = gen_mod.generate(seed, index)
        text = out[0] if isinstance(out, tuple) else out
        if not isinstance(text, str):
            raise TypeError(f"generator returned {type(text).__name__}")
    except BaseException as e:  # untrusted module code / generator: never an escaping exit status
        raise XiryuError(f"domain '{name}' case {seed}:{index}: {_describe_exc(e)}") from None
    oracle, ref_err = _run_oracle(ref_mod, text)
    if ref_err is not None:
        print(f"[domain] CASE MISMATCH seed={seed} index={index}: ORACLE ERROR: {ref_err}")
        return False
    pipe_status, pipe_detail, xry_text, pipe_depth = _run_pipeline_full(trans_mod, text)
    ok, why = _judge_depth(oracle, pipe_status, pipe_depth)
    if ok:
        config, _cfg_err = _load_domain_config(domain_dir)
        try:
            cat, why, _info = _check_program_semantics(
                ref_mod, text, oracle, pipe_status, xry_text, bool(config and config.tv_required)
            )
        except BaseException as e:  # untrusted code
            cat, why = "SEMANTICS_ERROR", _describe_exc(e)
        ok = cat == "ok"
        pipe_detail = "" if ok else cat
    tag = "MATCH" if ok else "MISMATCH"
    print(f"[domain] Case {tag}: {name} seed={seed} index={index} oracle={oracle['status']} pipeline={pipe_status}")
    if not ok:
        print(f"[domain] Detail: {why}" + (f" ({pipe_detail})" if pipe_detail else ""))
    print(text.rstrip())
    return ok


# ---------------------------------------------------------------------------
# Per-instance dual verification ("N-version on the actual input").
#
# For every spec checked by `check --domain` / `domain verify`, verdict A comes from the
# translator pipeline (translator.py -> .xry -> bmc_compiler -> CaDiCaL -> xiryu-kernel) and
# verdict B from reference.py's independent explicit-state semantics on the SAME text. A
# result is printed only if A and B agree under `_judge_one` (the gate's agreement rule) and,
# for VIOLATION in `bmc`/`induction` mode, on the shallowest violating step.
# Disagreement -> DomainMismatchError (exit 2). In addition, the translator's .xry is validated
# against reference.py's symbolic 1-step semantics (domain_tv.py, kernel-certified); see the TV
# policy below `run_translation_validation` for how the two checks combine (incl. budget).
#
# ROOT INVARIANT (domain mode): the CLI exits 0 or 1 ONLY from a printed, checked verdict (cross-
# checked by the reference and/or backed by a passing translation validation). Every other path --
# any Exception or BaseException from translator/reference/gate/engine -- ends in a non-verdict
# exit (2; 3 for an agreed VACUOUS/INCONCLUSIVE or an over-budget spec refused a
# translation-validation-only verdict) with a one-line message. Out of scope: untrusted domain code
# that ends the main process itself (e.g. os._exit) while it runs there (translator.translate,
# the gate's evaluate() of the examples).
# ---------------------------------------------------------------------------

DEFAULT_REFERENCE_TIMEOUT_S = 60.0
DEFAULT_REFERENCE_MEMORY_MB = 2048
_CHILD_MEMORY_RESERVE_BYTES = 16 * 1024 * 1024
_MAX_WITNESS_STEPS = 10_000


class DomainMismatchError(XiryuError):
    """Translator pipeline and independent reference disagree on one spec (CLI exit 2)."""


@dataclass
class DomainVerifyResult(VerifyResult):
    """A cross-checked domain verdict.

    `trace` is always None here so that no caller prints the translator's `.xry` trace as a
    confirmed counterexample; it is kept in `translator_trace` (NOT independently confirmed).
    `reference_witness` is the reference's own path to the violation, in domain terms.
    """

    translator_trace: list[dict] | None = None
    translator_loop_start: int | None = None
    reference_witness: list[dict] | None = None
    # Title printed above `reference_witness` (None: REFERENCE_WITNESS_TITLE).
    witness_title: str | None = None
    # Which independent assurance backs this result: "tv+reference", "tv", "reference", or "none"
    # (a non-verdict INCONCLUSIVE); printed as the mandatory `[xiryu] Assurance:` line.
    assurance: str = "reference"
    # Outcome of the per-instance 1-step translation validation (domain_tv.TV_*), if it ran.
    tv_status: str | None = None


def _printable_value(v: Any) -> Any:
    """Strings from untrusted domain code are printed with control characters escaped."""
    return domain_tv.printable(v) if isinstance(v, str) else v


def _sanitize_witness(w: Any, depth: Any) -> list[dict] | None | str:
    """Return a plain-data copy of a reference witness, None if absent, or an error string."""
    if w is None:
        return None
    if not isinstance(w, list) or not w or len(w) > _MAX_WITNESS_STEPS:
        return "witness must be a non-empty list"
    out: list[dict] = []
    for step in w:
        if not isinstance(step, dict):
            return "witness steps must be dicts"
        clean: dict[str, Any] = {}
        pr = _printable_value
        for k, v in step.items():
            if not isinstance(k, str):
                return "witness keys must be strings"
            if isinstance(v, (str, int, bool)) or v is None:
                clean[pr(k)] = pr(v)
            elif isinstance(v, (list, tuple)) and all(isinstance(x, (str, int, bool)) for x in v):
                clean[pr(k)] = [pr(x) for x in v]
            elif isinstance(v, dict) and all(
                isinstance(a, str) and isinstance(b, (str, int, bool)) for a, b in v.items()
            ):
                clean[pr(k)] = {pr(a): pr(b) for a, b in v.items()}
            else:
                return f"witness value for {k!r} is not plain data"
        out.append(clean)
    if isinstance(depth, int) and len(out) != depth + 1:
        return f"witness has {len(out)} steps but violation_depth={depth}"
    return out


def _reference_child(
    conn,
    ref_src: str,
    text: str,
    memory_mb: int | None,
    func: str = "evaluate",
    enforce_purity: bool = False,
    inherited_fds: tuple[int, ...] = (),
    ref_file: str | None = None,
) -> None:
    """Run `reference.evaluate(text)` (or `reference.semantics(text)`) in a child process and
    send one outcome tuple.

    For `func="semantics"` the outcomes are ("semantics", <JSON text>), ("absent", reason) if the
    reference defines no `semantics`, or ("status", {"status": "SPEC ERROR", ...}) on ValueError;
    the semantics is serialised to JSON in the child so only plain data reaches the parent.

    The reference module is created FRESH in this child from the gate-validated snapshot bytes
    (`ref_src` / `ref_file`), so code that ran earlier in the parent (e.g. translator.py) cannot
    have patched the module object the gate used.
    """
    _reset_child_signals()
    try:
        os.setsid()
    except OSError:
        pass
    try:
        conn_fd = conn.fileno()
    except Exception:
        conn_fd = -1
    if inherited_fds:
        _close_inherited_fds((conn_fd,), inherited_fds)
    _ACTIVE_PARENT_PIPE_FDS.clear()
    _ACTIVE_FORK_TASKS.clear()
    _ACTIVE_REF_HANDLES.clear()
    _ACTIVE_GATE_POOLS.clear()
    _ACTIVE_TEMP_DIRS.clear()
    _redirect_stdio_to_devnull((conn_fd,))

    reserve = None
    try:
        # A small reserve freed on MemoryError, so the budget outcome can still be reported.
        reserve = bytearray(_CHILD_MEMORY_RESERVE_BYTES)
        if memory_mb is not None and memory_mb > 0:
            try:
                import resource

                limit = int(memory_mb) * 1024 * 1024
                _, hard = resource.getrlimit(resource.RLIMIT_AS)
                if hard != resource.RLIM_INFINITY:
                    limit = min(limit, hard)
                resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
            except (ImportError, ValueError, OSError):
                pass  # no address-space limit on this platform; the wall-clock limit still applies
        if enforce_purity:
            _preimport_pure_stdlib()
        if ref_file is not None:
            ref_p = Path(ref_file)
            audit_dirs = (str(ref_p.parent.resolve()),) if enforce_purity else None
            ref_mod = _load_module(ref_p, "_domain_crosscheck_ref", audit_dirs=audit_dirs, enforce_audit=enforce_purity)
        else:
            ref_mod = _load_module_from_source(ref_src, "_domain_crosscheck_ref", enforce_audit=enforce_purity)
        call_ctx = (lambda: _audit_domain_scope((), enforce=True)) if enforce_purity else contextlib.nullcontext
        if func == "semantics":
            sem_fn = getattr(ref_mod, "semantics", None)
            if not callable(sem_fn):
                conn.send(("absent", "reference.py defines no semantics(text)"))
                return
            try:
                with call_ctx():
                    sem = sem_fn(text)
            except ValueError as e:
                conn.send(("status", {"status": "SPEC ERROR", "detail": domain_tv.printable(str(e)[:500])}))
                return
            try:
                payload = json.dumps(sem, allow_nan=False)
            except (TypeError, ValueError, RecursionError) as e:
                conn.send(("crash", f"reference.semantics returned data that is not plain JSON ({_describe_exc(e)})"[:500]))
                return
            if len(payload) > _MAX_SEMANTICS_JSON:
                conn.send(("crash", f"reference.semantics returned more than {_MAX_SEMANTICS_JSON // (1024 * 1024)} MiB of data"))
                return
            conn.send(("semantics", payload))
            return
        try:
            with call_ctx():
                res = ref_mod.evaluate(text)
        except ValueError as e:
            conn.send(("status", {"status": "SPEC ERROR", "detail": domain_tv.printable(str(e)[:500])}))
            return
        if not isinstance(res, dict) or res.get("status") not in VALID_ORACLE_STATUSES:
            conn.send(("crash", f"reference.evaluate returned invalid result: {res!r}"[:500]))
            return
        out: dict[str, Any] = {"status": res["status"]}
        if res.get("allow_inconclusive"):
            out["allow_inconclusive"] = True
        for key in ("states_explored", "violation_depth"):
            if isinstance(res.get(key), int) and not isinstance(res.get(key), bool):
                out[key] = res[key]
        if isinstance(res.get("detail"), str):
            out["detail"] = domain_tv.printable(res["detail"][:500])
        if res["status"] == "VIOLATION":
            w = _sanitize_witness(res.get("witness"), out.get("violation_depth"))
            if isinstance(w, str):
                conn.send(("crash", f"reference.evaluate returned an invalid witness: {w}"))
                return
            if w is not None:
                out["witness"] = w
        conn.send(("status", out))
    except MemoryError:
        reserve = None
        try:
            conn.send(("budget", f"memory limit {memory_mb} MiB exceeded"))
        except BaseException:
            pass
    except BaseException as e:  # reference.py is untrusted code: report, never propagate
        reserve = None
        try:
            conn.send(("crash", f"reference raised {_describe_exc(e)}"[:500]))
        except BaseException:
            pass
    finally:
        del reserve
        try:
            conn.close()
        except BaseException:
            pass


def _load_module_from_source(src: str, mod_name: str, *, enforce_audit: bool = False):
    with _tracked_tempdir("xiryu-domain-ref-") as td:
        sp = Path(td) / "reference_snapshot.py"
        sp.write_text(src, encoding="utf-8")
        sp.chmod(0o444)
        audit_dirs = (str(Path(td).resolve()),) if enforce_audit else None
        return _load_module(sp, mod_name, audit_dirs=audit_dirs, enforce_audit=enforce_audit)


def _self_vm_size_kb() -> int | None:
    """Return current process virtual address space size in KiB from /proc/self/status, or None."""
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmSize:"):
                parts = line.split()
                if len(parts) >= 2:
                    return int(parts[1])
    except (OSError, ValueError):
        pass
    return None


def _start_reference_budgeted(
    snapshot: DomainSnapshot,
    text: str,
    timeout_s: float = DEFAULT_REFERENCE_TIMEOUT_S,
    memory_mb: int | None = DEFAULT_REFERENCE_MEMORY_MB,
    func: str = "evaluate",
) -> tuple[Any, Any, float, float, int | None, str, str]:
    """Start `_reference_child` in a forked/spawned process and return a handle for `_finish_reference_budgeted`."""
    if func not in ("evaluate", "semantics"):
        raise XiryuError(f"unknown reference entry point {func!r}")
    if timeout_s is None or timeout_s <= 0:
        raise XiryuError("--reference-timeout must be a positive number of seconds")
    if memory_mb is not None and memory_mb <= 0:
        raise XiryuError("--reference-memory must be a positive number of MiB")
    methods = mp.get_all_start_methods()
    use_spawn = (
        memory_mb is not None
        and memory_mb > 0
        and "spawn" in methods
        and (vm_kb := _self_vm_size_kb()) is not None
        and vm_kb * 1024 >= int(memory_mb) * 1024 * 1024 // 2
    )
    start_method = "spawn" if use_spawn else ("fork" if "fork" in methods else "spawn")
    ctx = mp.get_context(start_method)
    t0 = time.monotonic()
    proc = None
    parent_conn = None
    pconn_fd = -1
    ref_dir = ""
    try:
        ref_dir = _mkdtemp_tracked("xiryu-domain-ref-")
        ref_file = Path(ref_dir) / "reference_snapshot.py"
        ref_file.write_text(snapshot.ref_src, encoding="utf-8")
        ref_file.chmod(0o444)

        parent_conn, child_conn = ctx.Pipe(duplex=False)
        # A forked child must also close the parent's end of its own pipe, or a child whose
        # parent died blocks forever writing a large payload (it holds the read end itself).
        inherited_fds = (
            tuple(_ACTIVE_PARENT_PIPE_FDS) + (parent_conn.fileno(),) if start_method == "fork" else ()
        )
        proc = ctx.Process(
            target=_reference_child,
            args=(
                child_conn,
                snapshot.ref_src,
                text,
                memory_mb,
                func,
                bool(getattr(snapshot, "from_cache", False)),
                inherited_fds,
                str(ref_file),
            ),
            daemon=True,
        )
        with _termination_blocked():
            proc.start()
            _ACTIVE_REF_HANDLES.add((proc, parent_conn))
            try:
                pconn_fd = parent_conn.fileno()
            except Exception:
                pconn_fd = -1
            if pconn_fd >= 0:
                _ACTIVE_PARENT_PIPE_FDS.add(pconn_fd)
        child_conn.close()
        return proc, parent_conn, t0, timeout_s, memory_mb, func, ref_dir
    except (XiryuError, KeyboardInterrupt, _TerminationSignal):
        if parent_conn is not None:
            if pconn_fd >= 0:
                _ACTIVE_PARENT_PIPE_FDS.discard(pconn_fd)
            parent_conn.close()
        if ref_dir:
            _ACTIVE_TEMP_DIRS.discard(ref_dir)
            shutil.rmtree(ref_dir, ignore_errors=True)
        raise
    except Exception as e:
        if proc is not None:
            _ACTIVE_REF_HANDLES.discard((proc, parent_conn))
        try:
            if proc is not None and proc.is_alive():
                proc.kill()
                proc.join(5)
        except Exception:
            pass
        if parent_conn is not None:
            if pconn_fd >= 0:
                _ACTIVE_PARENT_PIPE_FDS.discard(pconn_fd)
            parent_conn.close()
        if ref_dir:
            _ACTIVE_TEMP_DIRS.discard(ref_dir)
            shutil.rmtree(ref_dir, ignore_errors=True)
        raise XiryuError(f"cannot run the independent reference cross-check: {_describe_exc(e)}") from None


def _finish_reference_budgeted(
    handle: tuple[Any, Any, float, float, int | None, str, str],
    cancel: bool = False,
) -> tuple[str, Any, float]:
    """Wait for a started reference child up to its remaining budget, or kill it if `cancel=True`."""
    proc, parent_conn, t0, timeout_s, memory_mb, func, ref_dir = (
        handle if len(handle) == 7 else (*handle, "")
    )
    try:
        if cancel:
            return "budget", "cancelled", time.monotonic() - t0
        remaining = max(0.0, timeout_s - (time.monotonic() - t0))
        if not parent_conn.poll(remaining):
            return "budget", f"wall-clock limit {timeout_s:g}s exceeded", time.monotonic() - t0
        try:
            kind, payload = parent_conn.recv()
        except (EOFError, OSError):
            proc.join(5)
            code = proc.exitcode
            if code not in (0, None) and memory_mb:
                return (
                    "budget",
                    f"reference process died without a result under the {memory_mb} MiB memory limit "
                    f"(exit code {code}; presumed memory exhaustion)",
                    time.monotonic() - t0,
                )
            return "crash", f"reference process died without a result (exit code {code})", time.monotonic() - t0
        allowed = ("status", "budget", "crash") + (("semantics", "absent") if func == "semantics" else ())
        if kind not in allowed:
            return "crash", f"reference process sent an unexpected message {kind!r}", time.monotonic() - t0
        proc.join(5)
        if kind in ("crash", "budget", "absent") and isinstance(payload, str):
            payload = domain_tv.printable(payload)
        return kind, payload, time.monotonic() - t0
    except (XiryuError, KeyboardInterrupt, _TerminationSignal):
        raise
    except Exception as e:  # OSError on fork/pipe, UnpicklingError on recv, ...
        raise XiryuError(f"cannot run the independent reference cross-check: {_describe_exc(e)}") from None
    finally:
        # Kill first, untrack after: a signal in between must still find the child.
        try:
            pfd = parent_conn.fileno() if parent_conn is not None else -1
        except Exception:
            pfd = -1
        try:
            if proc is not None and proc.is_alive():
                pid = getattr(proc, "pid", None)
                killed = False
                if isinstance(pid, int) and pid > 0:
                    try:
                        os.killpg(pid, signal.SIGKILL)
                        killed = True
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                if not killed:
                    proc.kill()
                proc.join(5)
        except Exception:
            pass
        _ACTIVE_REF_HANDLES.discard((proc, parent_conn))
        if pfd >= 0:
            _ACTIVE_PARENT_PIPE_FDS.discard(pfd)
        if parent_conn is not None:
            parent_conn.close()
        if ref_dir:
            _ACTIVE_TEMP_DIRS.discard(ref_dir)
            shutil.rmtree(ref_dir, ignore_errors=True)


def run_reference_budgeted(
    snapshot: DomainSnapshot,
    text: str,
    timeout_s: float = DEFAULT_REFERENCE_TIMEOUT_S,
    memory_mb: int | None = DEFAULT_REFERENCE_MEMORY_MB,
    func: str = "evaluate",
) -> tuple[str, Any, float]:
    """Evaluate `text` with the snapshot's reference under a wall-clock + memory budget.

    The budget is enforced by the engine on a child process (it does not depend on
    reference.py cooperating). Returns (kind, payload, seconds) where kind is
    "status" (payload: oracle dict, incl. SPEC ERROR), "budget" (payload: reason) or
    "crash" (payload: message); for `func="semantics"` also "semantics" (payload: JSON text)
    and "absent". Never raises for anything the child does; failures to start the child
    (e.g. OSError: EAGAIN) raise XiryuError.
    """
    return _finish_reference_budgeted(
        _start_reference_budgeted(snapshot, text, timeout_s=timeout_s, memory_mb=memory_mb, func=func)
    )


_REAL_RUN_REFERENCE_BUDGETED = run_reference_budgeted


def _trace_depth(res: VerifyResult) -> int | None:
    """Depth of the pipeline's counterexample when it is the shallowest one (bmc / induction)."""
    if res.trace and res.mode in ("bmc", "induction") and res.loop_start is None:
        return len(res.trace) - 1
    return None


def _cross_check(
    name: str,
    spec_path: Path,
    pipe_status: str,
    pipe_res: VerifyResult | None,
    pipe_err: XrySpecError | None,
    ref_outcome: tuple[str, Any, float],
) -> DomainVerifyResult:
    """Combine verdict A (pipeline) and verdict B (reference) for one spec.

    Rules (documented in docs/domain-dsl.en.md "Per-instance cross-check"):
    - reference crash / invalid result      -> XiryuError (exit 2), translator verdict NOT shown
    - reference over budget                 -> not decided here. `_verify_one_spec` never passes a
      budget outcome to this function: it calls `_tv_only_result` instead (the verdict only with a
      passing TV, otherwise no verdict, exit 2). A budget outcome given directly (unit tests only)
      yields a non-verdict INCONCLUSIVE placeholder (phase "reference_budget"), never a verdict.
    - `_judge_one(reference, pipeline)` ok  -> the pipeline's verdict, detail notes the agreement
      (both SPEC ERROR -> XrySpecError, exit 2); for VIOLATION in bmc/induction mode the pipeline's
      shallowest violating step must equal the reference's `violation_depth`
    - otherwise                             -> DomainMismatchError (exit 2)
    """
    kind, payload, _secs = ref_outcome
    pipe_desc = pipe_status
    if pipe_res is not None and pipe_res.detail:
        pipe_desc += f" ({pipe_res.detail})"
    elif pipe_err is not None:
        pipe_desc += f" ({' '.join(str(pipe_err).split())})"
    if kind == "crash":
        raise XiryuError(
            f"domain '{name}': independent reference failed on {domain_tv.printable(str(spec_path))} ({payload}); "
            f"refusing to report the translator pipeline verdict ({pipe_status}) unconfirmed"
        )
    if kind == "budget":
        return DomainVerifyResult(
            status="INCONCLUSIVE",
            mode=pipe_res.mode if pipe_res is not None else "bmc",
            phase="reference_budget",
            detail=(
                f"independent reference could not confirm within its budget ({payload}); "
                f"translator pipeline said {pipe_desc}; not reported as a verdict "
                f"(raise --reference-timeout / --reference-memory to retry)"
            ),
        )
    oracle = payload
    ok, why = _judge_one(oracle, pipe_status)
    ref_status = oracle["status"]
    ref_desc = ref_status
    if oracle.get("detail"):
        ref_desc += f" ({' '.join(str(oracle['detail']).split())})"
    elif "violation_depth" in oracle:
        ref_desc += f" (at step {oracle['violation_depth']})"
    if not ok:
        raise DomainMismatchError(
            f"DOMAIN MISMATCH: translator pipeline={pipe_desc}, reference={ref_desc} "
            f"on {domain_tv.printable(str(spec_path))} (domain '{name}'); no verdict is reported because the two independent "
            f"implementations of spec.md disagree on this input (translator.py and/or reference.py is wrong)"
        )
    note = f"cross-checked by independent reference: {ref_status}"
    if pipe_status == "VIOLATION":
        assert pipe_res is not None
        pipe_depth = _trace_depth(pipe_res)
        ref_depth = oracle.get("violation_depth")
        if pipe_depth is not None and isinstance(ref_depth, int):
            if pipe_depth != ref_depth:
                raise DomainMismatchError(
                    f"DOMAIN MISMATCH: translator pipeline=VIOLATION at step {pipe_depth}, "
                    f"reference=VIOLATION at step {ref_depth} (shallowest violating step differs) "
                    f"on {domain_tv.printable(str(spec_path))} (domain '{name}'); no verdict is reported because the two "
                    f"independent implementations of spec.md disagree on this input"
                )
            note += f" at step {ref_depth} (shallowest violating step agrees)"
        elif pipe_depth is None:
            note += " (violation step not compared: the pipeline trace is not a shortest trace in this mode)"
        else:
            note += " (violation step not compared: reference returned no violation_depth)"
    if "states_explored" in oracle:
        note += f" ({oracle['states_explored']} states explored)"
    if pipe_status == "INCONCLUSIVE":
        note += ", INCONCLUSIVE allowed by reference"
    if pipe_status == "SPEC ERROR":
        assert pipe_err is not None
        ref_msg = " ".join(str(oracle.get("detail", "")).split())
        raise XrySpecError(f"{pipe_err}; {note}" + (f" ({ref_msg})" if ref_msg else ""))
    assert pipe_res is not None
    return DomainVerifyResult(
        status=pipe_res.status,
        mode=pipe_res.mode,
        phase=pipe_res.phase,
        trace=None,
        loop_start=None,
        detail=(f"{pipe_res.detail}; {note}" if pipe_res.detail else note),
        translator_trace=pipe_res.trace,
        translator_loop_start=pipe_res.loop_start,
        reference_witness=oracle.get("witness") if pipe_status == "VIOLATION" else None,
    )


REFERENCE_WITNESS_TITLE = "Counterexample from the independent reference (domain terms):"
TRANSLATOR_TRACE_TITLE = "Translator-level .xry trace (NOT independently confirmed):"


TV_REPLAY_TITLE = (
    "Counterexample (translator .xry trace, replayed step by step against the independent "
    "semantics; domain terms):"
)


def _format_domain_spec_error(spec_path: Path, msg: str) -> str:
    """Attach `<spec_path>:<line>:` to domain parse/validation errors when line info is present."""
    clean = domain_tv.printable(" ".join(str(msg).split()))
    safe_path = domain_tv.printable(str(spec_path))
    m = re.match(r"^(?:[A-Za-z_][A-Za-z0-9_-]*\s+)?line\s+(\d+)\s*:\s*(.*)$", clean)
    if m:
        return f"{safe_path}:{m.group(1)}: {m.group(2)}"
    return f"{safe_path}: {clean}"


def format_reference_witness(witness: list[dict], title: str = REFERENCE_WITNESS_TITLE) -> str:
    lines = [title]
    for i, step in enumerate(witness):
        n = step.get("step", i)
        parts: list[str] = []
        if step.get("transition") is not None:
            via = f"--{step['transition']}"
            if step.get("user") is not None and step.get("role") is not None:
                via += f" by {step['user']} ({step['role']})"
            elif step.get("user") is not None:
                via += f" by {step['user']}"
            elif step.get("role") is not None:
                via += f" by {step['role']}"
            parts.append(via + "-->")
        for k, v in step.items():
            if k in ("step", "transition", "role", "user"):
                continue
            if isinstance(v, list):
                v = "{" + ", ".join(str(x) for x in v) + "}"
            elif isinstance(v, dict):
                v = "{" + ", ".join(f"{a}={b}" for a, b in v.items()) + "}"
            parts.append(f"{k}={v}")
        lines.append(f"  Step {n}: " + " ".join(parts))
    return "\n".join(lines)


# `[xiryu] Assurance: <level> (<explanation>)`, printed for every domain result right after the
# Result line. <level> is machine-greppable; exit codes do not depend on it.
ASSURANCE_LINES = {
    "tv+reference": "translator+semantics+evaluate (translator, semantics() and evaluate() agree on this spec)",
    "reference": (
        "translator+evaluate (translator pipeline and evaluate() agree on this spec; "
        "translation validation not applied)"
    ),
    "tv": (
        "translator+semantics (translator and semantics() only: 2 independent implementations agree on this "
        "spec; the explicit reference evaluate() was not run to completion on it, so a mistake shared by "
        "translator.py and semantics() would not be caught)"
    ),
    "none": "none (not a verdict)",
}
# Suffix of the Result line of a translation-validation-only verdict.
TV_ONLY_RESULT_SUFFIX = " (2-implementation agreement; explicit reference skipped)"


def print_domain_check_result(res: VerifyResult, verbose: bool = False) -> int:
    """Print a cross-checked domain result; return its exit code.

    By default prints only the Result, Assurance, confirmed reference witness (domain terms),
    and Detail lines. The unconfirmed translator `.xry` trace is shown only when `verbose=True`.
    """
    is_domain = isinstance(res, DomainVerifyResult)
    suffix = TV_ONLY_RESULT_SUFFIX if is_domain and res.assurance == "tv" else ""
    print(f"[xiryu] Result: {res.status}{suffix}")
    if is_domain:
        print(f"[xiryu] Assurance: {ASSURANCE_LINES.get(res.assurance, res.assurance)}")
    if isinstance(res, DomainVerifyResult):
        if res.reference_witness:
            print(format_reference_witness(res.reference_witness, res.witness_title or REFERENCE_WITNESS_TITLE))
        if verbose and res.translator_trace:
            print(runner.format_trace(res.translator_trace, res.translator_loop_start, TRANSLATOR_TRACE_TITLE))
    elif verbose and res.trace:  # not produced by the cross-check (e.g. REJECTED passthrough has no trace)
        print(runner.format_trace(res.trace, res.loop_start, TRANSLATOR_TRACE_TITLE))
    if res.detail:
        print(f"[xiryu] Detail: {res.detail}")
    return runner.CHECK_EXIT_CODES[res.status]


# ---------------------------------------------------------------------------
# Per-instance 1-step translation validation (TV), see domain_tv.py.
#
# Policy (docs/domain-dsl.en.md section 3):
# - TV FAIL (a SAT obligation or a broken correspondence) -> DOMAIN MISMATCH (exit 2), whatever
#   the explicit reference says (its outcome is appended to the message for diagnosis).
# - TV PASS -> the explicit reference still runs under its budget; if it answers, both must agree
#   (`_cross_check`); if it is over budget, the pipeline verdict is reported on the strength of TV
#   (Result line suffix TV_ONLY_RESULT_SUFFIX, `[xiryu] Assurance: translator+semantics`), unless
#   --require-reference is given or the spec is outside the gate's size envelope (then a
#   non-verdict INCONCLUSIVE, exit 3).
# - TV NOT_APPLICABLE / ERROR -> a verdict only if the explicit reference agrees within its
#   budget; over budget -> no verdict (exit 2).
# ---------------------------------------------------------------------------


def _eval_tv_from_sem_outcome(
    spec: Any,
    sem_outcome: tuple[str, Any, float],
    t0: float,
) -> domain_tv.TVResult:
    kind, payload, _secs = sem_outcome
    if kind == "absent":
        return domain_tv.TVResult(domain_tv.TV_NOT_APPLICABLE, f"TV not applicable: {payload}")
    if kind in ("budget", "crash"):
        return domain_tv.TVResult(domain_tv.TV_ERROR, f"reference.semantics failed ({payload})")
    if kind == "status":
        detail = " ".join(str(payload.get("detail", "")).split()) if isinstance(payload, dict) else ""
        return domain_tv.TVResult(
            domain_tv.TV_FAIL,
            "the independent semantics rejects the spec (SPEC ERROR"
            + (f": {detail}" if detail else "")
            + ") but the translator lowered it to a valid .xry",
        )
    try:
        sem = domain_tv.parse_semantics(json.loads(payload))
    except (domain_tv.SemanticsError, ValueError, TypeError, RecursionError) as e:
        return domain_tv.TVResult(domain_tv.TV_ERROR, f"reference.semantics returned invalid semantics ({_describe_exc(e)})")
    try:
        res = domain_tv.validate_translation(sem, spec)
    except (XiryuError, ValueError, KeyError, RecursionError) as e:
        return domain_tv.TVResult(domain_tv.TV_ERROR, f"translation validation could not run ({_describe_exc(e)})", semantics=sem)
    res.seconds = time.monotonic() - t0
    return res


def run_translation_validation(
    snapshot: DomainSnapshot,
    text: str,
    xry_text: str,
    timeout_s: float = DEFAULT_REFERENCE_TIMEOUT_S,
    memory_mb: int | None = DEFAULT_REFERENCE_MEMORY_MB,
) -> domain_tv.TVResult:
    """Obtain the reference's symbolic semantics (budgeted child process, plain JSON data) and
    validate the translator's `.xry` against it, obligation by obligation (kernel-certified).

    Never returns PASS unless every obligation's UNSAT was accepted by xiryu-kernel. Failures to
    start the child raise XiryuError (as for the explicit reference)."""
    t0 = time.monotonic()
    try:
        spec = runner._parse(xry_text)
    except XrySpecError as e:
        return domain_tv.TVResult(domain_tv.TV_NOT_APPLICABLE, f"the .xry does not parse ({e})")
    sem_outcome = run_reference_budgeted(
        snapshot, text, timeout_s=timeout_s, memory_mb=memory_mb, func="semantics"
    )
    return _eval_tv_from_sem_outcome(spec, sem_outcome, t0)


def _tv_note(tv: domain_tv.TVResult) -> str:
    if tv.status == domain_tv.TV_PASS:
        return f"1-step translation validated (DRAT-certified; {tv.summary()})"
    label = "not applicable" if tv.status == domain_tv.TV_NOT_APPLICABLE else "error"
    return f"translation validation not applied ({label}: {tv.reason}); assurance: explicit reference cross-check only"


def _reference_summary_for_mismatch(
    name: str,
    spec_path: Path,
    pipe_status: str,
    pipe_res: VerifyResult | None,
    pipe_err: XrySpecError | None,
    ref_outcome: tuple[str, Any, float],
) -> str:
    """What the explicit reference said, for the message of a TV DOMAIN MISMATCH."""
    kind, payload, _ = ref_outcome
    if kind == "budget":
        return f"explicit reference: over budget ({payload})"
    if kind == "crash":
        return f"explicit reference: failed ({payload})"
    try:
        _cross_check(name, spec_path, pipe_status, pipe_res, pipe_err, ref_outcome)
    except DomainMismatchError as e:
        return f"explicit reference cross-check also disagrees: {e}"
    except (XiryuError, XrySpecError) as e:
        return f"explicit reference cross-check: {' '.join(str(e).split())}"
    return (
        f"the explicit reference happens to agree with the translator pipeline's verdict on this spec "
        f"({pipe_status}), but the lowered transition system is not the spec's"
    )


def _finalize_spec_verdict(
    snapshot: DomainSnapshot,
    spec_path: Path,
    xry_text: str | None,
    pipe_res: VerifyResult | None,
    pipe_err: XrySpecError | None,
    tv: domain_tv.TVResult,
    ref_outcome: tuple[str, Any, float],
    emit_xry: Path | None,
    require_reference: bool,
) -> VerifyResult:
    name = snapshot.name
    if pipe_res is not None and pipe_res.status == "REJECTED":
        return pipe_res
    pipe_status = pipe_res.status if pipe_res is not None else "SPEC ERROR"
    if snapshot.tv_required and pipe_res is not None and tv.status == domain_tv.TV_NOT_APPLICABLE:
        # domain.json declares TV required: a translation that escapes it (e.g. by declaring an
        # auxiliary state variable) is refused, never silently cross-checked by the BFS alone.
        raise DomainMismatchError(
            f"DOMAIN MISMATCH: translation validation is required for domain '{name}' (domain.json) but "
            f"is not applicable on {domain_tv.printable(str(spec_path))} ({tv.reason}); no verdict is reported"
        )
    if snapshot.tv_required and pipe_res is not None and tv.status == domain_tv.TV_ERROR:
        raise XiryuError(
            f"domain '{name}': no verdict for {domain_tv.printable(str(spec_path))}: translation validation is required (domain.json) "
            f"but did not run to completion ({tv.reason}); translator pipeline said {pipe_status}"
        )
    if tv.status == domain_tv.TV_FAIL:
        ref_note = _reference_summary_for_mismatch(name, spec_path, pipe_status, pipe_res, pipe_err, ref_outcome)
        raise DomainMismatchError(
            f"DOMAIN MISMATCH: 1-step translation validation failed on {domain_tv.printable(str(spec_path))} (domain '{name}'): "
            f"{tv.reason}; no verdict is reported because the translator's .xry does not mean the spec "
            f"(per the independently parsed semantics); {ref_note}"
        )
    if ref_outcome[0] == "budget":
        res = _tv_only_result(name, spec_path, pipe_res, pipe_status, tv, ref_outcome, snapshot, require_reference)
    else:
        res = _cross_check(name, spec_path, pipe_status, pipe_res, pipe_err, ref_outcome)
        res.detail = f"{res.detail}; {_tv_note(tv)}"
        res.tv_status = tv.status
        res.assurance = "tv+reference" if tv.status == domain_tv.TV_PASS else "reference"
    if emit_xry is not None and res.phase != "reference_budget" and isinstance(xry_text, str):
        # Written only after the two implementations agreed. The file carries only the
        # translator's word: the kernel certifies this .xry, not that it means the .aflow.
        try:
            emit_xry.write_bytes(xry_text.encode("utf-8"))
        except OSError as e:
            raise XiryuError(f"cannot write --emit-xry {emit_xry}: {e.strerror or e}") from e
    return res


def _verify_one_spec(
    snapshot: DomainSnapshot,
    spec_path: Path,
    emit_xry: Path | None,
    auto_steps: int | None,
    reference_timeout: float,
    reference_memory_mb: int | None,
    require_reference: bool = False,
) -> VerifyResult:
    name = snapshot.name
    trans_mod = snapshot.trans_mod
    text = _read_input(spec_path)
    pipe_res: VerifyResult | None = None
    pipe_err: XrySpecError | None = None
    xry_text: Any = None
    try:
        if getattr(snapshot, "from_cache", False):
            with _audit_domain_scope((), enforce=True):
                xry_text = trans_mod.translate(text)
        else:
            xry_text = trans_mod.translate(text)
    except ValueError as e:
        pipe_err = XrySpecError(_format_domain_spec_error(spec_path, str(e)))
    except BaseException as e:  # incl. SystemExit / KeyboardInterrupt raised by translator.py
        raise XiryuError(
            f"domain translator '{name}' failed unexpectedly ({_describe_exc(e)})"
        ) from None
    if pipe_err is None:
        if not isinstance(xry_text, str):
            raise XiryuError(
                f"domain translator '{name}' returned {type(xry_text).__name__}, expected str"
            )
        try:
            pipe_res = runner.verify_text(xry_text, auto_steps=auto_steps)
        except XrySpecError as e:
            pipe_err = e
    if pipe_res is not None and pipe_res.status == "REJECTED":
        # The kernel rejected the solver's certificate: an infrastructure failure, never a
        # verdict (exit 4). Nothing to cross-check; --emit-xry is not written.
        return pipe_res
    if pipe_res is not None:
        # semantics() is a cheap 1-step construction: it gets at least the default budget, so a
        # small --reference-timeout (meant for the explicit BFS) does not starve it.
        tv = run_translation_validation(
            snapshot,
            text,
            xry_text,
            timeout_s=max(reference_timeout, DEFAULT_REFERENCE_TIMEOUT_S),
            memory_mb=reference_memory_mb,
        )
    else:
        tv = domain_tv.TVResult(domain_tv.TV_NOT_APPLICABLE, "the translator produced no valid .xry")
    ref_outcome = run_reference_budgeted(
        snapshot, text, timeout_s=reference_timeout, memory_mb=reference_memory_mb
    )
    return _finalize_spec_verdict(
        snapshot, spec_path, xry_text, pipe_res, pipe_err, tv, ref_outcome, emit_xry, require_reference
    )


def _tv_only_result(
    name: str,
    spec_path: Path,
    pipe_res: VerifyResult | None,
    pipe_status: str,
    tv: domain_tv.TVResult,
    ref_outcome: tuple[str, Any, float],
    snapshot: DomainSnapshot | None = None,
    require_reference: bool = False,
) -> DomainVerifyResult:
    """The explicit reference is over budget: report the pipeline verdict only if TV passed, the
    spec is inside the gate's size envelope and --require-reference was not given (those two give
    a non-verdict INCONCLUSIVE, exit 3)."""
    budget_msg = ref_outcome[1]
    if tv.status != domain_tv.TV_PASS or pipe_res is None:
        what = "not applicable" if tv.status == domain_tv.TV_NOT_APPLICABLE else "did not run to completion"
        raise XiryuError(
            f"domain '{name}': no verdict for {domain_tv.printable(str(spec_path))}: translation validation {what} ({tv.reason}) "
            f"and the independent reference could not confirm within its budget ({budget_msg}); "
            f"translator pipeline said {pipe_status} (raise --reference-timeout / --reference-memory to retry)"
        )

    def no_verdict(why: str) -> DomainVerifyResult:
        return DomainVerifyResult(
            status="INCONCLUSIVE",
            mode=pipe_res.mode,
            phase="reference_budget",
            detail=(
                f"{why}; the explicit reference evaluate() could not confirm within its budget ({budget_msg}); "
                f"translator pipeline said {pipe_status} and 1-step translation validation passed ({tv.summary()}), "
                f"but that is not reported as a verdict (raise --reference-timeout / --reference-memory to retry)"
            ),
            assurance="none",
            tv_status=tv.status,
        )

    if require_reference:
        return no_verdict("--require-reference: a verdict needs the explicit reference")
    envelope = snapshot.size_envelope if snapshot is not None else None
    if envelope is None:
        return no_verdict("no size envelope from the acceptance gate")
    metrics = domain_tv.size_metrics(tv.semantics)
    beyond = [f"{k} {metrics[k]} > {envelope.get(k, 0)}" for k in domain_tv.COVERAGE_KEYS if metrics[k] > envelope.get(k, 0)]
    if beyond:
        return no_verdict(
            "the spec is larger than the sizes the acceptance gate exercised (domain.json coverage: "
            + ", ".join(beyond) + ")"
        )
    note = (
        "1-step translation validated (DRAT-certified); explicit reference skipped (over budget)"
        f" [{tv.summary()}; reference budget: {budget_msg}]"
    )
    witness = None
    if pipe_res.status == "VIOLATION":
        if not pipe_res.trace or pipe_res.loop_start is not None or pipe_res.mode != "bmc":
            raise XiryuError(f"domain '{name}': no verdict for {domain_tv.printable(str(spec_path))}: the pipeline gave no bmc trace to confirm")
        try:
            witness = domain_tv.replay_trace(tv.semantics, pipe_res.trace)
        except (ValueError, KeyError) as e:
            raise XiryuError(
                f"domain '{name}': no verdict for {domain_tv.printable(str(spec_path))}: the translator's counterexample does not replay "
                f"against the independent semantics ({e}) although translation validation passed; refusing"
            ) from None
        note += f"; counterexample replayed against the independent semantics (violation at step {len(witness) - 1})"
    return DomainVerifyResult(
        status=pipe_res.status,
        mode=pipe_res.mode,
        phase=pipe_res.phase,
        trace=None,
        loop_start=None,
        detail=(f"{pipe_res.detail}; {note}" if pipe_res.detail else note),
        translator_trace=None,
        translator_loop_start=None,
        reference_witness=witness,
        witness_title=TV_REPLAY_TITLE if witness is not None else None,
        assurance="tv",
        tv_status=tv.status,
    )


def _spawn_fork_task(fn, *args) -> tuple[int, int, str]:
    """Run `fn(*args)` in a forked child process (own session/pgid, clean FDs, TMPDIR); return `(pid, read_fd, tmp_dir)`."""
    sys.stdout.flush()
    sys.stderr.flush()
    tmp_dir = _mkdtemp_tracked("xiryu-phase-")
    r_fd, w_fd = os.pipe()
    fds_to_close = tuple(_ACTIVE_PARENT_PIPE_FDS)
    blocked = _termination_blocked()
    blocked.__enter__()
    try:
        pid = os.fork()
    except BaseException:
        blocked.__exit__(None, None, None)
        _ACTIVE_TEMP_DIRS.discard(tmp_dir)
        os.close(r_fd)
        os.close(w_fd)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    if pid == 0:
        exit_code = 1
        try:
            _reset_child_signals()
            try:
                os.setsid()
            except OSError:
                pass
            _close_inherited_fds((w_fd,), (r_fd,) + fds_to_close)
            _ACTIVE_PARENT_PIPE_FDS.clear()
            _ACTIVE_FORK_TASKS.clear()
            _ACTIVE_REF_HANDLES.clear()
            _ACTIVE_GATE_POOLS.clear()
            _ACTIVE_TEMP_DIRS.clear()
            _redirect_stdio_to_devnull((w_fd,))
            os.environ["TMPDIR"] = tmp_dir
            tempfile.tempdir = tmp_dir
            try:
                val = fn(*args)
                payload = pickle.dumps(("ok", val))
            except BaseException as e:
                try:
                    payload = pickle.dumps(("err", e))
                except BaseException:
                    payload = pickle.dumps(("err", XiryuError(f"verification child failed: {_describe_exc(e)}")))
            view = memoryview(payload)
            sent = 0
            while sent < len(view):
                sent += os.write(w_fd, view[sent:])
            os.close(w_fd)
            exit_code = 0
        except BaseException:
            exit_code = 1
        finally:
            os._exit(exit_code)
    try:
        os.close(w_fd)
        task = (pid, r_fd, tmp_dir)
        _ACTIVE_PARENT_PIPE_FDS.add(r_fd)
        _ACTIVE_FORK_TASKS.add(task)
    finally:
        blocked.__exit__(None, None, None)
    return task


def _collect_fork_task(pid: int, r_fd: int, tmp_dir: str, *, timeout_s: float | None = None) -> Any:
    """Read result from `(pid, r_fd)`, wait on `pid`, remove `tmp_dir`, and return or re-raise."""
    if pid <= 0 or r_fd < 0:
        raise XiryuError("internal error: invalid verification child task handle")
    chunks: list[bytes] = []
    status = 0
    timed_out = False
    deadline = (time.monotonic() + timeout_s) if timeout_s is not None else None
    try:
        while True:
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    timed_out = True
                    break
                rlist, _, _ = select.select([r_fd], [], [], rem)
                if not rlist:
                    timed_out = True
                    break
            chunk = os.read(r_fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        if timed_out:
            _kill_fork_task(pid, r_fd, tmp_dir)
        else:
            _ACTIVE_FORK_TASKS.discard((pid, r_fd, tmp_dir))
            _ACTIVE_PARENT_PIPE_FDS.discard(r_fd)
            if r_fd >= 0:
                try:
                    os.close(r_fd)
                except OSError:
                    pass
            if pid > 0:
                try:
                    _, status = os.waitpid(pid, 0)
                except ChildProcessError:
                    pass
            if tmp_dir:
                _ACTIVE_TEMP_DIRS.discard(tmp_dir)
                shutil.rmtree(tmp_dir, ignore_errors=True)
    if timed_out:
        raise XiryuError(f"verification child timed out after {timeout_s:g}s")
    if not chunks:
        raise XiryuError(f"verification child exited without a result (status {status})")
    tag, val = pickle.loads(b"".join(chunks))
    if tag == "err":
        raise val
    return val


def _kill_fork_task(pid: int, r_fd: int, tmp_dir: str) -> None:
    # Kill first, untrack after: a signal in between must still find the child.
    if pid > 0:
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
    _ACTIVE_FORK_TASKS.discard((pid, r_fd, tmp_dir))
    if r_fd >= 0:
        _ACTIVE_PARENT_PIPE_FDS.discard(r_fd)
        try:
            os.close(r_fd)
        except OSError:
            pass
    if tmp_dir:
        _ACTIVE_TEMP_DIRS.discard(tmp_dir)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _tv_validate_child(sem: dict, spec: Any) -> tuple[str, str, list, float]:
    res = domain_tv.validate_translation(sem, spec)
    return res.status, res.reason, res.obligations, res.seconds


def _take_task_result(
    task_tuple: tuple[int, int, str] | None,
    slot_key: tuple[int, str],
    precollected: dict[tuple[int, str], tuple[str, Any]],
) -> Any:
    if slot_key in precollected:
        tag, val = precollected.pop(slot_key)
        if tag == "err":
            raise val
        return val
    if task_tuple is None or task_tuple[0] <= 0 or task_tuple[1] < 0:
        raise XiryuError(f"missing verification child task handle for {slot_key[1]}")
    return _collect_fork_task(*task_tuple)


def _verify_bmc_phases_collect(
    entry_idx: int,
    entry: dict[str, Any],
    precollected: dict[tuple[int, str], tuple[str, Any]],
) -> VerifyResult:
    """Collect forked `bmc` phase tasks in exact order (sanity, then step 0..steps)."""
    spec = entry["spec"]
    sanity_task = entry["sanity_task"]
    entry["sanity_task"] = None
    phase_tasks: list[tuple[str, tuple[int, int, str] | None]] = entry["phase_tasks"]

    def kill_remaining(start_idx: int = 0) -> None:
        for i in range(start_idx, len(phase_tasks)):
            pname, task = phase_tasks[i]
            if task is not None:
                _kill_fork_task(*task)
                phase_tasks[i] = (pname, None)

    sanity_status, _, _, sanity_detail = _take_task_result(sanity_task, (entry_idx, "sanity"), precollected)
    if sanity_status == "REJECTED":
        kill_remaining(0)
        return VerifyResult(status="REJECTED", mode="bmc", phase="sanity", detail=sanity_detail)
    if sanity_status == "UNSAT":
        kill_remaining(0)
        return VerifyResult(
            status="VACUOUS",
            mode="bmc",
            phase="sanity",
            detail=(
                "init + rule constraints are contradictory (no initial state exists; "
                f"kernel-certified: {sanity_detail}), so VERIFIED would be meaningless"
            ),
        )
    for idx, (phase_name, task) in enumerate(phase_tasks):
        phase_tasks[idx] = (phase_name, None)
        skey = (entry_idx, f"phase:{idx}")
        status, trace, loop_start, detail = _take_task_result(task, skey, precollected)
        if status == "UNSAT":
            continue
        kill_remaining(idx + 1)
        if status == "REJECTED":
            return VerifyResult(status="REJECTED", mode="bmc", phase=phase_name, detail=detail)
        return VerifyResult(status="VIOLATION", mode="bmc", phase=phase_name, trace=trace, loop_start=loop_start)
    return VerifyResult(status="VERIFIED", mode="bmc", detail=f"VERIFIED UP TO {spec.steps} STEPS (BMC)")


def _verify_specs_batch_parallel(
    snapshot: DomainSnapshot,
    batch: list[Path],
    emit_xry: Path | None,
    reference_timeout: float,
    reference_memory_mb: int | None,
    require_reference: bool,
) -> list[tuple[Path, VerifyResult | None, Exception | None]]:
    """Verify a batch of domain specs with forked parallel BMC phases, TV, and references (zero threads)."""
    entries: list[dict[str, Any]] = []
    need_tools = False
    n_cpus = _effective_cpu_count()
    eval_concurrent = (reference_timeout >= 5.0 and n_cpus >= 3)
    enforce_purity = bool(getattr(snapshot, "from_cache", False))

    for spec_path in batch:
        entry: dict[str, Any] = {
            "path": spec_path,
            "text": None,
            "xry_text": None,
            "spec": None,
            "pipe_res": None,
            "pipe_err": None,
            "tv": None,
            "eval_handle": None,
            "eval_outcome": None,
            "sem_handle": None,
            "sanity_task": None,
            "phase_tasks": [],
            "pipe_task": None,
            "tv_task": None,
            "sem": None,
            "tv_t0": 0.0,
            "fatal_err": None,
        }
        try:
            text = _read_input(spec_path)
            entry["text"] = text
            try:
                if enforce_purity:
                    with _audit_domain_scope((), enforce=True):
                        xry_text = snapshot.trans_mod.translate(text)
                else:
                    xry_text = snapshot.trans_mod.translate(text)
            except ValueError as e:
                entry["pipe_err"] = XrySpecError(_format_domain_spec_error(spec_path, str(e)))
            except BaseException as e:
                raise XiryuError(
                    f"domain translator '{snapshot.name}' failed unexpectedly ({_describe_exc(e)})"
                ) from None
            if entry["pipe_err"] is None:
                if not isinstance(xry_text, str):
                    raise XiryuError(
                        f"domain translator '{snapshot.name}' returned {type(xry_text).__name__}, expected str"
                    )
                entry["xry_text"] = xry_text
                try:
                    entry["spec"] = runner._parse(xry_text)
                    need_tools = True
                except XrySpecError as e:
                    entry["pipe_err"] = e
        except (KeyboardInterrupt, _TerminationSignal):
            raise
        except (XiryuError, XrySpecError) as exc:
            entry["fatal_err"] = exc
        except BaseException as exc:
            entry["fatal_err"] = XiryuError(
                f"domain '{snapshot.name}' verification of {domain_tv.printable(str(spec_path))} failed: {_describe_exc(exc)}"
            )
        entries.append(entry)

    in_flight: list[tuple[tuple[int, str], tuple[int, int, str]]] = []
    precollected: dict[tuple[int, str], tuple[str, Any]] = {}

    def _clear_slot_ref(skey: tuple[int, str]) -> None:
        e_idx, tag = skey
        e_obj = entries[e_idx]
        if tag == "sanity":
            e_obj["sanity_task"] = None
        elif tag == "pipe":
            e_obj["pipe_task"] = None
        elif tag == "tv":
            e_obj["tv_task"] = None
        elif tag.startswith("phase:"):
            p_i = int(tag.split(":", 1)[1])
            pname = e_obj["phase_tasks"][p_i][0]
            e_obj["phase_tasks"][p_i] = (pname, None)

    def _wait_if_busy(max_conc: int) -> None:
        while len(in_flight) >= max_conc:
            fds = [t[1] for _, t in in_flight]
            readable, _, _ = select.select(fds, [], [])
            ready_fd = readable[0]
            for pos, (skey, task_tuple) in enumerate(in_flight):
                if task_tuple[1] == ready_fd:
                    in_flight.pop(pos)
                    _clear_slot_ref(skey)
                    try:
                        precollected[skey] = ("ok", _collect_fork_task(*task_tuple))
                    except (KeyboardInterrupt, _TerminationSignal):
                        raise
                    except BaseException as exc:
                        precollected[skey] = ("err", exc)
                    break

    def _spawn_throttled(e_idx: int, tag: str, fn, *args, max_conc: int) -> tuple[int, int, str]:
        _wait_if_busy(max_conc)
        t = _spawn_fork_task(fn, *args)
        in_flight.append(((e_idx, tag), t))
        return t

    try:
        if need_tools:
            runner.find_cadical()
            runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")

        # Reserve cores for concurrent reference processes so reference BFS is not starved on low-CPU hosts.
        valid_entries = [e for e in entries if e["fatal_err"] is None]
        reserved_eval = len(valid_entries) if eval_concurrent else 0
        reserved_sem = sum(1 for e in valid_entries if e["spec"] is not None)
        max_fork_conc = max(1, n_cpus - min(n_cpus - 1, reserved_eval + min(2, reserved_sem)))

        active_with_spec: list[tuple[int, dict[str, Any]]] = []
        for idx, entry in enumerate(entries):
            if entry["fatal_err"] is not None:
                continue
            try:
                if eval_concurrent:
                    entry["eval_handle"] = _start_reference_budgeted(
                        snapshot,
                        entry["text"],
                        timeout_s=reference_timeout,
                        memory_mb=reference_memory_mb,
                        func="evaluate",
                    )
                if entry["spec"] is not None:
                    entry["tv_t0"] = time.monotonic()
                    entry["sem_handle"] = _start_reference_budgeted(
                        snapshot,
                        entry["text"],
                        timeout_s=max(reference_timeout, DEFAULT_REFERENCE_TIMEOUT_S),
                        memory_mb=reference_memory_mb,
                        func="semantics",
                    )
                    spec = entry["spec"]
                    if spec.mode == "bmc" and spec.steps >= 2:
                        entry["sanity_task"] = _spawn_throttled(
                            idx, "sanity", runner._solve_and_certify, runner.compiler.sanity_cnf(spec),
                            max_conc=max_fork_conc,
                        )
                        for p_i, (pname, compiled) in enumerate(runner.compiler.iter_phases(spec)):
                            # Placeholder registered before spawn so iter_phases/fork failure cleans prior children.
                            entry["phase_tasks"].append((pname, None))
                            task_t = _spawn_throttled(
                                idx, f"phase:{p_i}", runner._solve_and_certify, compiled,
                                max_conc=max_fork_conc,
                            )
                            entry["phase_tasks"][p_i] = (pname, task_t)
                            del compiled
                    else:
                        entry["pipe_task"] = _spawn_throttled(
                            idx, "pipe", runner.verify_spec, spec,
                            max_conc=max_fork_conc,
                        )
                    active_with_spec.append((idx, entry))
                else:
                    entry["tv"] = domain_tv.TVResult(
                        domain_tv.TV_NOT_APPLICABLE, "the translator produced no valid .xry"
                    )
            except (KeyboardInterrupt, _TerminationSignal):
                raise
            except (XiryuError, XrySpecError) as exc:
                entry["fatal_err"] = exc
            except BaseException as exc:
                entry["fatal_err"] = XiryuError(
                    f"domain '{snapshot.name}' verification of {domain_tv.printable(str(entry['path']))} failed: {_describe_exc(exc)}"
                )

        # Evaluate semantics() and launch/run TV while BMC children execute in parallel.
        parallel_tv = len(active_with_spec) > 1
        for idx, entry in active_with_spec:
            if entry["fatal_err"] is not None:
                continue
            try:
                sem_handle = entry["sem_handle"]
                entry["sem_handle"] = None
                sem_outcome = _finish_reference_budgeted(sem_handle)
                if not parallel_tv:
                    entry["tv"] = _eval_tv_from_sem_outcome(entry["spec"], sem_outcome, entry["tv_t0"])
                else:
                    kind, payload, _ = sem_outcome
                    if kind == "semantics":
                        try:
                            sem = domain_tv.parse_semantics(json.loads(payload))
                            entry["sem"] = sem
                            entry["tv_task"] = _spawn_throttled(
                                idx, "tv", _tv_validate_child, sem, entry["spec"], max_conc=max_fork_conc
                            )
                        except (domain_tv.SemanticsError, ValueError, TypeError, RecursionError) as e:
                            entry["tv"] = domain_tv.TVResult(
                                domain_tv.TV_ERROR,
                                f"reference.semantics returned invalid semantics ({_describe_exc(e)})",
                            )
                    else:
                        entry["tv"] = _eval_tv_from_sem_outcome(entry["spec"], sem_outcome, entry["tv_t0"])
            except (KeyboardInterrupt, _TerminationSignal):
                raise
            except (XiryuError, XrySpecError) as exc:
                entry["fatal_err"] = exc
            except BaseException as exc:
                entry["fatal_err"] = XiryuError(
                    f"domain '{snapshot.name}' verification of {domain_tv.printable(str(entry['path']))} failed: {_describe_exc(exc)}"
                )

        # Collect TV and BMC results (draining `in_flight` refs cleanly).
        for idx, entry in active_with_spec:
            if entry["fatal_err"] is not None:
                continue
            try:
                tv_skey = (idx, "tv")
                if entry["tv_task"] is not None or tv_skey in precollected:
                    tv_task = entry["tv_task"]
                    entry["tv_task"] = None
                    in_flight[:] = [(k, t) for k, t in in_flight if k != tv_skey]
                    try:
                        st, reason, obls, _secs = _take_task_result(tv_task, tv_skey, precollected)
                        tv_res = domain_tv.TVResult(
                            st, reason, obligations=obls,
                            seconds=time.monotonic() - entry["tv_t0"], semantics=entry["sem"],
                        )
                    except (KeyboardInterrupt, _TerminationSignal):
                        raise
                    except (XiryuError, ValueError, KeyError, RecursionError) as e:
                        tv_res = domain_tv.TVResult(
                            domain_tv.TV_ERROR,
                            f"translation validation could not run ({_describe_exc(e)})",
                            semantics=entry["sem"],
                        )
                    entry["tv"] = tv_res
                pipe_skey = (idx, "pipe")
                if entry["pipe_task"] is not None or pipe_skey in precollected:
                    pipe_task = entry["pipe_task"]
                    entry["pipe_task"] = None
                    in_flight[:] = [(k, t) for k, t in in_flight if k != pipe_skey]
                    entry["pipe_res"] = _take_task_result(pipe_task, pipe_skey, precollected)
                else:
                    in_flight[:] = [(k, t) for k, t in in_flight if k[0] != idx]
                    entry["pipe_res"] = _verify_bmc_phases_collect(idx, entry, precollected)
            except (KeyboardInterrupt, _TerminationSignal):
                raise
            except (XiryuError, XrySpecError) as exc:
                entry["fatal_err"] = exc
            except BaseException as exc:
                entry["fatal_err"] = XiryuError(
                    f"domain '{snapshot.name}' verification of {domain_tv.printable(str(entry['path']))} failed: {_describe_exc(exc)}"
                )

        # Pass 1: finish/cancel EVERY concurrent reference child before any uncontended solo run/retry,
        # so siblings never contend with one another during retries.
        for entry in entries:
            eval_handle = entry["eval_handle"]
            entry["eval_handle"] = None
            if eval_handle is None:
                continue
            pipe_res = entry["pipe_res"]
            cancel = entry["fatal_err"] is not None or (pipe_res is not None and pipe_res.status == "REJECTED")
            try:
                entry["eval_outcome"] = _finish_reference_budgeted(eval_handle, cancel=cancel)
            except (KeyboardInterrupt, _TerminationSignal):
                raise
            except (XiryuError, XrySpecError) as exc:
                if entry["fatal_err"] is None:
                    entry["fatal_err"] = exc
            except BaseException as exc:
                if entry["fatal_err"] is None:
                    entry["fatal_err"] = XiryuError(
                        f"domain '{snapshot.name}' verification of {domain_tv.printable(str(entry['path']))} failed: {_describe_exc(exc)}"
                    )

        # Pass 2: uncontended solo reference run / retry (zero concurrent children alive), then finalize.
        results: list[tuple[Path, VerifyResult | None, Exception | None]] = []
        for entry in entries:
            spec_path = entry["path"]
            if entry["fatal_err"] is not None:
                results.append((spec_path, None, entry["fatal_err"]))
                continue
            pipe_res = entry["pipe_res"]
            if pipe_res is not None and pipe_res.status == "REJECTED":
                results.append((spec_path, pipe_res, None))
                continue
            try:
                ref_outcome = entry["eval_outcome"]
                if not eval_concurrent or ref_outcome is None or (
                    ref_outcome[0] == "budget" and "wall-clock" in str(ref_outcome[1])
                ):
                    ref_outcome = run_reference_budgeted(
                        snapshot,
                        entry["text"],
                        timeout_s=reference_timeout,
                        memory_mb=reference_memory_mb,
                        func="evaluate",
                    )
                res = _finalize_spec_verdict(
                    snapshot,
                    spec_path,
                    entry["xry_text"],
                    pipe_res,
                    entry["pipe_err"],
                    entry["tv"],
                    ref_outcome,
                    emit_xry,
                    require_reference,
                )
                results.append((spec_path, res, None))
            except (KeyboardInterrupt, _TerminationSignal):
                raise
            except (XiryuError, XrySpecError) as exc:
                results.append((spec_path, None, exc))
            except BaseException as exc:
                results.append(
                    (
                        spec_path,
                        None,
                        XiryuError(
                            f"domain '{snapshot.name}' verification of {domain_tv.printable(str(spec_path))} failed: {_describe_exc(exc)}"
                        ),
                    )
                )
        return results
    finally:
        for entry in entries:
            for tkey in ("sanity_task", "pipe_task", "tv_task"):
                if entry[tkey] is not None:
                    _kill_fork_task(*entry[tkey])
                    entry[tkey] = None
            for idx_p, (pname, ptask) in enumerate(entry["phase_tasks"]):
                if ptask is not None:
                    _kill_fork_task(*ptask)
                    entry["phase_tasks"][idx_p] = (pname, None)
            for hkey in ("eval_handle", "sem_handle"):
                if entry[hkey] is not None:
                    try:
                        _finish_reference_budgeted(entry[hkey], cancel=True)
                    except Exception:
                        pass
                    entry[hkey] = None


def _verify_specs_with_snapshot(
    snapshot: DomainSnapshot,
    spec_paths: list[Path],
    emit_xry: Path | None = None,
    auto_steps: int | None = None,
    reference_timeout: float = DEFAULT_REFERENCE_TIMEOUT_S,
    reference_memory_mb: int | None = DEFAULT_REFERENCE_MEMORY_MB,
    require_reference: bool = False,
) -> list[tuple[Path, VerifyResult | None, Exception | None]]:
    """Verify `spec_paths` with the translator AND the reference of `snapshot`, cross-checked.

    INTERNAL: `snapshot` MUST come from a live gate run that PASSED in the same invocation
    (`verify_domain_specs` is the only production caller). The unit tests call this directly
    with an injected faulty translator to exercise the cross-check in isolation (test-only
    gate bypass); no CLI path reaches it without the live gate.

    Every error is returned as an XiryuError or XrySpecError (never another exception type and
    never a BaseException such as SystemExit raised by untrusted code).
    """
    n_cpus = _effective_cpu_count()
    if (
        auto_steps is None
        and n_cpus >= 2
        and hasattr(os, "fork")
        and run_reference_budgeted is _REAL_RUN_REFERENCE_BUDGETED
        and spec_paths
    ):
        batch_size = (
            1
            if (len(spec_paths) == 1 or reference_timeout < 5.0 or emit_xry is not None or n_cpus < 8)
            else min(len(spec_paths), 6, max(1, n_cpus // 4))
        )
        all_results: list[tuple[Path, VerifyResult | None, Exception | None]] = []
        for lo in range(0, len(spec_paths), batch_size):
            all_results.extend(
                _verify_specs_batch_parallel(
                    snapshot,
                    spec_paths[lo : lo + batch_size],
                    emit_xry,
                    reference_timeout,
                    reference_memory_mb,
                    require_reference,
                )
            )
        return all_results

    results: list[tuple[Path, VerifyResult | None, Exception | None]] = []
    for spec_path in spec_paths:
        try:
            res = _verify_one_spec(
                snapshot, spec_path, emit_xry, auto_steps, reference_timeout, reference_memory_mb,
                require_reference,
            )
            results.append((spec_path, res, None))
        except (KeyboardInterrupt, _TerminationSignal):
            raise
        except (XiryuError, XrySpecError) as exc:
            results.append((spec_path, None, exc))
        except BaseException as exc:
            results.append(
                (
                    spec_path,
                    None,
                    XiryuError(f"domain '{snapshot.name}' verification of {domain_tv.printable(str(spec_path))} failed: {_describe_exc(exc)}"),
                )
            )
    return results


# ---------------------------------------------------------------------------
# Authenticated user-local gate cache (`~/.cache/xiryu/gate_cache`).
#
# Stores HMAC-SHA256-authenticated gate pass metadata outside the repository under a per-user
# 0700 directory with a 0600 secret key (`hmac.key`), keyed on a cryptographic fingerprint of:
#   - every regular file under domains/<name>/ (symlinks disable caching),
#   - all Python code under xiryu-forge/ plus xiryu.py,
#   - native ELF/Mach-O xiryu-kernel, cadical, and python binaries plus resolved shared libraries,
#   - curated runtime environment variables affecting Python/linker/kernel/CaDiCaL behavior, and
#   - Python version/platform, interpreter flags (sys.flags, -W, -X), gate configuration and
#     fixed PYTHONHASHSEED=0 (the TTL is checked when a record is loaded, not hashed).
# ---------------------------------------------------------------------------

GATE_CACHE_SCHEMA_VERSION = 6
DEFAULT_GATE_CACHE_TTL_S = 24 * 3600
_GATE_CACHE_KEY_FILE = "hmac.key"
_GATE_CACHE_KEY_BYTES = 32
# Curated environment variables that can change engine, Python, kernel, or CaDiCaL behavior.
# Pure domain code cannot access os.environ, so unrelated vars (TMPDIR, SHLVL, PWD, etc.) do not
# trigger unnecessary cache misses.
_ENV_FINGERPRINT_KEYS = frozenset(
    {
        "XIRYU_CADICAL",
        "LC_ALL",
        "LC_CTYPE",
        "LANG",
        "ASAN_OPTIONS",
        "UBSAN_OPTIONS",
        "TSAN_OPTIONS",
        "MALLOC_OPTIONS",
        "GLIBC_TUNABLES",
    }
)
_ENV_FINGERPRINT_PREFIXES = ("PYTHON", "LD_", "DYLD_")


def _curated_fingerprint_env() -> dict[str, str]:
    return {
        k: v
        for k, v in sorted(os.environ.items())
        if k in _ENV_FINGERPRINT_KEYS or k.startswith(_ENV_FINGERPRINT_PREFIXES)
    }


def _resolve_gate_cache_dir() -> Path:
    env_dir = os.environ.get("XIRYU_CACHE_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg_cache:
        return Path(xdg_cache) / "xiryu" / "gate_cache"
    return Path.home() / ".cache" / "xiryu" / "gate_cache"


def _is_owned_private(st: os.stat_result) -> tuple[bool, str]:
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        return False, f"owner uid {st.st_uid} != current uid {os.getuid()}"
    mode = stat.S_IMODE(st.st_mode)
    if (mode & 0o077) != 0:
        return False, f"permissions {oct(mode)} are too open (must not allow group/world access)"
    return True, ""


def _ensure_secure_cache_dir(cache_dir: Path, create: bool) -> tuple[bool, str]:
    try:
        if create and not cache_dir.exists() and not cache_dir.is_symlink():
            os.makedirs(cache_dir, mode=0o700, exist_ok=True)
            os.chmod(cache_dir, 0o700)
        st = os.lstat(cache_dir)
    except FileNotFoundError:
        return False, ""
    except OSError as e:
        return False, f"cache dir {cache_dir} cannot be inspected ({e.strerror or e})"
    if not stat.S_ISDIR(st.st_mode):
        return False, f"cache dir {cache_dir} is a symlink or non-directory"
    ok, why = _is_owned_private(st)
    if not ok:
        return False, f"cache dir {cache_dir} {why}"
    return True, ""


def _load_or_create_hmac_key(cache_dir: Path, create: bool) -> tuple[bytes | None, str]:
    key_path = cache_dir / _GATE_CACHE_KEY_FILE
    try:
        st = os.lstat(key_path)
    except FileNotFoundError:
        if not create:
            return None, ""
        try:
            fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        except OSError as e:
            return None, f"cannot create HMAC key {key_path} ({e.strerror or e})"
        else:
            key = secrets.token_bytes(_GATE_CACHE_KEY_BYTES)
            try:
                os.write(fd, key)
            finally:
                os.close(fd)
            return key, ""
        try:
            st = os.lstat(key_path)
        except OSError as e:
            return None, f"cannot inspect HMAC key {key_path} ({e.strerror or e})"
    except OSError as e:
        return None, f"cannot inspect HMAC key {key_path} ({e.strerror or e})"
    if not stat.S_ISREG(st.st_mode):
        return None, f"HMAC key {key_path} is a symlink or non-regular file"
    ok, why = _is_owned_private(st)
    if not ok:
        return None, f"HMAC key {key_path} {why}"
    try:
        key = key_path.read_bytes()
    except OSError as e:
        return None, f"cannot read HMAC key {key_path} ({e.strerror or e})"
    if len(key) != _GATE_CACHE_KEY_BYTES:
        return None, f"HMAC key {key_path} has invalid length ({len(key)} bytes)"
    return key, ""


def _read_domain_tree_checked(domain_dir: Path) -> tuple[dict[str, bytes] | None, str]:
    """Read all regular files under `domain_dir` into `{rel_posix: bytes}`; reject symlinks."""
    if not domain_dir.is_dir():
        return None, ""
    if domain_dir.is_symlink():
        return None, f"domain directory {domain_dir} is a symlink"
    files: dict[str, bytes] = {}
    try:
        for root, dirnames, filenames in os.walk(domain_dir, followlinks=False):
            root_p = Path(root)
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                if dname == "__pycache__":
                    continue
                dp = root_p / dname
                if dp.is_symlink():
                    return None, f"domain directory contains symlink {dp.relative_to(domain_dir).as_posix()!r}"
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs
            for fname in sorted(filenames):
                if fname == ".DS_Store":
                    continue
                fp = root_p / fname
                try:
                    st = os.lstat(fp)
                except OSError as e:
                    return None, f"cannot stat domain file {fp.name}: {e.strerror or e}"
                if not stat.S_ISREG(st.st_mode):
                    return None, f"domain contains symlink or non-regular file {fp.relative_to(domain_dir).as_posix()!r}"
                rel = fp.relative_to(domain_dir).as_posix()
                files[rel] = fp.read_bytes()
    except OSError as e:
        return None, f"cannot read domain directory: {e.strerror or e}"
    return files, ""


def _read_domain_tree(domain_dir: Path) -> dict[str, bytes] | None:
    files, _ = _read_domain_tree_checked(domain_dir)
    return files


def _is_native_binary(data: bytes) -> bool:
    if sys.platform.startswith("linux"):
        return data.startswith(b"\x7fELF")
    if sys.platform == "darwin":
        return data[:4] in (
            b"\xcf\xfa\xed\xfe",
            b"\xfe\xed\xfa\xcf",
            b"\xce\xfa\xed\xfe",
            b"\xfe\xed\xfa\xce",
            b"\xca\xfe\xba\xbe",
            b"\xbe\xba\xfe\xca",
        )
    return False


def _resolve_shared_libs(bin_paths: list[Path]) -> tuple[list[Path] | None, str]:
    """Resolve dynamic shared library paths for native executables; refuse unresolvable binaries."""
    libs: set[Path] = set()
    if not sys.platform.startswith("linux"):
        if sys.platform == "darwin":
            for bp in bin_paths:
                try:
                    res = subprocess.run(["otool", "-L", str(bp)], capture_output=True, text=True)
                except OSError as e:
                    return None, f"cannot run otool on {bp.name}: {e.strerror or e}"
                if res.returncode != 0:
                    return None, f"otool failed on {bp.name}"
                for line in res.stdout.splitlines()[1:]:
                    tok = line.strip().split(" ", 1)[0]
                    if tok.startswith("@"):
                        return None, f"unresolved rpath library {tok!r} for {bp.name}"
                    if tok.startswith("/"):
                        rp = Path(tok).resolve()
                        if not rp.is_file():
                            return None, f"missing shared library {tok!r} for {bp.name}"
                        libs.add(rp)
            return sorted(libs), ""
        return None, f"shared library inspection not supported on platform {sys.platform!r}"

    for bp in bin_paths:
        try:
            res = subprocess.run(["ldd", str(bp)], capture_output=True, text=True)
        except OSError as e:
            return None, f"cannot resolve shared libraries via ldd for {bp.name} ({e.strerror or e})"
        if res.returncode != 0:
            # Static ELF binaries return code 1 ("not a dynamic executable") on some ldd versions.
            combined = (res.stdout + "\n" + res.stderr).lower()
            if "not a dynamic executable" in combined or "statically linked" in combined:
                continue
            return None, f"cannot resolve shared libraries for {bp.name} (ldd exited {res.returncode})"
        for line in res.stdout.splitlines():
            s = line.strip()
            if not s or "not a dynamic executable" in s.lower() or "statically linked" in s.lower():
                continue
            if "not found" in s:
                return None, f"unresolved shared library for {bp.name}: {s}"
            lib_tok: str | None = None
            if "=>" in s:
                rhs = s.split("=>", 1)[1].strip()
                first = rhs.split()[0] if rhs else ""
                if first.startswith("/"):
                    lib_tok = first
                elif "linux-vdso.so" not in s and not first.startswith("(0x"):
                    return None, f"unresolved shared library path for {bp.name}: {s}"
            elif s.startswith("/"):
                lib_tok = s.split()[0]
            if lib_tok is not None:
                rp = Path(lib_tok).resolve()
                if not rp.is_file():
                    return None, f"shared library {lib_tok!r} for {bp.name} is not a regular file"
                libs.add(rp)
    return sorted(libs), ""


def _hash_chunk(h: Any, tag: str, data: bytes) -> None:
    tb = tag.encode("utf-8")
    h.update(len(tb).to_bytes(8, "big"))
    h.update(tb)
    h.update(len(data).to_bytes(8, "big"))
    h.update(data)


def _compute_gate_fingerprint(
    name: str,
    domain_files: dict[str, bytes],
    live_count: int,
    live_fresh_count: int,
    seed: int,
    kernel_path: str,
    cadical_path: str,
) -> tuple[str | None, str]:
    cadical_p = Path(cadical_path).resolve()
    kernel_p = Path(kernel_path).resolve()
    python_p = Path(sys.executable).resolve()
    bin_bytes: list[tuple[str, Path, bytes]] = []
    for tag, bp in (("xiryu-kernel", kernel_p), ("cadical", cadical_p), ("python", python_p)):
        try:
            data = bp.read_bytes()
        except OSError as e:
            return None, f"cannot read {tag} binary {bp}: {e.strerror or e}"
        if not _is_native_binary(data):
            return None, f"{tag} ({bp}) is not a native binary (wrapper scripts are not cached)"
        bin_bytes.append((tag, bp, data))

    shared_libs, lib_err = _resolve_shared_libs([kernel_p, cadical_p, python_p])
    if shared_libs is None:
        return None, lib_err

    h = hashlib.sha256()
    env_filtered = _curated_fingerprint_env()
    meta = {
        "schema": GATE_CACHE_SCHEMA_VERSION,
        "domain": name,
        "count": live_count,
        "fresh_count": live_fresh_count,
        "seed": seed,
        "min_sufficiency_hits": MIN_SUFFICIENCY_HITS,
        "min_faults": MIN_FAULTS,
        "min_semantic_mutants": MIN_SEMANTIC_MUTANTS,
        "explore_max_states": GATE_EXPLORE_MAX_STATES,
        "mutant_max_states": GATE_MUTANT_MAX_STATES,
        "engine_coverage_min": dict(sorted(ENGINE_COVERAGE_MIN.items())),
        "python_version": sys.version,
        "platform": sys.platform,
        # Interpreter flags change behaviour (-O strips asserts, -X options, warning filters).
        "python_flags": [[f, getattr(sys.flags, f)] for f in sorted(dir(sys.flags)) if not f.startswith(("_", "n_")) and f not in ("count", "index")],
        "python_warnoptions": list(sys.warnoptions),
        "python_xoptions": sorted((str(k), str(v)) for k, v in sys._xoptions.items()),
        "env": env_filtered,
    }
    _hash_chunk(h, "meta", _canonical_json_bytes(meta))
    for rel, data in sorted(domain_files.items()):
        _hash_chunk(h, f"domain:{rel}", data)

    forge_dir = Path(__file__).resolve().parent
    cli_path = forge_dir.parent / "xiryu.py"
    engine_files: list[tuple[str, Path]] = []
    for py_path in sorted(forge_dir.rglob("*.py")):
        if "__pycache__" in py_path.parts:
            continue
        engine_files.append((f"xiryu-forge/{py_path.relative_to(forge_dir).as_posix()}", py_path))
    if cli_path.is_file():
        engine_files.append(("xiryu.py", cli_path))
    for label, py_path in engine_files:
        _hash_chunk(h, f"code:{label}", py_path.read_bytes())

    for tag, bp, data in bin_bytes:
        _hash_chunk(h, f"bin:{tag}:{bp}", data)
    for lp in shared_libs:
        try:
            _hash_chunk(h, f"shlib:{lp}", lp.read_bytes())
        except OSError as e:
            return None, f"cannot read shared library {lp}: {e.strerror or e}"
    return h.hexdigest(), ""


def _canonical_json_bytes(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _cache_record_path(cache_dir: Path, name: str, fingerprint: str) -> Path:
    return cache_dir / f"gate_{name}_{fingerprint[:16]}.json"


def _try_load_cached_gate(
    name: str,
    domain_dir: Path,
    domain_files: dict[str, bytes],
    fingerprint: str,
    live_count: int,
    live_fresh_count: int,
    seed: int,
    cache_ttl_s: float = DEFAULT_GATE_CACHE_TTL_S,
) -> tuple[tuple[dict[str, Any], DomainSnapshot] | None, str]:
    cache_dir = _resolve_gate_cache_dir()
    ok_dir, dir_why = _ensure_secure_cache_dir(cache_dir, create=False)
    if not ok_dir:
        return None, dir_why
    key, key_why = _load_or_create_hmac_key(cache_dir, create=False)
    if key is None:
        return None, key_why
    rec_path = _cache_record_path(cache_dir, name, fingerprint)
    try:
        st = os.lstat(rec_path)
    except FileNotFoundError:
        return None, ""
    except OSError as e:
        return None, f"cannot inspect cache record {rec_path.name}: {e.strerror or e}"
    if not stat.S_ISREG(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
        return None, f"cache record {rec_path.name} is a symlink or owned by another user"
    try:
        raw = json.loads(rec_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        return None, f"cache record {rec_path.name} is unreadable or corrupt ({e})"
    if not isinstance(raw, dict):
        return None, f"cache record {rec_path.name} has invalid JSON shape"
    payload = raw.get("payload")
    mac = raw.get("mac")
    if not isinstance(payload, dict) or not isinstance(mac, str):
        return None, f"cache record {rec_path.name} missing payload/mac"
    try:
        expected_mac = hmac.new(key, _canonical_json_bytes(payload), hashlib.sha256).hexdigest()
    except (TypeError, ValueError):
        return None, f"cache record {rec_path.name} contains uncanonical data"
    if not hmac.compare_digest(expected_mac, mac):
        return None, f"cache record {rec_path.name} failed HMAC verification"

    created_ep = payload.get("created_epoch")
    if (
        payload.get("version") != GATE_CACHE_SCHEMA_VERSION
        or payload.get("domain") != name
        or payload.get("fingerprint") != fingerprint
        or payload.get("count") != live_count
        or payload.get("fresh_count") != live_fresh_count
        or payload.get("seed") != seed
        or not isinstance(payload.get("timestamp_utc"), str)
        or not isinstance(created_ep, (int, float))
        or isinstance(created_ep, bool)
        or not isinstance(payload.get("fresh_seed"), int)
        or isinstance(payload.get("fresh_seed"), bool)
        or not isinstance(payload.get("tv_required"), bool)
        or not isinstance(payload.get("size_envelope"), dict)
    ):
        return None, f"cache record {rec_path.name} metadata mismatch"

    age = time.time() - float(created_ep)
    if age < -60 or age > cache_ttl_s:
        return None, f"cached gate expired (age {int(max(0.0, age))}s > TTL {int(cache_ttl_s)}s)"

    for req in REQUIRED_FILES:
        if req not in domain_files:
            return None, ""
    try:
        sources = {fname: domain_files[fname].decode("utf-8") for fname in _SNAPSHOT_FILES}
    except (KeyError, UnicodeDecodeError):
        return None, ""
    static_why = _check_static_cacheability(sources)
    if static_why:
        return None, static_why
    cfg, cfg_errors = _load_domain_config(domain_dir, preloaded_files=domain_files)
    if cfg_errors or cfg is None:
        return None, ""
    if cfg.tv_required != payload["tv_required"] or dict(cfg.coverage) != payload["size_envelope"]:
        return None, ""
    try:
        trans_mod = _load_module_from_source(sources["translator.py"], f"_domain_trans_{name}", enforce_audit=True)
    except UntrustedCodeError as e:
        return None, str(e)
    except BaseException:
        return None, ""
    snap = DomainSnapshot(
        name,
        sources["translator.py"],
        sources["reference.py"],
        trans_mod,
        None,
        tv_required=cfg.tv_required,
        size_envelope=dict(cfg.coverage),
        from_cache=True,
    )
    return (payload, snap), ""


def _save_cached_gate(
    name: str,
    fingerprint: str,
    report: dict[str, Any],
    snapshot: DomainSnapshot,
) -> str:
    cache_dir = _resolve_gate_cache_dir()
    ok_dir, dir_why = _ensure_secure_cache_dir(cache_dir, create=True)
    if not ok_dir:
        return dir_why
    key, key_why = _load_or_create_hmac_key(cache_dir, create=True)
    if key is None:
        return key_why
    now_ep = time.time()
    payload: dict[str, Any] = {
        "version": GATE_CACHE_SCHEMA_VERSION,
        "domain": name,
        "fingerprint": fingerprint,
        "created_epoch": round(now_ep, 3),
        "timestamp_utc": datetime.fromtimestamp(now_ep, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "seed": int(report["seed"]),
        "fresh_seed": int(report["fresh_seed"]),
        "count": int(report["count"]),
        "fresh_count": int(report["fresh_count"]),
        "total_generated": int(report.get("total_generated", report["count"] + report["fresh_count"])),
        "examples_count": len(report.get("examples", {})),
        "faults_count": len(report.get("faults", {})),
        "sufficiency_count": len(report.get("sufficiency", {})),
        "positions_count": len(report.get("coverage", {}).get("positions", {})),
        "semantics_checked": int(report.get("semantics_checked", 0)),
        "tv_passed": int(report.get("tv_passed", 0)),
        "tv_required": bool(snapshot.tv_required),
        "size_envelope": dict(snapshot.size_envelope or {}),
    }
    mac = hmac.new(key, _canonical_json_bytes(payload), hashlib.sha256).hexdigest()
    record = json.dumps({"payload": payload, "mac": mac}, sort_keys=True, separators=(",", ":"))
    rec_path = _cache_record_path(cache_dir, name, fingerprint)
    tmp_path = cache_dir / f".tmp_{rec_path.name}_{os.getpid()}_{secrets.token_hex(4)}"
    try:
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, record.encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(str(tmp_path), str(rec_path))
        return ""
    except OSError as e:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        return f"cannot write cache record ({e.strerror or e})"


def _print_domain_gate_summary(
    name: str,
    meta: dict[str, Any],
    verbose: bool,
    cached: bool,
) -> None:
    seed = meta.get("seed", DEFAULT_GATE_SEED)
    fresh_seed = meta.get("fresh_seed", "?")
    cnt = meta.get("count", 0)
    fcnt = meta.get("fresh_count", 0)
    total_gen = meta.get("total_generated", (cnt + fcnt) if isinstance(cnt, int) and isinstance(fcnt, int) else "?")
    sem_n = meta.get("semantics_checked", 0)
    tv_n = meta.get("tv_passed", 0)
    tv_str = f"tv={tv_n}/{sem_n}" if sem_n else "tv=none"
    if cached:
        ts = meta.get("timestamp_utc", "?")
        suf_n = meta.get("sufficiency_count", 0)
        pos_n = meta.get("positions_count", 0)
        flt_n = meta.get("faults_count", 0)
        if verbose:
            print(
                f"[domain] Live gate PASSED: {name} "
                f"(cached {ts}, fixed_seed={seed} n={cnt}, fresh_seed={fresh_seed} n={fcnt}, "
                f"sufficiency={suf_n}/{suf_n}, semantics={sem_n} programs, tv_pass={tv_n}, "
                f"positions={pos_n}, faults={flt_n}/{flt_n})",
                file=sys.stderr,
            )
        else:
            print(
                f"[domain] Live gate PASSED: {name} "
                f"(cached; fresh_seed={fresh_seed}, {total_gen} gen, {flt_n} faults, {tv_str})",
                file=sys.stderr,
            )
            print(
                f"[domain] Gate cache: verified at {ts} (seed={seed}, fresh_seed={fresh_seed}; --no-cache to re-run)",
                file=sys.stderr,
            )
        return

    ex_n = len(meta.get("examples", {}))
    flt_n = len(meta.get("faults", {}))
    suf_n = len(meta.get("sufficiency", {}))
    pos_n = len(meta.get("coverage", {}).get("positions", {}))
    if verbose:
        print(
            f"[domain] Live gate PASSED: {name} "
            f"(fixed_seed={seed} n={cnt}, fresh_seed={fresh_seed} n={fcnt}, "
            f"sufficiency={suf_n}/{suf_n}, semantics={sem_n} programs, tv_pass={tv_n}, "
            f"positions={pos_n}, faults={flt_n}/{flt_n})",
            file=sys.stderr,
        )
    else:
        print(
            f"[domain] Live gate PASSED: {name} "
            f"(fresh_seed={fresh_seed}, {total_gen} gen, {ex_n} ex, {flt_n} faults, {tv_str})",
            file=sys.stderr,
        )


def verify_domain_specs(
    name: str,
    spec_paths: list[Path],
    domains_dir: Path | None = None,
    emit_xry: Path | None = None,
    auto_steps: int | None = None,
    live_count: int = LIVE_GATE_FIXED_COUNT,
    live_fresh_count: int = LIVE_GATE_FRESH_COUNT,
    reference_timeout: float = DEFAULT_REFERENCE_TIMEOUT_S,
    reference_memory_mb: int | None = DEFAULT_REFERENCE_MEMORY_MB,
    require_reference: bool = False,
    verbose: bool = False,
    use_cache: bool = True,
    cache_ttl_s: float = DEFAULT_GATE_CACHE_TTL_S,
) -> list[tuple[Path, VerifyResult | None, Exception | None]]:
    """Run (or verify an authenticated user-local cache of) the acceptance gate, then verify AND
    cross-check `spec_paths` on its snapshot.

    Refuses with XiryuError (CLI exit 2) if the live gate fails or any independence/manifest check
    fails. Each spec's result is reported only if the translator pipeline and the independent
    reference agree on that spec (see `_cross_check`). Never reads or trusts any repo-local `.gate.json`.
    """
    with _install_termination_handlers():
        return _verify_domain_specs_impl(
            name,
            spec_paths,
            domains_dir=domains_dir,
            emit_xry=emit_xry,
            auto_steps=auto_steps,
            live_count=live_count,
            live_fresh_count=live_fresh_count,
            reference_timeout=reference_timeout,
            reference_memory_mb=reference_memory_mb,
            require_reference=require_reference,
            verbose=verbose,
            use_cache=use_cache,
            cache_ttl_s=cache_ttl_s,
        )


def _verify_domain_specs_impl(
    name: str,
    spec_paths: list[Path],
    domains_dir: Path | None = None,
    emit_xry: Path | None = None,
    auto_steps: int | None = None,
    live_count: int = LIVE_GATE_FIXED_COUNT,
    live_fresh_count: int = LIVE_GATE_FRESH_COUNT,
    reference_timeout: float = DEFAULT_REFERENCE_TIMEOUT_S,
    reference_memory_mb: int | None = DEFAULT_REFERENCE_MEMORY_MB,
    require_reference: bool = False,
    verbose: bool = False,
    use_cache: bool = True,
    cache_ttl_s: float = DEFAULT_GATE_CACHE_TTL_S,
) -> list[tuple[Path, VerifyResult | None, Exception | None]]:
    if reference_timeout is None or reference_timeout <= 0:
        raise XiryuError("--reference-timeout must be a positive number of seconds")
    if reference_memory_mb is not None and reference_memory_mb <= 0:
        raise XiryuError("--reference-memory must be a positive number of MiB")
    eff_domains_dir = domains_dir if domains_dir is not None else DOMAINS_DIR
    domain_dir = resolve_domain_dir(name, eff_domains_dir)

    cached_meta: dict[str, Any] | None = None
    snapshot: DomainSnapshot | None = None
    domain_files: dict[str, bytes] | None = None
    fingerprint: str | None = None
    skip_notes: list[str] = []

    def note_skip(why: str) -> None:
        if why and why not in skip_notes:
            skip_notes.append(why)

    gate_mocked = _run_domain_gate_with_snapshot is not _REAL_RUN_DOMAIN_GATE_WITH_SNAPSHOT
    if not gate_mocked and domain_dir.is_dir():
        domain_files, tree_why = _read_domain_tree_checked(domain_dir)
        if domain_files is None:
            note_skip(tree_why)

    hashseed_fixed = (sys.flags.hash_randomization == 0 and os.environ.get("PYTHONHASHSEED") == DOMAIN_PYTHONHASHSEED)
    if use_cache and not gate_mocked and not hashseed_fixed:
        note_skip(f"PYTHONHASHSEED is not fixed to {DOMAIN_PYTHONHASHSEED}")

    if use_cache and not gate_mocked and hashseed_fixed and domain_files is not None:
        try:
            snap_srcs = {fn: domain_files[fn].decode("utf-8") for fn in _SNAPSHOT_FILES if fn in domain_files}
        except UnicodeDecodeError as e:
            snap_srcs = {}
            note_skip(f"cannot decode domain file: {e}")
        static_why = _check_static_cacheability(snap_srcs) if len(snap_srcs) == len(_SNAPSHOT_FILES) else ""
        if static_why:
            note_skip(static_why)
        else:
            cadical_path = runner.find_cadical()
            kernel_path = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
            fingerprint, fp_why = _compute_gate_fingerprint(
                name,
                domain_files,
                live_count,
                live_fresh_count,
                DEFAULT_GATE_SEED,
                kernel_path,
                cadical_path,
            )
            if fingerprint is None:
                note_skip(fp_why)
            else:
                hit, load_why = _try_load_cached_gate(
                    name,
                    domain_dir,
                    domain_files,
                    fingerprint,
                    live_count,
                    live_fresh_count,
                    DEFAULT_GATE_SEED,
                    cache_ttl_s=cache_ttl_s,
                )
                if hit is not None:
                    cached_meta, snapshot = hit
                else:
                    note_skip(load_why)

    if snapshot is not None and cached_meta is not None:
        _print_domain_gate_summary(name, cached_meta, verbose=verbose, cached=True)
    else:
        gate_kwargs: dict[str, Any] = dict(
            count=live_count,
            seed=DEFAULT_GATE_SEED,
            fresh_seed=None,
            fresh_count=live_fresh_count,
            domains_dir=eff_domains_dir,
            quiet=True,
            stop_on_first_fault_hit=True,
            preloaded_files=domain_files,
        )
        if use_cache and not gate_mocked and fingerprint is not None:
            gate_kwargs["check_cache_determinism"] = True
        passed, report, snapshot = _run_domain_gate_with_snapshot(name, **gate_kwargs)
        if not passed or snapshot is None:
            raise XiryuError(
                f"domain '{name}' failed live acceptance gate: {report.get('reason', 'unknown failure')}"
            )
        inelig = report.get("cache_ineligible_reason", "")
        if use_cache:
            if inelig:
                note_skip(inelig)
            elif fingerprint is not None:
                save_why = _save_cached_gate(name, fingerprint, report, snapshot)
                note_skip(save_why)
            if skip_notes:
                print(f"[domain] Gate cache skipped: {skip_notes[0]}", file=sys.stderr)
        _print_domain_gate_summary(name, report, verbose=verbose, cached=False)

    return _verify_specs_with_snapshot(
        snapshot,
        spec_paths,
        emit_xry=emit_xry,
        auto_steps=auto_steps,
        reference_timeout=reference_timeout,
        reference_memory_mb=reference_memory_mb,
        require_reference=require_reference,
    )


def verify_domain_spec(
    name: str,
    spec_path: Path,
    domains_dir: Path | None = None,
    emit_xry: Path | None = None,
    auto_steps: int | None = None,
    live_count: int = LIVE_GATE_FIXED_COUNT,
    live_fresh_count: int = LIVE_GATE_FRESH_COUNT,
    reference_timeout: float = DEFAULT_REFERENCE_TIMEOUT_S,
    reference_memory_mb: int | None = DEFAULT_REFERENCE_MEMORY_MB,
    require_reference: bool = False,
    verbose: bool = False,
    use_cache: bool = True,
    cache_ttl_s: float = DEFAULT_GATE_CACHE_TTL_S,
) -> VerifyResult:
    """Run live (or cached) acceptance gate and verify (with per-instance cross-check) a single domain spec."""
    items = verify_domain_specs(
        name,
        [spec_path],
        domains_dir=domains_dir,
        emit_xry=emit_xry,
        auto_steps=auto_steps,
        live_count=live_count,
        live_fresh_count=live_fresh_count,
        reference_timeout=reference_timeout,
        reference_memory_mb=reference_memory_mb,
        require_reference=require_reference,
        verbose=verbose,
        use_cache=use_cache,
        cache_ttl_s=cache_ttl_s,
    )
    _, res, err = items[0]
    if err is not None:
        raise err
    assert res is not None
    return res
