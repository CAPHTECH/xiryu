"""Bridge between Python `xiryu-forge` and the accelerated `xiryu-forge` Rust binary.

Architecture & trust boundary:
- `xiryu-forge` (Rust) is an UNTRUSTED frontend accelerator (just like Python `xiryu-forge/`).
- Every UNSAT proof MUST still be certified by the isolated `xiryu-kernel` TCB binary.
- `XIRYU_NO_RUST_FORGE=1` disables this bridge for pure-Python A/B parity & benchmark runs.
- `XIRYU_REQUIRE_RUST_FORGE=1` fails closed (`ToolNotFoundError` / `ToolError`) if the Rust
  binary is unavailable (enforced in CI).
"""
from __future__ import annotations

import atexit
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import bmc_compiler as bc
import runner
from runner import SolverError, ToolError, ToolNotFoundError, VerifyResult, XiryuError

_REPO_ROOT = Path(__file__).resolve().parent.parent
FORGE_PROTOCOL = "xiryu-forge protocol 1"
STALE_FORGE_MSG = "xiryu-forge binary is stale or incompatible; run cd xiryu-forge-rs && cargo build --release"
_forge_protocol_ok: set[tuple] = set()
_WORKER_LOCK = threading.Lock()
# (pid, forge_bin_str, tmpdir_val, Popen)
_WORKER: tuple[int, str, str, subprocess.Popen[bytes]] | None = None


def close_worker() -> None:
    """Terminate the persistent `xiryu-forge serve` worker in this process (safe in atexit/cleanup)."""
    global _WORKER
    with _WORKER_LOCK:
        entry = _WORKER
        _WORKER = None
    if entry is None:
        return
    proc = entry[3]
    try:
        if proc.stdin is not None:
            proc.stdin.close()
    except OSError:
        pass
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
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


atexit.register(close_worker)


def _reset_worker_after_fork() -> None:
    """Drop inherited parent worker handle in a forked child without killing parent's worker."""
    global _WORKER, _WORKER_LOCK
    entry = _WORKER
    _WORKER = None
    _WORKER_LOCK = threading.Lock()
    if entry is not None:
        proc = entry[3]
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
    """Internal signal to fall back to Python for edge-case ASTs not representable cleanly."""


def resolve_forge_bin() -> Path:
    """Resolve `xiryu-forge` binary: XIRYU_FORGE > newer executable of release/debug > release."""
    env_val = os.environ.get("XIRYU_FORGE", "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    release_bin = _REPO_ROOT / "xiryu-forge-rs/target/release/xiryu-forge"
    debug_bin = _REPO_ROOT / "xiryu-forge-rs/target/debug/xiryu-forge"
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
        code, out, _ = runner._run_tool([str(bin_path), "--protocol"], "xiryu-forge")
        if code != 0 or out != FORGE_PROTOCOL + "\n":
            got = runner._last_line(out) or "no protocol line"
            raise ToolError(
                f"{STALE_FORGE_MSG} ({bin_path}: `--protocol` gave exit {code} and {got!r}, "
                f"expected {FORGE_PROTOCOL!r})"
            )
        _forge_protocol_ok.add(key)
    return str(bin_path)


def active_forge_bin() -> Path | None:
    """Return verified `xiryu-forge` binary Path, None if disabled/absent when optional."""
    if os.environ.get("XIRYU_NO_RUST_FORGE", "").strip() == "1":
        return None
    explicit = os.environ.get("XIRYU_FORGE", "").strip()
    bin_path = resolve_forge_bin()
    if bin_path.is_file() and os.access(bin_path, os.X_OK):
        _require_forge(bin_path)
        return bin_path
    if explicit:
        raise ToolNotFoundError(f"XIRYU_FORGE points to missing or non-executable binary: {bin_path}")
    if os.environ.get("XIRYU_REQUIRE_RUST_FORGE", "").strip() == "1":
        raise ToolNotFoundError(
            f"XIRYU_REQUIRE_RUST_FORGE=1 but xiryu-forge binary not built: {bin_path} "
            "(run `cd xiryu-forge-rs && cargo build --release`)"
        )
    return None


def _default_threads() -> int:
    env_threads = os.environ.get("XIRYU_FORGE_THREADS", "").strip()
    if env_threads:
        try:
            n = int(env_threads)
            if n >= 1:
                return min(8, n)
        except ValueError:
            pass
    if hasattr(os, "sched_getaffinity"):
        try:
            n = len(os.sched_getaffinity(0))
            if n > 0:
                return min(8, n)
        except OSError:
            pass
    return min(8, os.cpu_count() or 1)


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


def serialize_spec(spec: bc.Spec) -> dict[str, Any]:
    atom_slot = {a: i for i, a in enumerate(spec.atoms)}
    act_slot = {a.name: i for i, a in enumerate(spec.actions)}
    return {
        "mode": spec.mode,
        "steps": spec.steps,
        "decls": [
            {"name": d.name, "kind": d.kind, "values": list(d.values)}
            for d in spec.decls
        ],
        "atoms": [[a[0], a[1]] for a in spec.atoms],
        "inits": [_ast_to_json(x, atom_slot, act_slot) for x in spec.inits],
        "rules": [_ast_to_json(x, atom_slot, act_slot) for x in spec.rules],
        "transitions": [_ast_to_json(x, atom_slot, act_slot) for x in spec.transitions],
        "actions": [
            {
                "name": a.name,
                "guard": _ast_to_json(a.guard, atom_slot, act_slot),
                "effect": _ast_to_json(a.effect, atom_slot, act_slot),
            }
            for a in spec.actions
        ],
        "forbids": [_ast_to_json(x, atom_slot, act_slot) for x in spec.forbids],
        "eventuallies": [_ast_to_json(x, atom_slot, act_slot) for x in spec.eventuallies],
        "always_eventuallies": [
            [_ast_to_json(tr, atom_slot, act_slot), _ast_to_json(gl, atom_slot, act_slot)]
            for tr, gl in spec.always_eventuallies
        ],
        "justices": [_ast_to_json(x, atom_slot, act_slot) for x in spec.justices],
        "compassions": [
            [_ast_to_json(en, atom_slot, act_slot), _ast_to_json(tk, atom_slot, act_slot)]
            for en, tk in spec.compassions
        ],
    }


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


def serialize_semantics(sem: Any) -> dict[str, Any]:
    return {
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
        "init": _bexpr_to_json(sem.init),
        "assume": _bexpr_to_json(sem.assume),
        "bad": _bexpr_to_json(sem.bad),
        "transitions": [
            {"name": t.name, "label": t.label, "rel": _bexpr_to_json(t.rel)}
            for t in sem.transitions
        ],
        "eventuallies": [_bexpr_to_json(x) for x in sem.eventuallies],
        "always_eventuallies": [
            [_bexpr_to_json(tr), _bexpr_to_json(gl)] for tr, gl in sem.always_eventuallies
        ],
        "justices": [_bexpr_to_json(x) for x in sem.justices],
        "compassions": [
            [_bexpr_to_json(en), _bexpr_to_json(tk)] for en, tk in sem.compassions
        ],
    }


def _close_proc_now(proc: subprocess.Popen[bytes]) -> None:
    for pipe in (proc.stdin, proc.stdout):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass
    try:
        if proc.poll() is None:
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=1.0)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _invoke_forge(
    subcmd: str,
    payload: dict[str, Any],
    *,
    cadical_path: str | None = None,
    kernel_path: str | None = None,
    threads: int | None = None,
    kernel_protocol_verified: bool = False,
) -> dict[str, Any]:
    global _WORKER
    forge_bin = _require_forge(resolve_forge_bin())
    req_obj: dict[str, Any] = {"cmd": subcmd, "payload": payload}
    if cadical_path is not None:
        req_obj["cadical"] = cadical_path
    if kernel_path is not None:
        req_obj["kernel"] = kernel_path
    if threads is not None:
        req_obj["threads"] = threads
    if kernel_protocol_verified:
        req_obj["kernel_protocol_verified"] = True
    req_line = json.dumps(req_obj, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"

    pid = os.getpid()
    tmpdir = os.environ.get("TMPDIR", "")
    raw_line = b""
    rc_err: int | None = None
    with _WORKER_LOCK:
        entry = _WORKER
        if (
            entry is None
            or entry[0] != pid
            or entry[1] != forge_bin
            or entry[2] != tmpdir
            or entry[3].poll() is not None
        ):
            if entry is not None:
                _WORKER = None
                _close_proc_now(entry[3])
            try:
                proc = subprocess.Popen(
                    [forge_bin, "serve"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            except OSError as e:
                raise ToolError(f"cannot run xiryu-forge ({forge_bin}): {e.strerror or e}") from e
            entry = (pid, forge_bin, tmpdir, proc)
            _WORKER = entry
        proc = entry[3]
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(req_line)
            proc.stdin.flush()
            raw_line = proc.stdout.readline()
        except OSError:
            raw_line = b""
        if not raw_line:
            _WORKER = None
            _close_proc_now(proc)
            rc_err = proc.returncode if proc.returncode is not None else -1

    if not raw_line:
        raise ToolError(runner._abnormal("xiryu-forge", rc_err if rc_err is not None else -1, "persistent worker EOF"))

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
    err_kind = data.get("error_kind")
    if err_kind is not None:
        msg = str(data.get("message", "xiryu-forge error"))
        if err_kind == "solver":
            raise SolverError(msg)
        if err_kind == "budget":
            import domain_tv
            raise domain_tv.ExploreBudget(msg)
        if err_kind == "tool":
            raise ToolError(msg)
        raise XiryuError(msg)
    return data


def verify_spec_rust(spec: bc.Spec, cadical_path: str, kernel_path: str) -> VerifyResult | None:
    """Run `verify-spec` via `xiryu-forge`; returns None if serialization must fall back."""
    try:
        spec_json = serialize_spec(spec)
    except _CannotSerialize:
        return None
    data = _invoke_forge(
        "verify-spec",
        spec_json,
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
    sem: Any, spec: bc.Spec, cadical_path: str, kernel_path: str, t_start: float
) -> Any | None:
    """Run `tv` via `xiryu-forge`; returns TVResult or None to fall back on edge serialization."""
    import domain_tv

    try:
        payload = {"semantics": serialize_semantics(sem), "spec": serialize_spec(spec)}
    except _CannotSerialize:
        return None
    data = _invoke_forge(
        "tv",
        payload,
        cadical_path=cadical_path,
        kernel_path=kernel_path,
        threads=_default_threads(),
        kernel_protocol_verified=True,
    )
    obligations = [
        domain_tv.Obligation(
            name=o["name"],
            status=o["status"],
            num_vars=int(o["num_vars"]),
            num_clauses=int(o["num_clauses"]),
            seconds=float(o["seconds"]),
        )
        for o in data.get("obligations", [])
    ]
    reason = data.get("reason", "")
    w = data.get("witness")
    if data["status"] == domain_tv.TV_FAIL and isinstance(w, dict):
        s = w["s"]
        s2 = w.get("s2")
        chosen_action = w.get("chosen_action")
        val_a = bool(w["val_a"])
        val_b = bool(w["val_b"])
        where = f"s = {domain_tv.format_state(sem, s)}"
        if s2 is not None:
            where += f", s' = {domain_tv.format_state(sem, s2, base=s)}"
        if chosen_action is not None:
            where += f", action = {chosen_action}"
        side_a = f"the translator's .xry ({w['a_desc']}) {'holds' if val_a else 'does not hold'}"
        side_b = f"the independent semantics {'holds' if val_b else 'does not hold'}"
        reason = (
            f"obligation {w['ob_name']} is satisfiable (sides differ; the model was re-evaluated on both "
            f"sides): for {where}: {side_a}, {side_b}"
        )
    return domain_tv.TVResult(
        status=data["status"],
        reason=reason,
        obligations=obligations,
        seconds=time.monotonic() - t_start,
        semantics=sem,
    )


def explore_rust(sem: Any, explore_mode: str, max_states: int, deadline: float | None) -> Any | None:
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
    except _CannotSerialize:
        return None
    data = _invoke_forge(
        "explore",
        {
            "explore_mode": explore_mode,
            "max_states": max_states,
            "timeout_ms": timeout_ms,
            "semantics": sem_json,
        },
    )
    return domain_tv.ExploreResult(
        status=data["status"],
        depth=data.get("depth"),
        states=int(data["states"]),
    )
