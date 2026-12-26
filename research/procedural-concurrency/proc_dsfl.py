"""Isolated research PoC (#316): minimal procedural concurrency DSFL -> .xry.

Strictly separates:
- Path A: `compile_to_xry()` lowering procedural AST to existing `.xry` specs.
- Path B: `explore_ast_reference()` direct AST interpreter + BFS enumerator.
- Independent `.xry` BFS checker: `explore_xry_text()` + `verify_correspondence()`.

Python 3.11+ stdlib only; leaves Xiryu Core and CLI untouched.
"""
from __future__ import annotations

import ast
import copy
import itertools
import json
import re
import subprocess
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# AST Definitions
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SharedVar:
    name: str
    size: int | None  # None = scalar, int = fixed array length
    var_type: str  # "bool" or "int"
    lo: int
    hi: int
    init: bool | int
    line: int

    def scalar_names(self) -> list[str]:
        if self.size is None:
            return [self.name]
        return [f"{self.name}_{idx}" for idx in range(self.size)]


@dataclass(frozen=True)
class ConstDecl:
    name: str
    expr: str
    line: int


@dataclass(frozen=True)
class AssignStmt:
    target: str  # e.g. "flag[i]" or "turn"
    expr: str
    line: int
    text: str


@dataclass(frozen=True)
class AwaitStmt:
    cond: str
    line: int
    text: str


@dataclass(frozen=True)
class AtomicStmt:
    body: tuple[Any, ...]  # AssignStmt | AwaitStmt
    line: int
    end_line: int
    text: str


@dataclass(frozen=True)
class CriticalStmt:
    body: tuple[Any, ...]  # empty or AssignStmt / AwaitStmt ("skip" -> empty)
    line: int
    end_line: int
    text: str


@dataclass(frozen=True)
class ProcessTemplate:
    name: str
    index_var: str
    lo: int
    hi: int
    consts: tuple[ConstDecl, ...]
    loop_body: tuple[Any, ...]
    line: int


@dataclass(frozen=True)
class CountInvariant:
    proc_name: str
    op: str  # "<="
    bound: int
    line: int
    text: str


@dataclass(frozen=True)
class ProcProgram:
    filename: str
    source: str
    shared: tuple[SharedVar, ...]
    assumes: tuple[tuple[str, int], ...]
    processes: tuple[ProcessTemplate, ...]
    invariants: tuple[CountInvariant, ...]


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

_SHARED_RE = re.compile(
    r"^shared\s+([A-Za-z_]\w*)(?:\[(\d+)\])?\s*:\s*(bool|(\d+)\.\.(\d+))\s*=\s*(.+)$"
)
_PROC_RE = re.compile(
    r"^process\s+([A-Za-z_]\w*)\s*\(\s*([A-Za-z_]\w*)\s+in\s+(\d+)\.\.(\d+)\s*\)\s*\{$"
)
_CONST_RE = re.compile(r"^const\s+([A-Za-z_]\w*)\s*=\s*(.+)$")
_INV_COUNT_RE = re.compile(
    r"^invariant\s+count\(([A-Za-z_]\w*)\.critical\)\s*(<=)\s*(\d+)$"
)
_ASSIGN_RE = re.compile(r"^([A-Za-z_]\w*(?:\[[^\]]+\])?)\s*=\s*(.+)$")


def _strip_comment(line: str) -> str:
    if "#" in line:
        line = line.split("#", 1)[0]
    return line.strip()


def _parse_block_stmts(lines: list[tuple[int, str]], pos: int) -> tuple[list[Any], int, int]:
    stmts: list[Any] = []
    while pos < len(lines):
        lineno, text = lines[pos]
        if text == "}":
            return stmts, pos + 1, lineno
        if text == "skip":
            pos += 1
            continue
        if text.startswith("atomic") and text.endswith("{"):
            inner, pos, end_line = _parse_block_stmts(lines, pos + 1)
            for s in inner:
                if not isinstance(s, (AssignStmt, AwaitStmt)):
                    raise ValueError(f"line {s.line}: unsupported statement inside atomic block: {s}")
            if not inner:
                raise ValueError(f"line {lineno}: empty atomic block")
            summary = "atomic { " + "; ".join(s.text for s in inner) + " }"
            stmts.append(AtomicStmt(tuple(inner), lineno, end_line, summary))
            continue
        if text.startswith("critical") and text.endswith("{"):
            inner, pos, end_line = _parse_block_stmts(lines, pos + 1)
            stmts.append(CriticalStmt(tuple(inner), lineno, end_line, "critical { ... }"))
            continue
        if text.startswith("await "):
            cond = text[len("await "):].strip()
            stmts.append(AwaitStmt(cond, lineno, text))
            pos += 1
            continue
        m = _ASSIGN_RE.match(text)
        if m:
            stmts.append(AssignStmt(m.group(1), m.group(2).strip(), lineno, text))
            pos += 1
            continue
        raise ValueError(f"line {lineno}: unrecognized statement: {text!r}")
    raise ValueError("unclosed '{' block")


def parse_proc(source: str, filename: str = "<string>") -> ProcProgram:
    lines: list[tuple[int, str]] = []
    for idx, raw in enumerate(source.splitlines(), start=1):
        s = _strip_comment(raw)
        if s:
            lines.append((idx, s))

    shared: list[SharedVar] = []
    assumes: list[tuple[str, int]] = []
    processes: list[ProcessTemplate] = []
    invariants: list[CountInvariant] = []

    pos = 0
    while pos < len(lines):
        lineno, text = lines[pos]
        ms = _SHARED_RE.match(text)
        if ms:
            name = ms.group(1)
            size = int(ms.group(2)) if ms.group(2) is not None else None
            if ms.group(3) == "bool":
                vtype, lo, hi = "bool", 0, 1
                raw_init = ms.group(6).strip()
                if raw_init not in ("true", "false"):
                    raise ValueError(f"line {lineno}: invalid bool init {raw_init!r}")
                init: bool | int = raw_init == "true"
            else:
                vtype, lo, hi = "int", int(ms.group(4)), int(ms.group(5))
                init = int(ms.group(6).strip())
                if not (lo <= init <= hi):
                    raise ValueError(f"line {lineno}: init {init} outside {lo}..{hi}")
            shared.append(SharedVar(name, size, vtype, lo, hi, init, lineno))
            pos += 1
            continue
        if text.startswith("assume "):
            assumes.append((text[len("assume "):].strip(), lineno))
            pos += 1
            continue
        mi = _INV_COUNT_RE.match(text)
        if mi:
            invariants.append(CountInvariant(mi.group(1), mi.group(2), int(mi.group(3)), lineno, text))
            pos += 1
            continue
        mp = _PROC_RE.match(text)
        if mp:
            pname, ivar, plo, phi = mp.group(1), mp.group(2), int(mp.group(3)), int(mp.group(4))
            consts: list[ConstDecl] = []
            loop_body: list[Any] | None = None
            pos += 1
            while pos < len(lines):
                pl, pt = lines[pos]
                if pt == "}":
                    pos += 1
                    break
                mc = _CONST_RE.match(pt)
                if mc:
                    consts.append(ConstDecl(mc.group(1), mc.group(2).strip(), pl))
                    pos += 1
                    continue
                if pt == "loop {":
                    body, pos, _ = _parse_block_stmts(lines, pos + 1)
                    if loop_body is not None:
                        raise ValueError(f"line {pl}: duplicate loop block in {pname}")
                    loop_body = body
                    continue
                raise ValueError(f"line {pl}: unexpected line in process {pname}: {pt!r}")
            if loop_body is None:
                raise ValueError(f"line {lineno}: process {pname} missing loop {{ ... }}")
            processes.append(ProcessTemplate(pname, ivar, plo, phi, tuple(consts), tuple(loop_body), lineno))
            continue
        raise ValueError(f"line {lineno}: unrecognized top-level line: {text!r}")

    return ProcProgram(filename, source, tuple(shared), tuple(assumes), tuple(processes), tuple(invariants))


# ---------------------------------------------------------------------------
# Expression Utilities (safe AST conversion, no eval)
# ---------------------------------------------------------------------------

def _to_py_expr(expr: str) -> str:
    s = expr.strip()
    s = re.sub(r"!(?!=)", " not ", s)
    s = s.replace("&&", " and ").replace("||", " or ")
    s = re.sub(r"\btrue\b", "True", s)
    s = re.sub(r"\bfalse\b", "False", s)
    return s.strip()


def _eval_int_const(expr: str, env: dict[str, int]) -> int:
    tree = ast.parse(_to_py_expr(expr), mode="eval")

    def ev(node: ast.AST) -> int:
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return node.value
        if isinstance(node, ast.Name) and node.id in env:
            return env[node.id]
        if isinstance(node, ast.BinOp):
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -ev(node.operand)
        raise ValueError(f"unsupported const expression: {expr!r}")

    return ev(tree.body)


def _eval_expr_state(expr: str, consts: dict[str, int], state: dict[str, Any]) -> Any:
    tree = ast.parse(_to_py_expr(expr), mode="eval")

    def ev(node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in state:
                return state[node.id]
            if node.id in consts:
                return consts[node.id]
            raise ValueError(f"unknown identifier {node.id!r} in {expr!r}")
        if isinstance(node, ast.Subscript):
            assert isinstance(node.value, ast.Name)
            idx = ev(node.slice)
            key = f"{node.value.id}_{idx}"
            if key not in state:
                raise ValueError(f"unknown array element {key!r} in {expr!r}")
            return state[key]
        if isinstance(node, ast.UnaryOp):
            v = ev(node.operand)
            if isinstance(node.op, ast.Not):
                return not bool(v)
            if isinstance(node.op, ast.USub):
                return -int(v)
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                return all(bool(ev(v)) for v in node.values)
            if isinstance(node.op, ast.Or):
                return any(bool(ev(v)) for v in node.values)
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            left, right = ev(node.left), ev(node.comparators[0])
            op = node.ops[0]
            if isinstance(op, ast.Eq):
                return left == right
            if isinstance(op, ast.NotEq):
                return left != right
            if isinstance(op, ast.Lt):
                return left < right
            if isinstance(op, ast.LtE):
                return left <= right
            if isinstance(op, ast.Gt):
                return left > right
            if isinstance(op, ast.GtE):
                return left >= right
        if isinstance(node, ast.BinOp):
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
        raise ValueError(f"unsupported expression {expr!r}")

    return ev(tree.body)


def _render_xry_expr(expr: str, consts: dict[str, int], shared_map: dict[str, SharedVar]) -> str:
    tree = ast.parse(_to_py_expr(expr), mode="eval")

    def rd(node: ast.AST) -> str:
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool):
                return "true" if node.value else "false"
            return str(node.value)
        if isinstance(node, ast.Name):
            if node.id in consts:
                return str(consts[node.id])
            if node.id in shared_map:
                return node.id
            raise ValueError(f"unknown identifier {node.id!r} in {expr!r}")
        if isinstance(node, ast.Subscript):
            assert isinstance(node.value, ast.Name)
            idx = _eval_int_const(ast.unparse(node.slice), consts)
            sv = shared_map[node.value.id]
            if sv.size is None or not (0 <= idx < sv.size):
                raise ValueError(f"index {idx} out of range for {sv.name}[{sv.size}]")
            return f"{sv.name}_{idx}"
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            inner = rd(node.operand)
            return f"not ({inner})"
        if isinstance(node, ast.BoolOp):
            op = " and " if isinstance(node.op, ast.And) else " or "
            return "(" + op.join(rd(v) for v in node.values) + ")"
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            op_map = {
                ast.Eq: "==",
                ast.NotEq: "!=",
                ast.Lt: "<",
                ast.LtE: "<=",
                ast.Gt: ">",
                ast.GtE: ">=",
            }
            sym = op_map[type(node.ops[0])]
            return f"({rd(node.left)}{sym}{rd(node.comparators[0])})"
        raise ValueError(f"unsupported expression in .xry lowering: {expr!r}")

    return rd(tree.body)


def _resolve_target(target: str, consts: dict[str, int], shared_map: dict[str, SharedVar]) -> tuple[str, SharedVar]:
    if "[" in target:
        base, rest = target.split("[", 1)
        idx_expr = rest.rstrip("]")
        idx = _eval_int_const(idx_expr, consts)
        sv = shared_map[base]
        if sv.size is None or not (0 <= idx < sv.size):
            raise ValueError(f"index {idx} out of range for {base}")
        return f"{base}_{idx}", sv
    return target, shared_map[target]


# ---------------------------------------------------------------------------
# Process Flattening (per-instance transition records)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ActionMeta:
    action_id: str
    proc: str
    pid: int
    pc_var: str
    from_pc: str
    to_pc: str
    line: int
    end_line: int
    stmt_text: str
    in_atomic: bool
    is_stutter: bool
    is_enter: bool
    is_exit: bool
    writes: tuple[str, ...]
    short_label: str


@dataclass(frozen=True)
class CompiledXry:
    text: str
    pc_vars: dict[str, str]  # "Worker[0]" -> "pc_Worker_0"
    pc_states: dict[str, tuple[str, ...]]  # pc_var -> ordered PC labels
    critical_pcs: dict[str, frozenset[str]]  # pc_var -> PC labels inside critical
    wait_pcs: dict[str, frozenset[str]]  # pc_var -> PC labels just before await
    action_map: dict[str, ActionMeta]
    atomic_assumptions: tuple[dict[str, Any], ...]


def _build_process_steps(
    proc: ProcessTemplate,
    pid: int,
    shared_map: dict[str, SharedVar],
    *,
    drop_await_guard: bool = False,
    corrupt_assign_value: bool = False,
) -> tuple[str, str, list[str], set[str], set[str], list[tuple[ActionMeta, list[str], list[str]]], list[dict[str, Any]]]:
    consts: dict[str, int] = {proc.index_var: pid}
    for c in proc.consts:
        consts[c.name] = _eval_int_const(c.expr, consts)

    pc_var = f"pc_{proc.name}_{pid}"
    # Expand loop body into transition units.
    # For `critical { skip }`, the critical section is the PC between the preceding
    # statement (await/enter) and the following statement (exit/release), matching the
    # 1-transition enter and 1-transition exit+release granularity of Issue #316.
    units: list[tuple[str, Any, bool]] = []  # (label_hint, stmt, in_critical)
    pending_critical = False
    for stmt in proc.loop_body:
        if isinstance(stmt, CriticalStmt):
            if not stmt.body:
                pending_critical = True
            else:
                for inner in stmt.body:
                    units.append(("crit", inner, True))
        else:
            units.append(("wait" if isinstance(stmt, AwaitStmt) else "s", stmt, pending_critical))
            pending_critical = False

    if not units:
        raise ValueError(f"process {proc.name} has no executable statements")

    n = len(units)
    pc_names: list[str] = []
    for idx, (hint, _, in_crit) in enumerate(units):
        if idx == 0:
            pc_names.append("idle")
        elif in_crit:
            pc_names.append("crit" if idx == sum(1 for _, _, c in units[:idx] if not c) else f"crit_{idx}")
        elif hint == "wait":
            pc_names.append("wait")
        else:
            pc_names.append(f"s{idx}")

    # Ensure unique PC names while keeping clean idle/wait/crit names.
    seen_pc: set[str] = set()
    unique_pcs: list[str] = []
    for idx, name in enumerate(pc_names):
        cand = name if name not in seen_pc else f"{name}_{idx}"
        seen_pc.add(cand)
        unique_pcs.append(cand)
    pc_names = unique_pcs

    crit_pcs = {pc_names[idx] for idx, (_, _, c) in enumerate(units) if c}
    wait_pcs = {pc_names[idx] for idx, (_, st, _) in enumerate(units) if isinstance(st, AwaitStmt)}

    actions: list[tuple[ActionMeta, list[str], list[str]]] = []
    atomic_assumptions: list[dict[str, Any]] = []

    for idx, (_, stmt, in_crit) in enumerate(units):
        from_pc = pc_names[idx]
        to_pc = pc_names[(idx + 1) % n]
        guards = [f"{pc_var}=={from_pc}"]
        effects = [f"next.{pc_var}=={to_pc}"]
        writes: list[str] = []
        in_atomic = False
        is_enter = to_pc in crit_pcs and from_pc not in crit_pcs
        is_exit = from_pc in crit_pcs and to_pc not in crit_pcs

        if isinstance(stmt, AwaitStmt):
            if not drop_await_guard:
                guards.append(_render_xry_expr(stmt.cond, consts, shared_map))
            line, end_line, st_text = stmt.line, stmt.line, stmt.text
            short = f"P{pid}.enter" if is_enter else f"P{pid}.await"
        elif isinstance(stmt, AssignStmt):
            var_name, sv = _resolve_target(stmt.target, consts, shared_map)
            rhs_val = _render_xry_expr(stmt.expr, consts, shared_map)
            if corrupt_assign_value and sv.var_type == "bool":
                rhs_val = "false" if rhs_val == "true" else "true"
            elif corrupt_assign_value and sv.var_type == "int":
                rhs_val = str(sv.lo) if rhs_val != str(sv.lo) else str(sv.hi)
            if sv.var_type == "bool":
                effects.append(f"next.{var_name}" if rhs_val == "true" else f"not next.{var_name}")
            else:
                effects.append(f"next.{var_name}=={rhs_val}")
            writes.append(var_name)
            line, end_line, st_text = stmt.line, stmt.line, stmt.text
            if is_exit:
                short = f"P{pid}.exit"
            else:
                disp_rhs = _eval_expr_state(stmt.expr, consts, {}) if _is_const_expr(stmt.expr, consts) else rhs_val
                if isinstance(disp_rhs, bool):
                    disp_rhs = "true" if disp_rhs else "false"
                short = f"P{pid}.{sv.name}={disp_rhs}"
        elif isinstance(stmt, AtomicStmt):
            in_atomic = True
            atomic_assumptions.append({
                "proc": proc.name,
                "pid": pid,
                "line": stmt.line,
                "end_line": stmt.end_line,
                "text": stmt.text,
            })
            short_parts: list[str] = []
            for inner in stmt.body:
                if isinstance(inner, AwaitStmt):
                    if not drop_await_guard:
                        guards.append(_render_xry_expr(inner.cond, consts, shared_map))
                    short_parts.append("await")
                elif isinstance(inner, AssignStmt):
                    var_name, sv = _resolve_target(inner.target, consts, shared_map)
                    rhs_val = _render_xry_expr(inner.expr, consts, shared_map)
                    if corrupt_assign_value and sv.var_type == "bool":
                        rhs_val = "false" if rhs_val == "true" else "true"
                    if sv.var_type == "bool":
                        effects.append(f"next.{var_name}" if rhs_val == "true" else f"not next.{var_name}")
                    else:
                        effects.append(f"next.{var_name}=={rhs_val}")
                    writes.append(var_name)
                    short_parts.append(sv.name)
            line, end_line, st_text = stmt.line, stmt.end_line, stmt.text
            short = f"P{pid}.atomic({','.join(short_parts)})"
        else:
            raise ValueError(f"unsupported unit statement: {stmt}")

        action_id = f"{proc.name.lower()}_{pid}_s{idx}"
        meta = ActionMeta(
            action_id=action_id,
            proc=proc.name,
            pid=pid,
            pc_var=pc_var,
            from_pc=from_pc,
            to_pc=to_pc,
            line=line,
            end_line=end_line,
            stmt_text=st_text,
            in_atomic=in_atomic,
            is_stutter=False,
            is_enter=is_enter,
            is_exit=is_exit,
            writes=tuple(writes),
            short_label=short,
        )
        actions.append((meta, guards, effects))

    return f"{proc.name}[{pid}]", pc_var, pc_names, crit_pcs, wait_pcs, actions, atomic_assumptions


def _is_const_expr(expr: str, consts: dict[str, int]) -> bool:
    try:
        _eval_expr_state(expr, consts, {})
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Path A: .xry Compiler
# ---------------------------------------------------------------------------

def compile_to_xry(
    program: ProcProgram,
    *,
    mode: str = "bmc",
    steps: int = 10,
    helper_invariants: tuple[str, ...] = (),
    liveness: bool = False,
    fair_pids: tuple[int, ...] = (),
    fault: str | None = None,
) -> CompiledXry:
    """Lower a ProcProgram to an existing `.xry` specification (Path A).

    Optional `fault` injects controlled compiler defects for self-testing:
    - "drop_await_guard"
    - "corrupt_assign_value"
    - "swap_atomic_order"
    """
    prog = program
    if fault == "swap_atomic_order":
        prog = _inject_swap_order(program)

    shared_map = {sv.name: sv for sv in prog.shared}
    lines: list[str] = [
        f"# Generated by research/procedural-concurrency/proc_dsfl.py from {Path(prog.filename).name}",
        f"mode {mode}",
        f"steps {steps}",
        "",
    ]

    init_parts: list[str] = []
    for sv in prog.shared:
        for sname in sv.scalar_names():
            if sv.var_type == "bool":
                lines.append(f"var {sname}")
                init_parts.append(sname if sv.init else f"not {sname}")
            else:
                lines.append(f"int {sname} {sv.lo}..{sv.hi}")
                init_parts.append(f"{sname}=={sv.init}")

    pc_vars: dict[str, str] = {}
    pc_states: dict[str, tuple[str, ...]] = {}
    critical_pcs: dict[str, frozenset[str]] = {}
    wait_pcs: dict[str, frozenset[str]] = {}
    action_map: dict[str, ActionMeta] = {}
    atomic_assumptions: list[dict[str, Any]] = []
    all_actions: list[tuple[ActionMeta, list[str], list[str]]] = []

    for pt in prog.processes:
        for pid in range(pt.lo, pt.hi + 1):
            label, pc_var, pc_names, c_pcs, w_pcs, acts, atoms = _build_process_steps(
                pt,
                pid,
                shared_map,
                drop_await_guard=(fault == "drop_await_guard"),
                corrupt_assign_value=(fault == "corrupt_assign_value"),
            )
            pc_vars[label] = pc_var
            pc_states[pc_var] = tuple(pc_names)
            critical_pcs[pc_var] = frozenset(c_pcs)
            wait_pcs[pc_var] = frozenset(w_pcs)
            lines.append(f"enum {pc_var} = " + " | ".join(pc_names))
            init_parts.append(f"{pc_var}=={pc_names[0]}")
            all_actions.extend(acts)
            atomic_assumptions.extend(atoms)

    lines.append("")
    lines.append("init " + " and ".join(init_parts))
    for assume_expr, _ in prog.assumes:
        lines.append("assume " + _render_xry_expr(assume_expr, {}, shared_map))
    lines.append("")

    for meta, guards, effects in all_actions:
        action_map[meta.action_id] = meta
        lines.append(f"action {meta.action_id}: " + " and ".join(guards) + " => " + " and ".join(effects))

    if liveness:
        lines.append("")
        # Explicit stutter actions so processes may remain idle or critical.
        for label, pc_var in pc_vars.items():
            pid = int(label.split("[", 1)[1].rstrip("]"))
            proc = label.split("[", 1)[0]
            stutter_pcs = [pc_states[pc_var][0], *sorted(critical_pcs[pc_var])]
            stutter_id = f"{proc.lower()}_{pid}_stay"
            cond = " or ".join(f"{pc_var}=={p}" for p in stutter_pcs)
            lines.append(f"action {stutter_id}: {cond} => true")
            action_map[stutter_id] = ActionMeta(
                action_id=stutter_id,
                proc=proc,
                pid=pid,
                pc_var=pc_var,
                from_pc="stay",
                to_pc="stay",
                line=0,
                end_line=0,
                stmt_text="stay",
                in_atomic=False,
                is_stutter=True,
                is_enter=False,
                is_exit=False,
                writes=(),
                short_label=f"P{pid}.stay",
            )
        lines.append("")
        fair_set = set(fair_pids)
        for meta, _, _ in all_actions:
            if meta.pid in fair_set and (meta.is_enter or meta.is_exit or (not meta.in_atomic and meta.to_pc in wait_pcs[meta.pc_var])):
                lines.append(f"weak_fair {meta.action_id}")
        lines.append("")
        for label, pc_var in pc_vars.items():
            w_list = sorted(wait_pcs[pc_var])
            c_list = sorted(critical_pcs[pc_var])
            if w_list and c_list:
                lines.append(f"always_eventually {pc_var}=={w_list[0]} -> {pc_var}=={c_list[0]}")
    else:
        lines.append("")
        for inv in prog.invariants:
            matching_vars = [
                pc_var for label, pc_var in pc_vars.items()
                if label.startswith(f"{inv.proc_name}[")
            ]
            if inv.op != "<=":
                raise ValueError(f"unsupported invariant op {inv.op!r}")
            k = inv.bound + 1
            for combo in itertools.combinations(matching_vars, k):
                clauses = [f"{v}=={sorted(critical_pcs[v])[0]}" for v in combo]
                lines.append("forbid " + " and ".join(clauses))
        for h in helper_invariants:
            lines.append(f"forbid {h}")

    return CompiledXry(
        text="\n".join(lines) + "\n",
        pc_vars=pc_vars,
        pc_states=pc_states,
        critical_pcs=critical_pcs,
        wait_pcs=wait_pcs,
        action_map=action_map,
        atomic_assumptions=tuple(atomic_assumptions),
    )


def _inject_swap_order(program: ProcProgram) -> ProcProgram:
    """Fault injector: swaps the first two adjacent assignments (or inside atomic)."""
    new_procs: list[ProcessTemplate] = []
    swapped = False
    for pt in program.processes:
        body = list(pt.loop_body)
        for i, stmt in enumerate(body):
            if isinstance(stmt, AtomicStmt) and len(stmt.body) == 2 and all(isinstance(s, AssignStmt) for s in stmt.body):
                body[i] = AtomicStmt((stmt.body[1], stmt.body[0]), stmt.line, stmt.end_line, stmt.text)
                swapped = True
                break
            if i + 1 < len(body) and isinstance(stmt, AssignStmt) and isinstance(body[i + 1], AssignStmt):
                body[i], body[i + 1] = body[i + 1], body[i]
                swapped = True
                break
        new_procs.append(ProcessTemplate(pt.name, pt.index_var, pt.lo, pt.hi, pt.consts, tuple(body), pt.line))
    if not swapped:
        raise ValueError("no swappable statement pair found")
    return ProcProgram(program.filename, program.source, program.shared, program.assumes, tuple(new_procs), program.invariants)


# ---------------------------------------------------------------------------
# Path B: Independent AST Reference Interpreter & BFS Enumerator
# ---------------------------------------------------------------------------

def explore_ast_reference(program: ProcProgram) -> dict[str, Any]:
    """Directly interpret the procedural AST via BFS (zero code shared with Path A)."""
    shared_map = {sv.name: sv for sv in program.shared}
    init_state: dict[str, Any] = {}
    for sv in program.shared:
        if sv.size is None:
            init_state[sv.name] = sv.init
        else:
            for idx in range(sv.size):
                init_state[f"{sv.name}_{idx}"] = sv.init

    # Expand each process instance into an ordered instruction list directly from AST.
    instances: list[dict[str, Any]] = []
    for pt in program.processes:
        for pid in range(pt.lo, pt.hi + 1):
            consts: dict[str, int] = {pt.index_var: pid}
            for c in pt.consts:
                consts[c.name] = _eval_int_const(c.expr, consts)
            instrs: list[tuple[Any, bool]] = []
            pending_crit = False
            for st in pt.loop_body:
                if isinstance(st, CriticalStmt):
                    if not st.body:
                        pending_crit = True
                    else:
                        for inner in st.body:
                            instrs.append((inner, True))
                else:
                    instrs.append((st, pending_crit))
                    pending_crit = False
            pc_key = f"pc_{pt.name}_{pid}"
            init_state[pc_key] = 0
            instances.append({
                "proc": pt.name,
                "pid": pid,
                "pc_key": pc_key,
                "consts": consts,
                "instrs": instrs,
            })

    def freeze(s: dict[str, Any]) -> tuple[tuple[str, Any], ...]:
        return tuple(sorted(s.items()))

    def assumes_hold(s: dict[str, Any]) -> bool:
        return all(bool(_eval_expr_state(expr, {}, s)) for expr, _ in program.assumes)

    def violates(s: dict[str, Any]) -> bool:
        for inv in program.invariants:
            crit_count = sum(
                1 for inst in instances
                if inst["proc"] == inv.proc_name and inst["instrs"][s[inst["pc_key"]]][1]
            )
            if not (crit_count <= inv.bound):
                return True
        return False

    if not assumes_hold(init_state):
        return {
            "vacuous": True,
            "reachable_states": 0,
            "transitions": 0,
            "deadlocks": 0,
            "violation": False,
            "shortest_counterexample": [],
            "state_set": set(),
            "edge_set": set(),
        }

    def step_inst(s: dict[str, Any], inst: dict[str, Any]) -> tuple[dict[str, Any], str, dict[str, Any]] | None:
        pc_key = inst["pc_key"]
        idx = s[pc_key]
        stmt, in_crit = inst["instrs"][idx]
        consts = inst["consts"]
        nxt_idx = (idx + 1) % len(inst["instrs"])
        nxt = dict(s)
        changes: dict[str, Any] = {}

        def do_assign(a: AssignStmt) -> None:
            if "[" in a.target:
                base, rest = a.target.split("[", 1)
                arr_idx = _eval_int_const(rest.rstrip("]"), consts)
                key = f"{base}_{arr_idx}"
            else:
                key = a.target
            val = _eval_expr_state(a.expr, consts, nxt)
            nxt[key] = val
            changes[key] = val

        if isinstance(stmt, AwaitStmt):
            if not bool(_eval_expr_state(stmt.cond, consts, s)):
                return None
            label = f"P{inst['pid']}.enter" if (inst["instrs"][nxt_idx][1] and not in_crit) else f"P{inst['pid']}.await"
        elif isinstance(stmt, AssignStmt):
            do_assign(stmt)
            if in_crit and not inst["instrs"][nxt_idx][1]:
                label = f"P{inst['pid']}.exit"
            else:
                k, v = next(iter(changes.items()))
                sv_name = k.split("_", 1)[0] if k in _array_elem_names(shared_map) else k
                dv = ("true" if v else "false") if isinstance(v, bool) else str(v)
                label = f"P{inst['pid']}.{sv_name}={dv}"
        elif isinstance(stmt, AtomicStmt):
            for inner in stmt.body:
                if isinstance(inner, AwaitStmt):
                    if not bool(_eval_expr_state(inner.cond, consts, nxt)):
                        return None
                elif isinstance(inner, AssignStmt):
                    do_assign(inner)
            label = f"P{inst['pid']}.atomic({','.join(changes.keys())})"
        else:
            raise ValueError(f"unsupported AST stmt: {stmt}")

        nxt[pc_key] = nxt_idx
        if not assumes_hold(nxt):
            return None
        return nxt, label, changes

    init_f = freeze(init_state)
    seen: set[tuple[tuple[str, Any], ...]] = {init_f}
    edges: set[tuple[tuple[tuple[str, Any], ...], str, tuple[tuple[str, Any], ...]]] = set()
    parent: dict[tuple[tuple[str, Any], ...], tuple[tuple[tuple[str, Any], ...], dict[str, Any]] | None] = {init_f: None}
    deadlocks = 0
    viol_state: tuple[tuple[str, Any], ...] | None = init_f if violates(init_state) else None

    q = deque([init_state])
    while q:
        cur = q.popleft()
        cur_f = freeze(cur)
        enabled = 0
        for inst in instances:
            res = step_inst(cur, inst)
            if res is None:
                continue
            enabled += 1
            nxt, short_label, changes = res
            nxt_f = freeze(nxt)
            pc_idx = cur[inst["pc_key"]]
            stmt, _ = inst["instrs"][pc_idx]
            aid = f"{inst['proc'].lower()}_{inst['pid']}_s{pc_idx}"
            edges.add((cur_f, aid, nxt_f))
            if nxt_f not in seen:
                seen.add(nxt_f)
                parent[nxt_f] = (cur_f, {
                    "action_id": aid,
                    "short": short_label,
                    "proc": inst["proc"],
                    "pid": inst["pid"],
                    "line": stmt.line,
                    "stmt": stmt.text,
                    "shared_changes": changes,
                })
                if viol_state is None and violates(nxt):
                    viol_state = nxt_f
                q.append(nxt)
        if enabled == 0:
            deadlocks += 1

    shortest_cex: list[dict[str, Any]] = []
    if viol_state is not None:
        cur_k = viol_state
        while parent[cur_k] is not None:
            prev_k, step_info = parent[cur_k]  # type: ignore[misc]
            shortest_cex.append(step_info)
            cur_k = prev_k
        shortest_cex.reverse()
        for step_num, item in enumerate(shortest_cex, start=1):
            item["step"] = step_num

    return {
        "vacuous": False,
        "reachable_states": len(seen),
        "transitions": len(edges),
        "deadlocks": deadlocks,
        "violation": viol_state is not None,
        "shortest_counterexample": shortest_cex,
        "state_set": seen,
        "edge_set": edges,
        "instances": instances,
    }


def _array_elem_names(shared_map: dict[str, SharedVar]) -> set[str]:
    out: set[str] = set()
    for sv in shared_map.values():
        if sv.size is not None:
            out.update(sv.scalar_names())
    return out


# ---------------------------------------------------------------------------
# Independent .xry BFS Evaluator & Path A <-> Path B Correspondence Checker
# ---------------------------------------------------------------------------

def _xry_eval_expr(expr: str, state: dict[str, Any]) -> Any:
    s = expr.strip()
    s = re.sub(r"\btrue\b", "True", s)
    s = re.sub(r"\bfalse\b", "False", s)
    # Quote enum identifiers that aren't Python keywords or state variable names.
    tokens = re.findall(r"[A-Za-z_]\w*", s)
    env = dict(state)
    for tok in tokens:
        if tok not in env and tok not in ("and", "or", "not", "True", "False"):
            env[tok] = tok
    tree = ast.parse(s, mode="eval")

    def ev(node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return env[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not bool(ev(node.operand))
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                return all(bool(ev(v)) for v in node.values)
            return any(bool(ev(v)) for v in node.values)
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            l, r = ev(node.left), ev(node.comparators[0])
            op = node.ops[0]
            if isinstance(op, ast.Eq):
                return l == r
            if isinstance(op, ast.NotEq):
                return l != r
        raise ValueError(f"unsupported .xry expr: {expr!r}")

    return ev(tree.body)


def _xry_apply_effect(effect: str, state: dict[str, Any]) -> dict[str, Any]:
    nxt = dict(state)
    for clause in _split_top_and(effect):
        c = clause.strip()
        if c == "true":
            continue
        if c.startswith("not next."):
            nxt[c[len("not next."):].strip()] = False
        elif c.startswith("next.") and "==" in c:
            var, raw_val = c[len("next."):].split("==", 1)
            var, raw_val = var.strip(), raw_val.strip()
            if raw_val.isdigit():
                nxt[var] = int(raw_val)
            elif raw_val == "true":
                nxt[var] = True
            elif raw_val == "false":
                nxt[var] = False
            else:
                nxt[var] = raw_val
        elif c.startswith("next."):
            nxt[c[len("next."):].strip()] = True
        else:
            raise ValueError(f"unsupported .xry effect clause: {c!r}")
    return nxt


def _split_top_and(expr: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    buf: list[str] = []
    for tok in re.split(r"(\s+and\s+|\(|\))", expr):
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth -= 1
        if depth == 0 and re.fullmatch(r"\s+and\s+", tok):
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(tok)
    if buf:
        parts.append("".join(buf))
    return parts


def verify_correspondence(program: ProcProgram, compiled: CompiledXry) -> dict[str, Any]:
    """Compare Path B (AST BFS) against independent evaluation of Path A's .xry."""
    ref = explore_ast_reference(program)

    # Parse emitted .xry independently.
    init_exprs: list[str] = []
    assume_exprs: list[str] = []
    actions: list[tuple[str, str, str]] = []
    forbids: list[str] = []
    enum_maps: dict[str, list[str]] = {}
    for raw in compiled.text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("enum "):
            name, vals = line[len("enum "):].split("=", 1)
            enum_maps[name.strip()] = [v.strip() for v in vals.split("|")]
        elif line.startswith("init "):
            init_exprs.append(line[len("init "):].strip())
        elif line.startswith("assume "):
            assume_exprs.append(line[len("assume "):].strip())
        elif line.startswith("action "):
            head, rhs = line[len("action "):].split(":", 1)
            guard, effect = rhs.split("=>", 1)
            actions.append((head.strip(), guard.strip(), effect.strip()))
        elif line.startswith("forbid "):
            forbids.append(line[len("forbid "):].strip())

    # Build initial state from init clauses.
    init_state: dict[str, Any] = {}
    for expr in init_exprs:
        for clause in _split_top_and(expr):
            c = clause.strip()
            if c.startswith("not "):
                init_state[c[len("not "):].strip()] = False
            elif "==" in c:
                var, val = c.split("==", 1)
                var, val = var.strip(), val.strip()
                init_state[var] = int(val) if val.isdigit() else val
            else:
                init_state[c] = True

    def project(s: dict[str, Any]) -> tuple[tuple[str, Any], ...]:
        out: dict[str, Any] = {}
        for k, v in s.items():
            if k in enum_maps:
                out[k] = enum_maps[k].index(v)
            else:
                out[k] = v
        return tuple(sorted(out.items()))

    def assumes_ok(s: dict[str, Any]) -> bool:
        return all(bool(_xry_eval_expr(a, s)) for a in assume_exprs)

    def violates(s: dict[str, Any]) -> bool:
        return any(bool(_xry_eval_expr(f, s)) for f in forbids)

    if not assumes_ok(init_state):
        match = ref["vacuous"]
        return {"status": "MATCH" if match else "MISMATCH", "reason": "both vacuous" if match else "vacuity mismatch"}

    if ref["vacuous"]:
        return {"status": "MISMATCH", "reason": "Path B vacuous but Path A non-vacuous"}

    init_p = project(init_state)
    seen = {init_p}
    edges: set[tuple[Any, str, Any]] = set()
    deadlocks = 0
    xry_viol = violates(init_state)
    q = deque([init_state])
    while q:
        cur = q.popleft()
        cur_p = project(cur)
        enabled = 0
        for aid, guard, effect in actions:
            if aid.endswith("_stay"):
                continue
            if not bool(_xry_eval_expr(guard, cur)):
                continue
            nxt = _xry_apply_effect(effect, cur)
            if not assumes_ok(nxt):
                continue
            enabled += 1
            nxt_p = project(nxt)
            edges.add((cur_p, aid, nxt_p))
            if nxt_p not in seen:
                seen.add(nxt_p)
                if violates(nxt):
                    xry_viol = True
                q.append(nxt)
        if enabled == 0:
            deadlocks += 1

    mismatches: list[str] = []
    if seen != ref["state_set"]:
        mismatches.append(f"state set mismatch (path_a={len(seen)}, path_b={ref['reachable_states']})")
    if edges != ref["edge_set"]:
        mismatches.append(f"edge set mismatch (path_a={len(edges)}, path_b={ref['transitions']})")
    if deadlocks != ref["deadlocks"]:
        mismatches.append(f"deadlock mismatch (path_a={deadlocks}, path_b={ref['deadlocks']})")
    if xry_viol != ref["violation"]:
        mismatches.append(f"violation mismatch (path_a={xry_viol}, path_b={ref['violation']})")

    return {
        "status": "MATCH" if not mismatches else "MISMATCH",
        "reason": "; ".join(mismatches) if mismatches else "exact bijection on states, labeled edges, deadlocks, and verdict",
        "path_a_states": len(seen),
        "path_b_states": ref["reachable_states"],
        "path_a_transitions": len(edges),
        "path_b_transitions": ref["transitions"],
        "deadlocks": deadlocks,
        "violation": xry_viol,
    }


def run_path_a_fault_injection(program: ProcProgram) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    for fault in ("drop_await_guard", "swap_atomic_order", "corrupt_assign_value"):
        compiled = compile_to_xry(program, mode="bmc", steps=6, fault=fault)
        corr = verify_correspondence(program, compiled)
        results.append({
            "fault": fault,
            "detected": corr["status"] == "MISMATCH",
            "reason": corr["reason"],
        })
    detected = sum(1 for r in results if r["detected"])
    return {"target_model": Path(program.filename).name, "detected": detected, "total": len(results), "cases": results}


# ---------------------------------------------------------------------------
# Native xiryu Runner & Source-Level Counterexample Reconstruction
# ---------------------------------------------------------------------------

def run_xiryu_check(
    xiryu_bin: Path,
    xry_text: str,
    *,
    auto_steps: int | None = None,
    timeout_s: float = 120.0,
) -> dict[str, Any]:
    with tempfile.NamedTemporaryFile("w", suffix=".xry", encoding="utf-8", delete=False) as tf:
        tf.write(xry_text)
        tmp_path = Path(tf.name)
    try:
        cmd = [str(xiryu_bin), "check", "--json", "--full-trace"]
        if auto_steps is not None:
            cmd.extend(["--auto-steps", str(auto_steps)])
        cmd.append(str(tmp_path))
        t0 = time.perf_counter()
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=timeout_s, check=False)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        doc = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else None
        res = doc["results"][0] if doc and doc.get("results") else None
        return {
            "exit_code": proc.returncode,
            "elapsed_ms": elapsed_ms,
            "status": res["status"] if res else "ERROR",
            "mode": res["mode"] if res else None,
            "steps": res["steps"] if res else None,
            "detail": res["detail"] if res else "",
            "scope": res["scope"] if res else "",
            "unmodeled": res["unmodeled"] if res else "",
            "trace": res["trace"] if res else None,
            "violated": res["violated"] if res else None,
            "stderr": proc.stderr.strip(),
        }
    finally:
        tmp_path.unlink(missing_ok=True)


def reconstruct_trace(program: ProcProgram, compiled: CompiledXry, xry_result: dict[str, Any]) -> list[dict[str, Any]]:
    """Map xiryu --full-trace states back to procedural statements & interleavings."""
    trace = xry_result.get("trace")
    if not trace or trace.get("format") != "full":
        return []
    states: list[dict[str, Any]] = trace["states"]
    pc_to_actions: dict[tuple[str, str, str], list[ActionMeta]] = {}
    for meta in compiled.action_map.values():
        if meta.is_stutter:
            continue
        pc_to_actions.setdefault((meta.pc_var, meta.from_pc, meta.to_pc), []).append(meta)

    # Track per-process paused span (line of last executed non-atomic statement).
    last_exec: dict[str, ActionMeta] = {}
    next_stmt_by_pc: dict[tuple[str, str], ActionMeta] = {
        (m.pc_var, m.from_pc): m for m in compiled.action_map.values() if not m.is_stutter
    }

    steps: list[dict[str, Any]] = []
    for idx in range(len(states) - 1):
        s0, s1 = states[idx], states[idx + 1]
        changed_pcs = [pc_v for pc_v in compiled.pc_vars.values() if s0.get(pc_v) != s1.get(pc_v)]
        shared_diff = {
            k: {"from": s0.get(k), "to": s1.get(k)}
            for k in sorted(s1.keys())
            if k not in compiled.pc_vars.values() and s0.get(k) != s1.get(k)
        }
        if not changed_pcs:
            steps.append({
                "step": idx + 1,
                "kind": "stutter",
                "short": "stutter",
                "shared_changes": shared_diff,
                "interleaving_note": None,
            })
            continue
        pc_v = changed_pcs[0]
        from_pc, to_pc = s0[pc_v], s1[pc_v]
        meta = pc_to_actions[(pc_v, from_pc, to_pc)][0]
        proc_label = f"{meta.proc}[{meta.pid}]"

        # Detect interleaving: another process is paused mid-sequence (not idle and not crit).
        interleaving_notes: list[str] = []
        for other_label, other_pc in compiled.pc_vars.items():
            if other_pc == pc_v:
                continue
            other_state = s0[other_pc]
            idle_pc = compiled.pc_states[other_pc][0]
            if other_state != idle_pc and other_state not in compiled.critical_pcs[other_pc]:
                prev_m = last_exec.get(other_label)
                next_m = next_stmt_by_pc.get((other_pc, other_state))
                if prev_m and next_m:
                    interleaving_notes.append(
                        f"while {other_label} paused between line {prev_m.line} ({prev_m.stmt_text}) and line {next_m.line} ({next_m.stmt_text})"
                    )

        last_exec[proc_label] = meta
        steps.append({
            "step": idx + 1,
            "proc": meta.proc,
            "pid": meta.pid,
            "line": meta.line,
            "end_line": meta.end_line,
            "stmt": meta.stmt_text,
            "short": meta.short_label,
            "from_pc": from_pc,
            "to_pc": to_pc,
            "shared_changes": shared_diff,
            "interleaving_note": "; ".join(interleaving_notes) if interleaving_notes else None,
        })
    return steps


# ---------------------------------------------------------------------------
# De-Atomization Analyzer
# ---------------------------------------------------------------------------

def _replace_atomic_block(program: ProcProgram, proc_idx: int, stmt_idx: int, replacement: tuple[Any, ...]) -> ProcProgram:
    new_procs = list(program.processes)
    pt = new_procs[proc_idx]
    body = list(pt.loop_body)
    body[stmt_idx:stmt_idx + 1] = list(replacement)
    new_procs[proc_idx] = ProcessTemplate(pt.name, pt.index_var, pt.lo, pt.hi, pt.consts, tuple(body), pt.line)
    return ProcProgram(program.filename, program.source, program.shared, program.assumes, tuple(new_procs), program.invariants)


def analyze_atomicity(program: ProcProgram, xiryu_bin: Path, *, bmc_steps: int = 10) -> list[dict[str, Any]]:
    reports: list[dict[str, Any]] = []
    for p_idx, pt in enumerate(program.processes):
        for s_idx, stmt in enumerate(pt.loop_body):
            if not isinstance(stmt, AtomicStmt):
                continue
            base_ref = explore_ast_reference(program)
            base_comp = compile_to_xry(program, mode="bmc", steps=bmc_steps)
            base_res = run_xiryu_check(xiryu_bin, base_comp.text)

            decl_prog = _replace_atomic_block(program, p_idx, s_idx, stmt.body)
            decl_ref = explore_ast_reference(decl_prog)
            decl_comp = compile_to_xry(decl_prog, mode="bmc", steps=bmc_steps)
            decl_res = run_xiryu_check(xiryu_bin, decl_comp.text)

            rev_info: dict[str, Any] | None = None
            if len(stmt.body) == 2 and all(isinstance(s, AssignStmt) for s in stmt.body):
                rev_prog = _replace_atomic_block(program, p_idx, s_idx, (stmt.body[1], stmt.body[0]))
                rev_ref = explore_ast_reference(rev_prog)
                rev_comp = compile_to_xry(rev_prog, mode="bmc", steps=bmc_steps)
                rev_res = run_xiryu_check(xiryu_bin, rev_comp.text)
                rev_info = {
                    "reachable_states": rev_ref["reachable_states"],
                    "xiryu_status": rev_res["status"],
                    "exit_code": rev_res["exit_code"],
                    "trace": reconstruct_trace(rev_prog, rev_comp, rev_res),
                }

            if decl_res["status"] == "VIOLATION":
                classification = "REQUIRED_FOR_SEQUENTIAL_INTERLEAVING"
                obligation = "Implementation MUST enforce atomicity (CAS, lock, or transaction) across these statements."
            elif rev_info and rev_info["xiryu_status"] == "VIOLATION":
                classification = "SENSITIVE_TO_REORDERING"
                obligation = (
                    "Single lock across both writes is unnecessary under sequential consistency, "
                    "but implementation MUST preserve write ordering (memory fence / release-acquire / SC)."
                )
            else:
                classification = "REDUNDANT_UNDER_SC"
                obligation = "Safe in tested SC splits; weak-memory and non-modeled interactions remain unchecked."

            reports.append({
                "process": pt.name,
                "line": stmt.line,
                "end_line": stmt.end_line,
                "text": stmt.text,
                "atomic": {
                    "reachable_states": base_ref["reachable_states"],
                    "xiryu_status": base_res["status"],
                    "exit_code": base_res["exit_code"],
                },
                "deatomized_declared": {
                    "reachable_states": decl_ref["reachable_states"],
                    "xiryu_status": decl_res["status"],
                    "exit_code": decl_res["exit_code"],
                    "trace": reconstruct_trace(decl_prog, decl_comp, decl_res),
                },
                "deatomized_reversed": rev_info,
                "classification": classification,
                "implementation_obligation": obligation,
            })
    return reports
