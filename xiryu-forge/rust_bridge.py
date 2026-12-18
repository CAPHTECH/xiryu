"""Bridge between Python `xiryu-forge` and the accelerated `xiryu-forge` Rust binary.

Architecture & trust boundary:
- `xiryu-forge` (Rust) is an UNTRUSTED frontend accelerator (just like Python `xiryu-forge/`).
- Every UNSAT proof MUST still be certified by the isolated `xiryu-kernel` TCB binary.
- For TV, Python independently checks obligation names/order/statuses and re-evaluates `FAIL`
  witnesses via `_eval_a`/`eval_b`, while relying on `xiryu-forge` (verified by spy-kernel &
  selective-rejection tests) to invoke `xiryu-kernel` for every UNSAT obligation; Python cannot
  cryptographically prove from outside `xiryu-forge` that `xiryu-kernel` ran on each sub-call.
- The Rust forge is mandatory (Issue #137): a missing, stale or unusable `xiryu-forge` binary is a
  `ToolNotFoundError` / `ToolError` (`[xiryu] ERROR`, exit 2), never a pure-Python fallback, and an
  input the bridge cannot serialize is a `ToolError` too.
- Invalid `XIRYU_FORGE_THREADS` fails closed with `ToolError`.
"""
from __future__ import annotations

import atexit
import json
import math
import ntpath
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Any

import bmc_compiler as bc
import runner
from runner import SolverError, ToolError, ToolNotFoundError, VerifyResult, XiryuError

_REPO_ROOT = Path(__file__).resolve().parent.parent
_EXE = ".exe" if sys.platform == "win32" else ""
_HAS_KILLPG = hasattr(os, "killpg") and hasattr(signal, "SIGKILL")
FORGE_PROTOCOL = "xiryu-forge protocol 9"
STALE_FORGE_MSG = "xiryu-forge binary is stale or incompatible; run cd xiryu-forge-rs && cargo build --release"
_forge_protocol_ok: set[tuple] = set()
_WORKER_LOCK = threading.Lock()
_REQ_SEQ = 0
# (pid, forge_bin_str, py_tempdir, env_tmpdir, Popen, worker_tmpdir)
_WORKER: tuple[int, str, str, str, subprocess.Popen[bytes], str] | None = None


def _sweep_worker_tempdirs(proc_pid: int, temp_root: str) -> None:
    if not temp_root:
        return
    prefix = f"xiryu-rs-{proc_pid}-"
    try:
        for name in os.listdir(temp_root):
            if name.startswith(prefix):
                shutil.rmtree(os.path.join(temp_root, name), ignore_errors=True)
    except OSError:
        pass


def _windows_taskkill_exe() -> str:
    sys_root = (os.environ.get("SystemRoot") or os.environ.get("WINDIR") or "").strip()
    if not sys_root or not ntpath.splitdrive(sys_root)[0] or not ntpath.isabs(sys_root):
        sys_root = r"C:\Windows"
    return ntpath.join(sys_root, "System32", "taskkill.exe")


def _kill_proc_group(proc: subprocess.Popen[bytes]) -> None:
    """Terminate `proc` and its process tree cleanly across POSIX and Windows."""
    if _HAS_KILLPG:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    elif sys.platform == "win32":
        try:
            subprocess.run(
                [_windows_taskkill_exe(), "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _close_proc_now(proc: subprocess.Popen[bytes], worker_tmpdir: str = "") -> None:
    for pipe in (proc.stdin, proc.stdout):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass
    try:
        if proc.poll() is None:
            _kill_proc_group(proc)
    except OSError:
        pass
    try:
        proc.wait(timeout=1.0)
    except (OSError, subprocess.TimeoutExpired):
        pass
    _sweep_worker_tempdirs(proc.pid, worker_tmpdir)


def close_worker() -> None:
    """Terminate the persistent `xiryu-forge serve` worker in this process (safe in atexit/cleanup)."""
    global _WORKER
    with _WORKER_LOCK:
        entry = _WORKER
        _WORKER = None
    if entry is None:
        return
    proc, worker_tmpdir = entry[4], entry[5]
    try:
        if proc.stdin is not None:
            proc.stdin.close()
    except OSError:
        pass
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        _kill_proc_group(proc)
        try:
            proc.wait(timeout=1.0)
        except OSError:
            pass
    except OSError:
        pass
    try:
        if proc.stdout is not None:
            proc.stdout.close()
    except OSError:
        pass
    _sweep_worker_tempdirs(proc.pid, worker_tmpdir)


def terminate_worker_now() -> None:
    """Signal-handler-safe immediate termination + tempdir removal for the active serve worker."""
    global _WORKER
    entry = _WORKER
    _WORKER = None
    if entry is None:
        return
    proc, worker_tmpdir = entry[4], entry[5]
    _kill_proc_group(proc)
    try:
        proc.wait(timeout=0.5)
    except (OSError, subprocess.TimeoutExpired):
        pass
    for pipe in (proc.stdin, proc.stdout):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass
    _sweep_worker_tempdirs(proc.pid, worker_tmpdir)


atexit.register(close_worker)


def _reset_worker_after_fork() -> None:
    """Drop inherited parent worker handle in a forked child without killing parent's worker."""
    global _WORKER, _WORKER_LOCK, _REQ_SEQ
    entry = _WORKER
    _WORKER = None
    _WORKER_LOCK = threading.Lock()
    _REQ_SEQ = 0
    if entry is not None:
        proc = entry[4]
        # Disarm Popen.__del__ in the child so GC never waits on or warns about parent's worker.
        proc._child_created = False
        if proc.returncode is None:
            proc.returncode = 0
        for pipe in (proc.stdin, proc.stdout):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_worker_after_fork)


class _CannotSerialize(Exception):
    """An AST the bridge cannot represent; the callers turn it into a `ToolError` (no fallback)."""


def resolve_forge_bin() -> Path:
    """Resolve `xiryu-forge` binary: XIRYU_FORGE > newer executable of release/debug > release."""
    env_val = os.environ.get("XIRYU_FORGE", "").strip()
    if env_val:
        return runner.env_path(env_val, "XIRYU_FORGE")
    release_bin = _REPO_ROOT / f"xiryu-forge-rs/target/release/xiryu-forge{_EXE}"
    debug_bin = _REPO_ROOT / f"xiryu-forge-rs/target/debug/xiryu-forge{_EXE}"
    rel_ok = release_bin.is_file() and os.access(release_bin, os.X_OK)
    dbg_ok = debug_bin.is_file() and os.access(debug_bin, os.X_OK)
    if rel_ok and dbg_ok:
        try:
            rel_mtime = release_bin.stat().st_mtime_ns
            dbg_mtime = debug_bin.stat().st_mtime_ns
            return debug_bin if dbg_mtime > rel_mtime else release_bin
        except OSError:
            return release_bin
    if dbg_ok:
        return debug_bin
    return release_bin


def _require_forge(bin_path: Path) -> str:
    if not (bin_path.is_file() and os.access(bin_path, os.X_OK)):
        raise ToolNotFoundError(
            f"xiryu-forge binary not built: {bin_path} "
            "(run `cd xiryu-forge-rs && cargo build --release`)"
        )
    try:
        st = bin_path.stat()
    except OSError as e:
        raise ToolError(f"cannot run xiryu-forge ({bin_path}): {e.strerror or e}") from e
    key = (str(bin_path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    if key not in _forge_protocol_ok:
        code, out, err = runner._run_tool([str(bin_path), "--protocol"], "xiryu-forge")
        if code != 0 or out != FORGE_PROTOCOL + "\n":
            # A current binary that refuses to start (exit 2, e.g. an invalid XIRYU_MAX_MEMORY_MB) says
            # why on stderr; rebuilding would not help, so show that instead of the stale-binary advice.
            native = runner._last_line(err)
            if code == 2 and not out and native.startswith("[xiryu] ERROR: "):
                raise ToolError(f"xiryu-forge ({bin_path}) did not start: {native[len('[xiryu] ERROR: '):]}")
            got = runner._last_line(out) or "no protocol line"
            raise ToolError(
                f"{STALE_FORGE_MSG} ({bin_path}: `--protocol` gave exit {code} and {got!r}, "
                f"expected {FORGE_PROTOCOL!r})"
            )
        _forge_protocol_ok.add(key)
    return str(bin_path)


def active_forge_bin() -> Path:
    """Return the verified `xiryu-forge` binary. The forge is mandatory: a missing binary raises
    `ToolNotFoundError` and a stale one `ToolError` (both `[xiryu] ERROR`, exit 2)."""
    explicit = os.environ.get("XIRYU_FORGE", "").strip()
    bin_path = resolve_forge_bin()
    runner.check_env_path(bin_path)
    if bin_path.is_file() and os.access(bin_path, os.X_OK):
        _require_forge(bin_path)
        return bin_path
    if explicit:
        raise ToolNotFoundError(f"XIRYU_FORGE points to missing or non-executable binary: {bin_path}")
    raise ToolNotFoundError(
        f"xiryu-forge binary not built: {bin_path} (run `cd xiryu-forge-rs && cargo build --release`)"
    )


def _default_threads() -> int:
    env_threads = os.environ.get("XIRYU_FORGE_THREADS", "").strip()
    if env_threads:
        try:
            n = int(env_threads)
        except ValueError as e:
            raise ToolError(
                f"invalid XIRYU_FORGE_THREADS={env_threads!r} (expected positive integer)"
            ) from e
        if n < 1:
            raise ToolError(
                f"invalid XIRYU_FORGE_THREADS={env_threads!r} (expected positive integer)"
            )
        return min(32, n)
    if hasattr(os, "sched_getaffinity"):
        try:
            n = len(os.sched_getaffinity(0))
            if n > 0:
                return min(16, n)
        except OSError:
            pass
    return min(16, os.cpu_count() or 1)


def _ast_to_json(root: Any, atom_slot: dict[Any, int], act_slot: dict[str, int]) -> Any:
    """Iterative post-order AST serializer matching `cnf::BoolAst::from_json` (no recursion limit)."""
    stack: list[tuple[Any, int]] = [(root, 0)]
    results: list[Any] = []
    while stack:
        node, state = stack.pop()
        if isinstance(node, bc.BoolConst):
            results.append(["const", bool(node.value)])
        elif isinstance(node, bc.LitNode):
            idx = atom_slot.get(node.atom)
            if idx is None:
                raise _CannotSerialize(f"unindexed atom {node.atom!r}")
            results.append(["lit", bool(node.positive), bool(node.is_next), idx])
        elif isinstance(node, bc.ActionTaken):
            idx = act_slot.get(node.name)
            if idx is None:
                raise _CannotSerialize(f"unindexed action {node.name!r}")
            results.append(["act", bool(node.positive), node.name, idx])
        elif isinstance(node, bc.NotNode):
            if state == 0:
                stack.append((node, 1))
                stack.append((node.sub, 0))
            else:
                sub = results.pop()
                results.append(["not", sub])
        elif isinstance(node, (bc.AndNode, bc.OrNode)):
            if state == 0:
                stack.append((node, 1))
                for child in reversed(node.items):
                    stack.append((child, 0))
            else:
                n = len(node.items)
                items = results[-n:] if n else []
                if n:
                    del results[-n:]
                tag = "and" if isinstance(node, bc.AndNode) else "or"
                results.append([tag, items])
        elif isinstance(node, bc.ImpNode):
            if state == 0:
                stack.append((node, 1))
                stack.append((node.rhs, 0))
                stack.append((node.lhs, 0))
            else:
                rhs = results.pop()
                lhs = results.pop()
                results.append(["imp", lhs, rhs])
        elif isinstance(node, bc.IffNode):
            if state == 0:
                stack.append((node, 1))
                stack.append((node.rhs, 0))
                stack.append((node.lhs, 0))
            else:
                rhs = results.pop()
                lhs = results.pop()
                results.append(["iff", lhs, rhs, bool(node.negated)])
        else:
            raise _CannotSerialize(f"unsupported AST node {type(node).__name__}")
    return results[0]


def _ast_to_dag(
    root: Any,
    atom_slot: dict[Any, int],
    act_slot: dict[str, int],
    tab: list[Any],
    memo: dict[Any, int],
    id_memo: dict[int, int] | None = None,
) -> int:
    """Protocol 9: hash-cons `root` into the shared `ast_nodes` table and return its index.

    Each table entry has the inline `_ast_to_json` shape with child positions replaced by the
    indices of earlier entries (post-order), so the Rust side expands it to the same tree.
    """
    if id_memo is not None:
        cached = id_memo.get(id(root))
        if cached is not None:
            return cached
    lit_t = bc.LitNode
    and_t = bc.AndNode
    or_t = bc.OrNode
    not_t = bc.NotNode
    const_t = bc.BoolConst
    act_t = bc.ActionTaken
    imp_t = bc.ImpNode
    iff_t = bc.IffNode
    stack: list[tuple[Any, int]] = [(root, 0)]
    results: list[int] = []
    while stack:
        node, state = stack.pop()
        if state == 0 and id_memo is not None:
            cached = id_memo.get(id(node))
            if cached is not None:
                results.append(cached)
                continue
        t = type(node)
        if t is lit_t:
            idx = atom_slot.get(node.atom)
            if idx is None:
                raise _CannotSerialize(f"unindexed atom {node.atom!r}")
            key: Any = ("lit", bool(node.positive), bool(node.is_next), idx)
        elif t is and_t or t is or_t:
            if state == 0:
                stack.append((node, 1))
                for child in reversed(node.items):
                    stack.append((child, 0))
                continue
            n = len(node.items)
            items = tuple(results[-n:]) if n else ()
            if n:
                del results[-n:]
            key = ("and" if t is and_t else "or", items)
        elif t is not_t:
            if state == 0:
                stack.append((node, 1))
                stack.append((node.sub, 0))
                continue
            key = ("not", results.pop())
        elif t is const_t:
            key = ("const", bool(node.value))
        elif t is act_t:
            idx = act_slot.get(node.name)
            if idx is None:
                raise _CannotSerialize(f"unindexed action {node.name!r}")
            key = ("act", bool(node.positive), node.name, idx)
        elif t is imp_t or t is iff_t:
            if state == 0:
                stack.append((node, 1))
                stack.append((node.rhs, 0))
                stack.append((node.lhs, 0))
                continue
            rhs = results.pop()
            lhs = results.pop()
            key = ("imp", lhs, rhs) if t is imp_t else ("iff", lhs, rhs, bool(node.negated))
        elif isinstance(node, const_t):
            key = ("const", bool(node.value))
        elif isinstance(node, lit_t):
            idx = atom_slot.get(node.atom)
            if idx is None:
                raise _CannotSerialize(f"unindexed atom {node.atom!r}")
            key = ("lit", bool(node.positive), bool(node.is_next), idx)
        elif isinstance(node, act_t):
            idx = act_slot.get(node.name)
            if idx is None:
                raise _CannotSerialize(f"unindexed action {node.name!r}")
            key = ("act", bool(node.positive), node.name, idx)
        elif isinstance(node, not_t):
            if state == 0:
                stack.append((node, 1))
                stack.append((node.sub, 0))
                continue
            key = ("not", results.pop())
        elif isinstance(node, (and_t, or_t)):
            if state == 0:
                stack.append((node, 1))
                for child in reversed(node.items):
                    stack.append((child, 0))
                continue
            n = len(node.items)
            items = tuple(results[-n:]) if n else ()
            if n:
                del results[-n:]
            key = ("and" if isinstance(node, and_t) else "or", items)
        elif isinstance(node, (imp_t, iff_t)):
            if state == 0:
                stack.append((node, 1))
                stack.append((node.rhs, 0))
                stack.append((node.lhs, 0))
                continue
            rhs = results.pop()
            lhs = results.pop()
            key = ("imp", lhs, rhs) if isinstance(node, imp_t) else ("iff", lhs, rhs, bool(node.negated))
        else:
            raise _CannotSerialize(f"unsupported AST node {type(node).__name__}")
        i = memo.get(key)
        if i is None:
            i = len(tab)
            memo[key] = i
            tab.append(key)  # tuples encode as JSON arrays
        if id_memo is not None:
            id_memo[id(node)] = i
        results.append(i)
    return results[0]


def serialize_spec(spec: bc.Spec) -> dict[str, Any]:
    atom_slot = {a: i for i, a in enumerate(spec.atoms)}
    act_slot = {a.name: i for i, a in enumerate(spec.actions)}
    tab: list[Any] = []
    memo: dict[Any, int] = {}
    id_memo: dict[int, int] = {}

    def ast(x: Any) -> int:
        return _ast_to_dag(x, atom_slot, act_slot, tab, memo, id_memo)

    out = {
        "mode": spec.mode,
        "steps": spec.steps,
        "decls": [
            {"name": d.name, "kind": d.kind, "values": list(d.values)}
            for d in spec.decls
        ],
        "atoms": [[a[0], a[1]] for a in spec.atoms],
        "inits": [ast(x) for x in spec.inits],
        "rules": [ast(x) for x in spec.rules],
        "transitions": [ast(x) for x in spec.transitions],
        "actions": [{"name": a.name, "guard": ast(a.guard), "effect": ast(a.effect)} for a in spec.actions],
        "forbids": [ast(x) for x in spec.forbids],
        "eventuallies": [ast(x) for x in spec.eventuallies],
        "always_eventuallies": [[ast(tr), ast(gl)] for tr, gl in spec.always_eventuallies],
        "justices": [ast(x) for x in spec.justices],
        "compassions": [[ast(en), ast(tk)] for en, tk in spec.compassions],
    }
    out["ast_nodes"] = tab
    return out


def _bexpr_to_json(root: tuple) -> Any:
    """Iterative serializer for Side B `BExpr` tuples."""
    stack: list[tuple[tuple, int]] = [(root, 0)]
    results: list[Any] = []
    while stack:
        node, state = stack.pop()
        op = node[0]
        if op in ("const", "action"):
            results.append([op, node[1]])
        elif op in ("cur", "next"):
            results.append([op, node[1], node[2]])
        elif op == "not":
            if state == 0:
                stack.append((node, 1))
                stack.append((node[1], 0))
            else:
                sub = results.pop()
                results.append(["not", sub])
        elif op in ("and", "or"):
            args = node[1]
            if state == 0:
                stack.append((node, 1))
                for child in reversed(args):
                    stack.append((child, 0))
            else:
                n = len(args)
                items = results[-n:] if n else []
                if n:
                    del results[-n:]
                results.append([op, items])
        else:
            raise _CannotSerialize(f"unsupported BExpr op {op!r}")
    return results[0]


# Leaf payload types that may be shared: exactly the JSON scalars `tv::BExpr` accepts. Python's `==`
# equates `True`, `1` and `1.0` (and `0.0` with `-0.0`), which serialize differently, so a key carries
# the exact type; any other payload type gets an entry of its own, as it would inline.
_SHAREABLE_LEAF_TYPES = (bool, int, str)


def _bexpr_to_dag(
    root: tuple, tab: list[Any], memo: dict[Any, int], id_memo: dict[int, int] | None = None
) -> int:
    """Protocol 9: hash-cons a Side B `BExpr` into the shared `ast_nodes` table (see `_ast_to_dag`)."""
    if id_memo is not None:
        cached = id_memo.get(id(root))
        if cached is not None:
            return cached
    stack: list[tuple[tuple, int]] = [(root, 0)]
    results: list[int] = []
    while stack:
        node, state = stack.pop()
        if state == 0 and id_memo is not None:
            cached = id_memo.get(id(node))
            if cached is not None:
                results.append(cached)
                continue
        op = node[0]
        if op == "cur" or op == "next":
            v1, v2 = node[1], node[2]
            entry: Any = (op, v1, v2)
            t1, t2 = type(v1), type(v2)
            key: Any = (
                (op, t1, v1, t2, v2)
                if t1 in _SHAREABLE_LEAF_TYPES and t2 in _SHAREABLE_LEAF_TYPES
                else None
            )
        elif op == "and" or op == "or":
            args = node[1]
            if state == 0:
                stack.append((node, 1))
                for child in reversed(args):
                    stack.append((child, 0))
                continue
            n = len(args)
            items = tuple(results[-n:]) if n else ()
            if n:
                del results[-n:]
            key = entry = (op, items)
        elif op == "not":
            if state == 0:
                stack.append((node, 1))
                stack.append((node[1], 0))
                continue
            key = entry = ("not", results.pop())
        elif op == "const" or op == "action":
            v1 = node[1]
            entry = (op, v1)
            t1 = type(v1)
            key = (op, t1, v1) if t1 in _SHAREABLE_LEAF_TYPES else None
        else:
            raise _CannotSerialize(f"unsupported BExpr op {op!r}")
        i = memo.get(key) if key is not None else None
        if i is None:
            i = len(tab)
            if key is not None:
                memo[key] = i
            tab.append(entry)
        if id_memo is not None and key is not None:
            id_memo[id(node)] = i
        results.append(i)
    return results[0]


def serialize_semantics(sem: Any) -> dict[str, Any]:
    tab: list[Any] = []
    memo: dict[Any, int] = {}
    id_memo: dict[int, int] = {}

    def bx(x: tuple) -> int:
        return _bexpr_to_dag(x, tab, memo, id_memo)

    out = {
        "mode": sem.mode,
        "horizon": sem.horizon,
        "vars": [
            {
                "name": v.name,
                "kind": v.kind,
                **({"values": list(v.values)} if v.kind != "bool" else {}),
            }
            for v in sem.vars
        ],
        "init": bx(sem.init),
        "assume": bx(sem.assume),
        "bad": bx(sem.bad),
        "transitions": [{"name": t.name, "label": t.label, "rel": bx(t.rel)} for t in sem.transitions],
        "eventuallies": [bx(x) for x in sem.eventuallies],
        "always_eventuallies": [[bx(tr), bx(gl)] for tr, gl in sem.always_eventuallies],
        "justices": [bx(x) for x in sem.justices],
        "compassions": [[bx(en), bx(tk)] for en, tk in sem.compassions],
    }
    out["ast_nodes"] = tab
    return out


def _invoke_forge(
    subcmd: str,
    payload: dict[str, Any],
    *,
    forge_bin_path: Path | None = None,
    cadical_path: str | None = None,
    kernel_path: str | None = None,
    threads: int | None = None,
    kernel_protocol_verified: bool = False,
) -> dict[str, Any]:
    global _WORKER, _REQ_SEQ
    forge_bin = _require_forge(forge_bin_path if forge_bin_path is not None else resolve_forge_bin())

    pid = os.getpid()
    try:
        py_tempdir = runner._gettempdir_atomic()
    except OSError as e:  # no usable temporary directory: an ERROR (exit 2), not a traceback
        raise ToolError(f"temporary file error: no usable temporary directory ({e.strerror or e})") from e
    env_tmpdir = (
        os.environ.get("TMPDIR", "")
        if sys.platform != "win32"
        else f"{os.environ.get('TMPDIR', '')}|{os.environ.get('TEMP', '')}|{os.environ.get('TMP', '')}"
    )
    raw_line = b""
    rc_err: int | None = None
    with _WORKER_LOCK:
        _REQ_SEQ += 1
        req_id = _REQ_SEQ
        req_obj: dict[str, Any] = {"req_id": req_id, "cmd": subcmd, "payload": payload}
        if cadical_path is not None:
            req_obj["cadical"] = cadical_path
        if kernel_path is not None:
            req_obj["kernel"] = kernel_path
        if threads is not None:
            req_obj["threads"] = threads
        if kernel_protocol_verified:
            req_obj["kernel_protocol_verified"] = True
        req_line = json.dumps(req_obj, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"

        entry = _WORKER
        if (
            entry is None
            or entry[0] != pid
            or entry[1] != forge_bin
            or entry[2] != py_tempdir
            or entry[3] != env_tmpdir
            or entry[4].poll() is not None
        ):
            if entry is not None:
                _WORKER = None
                _close_proc_now(entry[4], entry[5])
            worker_tmpdir = py_tempdir
            child_env = dict(os.environ, TMPDIR=worker_tmpdir)
            if sys.platform == "win32":
                child_env["TEMP"] = worker_tmpdir
                child_env["TMP"] = worker_tmpdir
            popen_kw: dict[str, Any] = (
                {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                if sys.platform == "win32"
                else {"start_new_session": True}
            )
            try:
                proc = subprocess.Popen(
                    [forge_bin, "serve", "--parent-pid", str(pid)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env=child_env,
                    **popen_kw,
                )
            except OSError as e:
                raise ToolError(f"cannot run xiryu-forge ({forge_bin}): {e.strerror or e}") from e
            entry = (pid, forge_bin, py_tempdir, env_tmpdir, proc, worker_tmpdir)
            _WORKER = entry
        proc, worker_tmpdir = entry[4], entry[5]
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(req_line)
            proc.stdin.flush()
            raw_line = proc.stdout.readline()
        except OSError:
            raw_line = b""
        except BaseException:
            # Must discard worker on SIGALRM / KeyboardInterrupt / any abort so unread pipe
            # output from the interrupted request can never desync subsequent requests.
            _WORKER = None
            _close_proc_now(proc, worker_tmpdir)
            raise
        if not raw_line:
            _WORKER = None
            # Let a worker that ended by itself report its own exit code (exit 2: the memory cap of
            # xiryu-forge-rs/src/mem_cap.rs) before `_close_proc_now` kills whatever is left.
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
            _close_proc_now(proc, worker_tmpdir)
            rc_err = proc.returncode if proc.returncode is not None else -1

    if not raw_line:
        detail = "persistent worker EOF"
        if rc_err == 2:
            detail += " (exit 2: over the native memory limit XIRYU_MAX_MEMORY_MB, or a startup error)"
        raise ToolError(runner._abnormal("xiryu-forge", rc_err if rc_err is not None else -1, detail))

    try:
        line_str = raw_line.decode("utf-8").strip()
    except UnicodeDecodeError as e:
        raise ToolError("xiryu-forge wrote non-UTF-8 output") from e

    if not line_str.startswith("{"):
        raise ToolError(f"xiryu-forge wrote unexpected output: {line_str!r}")
    try:
        data = json.loads(line_str)
    except json.JSONDecodeError as e:
        raise ToolError(f"xiryu-forge wrote invalid JSON: {e}") from e
    if type(data.get("req_id")) is not int or data.get("req_id") != req_id:
        with _WORKER_LOCK:
            if _WORKER is not None and _WORKER[4] is proc:
                _WORKER = None
            _close_proc_now(proc, worker_tmpdir)
        raise ToolError(
            f"xiryu-forge response req_id mismatch (expected {req_id}, got {data.get('req_id')!r})"
        )
    err_kind = data.get("error_kind")
    if err_kind is not None:
        msg = str(data.get("message", "xiryu-forge error"))
        if err_kind == "limit":
            raise bc.XryLimitError(msg)
        if err_kind == "spec":
            raise bc.XrySpecError(msg)
        if err_kind == "domain_mismatch":
            import domain_engine
            raise domain_engine.DomainMismatchError(msg)
        if err_kind == "sql_extract":
            import sql_extract
            raise sql_extract.SqlExtractError(msg)
        if err_kind == "config_extract":
            import config_extract
            raise config_extract.ConfigExtractError(msg)
        if err_kind == "solver":
            raise SolverError(msg)
        if err_kind == "budget":
            import domain_tv
            raise domain_tv.ExploreBudget(msg)
        if err_kind == "tool_not_found":
            raise ToolNotFoundError(msg)
        if err_kind == "tool":
            raise ToolError(msg)
        raise XiryuError(msg)
    return data


def _decode_spec_ir(data: dict[str, Any]) -> bc.Spec:
    """Reconstruct trace data classes from the forge's postorder expression table."""
    if data["schema"] != "xiryu-spec-ir/v1":
        raise ToolError(STALE_FORGE_MSG)
    decls = tuple(bc.Decl(name, kind, tuple(values)) for name, kind, values in data["decls"])
    atoms = tuple((d.name, v) for d in decls for v in ((None,) if d.kind == "bool" else d.values))
    nodes: list[Any] = []

    def lookup(table: Sequence[Any], i: int) -> Any:
        if type(i) is not int or i < 0 or i >= len(table):
            raise ToolError("invalid index in xiryu-forge spec IR")
        return table[i]

    def node(i: int) -> Any:
        return lookup(nodes, i)

    action_names = [a[0] for a in data["actions"]]
    for row in data["ast_nodes"]:
        match row:
            case ["const", value]:
                nodes.append(bc.BoolConst(value))
            case ["lit", positive, is_next, idx]:
                nodes.append(bc.LitNode(positive, is_next, lookup(atoms, idx)))
            case ["act", positive, name, idx] if lookup(action_names, idx) == name:
                nodes.append(bc.ActionTaken(positive, name))
            case ["not", sub]:
                nodes.append(bc.NotNode(node(sub)))
            case ["and" | "or" as op, items]:
                ctor = bc.AndNode if op == "and" else bc.OrNode
                nodes.append(ctor(tuple(node(i) for i in items)))
            case ["imp", lhs, rhs]:
                nodes.append(bc.ImpNode(node(lhs), node(rhs)))
            case ["iff", lhs, rhs, negated]:
                nodes.append(bc.IffNode(node(lhs), node(rhs), negated))
            case _:
                raise ToolError("invalid expression in xiryu-forge spec IR")

    actions = tuple(bc.Action(name, node(g), node(e), tuple(frame), line, file)
                    for name, g, e, frame, line, file in data["actions"])

    def _decode_map(row):
        name, index, is_set, key_kind, keys, kind, values, cells, line, file, *rest = row
        norm_keys = tuple(tuple(k) if isinstance(k, list) else k for k in keys)
        domains = tuple((ak, tuple(aks)) for ak, aks in rest[0]) if rest else ((key_kind, norm_keys),)
        return bc.MapInfo(name, index, is_set, key_kind, norm_keys, kind, tuple(values), tuple(cells),
                          line, file, domains)

    def _decode_origin(row):
        template, key, line, file, param = row
        return (
            template,
            tuple(key) if isinstance(key, list) else key,
            line,
            file,
            tuple(param) if isinstance(param, list) else param,
        )

    maps = tuple(_decode_map(row) for row in data["maps"])
    return bc.Spec(
        mode=data["mode"], steps=data["steps"], decls=decls, atoms=atoms, actions=actions, maps=maps,
        public_names=data["public_names"],
        action_origins={k: _decode_origin(v) for k, v in data["action_origins"].items()},
        init_origins=[None if x is None else tuple(x) for x in data["init_origins"]],
        inits=[node(i) for i in data["inits"]],
        rules=[node(i) for i in data["rules"]],
        transitions=[node(i) for i in data["transitions"]],
        forbids=[node(i) for i in data["forbids"]],
        eventuallies=[node(i) for i in data["eventuallies"]],
        always_eventuallies=[(node(a), node(b)) for a, b in data["always_eventuallies"]],
        justices=[node(i) for i in data["justices"]],
        compassions=[(node(a), node(b)) for a, b in data["compassions"]],
    )


def parse_spec_rust(text: str, base_dir: Path | None = None, source_name: str | None = None) -> bc.Spec:
    """Parse .xry including its includes in the native worker, without a solver or a Python fallback."""
    # A reused worker retains the directory in which it started.
    payload = {"spec_text": text, "base_dir": str(base_dir.absolute()) if base_dir is not None else None,
               "source_name": source_name}
    data = _invoke_forge("spec-ir", payload, forge_bin_path=active_forge_bin())
    try:
        return _decode_spec_ir(data)
    except (KeyError, TypeError, ValueError, IndexError, AttributeError) as exc:
        raise ToolError(f"invalid xiryu-forge spec IR: {exc}") from exc


def verify_spec_rust(
    spec: bc.Spec,
    cadical_path: str,
    kernel_path: str,
    *,
    forge_bin_path: Path | None = None,
) -> VerifyResult:
    """Run `verify-spec` via `xiryu-forge` (a spec it cannot serialize is a `ToolError`)."""
    try:
        spec_json = serialize_spec(spec)
    except _CannotSerialize as e:
        raise ToolError(f"xiryu-forge cannot serialize spec ({e})") from e
    data = _invoke_forge(
        "verify-spec",
        spec_json,
        forge_bin_path=forge_bin_path,
        cadical_path=cadical_path,
        kernel_path=kernel_path,
        threads=_default_threads(),
        kernel_protocol_verified=True,
    )
    return VerifyResult(
        status=data["status"],
        mode=data["mode"],
        phase=data.get("phase", ""),
        trace=data.get("trace"),
        loop_start=data.get("loop_start"),
        detail=data.get("detail", ""),
    )


def validate_translation_rust(
    sem: Any,
    spec: bc.Spec,
    jobs: list[tuple[str, str, int, Any, tuple, bool]],
    cadical_path: str,
    kernel_path: str,
    t_start: float,
    *,
    include_transitions: bool = False,
    forge_bin_path: Path | None = None,
) -> Any:
    """Run `tv` via `xiryu-forge`; returns a TVResult (an input it cannot serialize is a `ToolError`)."""
    import domain_tv

    try:
        payload = {"semantics": serialize_semantics(sem), "spec": serialize_spec(spec)}
    except _CannotSerialize as e:
        raise ToolError(f"xiryu-forge cannot serialize TV input ({e})") from e
    if include_transitions:
        payload["include_transitions"] = True
    data = _invoke_forge(
        "tv",
        payload,
        forge_bin_path=forge_bin_path,
        cadical_path=cadical_path,
        kernel_path=kernel_path,
        threads=_default_threads(),
        kernel_protocol_verified=True,
    )
    elapsed = time.monotonic() - t_start
    raw_obs = data.get("obligations", [])
    if not isinstance(raw_obs, list):
        return domain_tv.TVResult(
            domain_tv.TV_ERROR,
            "internal inconsistency: malformed obligations list in TV response from xiryu-forge",
            [],
            elapsed,
            sem,
        )
    obligations: list[Any] = []
    for o in raw_obs:
        if (
            not isinstance(o, dict)
            or not isinstance(o.get("name"), str)
            or not isinstance(o.get("status"), str)
            or isinstance(o.get("num_vars"), bool)
            or not isinstance(o.get("num_vars"), int)
            or isinstance(o.get("num_clauses"), bool)
            or not isinstance(o.get("num_clauses"), int)
            or isinstance(o.get("seconds"), bool)
            or not isinstance(o.get("seconds"), (int, float))
        ):
            return domain_tv.TVResult(
                domain_tv.TV_ERROR,
                "internal inconsistency: malformed TV obligation entry from xiryu-forge",
                obligations,
                elapsed,
                sem,
            )
        obligations.append(
            domain_tv.Obligation(
                name=o["name"],
                status=o["status"],
                num_vars=int(o["num_vars"]),
                num_clauses=int(o["num_clauses"]),
                seconds=float(o["seconds"]),
            )
        )
    expected_names = [j[0] for j in jobs]
    got_names = [o.name for o in obligations]
    status = data.get("status")

    if status == domain_tv.TV_PASS:
        if got_names != expected_names or any(o.status != "UNSAT" for o in obligations):
            return domain_tv.TVResult(
                domain_tv.TV_ERROR,
                f"internal inconsistency: Rust TV obligations mismatch (expected {expected_names}, got {[(o.name, o.status) for o in obligations]})",
                obligations,
                elapsed,
                sem,
            )
        return domain_tv.TVResult(status, data.get("reason", ""), obligations, elapsed, sem)

    if status == domain_tv.TV_FAIL:
        w = data.get("witness")
        n_obs = len(obligations)
        job_by_name = {j[0]: j for j in jobs}
        if (
            n_obs == 0
            or n_obs > len(expected_names)
            or got_names != expected_names[:n_obs]
            or any(o.status != "UNSAT" for o in obligations[:-1])
            or obligations[-1].status != "SAT"
            or not isinstance(w, dict)
            or w.get("ob_name") != obligations[-1].name
            or w.get("ob_name") not in job_by_name
        ):
            return domain_tv.TVResult(
                domain_tv.TV_ERROR,
                "internal inconsistency: malformed TV FAIL response from xiryu-forge",
                obligations,
                elapsed,
                sem,
            )
        _nm, a_desc, layers, a_ast, b_expr, _inc = job_by_name[w["ob_name"]]
        s = w.get("s")
        s2 = w.get("s2")
        chosen_action = w.get("chosen_action")
        raw_val_a = w.get("val_a")
        raw_val_b = w.get("val_b")
        if (
            not isinstance(s, dict)
            or (s2 is not None and not isinstance(s2, dict))
            or (chosen_action is not None and not isinstance(chosen_action, str))
            or not isinstance(raw_val_a, bool)
            or not isinstance(raw_val_b, bool)
        ):
            return domain_tv.TVResult(
                domain_tv.TV_ERROR,
                "internal inconsistency: malformed TV FAIL witness from xiryu-forge",
                obligations,
                elapsed,
                sem,
            )
        val_a = raw_val_a
        val_b = raw_val_b
        if layers != (2 if s2 is not None else 1):
            return domain_tv.TVResult(
                domain_tv.TV_ERROR,
                f"internal inconsistency: obligation {w['ob_name']} witness arity mismatch",
                obligations,
                elapsed,
                sem,
            )
        try:
            py_val_a = domain_tv._eval_a(a_ast, s, s2, action=chosen_action)
            py_val_b = domain_tv.eval_b(b_expr, s, s2, action=chosen_action)
        except (KeyError, TypeError, ValueError) as exc:
            return domain_tv.TVResult(
                domain_tv.TV_ERROR,
                f"internal inconsistency: obligation {w['ob_name']} witness evaluation error ({exc})",
                obligations,
                elapsed,
                sem,
            )
        if py_val_a != val_a or py_val_b != val_b or py_val_a == py_val_b:
            return domain_tv.TVResult(
                domain_tv.TV_ERROR,
                f"internal inconsistency: obligation {w['ob_name']} witness evaluation mismatch "
                f"(rust=({val_a},{val_b}) python=({py_val_a},{py_val_b}))",
                obligations,
                elapsed,
                sem,
            )
        where = f"s = {domain_tv.format_state(sem, s)}"
        if s2 is not None:
            where += f", s' = {domain_tv.format_state(sem, s2, base=s)}"
        if chosen_action is not None:
            where += f", action = {chosen_action}"
        side_a = f"the translator's .xry ({a_desc}) {'holds' if val_a else 'does not hold'}"
        side_b = f"the independent semantics {'holds' if val_b else 'does not hold'}"
        reason = (
            f"obligation {w['ob_name']} is satisfiable (sides differ; the model was re-evaluated on both "
            f"sides): for {where}: {side_a}, {side_b}"
        )
        return domain_tv.TVResult(domain_tv.TV_FAIL, reason, obligations, elapsed, sem)

    if status == domain_tv.TV_ERROR:
        return domain_tv.TVResult(domain_tv.TV_ERROR, data.get("reason", "translation validation error"), obligations, elapsed, sem)

    return domain_tv.TVResult(domain_tv.TV_ERROR, f"unexpected TV status {status!r}", obligations, elapsed, sem)


def explore_rust(
    sem: Any,
    explore_mode: str,
    max_states: int,
    deadline: float | None,
    *,
    forge_bin_path: Path | None = None,
) -> Any:
    """Run `explore` / `explore_induction` / `explore_ltl` via `xiryu-forge`."""
    import domain_tv

    timeout_ms: int | None = None
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise domain_tv.ExploreBudget("explicit search timed out")
        timeout_ms = max(1, int(rem * 1000))

    try:
        sem_json = serialize_semantics(sem)
    except _CannotSerialize as e:
        raise ToolError(f"xiryu-forge cannot serialize semantics ({e})") from e
    data = _invoke_forge(
        "explore",
        {
            "explore_mode": explore_mode,
            "max_states": max_states,
            "timeout_ms": timeout_ms,
            "semantics": sem_json,
        },
        forge_bin_path=forge_bin_path,
    )
    return domain_tv.ExploreResult(
        status=data["status"],
        depth=data.get("depth"),
        states=int(data["states"]),
    )


def decl_compile_rust(
    schema_source: str | Path,
    spec_text: str,
    *,
    base_dir: Path | None = None,
    source_name: str | None = None,
    templates_dir: Path | None = None,
    disabled_macros: frozenset[str] = frozenset(),
    expr_macro_overrides: dict[str, bool] | None = None,
    disabled_effect_macros: frozenset[str] = frozenset(),
    include_metadata: bool = False,
    forge_bin_path: Path | None = None,
) -> dict[str, Any]:
    """Run `decl-compile` via `xiryu-forge`, returning Rust Path A `.xry` and Path B `semantics`."""
    import declarative_schema

    tdir = templates_dir if templates_dir is not None else declarative_schema.TEMPLATES_DIR
    payload: dict[str, Any] = {
        "schema_source": str(schema_source.absolute() if isinstance(schema_source, Path) else schema_source),
        "spec_text": spec_text,
        "base_dir": str(base_dir.absolute()) if base_dir is not None else None,
        "source_name": source_name,
        "templates_dir": str(tdir),
        "disabled_macros": sorted(disabled_macros),
        "expr_macro_overrides": dict(expr_macro_overrides) if expr_macro_overrides else None,
        "disabled_effect_macros": sorted(disabled_effect_macros),
    }
    if include_metadata:
        payload["include_metadata"] = True
    return _invoke_forge("decl-compile", payload, forge_bin_path=forge_bin_path)


def meta_generate_rust(
    spec_text: str,
    *,
    schema_source: str | Path | None = None,
    base_dir: Path | None = None,
    source_name: str | None = None,
    templates_dir: Path | None = None,
    forge_bin_path: Path | None = None,
) -> dict[str, Any]:
    """Generate existing `#4` `meta` mutations directly via `xiryu-forge` (without solving or parsing labels)."""
    payload: dict[str, Any] = {
        "spec_text": spec_text,
        "base_dir": str(base_dir.absolute()) if base_dir is not None else None,
        "source_name": source_name,
    }
    if schema_source is not None:
        import declarative_schema

        tdir = templates_dir if templates_dir is not None else declarative_schema.TEMPLATES_DIR
        payload["schema_source"] = str(schema_source.absolute() if isinstance(schema_source, Path) else schema_source)
        payload["templates_dir"] = str(tdir)
    return _invoke_forge("meta-generate", payload, forge_bin_path=forge_bin_path)


def decl_check_rust(
    schema_source: str | Path,
    spec_text: str,
    cadical_path: str,
    kernel_path: str,
    *,
    base_dir: Path | None = None,
    source_name: str | None = None,
    templates_dir: Path | None = None,
    auto_steps: int | None = None,
    require_reference: bool = False,
    reference_timeout_s: float = 60.0,
    max_states: int = 50_000,
    disabled_macros: frozenset[str] = frozenset(),
    expr_macro_overrides: dict[str, bool] | None = None,
    disabled_effect_macros: frozenset[str] = frozenset(),
    include_xry: bool = False,
    forge_bin_path: Path | None = None,
) -> dict[str, Any]:
    """Run full declarative single-spec check (`decl-check`) via `xiryu-forge`."""
    import declarative_schema

    tdir = templates_dir if templates_dir is not None else declarative_schema.TEMPLATES_DIR
    runner_timeout_val: float | None
    if math.isnan(reference_timeout_s) or reference_timeout_s < 0.0:
        raise ToolError("--reference-timeout must be a non-negative number (not NaN)")
    if math.isinf(reference_timeout_s):
        runner_timeout_val = None
    else:
        runner_timeout_val = float(reference_timeout_s)

    payload: dict[str, Any] = {
        "schema_source": str(schema_source.absolute() if isinstance(schema_source, Path) else schema_source),
        "spec_text": spec_text,
        "base_dir": str(base_dir.absolute()) if base_dir is not None else None,
        "source_name": source_name,
        "templates_dir": str(tdir),
        "auto_steps": auto_steps,
        "require_reference": bool(require_reference),
        "reference_timeout_s": runner_timeout_val,
        "max_states": int(max_states),
        "disabled_macros": sorted(disabled_macros),
        "expr_macro_overrides": dict(expr_macro_overrides) if expr_macro_overrides else None,
        "disabled_effect_macros": sorted(disabled_effect_macros),
        "include_xry": bool(include_xry),
    }
    return _invoke_forge(
        "decl-check",
        payload,
        forge_bin_path=forge_bin_path,
        cadical_path=cadical_path,
        kernel_path=kernel_path,
        threads=_default_threads(),
        kernel_protocol_verified=True,
    )


def sql_extract_rust(
    inputs: Any,
    *,
    dialect: Any = None,
    releases_path: Any = None,
    allow_rollback: Any = False,
    horizon: Any = None,
    checks: Any = None,
    forge_bin_path: Path | None = None,
) -> str:
    """Lower SQL migration input(s) (+ optional releases manifest) via `xiryu-forge`."""
    import sql_extract

    if isinstance(inputs, (str, Path)):
        raw_inputs: list[Any] = [inputs]
    elif isinstance(inputs, Sequence) and not isinstance(inputs, (bytes, bytearray)):
        raw_inputs = list(inputs)
    else:
        raise sql_extract.SqlExtractError("inputs must be a sequence of file/directory paths or '-'")

    norm_inputs: list[str] = []
    for entry in raw_inputs:
        if not isinstance(entry, (str, Path)):
            raise sql_extract.SqlExtractError(f"invalid SQL input path {entry!r}")
        norm_inputs.append(str(entry))

    rel_str: str | None
    if releases_path is None:
        rel_str = None
    elif isinstance(releases_path, (str, Path)):
        rel_str = str(releases_path)
    else:
        raise sql_extract.SqlExtractError(f"releases manifest path must be a path or string, got {releases_path!r}")

    if dialect is not None and not isinstance(dialect, str):
        raise sql_extract.SqlExtractError(
            f"unsupported SQL dialect {dialect!r}; expected one of {', '.join(sql_extract.SUPPORTED_DIALECTS)}"
        )

    if not isinstance(allow_rollback, bool):
        raise sql_extract.SqlExtractError(f"allow_rollback must be a boolean, got {allow_rollback!r}")

    if horizon is not None and (
        isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < -(1 << 62) or horizon > (1 << 62)
    ):
        raise sql_extract.SqlExtractError(
            f"horizon must be an integer in 0..{sql_extract.MAX_HORIZON}, got {horizon!r}"
        )

    norm_checks: list[str] | str | None
    if checks is None:
        norm_checks = None
    elif isinstance(checks, str):
        norm_checks = checks
    elif isinstance(checks, Sequence) and not isinstance(checks, (bytes, bytearray)):
        norm_checks = []
        for entry in checks:
            if not isinstance(entry, str):
                raise sql_extract.SqlExtractError(f"checks: check policy name must be a string, got {entry!r}")
            norm_checks.append(entry)
    else:
        raise sql_extract.SqlExtractError(f"checks: invalid checks parameter {checks!r}")

    stdin_text: str | None = None
    if (
        norm_inputs.count("-") == 1
        and (rel_str is None or Path(rel_str).is_file())
        and (dialect is None or dialect.lower() in sql_extract.SUPPORTED_DIALECTS)
        and (horizon is None or 0 <= horizon <= sql_extract.MAX_HORIZON)
    ):
        try:
            raw_buf = getattr(sys.stdin, "buffer", None)
            if raw_buf is not None:
                stdin_text = raw_buf.read().decode("utf-8")
            else:
                stdin_text = sys.stdin.read()
        except (OSError, UnicodeDecodeError) as e:
            raise sql_extract.SqlExtractError(f"cannot read SQL from stdin: {e}") from e

    payload: dict[str, Any] = {
        "inputs": norm_inputs,
        "dialect": dialect,
        "releases_path": rel_str,
        "allow_rollback": allow_rollback,
        "horizon": horizon,
        "checks": norm_checks,
        "stdin_text": stdin_text,
        "cwd": os.getcwd(),
    }
    data = _invoke_forge("sql-extract", payload, forge_bin_path=forge_bin_path)
    return str(data["sqlm"])


def config_detect_format_rust(
    text: str,
    filename: str = "",
    *,
    forge_bin_path: Path | None = None,
) -> str:
    """Detect infrastructure config format (`compose`/`k8s`/`terraform`) via `xiryu-forge`."""
    import config_extract

    if not isinstance(filename, str):
        raise config_extract.ConfigExtractError(
            f"filename must be a string, got {type(filename).__name__}"
        )
    if not isinstance(text, str):
        file_hint = f" for {filename!r}" if filename else ""
        raise config_extract.ConfigExtractError(
            f"cannot detect config format{file_hint}: empty input"
        )
    payload: dict[str, Any] = {
        "action": "detect",
        "text": text,
        "filename": filename,
    }
    data = _invoke_forge("config-extract", payload, forge_bin_path=forge_bin_path)
    return str(data["format"])


def config_extract_rust(
    text: str,
    *,
    fmt: str = "auto",
    filename: str = "",
    max_replicas: int = 4,
    emit_pools: bool = False,
    ignore_kinds: Collection[str] = (),
    forge_bin_path: Path | None = None,
) -> str:
    """Extract Compose / K8s / Terraform config into `.dsl` via `xiryu-forge`."""
    import config_extract

    if not isinstance(fmt, str):
        raise config_extract.ConfigExtractError(
            f"unsupported config format {fmt!r} (expected one of: {', '.join(config_extract.SUPPORTED_FORMATS)})"
        )
    if not isinstance(filename, str):
        raise config_extract.ConfigExtractError(
            f"filename must be a string, got {type(filename).__name__}"
        )
    if not isinstance(max_replicas, int) or isinstance(max_replicas, bool) or max_replicas < 1:
        raise config_extract.ConfigExtractError(
            f"max_replicas must be a positive integer, got {max_replicas!r}"
        )
    if isinstance(ignore_kinds, (str, bytes, bytearray)) or not isinstance(ignore_kinds, Collection):
        raise config_extract.ConfigExtractError(
            f"--ignore-kind requires a collection of kind strings, not {type(ignore_kinds).__name__}"
        )
    norm_ignore_kinds: list[str] = []
    for k in ignore_kinds:
        if not isinstance(k, str):
            raise config_extract.ConfigExtractError(
                f"--ignore-kind entries must be strings, got {k!r}"
            )
        norm_ignore_kinds.append(k)
    if not isinstance(text, str):
        if fmt == "auto":
            file_hint = f" for {filename!r}" if filename else ""
            raise config_extract.ConfigExtractError(
                f"cannot detect config format{file_hint}: empty input"
            )
        raise config_extract.ConfigExtractError(
            f"config text must be a string, got {type(text).__name__}"
        )

    payload: dict[str, Any] = {
        "action": "extract",
        "format": fmt,
        "text": text,
        "filename": filename,
        "max_replicas": max_replicas,
        "emit_pools": bool(emit_pools),
        "ignore_kinds": norm_ignore_kinds,
    }
    data = _invoke_forge("config-extract", payload, forge_bin_path=forge_bin_path)
    for w in data.get("warnings") or ():
        print(w, file=sys.stderr)
    return str(data["dsl"])
