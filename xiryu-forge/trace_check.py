"""Pure-Python runtime trace conformance checker (`xiryu.py trace check`) for `.xry` specs."""
from __future__ import annotations

from dataclasses import dataclass, replace
from types import SimpleNamespace
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

import agent_output
import annotation_reader
import bmc_compiler as bc
import domain_tv
import runner
import structure_audit

SCHEMA_VERSION = "xiryu-trace-check/v1"
FIREABLE_MAX_TICKS = 50_000
FAIRNESS_MAX_NODES = 50_000

_TRACE_JSON_TOP_KEYS = frozenset({"steps", "loop_start"})
_TRACE_JSON_STEP_KEYS = frozenset({"state", "action"})
_TRACE_JSONL_META_KEYS = frozenset({"loop_start"})
_TRACE_JSONL_STEP_KEYS = frozenset({"state", "action", "loop_start"})

_CEX_STEP_RE = re.compile(r"^\s*(?:(\[LOOP START\])\s+)?Step (0|[1-9]\d*): (.*)$")
_CEX_LASSO_RE = re.compile(
    r"^\s*---> Step (0|[1-9]\d*) equals Step (0|[1-9]\d*): "
    r"Steps (0|[1-9]\d*)\.\.(0|[1-9]\d*) repeat forever \(Liveness violated\)\s*$"
)
_INT_LITERAL_RE = re.compile(r"^(?:0|-?[1-9]\d*)$")


# The `.xry` property list in `bc.Spec` order (moved from the removed `mutator.py`, Issue #137 P2b): property
# ids F<n> / E<n> / AE<n> and labels as `meta` prints them, used for `violated` attribution.
_ALLOW_STRONGER_RE = re.compile(r"(?<![A-Za-z0-9_:-])meta:allow-stronger(?![A-Za-z0-9_-])")


@dataclass(frozen=True)
class PropertyEntry:
    id: str
    kind: str  # "forbid" | "eventually" | "always_eventually"
    index: int
    label: str
    allow_stronger: bool = False


def has_allow_stronger(text: str) -> bool:
    text = text.split("#:", 1)[0]
    return bool(_ALLOW_STRONGER_RE.search(text))


def _extract_xry_properties(resolved_lines: list[bc.SourceLine]) -> list[tuple[int, PropertyEntry, str, bool]]:
    """Return `[(line_idx, PropertyEntry, body_expr, is_invariant), ...]` in exact `compiler.Spec` order."""
    forbids: list[tuple[int, str, str, bool, bool]] = []
    ev_list: list[tuple[int, str, str, bool]] = []
    ae_list: list[tuple[int, str, str, bool]] = []
    pending_stronger = False

    for idx, sl in enumerate(resolved_lines):
        raw = sl.text
        hash_idx = raw.find("#")
        comment_part = raw[hash_idx:] if hash_idx >= 0 else ""
        stripped = (raw[:hash_idx] if hash_idx >= 0 else raw).strip()
        if not stripped and not comment_part:
            pending_stronger = False
            continue
        if not stripped:
            pending_stronger = pending_stronger or has_allow_stronger(comment_part)
            continue
        allow_s = pending_stronger or has_allow_stronger(comment_part)
        pending_stronger = False
        loc = f"{sl.file}:{sl.line_no}: " if sl.file is not None else ""
        if stripped.startswith("forbid "):
            forbids.append((idx, loc, stripped[len("forbid ") :].strip(), False, allow_s))
        elif stripped.startswith("invariant "):
            forbids.append((idx, loc, stripped[len("invariant ") :].strip(), True, allow_s))
        elif stripped.startswith("eventually "):
            ev_list.append((idx, loc, stripped[len("eventually ") :].strip(), allow_s))
        elif stripped.startswith("always_eventually "):
            ae_list.append((idx, loc, stripped[len("always_eventually ") :].strip(), allow_s))

    entries: list[tuple[int, PropertyEntry, str, bool]] = []
    for f_i, (idx, _loc, body, is_inv, allow_s) in enumerate(forbids):
        kw = "invariant" if is_inv else "forbid"
        entries.append((idx, PropertyEntry(f"F{f_i + 1}", "forbid", f_i, f"{kw} {body}", allow_s), body, is_inv))
    for e_i, (idx, _loc, body, allow_s) in enumerate(ev_list):
        entries.append((idx, PropertyEntry(f"E{e_i + 1}", "eventually", e_i, f"eventually {body}", allow_s), body, False))
    for a_i, (idx, _loc, body, allow_s) in enumerate(ae_list):
        entries.append((idx, PropertyEntry(f"AE{a_i + 1}", "always_eventually", a_i, f"always_eventually {body}", allow_s), body, False))
    return entries

REASON_ASSUME_VIOLATED = "ASSUME_VIOLATED"
REASON_INIT_VIOLATED = "INIT_VIOLATED"
REASON_GUARD_FALSE = "GUARD_FALSE"
REASON_DEADLOCKED_ACTION = "DEADLOCKED_ACTION"
REASON_EFFECT_MISMATCH = "EFFECT_MISMATCH"
REASON_NO_ENABLED_ACTION = "NO_ENABLED_ACTION"
REASON_DEADLOCKED_STATE = "DEADLOCKED_STATE"
REASON_NO_MATCHING_TRANSITION = "NO_MATCHING_TRANSITION"
REASON_LASSO_NOT_CLOSED = "LASSO_NOT_CLOSED"
REASON_UNFAIR_LASSO = "UNFAIR_LASSO"


@dataclass(frozen=True)
class _ParsedTrace:
    steps: tuple[tuple[dict[str, Any], str | None], ...]
    loop_start: int | None


# ------------------------------------------------------------------ Input / JSON
def _is_stdin_target(raw: str) -> bool:
    if raw == "-":
        return True
    if sys.platform != "win32":
        abspath = os.path.abspath(raw)
        if abspath in ("/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"):
            return True
        if re.fullmatch(r"/proc/\d+/fd/0", abspath):
            return True
    return False


def _read_stdin_utf8(what: str) -> str:
    try:
        data = sys.stdin.buffer.read()
    except OSError as e:
        raise runner.XiryuError(f"cannot read {what} from stdin: {e.strerror or e}") from e
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise runner.XiryuError(f"cannot read {what} from stdin: not UTF-8 text ({e.reason})") from e


def _strict_object_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"duplicate JSON key {k!r}")
        obj[k] = v
    return obj


def _reject_bad_json_constant(tok: str) -> Any:
    raise ValueError(f"non-standard JSON constant {tok!r} is not allowed")


def _parse_strict_json(text: str, ctx: str) -> Any:
    try:
        return json.loads(
            text,
            object_pairs_hook=_strict_object_pairs_hook,
            parse_constant=_reject_bad_json_constant,
        )
    except RecursionError as e:
        raise runner.XiryuError(f"{ctx}: JSON nesting depth exceeded") from e
    except ValueError as e:
        raise runner.XiryuError(f"{ctx}: invalid JSON ({e})") from e


def _require_strict_int(val: Any, ctx: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise runner.XiryuError(f"{ctx}: expected integer, got {type(val).__name__}")
    return val


def _parse_action_field(obj: dict[str, Any], idx: int, ctx: str) -> str | None:
    if "action" not in obj or obj["action"] is None:
        return None
    act = obj["action"]
    if not isinstance(act, str):
        raise runner.XiryuError(f"{ctx}: step {idx} `action` must be a string or null")
    if idx == 0:
        raise runner.XiryuError(f"{ctx}: step 0 must not specify an `action`")
    return act


def _parse_json_trace(text: str) -> _ParsedTrace:
    doc = _parse_strict_json(text, "trace JSON")
    if not isinstance(doc, dict):
        raise runner.XiryuError("trace JSON: top-level value must be an object")
    extra_top = sorted(set(doc) - _TRACE_JSON_TOP_KEYS)
    if extra_top:
        raise runner.XiryuError(f"trace JSON: unknown top-level key(s) {', '.join(extra_top)}")
    if "steps" not in doc or not isinstance(doc["steps"], list):
        raise runner.XiryuError("trace JSON: `steps` must be a non-empty list")
    raw_steps = doc["steps"]
    if not raw_steps:
        raise runner.XiryuError("trace JSON: trace must contain at least 1 step")

    raw_loop = doc.get("loop_start")
    loop_start = None if raw_loop is None else _require_strict_int(raw_loop, "trace JSON `loop_start`")

    steps: list[tuple[dict[str, Any], str | None]] = []
    for idx, item in enumerate(raw_steps):
        if not isinstance(item, dict):
            raise runner.XiryuError(f"trace JSON: step {idx} must be an object")
        extra_s = sorted(set(item) - _TRACE_JSON_STEP_KEYS)
        if extra_s:
            raise runner.XiryuError(f"trace JSON: step {idx} unknown key(s) {', '.join(extra_s)}")
        if "state" not in item or not isinstance(item["state"], dict):
            raise runner.XiryuError(f"trace JSON: step {idx} must include a `state` object")
        act = _parse_action_field(item, idx, "trace JSON")
        steps.append((item["state"], act))
    return _ParsedTrace(tuple(steps), loop_start)


def _parse_jsonl_trace(text: str) -> _ParsedTrace:
    lines = text.split("\n")
    non_empty: list[tuple[int, str]] = []
    for ln_no, raw in enumerate(lines, start=1):
        if raw.endswith("\r"):
            raw = raw[:-1]
        if raw.strip():
            non_empty.append((ln_no, raw))
    if not non_empty:
        raise runner.XiryuError("trace JSONL: empty trace")

    meta_loop: int | None = None
    step_loop: int | None = None
    steps: list[tuple[dict[str, Any], str | None]] = []

    for pos, (ln_no, raw) in enumerate(non_empty):
        ctx = f"trace JSONL line {ln_no}"
        obj = _parse_strict_json(raw, ctx)
        if not isinstance(obj, dict):
            raise runner.XiryuError(f"{ctx}: line must be a JSON object")
        if "meta" in obj:
            if pos != 0 or set(obj) != {"meta"}:
                raise runner.XiryuError(f"{ctx}: `meta` is only allowed as the sole key on the first record")
            meta_obj = obj["meta"]
            if not isinstance(meta_obj, dict):
                raise runner.XiryuError(f"{ctx}: `meta` must be an object")
            extra_m = sorted(set(meta_obj) - _TRACE_JSONL_META_KEYS)
            if extra_m:
                raise runner.XiryuError(f"{ctx}: unknown `meta` key(s) {', '.join(extra_m)}")
            if meta_obj.get("loop_start") is not None:
                meta_loop = _require_strict_int(meta_obj["loop_start"], f"{ctx} `meta.loop_start`")
            continue

        extra_s = sorted(set(obj) - _TRACE_JSONL_STEP_KEYS)
        if extra_s:
            raise runner.XiryuError(f"{ctx}: unknown key(s) {', '.join(extra_s)}")
        if "state" not in obj or not isinstance(obj["state"], dict):
            raise runner.XiryuError(f"{ctx}: step record must include a `state` object")

        step_idx = len(steps)
        act = _parse_action_field(obj, step_idx, ctx)
        if "loop_start" in obj:
            ls_val = obj["loop_start"]
            if not isinstance(ls_val, bool):
                raise runner.XiryuError(f"{ctx}: step `loop_start` must be a boolean")
            if ls_val:
                if step_loop is not None:
                    raise runner.XiryuError(f"{ctx}: duplicate `loop_start: true` step marker")
                if meta_loop is not None:
                    raise runner.XiryuError(f"{ctx}: conflicting `meta.loop_start` and step `loop_start: true`")
                step_loop = step_idx
        steps.append((obj["state"], act))

    if not steps:
        raise runner.XiryuError("trace JSONL: trace must contain at least 1 step")
    loop_start = meta_loop if meta_loop is not None else step_loop
    return _ParsedTrace(tuple(steps), loop_start)


def _parse_cex_state(body: str, spec: bc.Spec, ln_no: int) -> dict[str, Any]:
    decls_by_name = {d.name: d for d in spec.decls}
    state: dict[str, Any] = {}
    s = body.strip()
    if not s:
        raise runner.XiryuError(f"--from-cex line {ln_no}: empty step state")
    if s == "(none)":
        for d in spec.decls:
            if d.kind != "bool":
                raise runner.XiryuError(f"--from-cex line {ln_no}: `(none)` is invalid with {d.kind} {d.name!r}")
            state[d.name] = False
        return state

    tokens = s.split(", ")
    seen_vars: set[str] = set()
    for tok in tokens:
        if not tok or tok != tok.strip():
            raise runner.XiryuError(f"--from-cex line {ln_no}: malformed state token {tok!r}")
        if "==" in tok:
            vname, raw_val = tok.split("==", 1)
            if not vname or "==" in raw_val or not raw_val:
                raise runner.XiryuError(f"--from-cex line {ln_no}: malformed assignment {tok!r}")
            d = decls_by_name.get(vname)
            if d is None:
                raise runner.XiryuError(f"--from-cex line {ln_no}: undeclared variable {vname!r}")
            if d.kind == "bool":
                raise runner.XiryuError(f"--from-cex line {ln_no}: bool variable {vname!r} must use bare name form")
            if vname in seen_vars:
                raise runner.XiryuError(f"--from-cex line {ln_no}: duplicate variable {vname!r}")
            seen_vars.add(vname)
            if d.kind == "enum":
                if raw_val not in d.values:
                    raise runner.XiryuError(f"--from-cex line {ln_no}: invalid value {raw_val!r} for enum {vname!r}")
                state[vname] = raw_val
            else:
                if not _INT_LITERAL_RE.fullmatch(raw_val):
                    raise runner.XiryuError(f"--from-cex line {ln_no}: invalid integer literal {raw_val!r} for {vname!r}")
                ival = int(raw_val)
                if ival not in d.values:
                    raise runner.XiryuError(f"--from-cex line {ln_no}: out-of-range int {ival} for {vname!r}")
                state[vname] = ival
        else:
            d = decls_by_name.get(tok)
            if d is None or d.kind != "bool":
                raise runner.XiryuError(f"--from-cex line {ln_no}: invalid bare bool token {tok!r}")
            if tok in seen_vars:
                raise runner.XiryuError(f"--from-cex line {ln_no}: duplicate bool variable {tok!r}")
            seen_vars.add(tok)
            state[tok] = True

    for d in spec.decls:
        if d.name in state:
            continue
        if d.kind == "bool":
            state[d.name] = False
        else:
            raise runner.XiryuError(f"--from-cex line {ln_no}: missing {d.kind} variable {d.name!r}")
    return state


def _apply_cex_diff(prev: dict[str, Any], body: str, spec: bc.Spec, ln_no: int) -> dict[str, Any]:
    """Re-expand one diff-compressed `--from-cex` step against the previous full state.

    Strict: each token names a declared variable once and actually changes it (`v` = bool became
    true, `!v` = bool became false, `v==x` = enum/int set to x); `(no change)` = stutter step."""
    decls_by_name = {d.name: d for d in spec.decls}
    s = body.strip()
    state = dict(prev)
    if s == agent_output.NO_CHANGE:
        return state
    if not s:
        raise runner.XiryuError(f"--from-cex line {ln_no}: empty diff step")
    seen: set[str] = set()
    for tok in s.split(", "):
        if not tok or tok != tok.strip():
            raise runner.XiryuError(f"--from-cex line {ln_no}: malformed diff token {tok!r}")
        if "==" in tok:
            vname, raw_val = tok.split("==", 1)
            d = decls_by_name.get(vname)
            if d is None or d.kind == "bool" or not raw_val or "==" in raw_val:
                raise runner.XiryuError(f"--from-cex line {ln_no}: malformed diff assignment {tok!r}")
            if d.kind == "enum":
                if raw_val not in d.values:
                    raise runner.XiryuError(f"--from-cex line {ln_no}: invalid value {raw_val!r} for enum {vname!r}")
                val: Any = raw_val
            else:
                if not _INT_LITERAL_RE.fullmatch(raw_val) or int(raw_val) not in d.values:
                    raise runner.XiryuError(f"--from-cex line {ln_no}: invalid int value {raw_val!r} for {vname!r}")
                val = int(raw_val)
        else:
            vname = tok[1:] if tok.startswith("!") else tok
            d = decls_by_name.get(vname)
            if d is None or d.kind != "bool":
                raise runner.XiryuError(f"--from-cex line {ln_no}: invalid diff bool token {tok!r}")
            val = not tok.startswith("!")
        if vname in seen:
            raise runner.XiryuError(f"--from-cex line {ln_no}: variable {vname!r} listed twice in one diff step")
        seen.add(vname)
        if state[vname] == val:
            raise runner.XiryuError(f"--from-cex line {ln_no}: diff token {tok!r} does not change {vname!r}")
        state[vname] = val
    return state


def _parse_cex_trace(text: str, spec: bc.Spec) -> _ParsedTrace:
    try:
        lines = bc.split_spec_lines(text, "<trace>")
    except bc.XrySpecError as e:
        raise runner.XiryuError(f"--from-cex: {e}") from e
    if text.endswith("\n") and len(lines) > 1 and lines[-1] == "":
        lines = lines[:-1]

    idx = 0
    n = len(lines)
    while idx < n and not lines[idx].strip():
        idx += 1

    if idx < n and lines[idx].strip().startswith("[xiryu]"):
        res_line = lines[idx].strip()
        if res_line != "[xiryu] Result: VIOLATION":
            raise runner.XiryuError(f"--from-cex line {idx + 1}: expected `[xiryu] Result: VIOLATION`, got {res_line!r}")
        idx += 1
        while idx < n and not lines[idx].strip():
            idx += 1

    title = lines[idx].strip() if idx < n else None
    # Diff-compressed (default `check` output since #26) or full (`check --full-trace`) form.
    diff_form = title == f"Counterexample Trace: {agent_output.DIFF_LEGEND}"
    if title != "Counterexample Trace:" and not diff_form:
        got = title if title is not None else "<EOF>"
        raise runner.XiryuError(f"--from-cex line {min(idx + 1, max(1, n))}: expected `Counterexample Trace:`, got {got!r}")
    idx += 1

    steps: list[tuple[dict[str, Any], str | None]] = []
    seen_loop_start: int | None = None
    expected_step = 0

    while idx < n:
        raw = lines[idx]
        m_step = _CEX_STEP_RE.match(raw)
        if not m_step:
            break
        loop_tag, num_str, body = m_step.groups()
        step_num = int(num_str)
        if step_num != expected_step:
            raise runner.XiryuError(f"--from-cex line {idx + 1}: expected Step {expected_step}, got Step {step_num}")
        if loop_tag is not None:
            if seen_loop_start is not None:
                raise runner.XiryuError(f"--from-cex line {idx + 1}: duplicate [LOOP START] marker")
            seen_loop_start = step_num
        if diff_form and steps:
            steps.append((_apply_cex_diff(steps[-1][0], body, spec, idx + 1), None))
        else:
            steps.append((_parse_cex_state(body, spec, idx + 1), None))
        expected_step += 1
        idx += 1

    if not steps:
        raise runner.XiryuError(f"--from-cex line {idx + 1}: `Counterexample Trace:` contains no steps")

    saw_trailer = False
    if idx < n:
        m_lasso = _CEX_LASSO_RE.match(lines[idx])
        if m_lasso:
            saw_trailer = True
            t_last, t_ls1, t_ls2, t_prev = (int(g) for g in m_lasso.groups())
            last_idx = len(steps) - 1
            if seen_loop_start is None:
                raise runner.XiryuError(f"--from-cex line {idx + 1}: lasso summary without [LOOP START]")
            if (t_last, t_ls1, t_ls2, t_prev) != (last_idx, seen_loop_start, seen_loop_start, last_idx - 1):
                raise runner.XiryuError(
                    f"--from-cex line {idx + 1}: inconsistent lasso trailer ({t_last}, {t_ls1}, {t_ls2}, {t_prev}) "
                    f"for Step {seen_loop_start}..{last_idx}"
                )
            idx += 1

    if seen_loop_start is not None and not saw_trailer:
        raise runner.XiryuError(f"--from-cex line {idx + 1}: [LOOP START] present without matching lasso trailer")

    while idx < n and not lines[idx].strip():
        idx += 1

    if idx < n and lines[idx].strip().startswith("[xiryu] Detail:"):
        idx += 1
        while idx < n and not lines[idx].strip():
            idx += 1

    if idx < n and lines[idx].strip().startswith("[xiryu] Scope:"):
        idx += 1
        while idx < n and not lines[idx].strip():
            idx += 1

    if idx < n:
        raise runner.XiryuError(f"--from-cex line {idx + 1}: unexpected trailing line {lines[idx].strip()!r}")

    return _ParsedTrace(tuple(steps), seen_loop_start)


def _validate_states_and_actions(
    parsed: _ParsedTrace,
    spec: bc.Spec,
    *,
    expect_violation: bool,
) -> tuple[list[dict[str, Any]], list[str | None], int | None]:
    n_last = len(parsed.steps) - 1
    loop_start = parsed.loop_start
    if loop_start is not None:
        if spec.mode in ("bmc", "induction"):
            raise runner.XiryuError(f"`loop_start` is invalid in `mode {spec.mode}`")
        if not (0 <= loop_start < n_last):
            raise runner.XiryuError(f"`loop_start` {loop_start} out of range (expected 0 <= loop_start < {n_last})")
    elif spec.mode in ("ltl", "ltl_complete") and expect_violation:
        raise runner.XiryuError(f"`--expect-violation` in `mode {spec.mode}` requires `loop_start`")

    decls_by_name = {d.name: d for d in spec.decls}
    expected_vars = set(decls_by_name)
    action_names = {a.name for a in spec.actions}

    states: list[dict[str, Any]] = []
    actions: list[str | None] = []

    for t, (raw_state, act_name) in enumerate(parsed.steps):
        keys = set(raw_state)
        missing = sorted(expected_vars - keys)
        extra = sorted(keys - expected_vars)
        if missing or extra:
            parts: list[str] = []
            if missing:
                parts.append(f"missing: {', '.join(missing)}")
            if extra:
                parts.append(f"undeclared: {', '.join(extra)}")
            raise runner.XiryuError(f"step {t} state keys mismatch ({'; '.join(parts)})")

        typed: dict[str, Any] = {}
        for vname, val in raw_state.items():
            d = decls_by_name[vname]
            if d.kind == "bool":
                if not isinstance(val, bool):
                    raise runner.XiryuError(f"step {t} variable {vname!r}: expected bool, got {type(val).__name__}")
                typed[vname] = val
            elif d.kind == "enum":
                if not isinstance(val, str):
                    raise runner.XiryuError(f"step {t} variable {vname!r}: expected enum string, got {type(val).__name__}")
                if val not in d.values:
                    raise runner.XiryuError(f"step {t} variable {vname!r}: invalid enum value {val!r}")
                typed[vname] = val
            else:
                if isinstance(val, bool) or not isinstance(val, int):
                    raise runner.XiryuError(f"step {t} variable {vname!r}: expected int, got {type(val).__name__}")
                if val not in d.values:
                    raise runner.XiryuError(
                        f"step {t} variable {vname!r}: int {val} outside {d.values[0]}..{d.values[-1]}"
                    )
                typed[vname] = val
        states.append(typed)

        if act_name is not None:
            if not spec.actions:
                raise runner.XiryuError(f"step {t}: trace specifies `action` {act_name!r}, but spec has no actions")
            if act_name not in action_names:
                raise runner.XiryuError(f"step {t}: undeclared action {act_name!r}")
        actions.append(act_name)

    return states, actions, loop_start


# --------------------------------------------------------------- Direct Fireable
# Folded AST representation preserves DAG sharing (crucial for `<->` chains):
#   ("const", bool)
#   ("lit", pos: bool, var_name: str, target_val: Any)  # None for bool, else str|int
#   ("not", sub)
#   ("and", tuple_of_nodes)
#   ("or", tuple_of_nodes)
#   ("imp", lhs, rhs)
#   ("iff", lhs, rhs, negated: bool)
def _fold_ast_list(roots: list[tuple[Any, bool]], s: dict[str, Any]) -> list[tuple]:
    """Iteratively substitute current state `s` into `bc` AST nodes and simplify constants.

    For each `(root, treat_cur_as_next)`:
      - `treat_cur_as_next=False` (`effect` / `trans`): `is_next=False` evaluates on `s`, `is_next=True` is unknown.
      - `treat_cur_as_next=True` (`user_rules` on `s'`): `is_next=False` is treated as next-state `s'`.
    """
    memo: dict[tuple[int, bool], tuple] = {}
    true_node = ("const", True)
    false_node = ("const", False)

    for root, cur_is_next in roots:
        if (id(root), cur_is_next) in memo:
            continue
        stack: list[tuple[Any, bool, bool]] = [(root, cur_is_next, False)]
        while stack:
            node, cin, ready = stack.pop()
            key = (id(node), cin)
            if key in memo:
                continue
            if not ready:
                if isinstance(node, (bc.BoolConst, bc.HavocNode, bc.LitNode)):
                    ready = True
                elif isinstance(node, bc.NotNode):
                    stack.append((node, cin, True))
                    stack.append((node.sub, cin, False))
                    continue
                elif isinstance(node, (bc.AndNode, bc.OrNode)):
                    stack.append((node, cin, True))
                    for ch in reversed(node.items):
                        stack.append((ch, cin, False))
                    continue
                elif isinstance(node, (bc.ImpNode, bc.IffNode)):
                    stack.append((node, cin, True))
                    stack.append((node.rhs, cin, False))
                    stack.append((node.lhs, cin, False))
                    continue
                else:
                    raise ValueError(f"unexpected AST node {type(node).__name__} in fireable check")

            if isinstance(node, (bc.BoolConst, bc.HavocNode)):
                memo[key] = true_node if (isinstance(node, bc.HavocNode) or node.value) else false_node
            elif isinstance(node, bc.LitNode):
                if node.is_next or cin:
                    vname, tval = node.atom
                    memo[key] = ("lit", node.positive, vname, tval)
                else:
                    vname, tval = node.atom
                    val = bool(s[vname]) if tval is None else (s[vname] == tval)
                    res = val if node.positive else not val
                    memo[key] = true_node if res else false_node
            elif isinstance(node, bc.NotNode):
                sub = memo[(id(node.sub), cin)]
                if sub[0] == "const":
                    memo[key] = false_node if sub[1] else true_node
                elif sub[0] == "not":
                    memo[key] = sub[1]
                elif sub[0] == "lit":
                    memo[key] = ("lit", not sub[1], sub[2], sub[3])
                else:
                    memo[key] = ("not", sub)
            elif isinstance(node, bc.AndNode):
                kept: list[tuple] = []
                killed = False
                for ch in node.items:
                    c = memo[(id(ch), cin)]
                    if c[0] == "const":
                        if not c[1]:
                            memo[key] = false_node
                            killed = True
                            break
                    elif c[0] == "and":
                        kept.extend(c[1])
                    else:
                        kept.append(c)
                if not killed:
                    if not kept:
                        memo[key] = true_node
                    elif len(kept) == 1:
                        memo[key] = kept[0]
                    else:
                        memo[key] = ("and", tuple(kept))
            elif isinstance(node, bc.OrNode):
                kept_o: list[tuple] = []
                satisfied = False
                for ch in node.items:
                    c = memo[(id(ch), cin)]
                    if c[0] == "const":
                        if c[1]:
                            memo[key] = true_node
                            satisfied = True
                            break
                    elif c[0] == "or":
                        kept_o.extend(c[1])
                    else:
                        kept_o.append(c)
                if not satisfied:
                    if not kept_o:
                        memo[key] = false_node
                    elif len(kept_o) == 1:
                        memo[key] = kept_o[0]
                    else:
                        memo[key] = ("or", tuple(kept_o))
            elif isinstance(node, bc.ImpNode):
                lh = memo[(id(node.lhs), cin)]
                rh = memo[(id(node.rhs), cin)]
                if lh[0] == "const":
                    memo[key] = true_node if not lh[1] else rh
                elif rh[0] == "const":
                    if rh[1]:
                        memo[key] = true_node
                    else:
                        memo[key] = ("lit", not lh[1], lh[2], lh[3]) if lh[0] == "lit" else ("not", lh)
                else:
                    memo[key] = ("imp", lh, rh)
            elif isinstance(node, bc.IffNode):
                lh = memo[(id(node.lhs), cin)]
                rh = memo[(id(node.rhs), cin)]
                neg = node.negated
                if lh[0] == "const" and rh[0] == "const":
                    res_b = (lh[1] == rh[1]) != neg
                    memo[key] = true_node if res_b else false_node
                elif lh[0] == "const":
                    want_pos = lh[1] != neg
                    memo[key] = rh if want_pos else (("lit", not rh[1], rh[2], rh[3]) if rh[0] == "lit" else ("not", rh))
                elif rh[0] == "const":
                    want_pos = rh[1] != neg
                    memo[key] = lh if want_pos else (("lit", not lh[1], lh[2], lh[3]) if lh[0] == "lit" else ("not", lh))
                else:
                    memo[key] = ("iff", lh, rh, neg)

    conjuncts: list[tuple] = []
    for root, cur_is_next in roots:
        f = memo[(id(root), cur_is_next)]
        if f[0] == "const":
            if not f[1]:
                return [false_node]
        elif f[0] == "and":
            conjuncts.extend(f[1])
        else:
            conjuncts.append(f)
    return conjuncts


def _collect_vars_in_folded(node: tuple) -> set[str]:
    seen_ids: set[int] = set()
    vset: set[str] = set()
    stack = [node]
    while stack:
        cur = stack.pop()
        cid = id(cur)
        if cid in seen_ids:
            continue
        seen_ids.add(cid)
        op = cur[0]
        if op == "lit":
            vset.add(cur[2])
        elif op == "not":
            stack.append(cur[1])
        elif op in ("and", "or"):
            stack.extend(cur[1])
        elif op in ("imp", "iff"):
            stack.append(cur[1])
            stack.append(cur[2])
    return vset


def _eval3_folded(root: tuple, env: dict[str, Any], memo: dict[int, bool | None]) -> bool | None:
    """Iterative 3-valued DAG evaluator over a folded boolean formula (`True`/`False`/`None`)."""
    rid = id(root)
    if rid in memo:
        return memo[rid]
    stack: list[tuple[tuple, bool]] = [(root, False)]
    while stack:
        cur, ready = stack.pop()
        cid = id(cur)
        if cid in memo:
            continue
        op = cur[0]
        if not ready:
            if op == "const":
                memo[cid] = cur[1]
            elif op == "lit":
                _, pos, vname, tval = cur
                if vname not in env:
                    memo[cid] = None
                else:
                    val = bool(env[vname]) if tval is None else (env[vname] == tval)
                    memo[cid] = val if pos else not val
            elif op == "not":
                stack.append((cur, True))
                stack.append((cur[1], False))
            elif op in ("and", "or"):
                stack.append((cur, True))
                for ch in reversed(cur[1]):
                    stack.append((ch, False))
            elif op in ("imp", "iff"):
                stack.append((cur, True))
                stack.append((cur[2], False))
                stack.append((cur[1], False))
            continue

        if op == "not":
            v = memo[id(cur[1])]
            memo[cid] = None if v is None else not v
        elif op == "and":
            has_none = False
            falsified = False
            for ch in cur[1]:
                cv = memo[id(ch)]
                if cv is False:
                    memo[cid] = False
                    falsified = True
                    break
                if cv is None:
                    has_none = True
            if not falsified:
                memo[cid] = None if has_none else True
        elif op == "or":
            has_none = False
            satisfied = False
            for ch in cur[1]:
                cv = memo[id(ch)]
                if cv is True:
                    memo[cid] = True
                    satisfied = True
                    break
                if cv is None:
                    has_none = True
            if not satisfied:
                memo[cid] = None if has_none else False
        elif op == "imp":
            lh = memo[id(cur[1])]
            if lh is False:
                memo[cid] = True
            else:
                rh = memo[id(cur[2])]
                if rh is True:
                    memo[cid] = True
                elif lh is True and rh is False:
                    memo[cid] = False
                else:
                    memo[cid] = None
        elif op == "iff":
            lh = memo[id(cur[1])]
            if lh is None:
                memo[cid] = None
            else:
                rh = memo[id(cur[2])]
                if rh is None:
                    memo[cid] = None
                else:
                    memo[cid] = (lh == rh) != cur[3]
    return memo[rid]


def _order_component_vars(comp_conjuncts: list[tuple], comp_vars: list[str], var_sets: list[set[str]]) -> list[str]:
    """BFS variable ordering starting from smallest conjuncts so constraints tighten immediately."""
    adj: dict[str, set[str]] = {v: set() for v in comp_vars}
    for vs in var_sets:
        vs_list = [v for v in vs if v in adj]
        for v in vs_list:
            adj[v].update(u for u in vs_list if u != v)
    seeds: list[str] = []
    for _, vs in sorted(zip(comp_conjuncts, var_sets), key=lambda pair: len(pair[1])):
        for v in sorted(vs):
            if v in adj:
                seeds.append(v)

    ordered: list[str] = []
    visited: set[str] = set()
    for seed in seeds + sorted(comp_vars):
        if seed in visited:
            continue
        queue = [seed]
        visited.add(seed)
        while queue:
            cur = queue.pop(0)
            ordered.append(cur)
            for nb in sorted(adj[cur]):
                if nb not in visited:
                    visited.add(nb)
                    queue.append(nb)
    return ordered


def _solve_component(
    comp_conjuncts: list[tuple],
    var_order: list[str],
    domains: dict[str, tuple[Any, ...]],
    ticks_left: list[int],
) -> bool:
    """Iterative 3-valued backtracking solver returning True iff component is satisfiable."""
    n_vars = len(var_order)
    if n_vars == 0:
        memo: dict[int, bool | None] = {}
        return all(_eval3_folded(c, {}, memo) is True for c in comp_conjuncts)

    env: dict[str, Any] = {}
    choice_idx = [0] * n_vars
    depth = 0
    val_lists = [domains[v] for v in var_order]

    while depth >= 0:
        if depth == n_vars:
            return True
        ci = choice_idx[depth]
        vals = val_lists[depth]
        if ci >= len(vals):
            env.pop(var_order[depth], None)
            choice_idx[depth] = 0
            depth -= 1
            continue

        choice_idx[depth] = ci + 1
        env[var_order[depth]] = vals[ci]
        ticks_left[0] -= 1
        if ticks_left[0] < 0:
            raise runner.XiryuError(f"fireable satisfiability check exceeded {FIREABLE_MAX_TICKS} ticks")

        memo = {}
        ok = True
        for conj in comp_conjuncts:
            if _eval3_folded(conj, env, memo) is False:
                ok = False
                break
        if ok:
            depth += 1
    return False


def _is_fireable(
    spec: bc.Spec,
    user_rules: tuple[Any, ...],
    s: dict[str, Any],
    act: bc.Action | None,
) -> bool:
    """Return True iff `s` can transition to at least one legal `s'` (satisfying `assume`)."""
    if act is not None and not domain_tv._eval_a(act.guard, s, None):
        return False

    roots: list[tuple[Any, bool]] = []
    if act is not None:
        roots.append((act.effect, False))
    for tr in spec.transitions:
        roots.append((tr, False))
    for ur in user_rules:
        roots.append((ur, True))

    conjuncts = _fold_ast_list(roots, s)
    if not conjuncts:
        return True
    for c in conjuncts:
        if c[0] == "const" and not c[1]:
            return False

    domains: dict[str, list[Any]] = {
        d.name: ([True, False] if d.kind == "bool" else list(d.values))
        for d in spec.decls
    }

    # Unit literal domain pruning
    remaining: list[tuple] = []
    for c in conjuncts:
        if c[0] == "lit":
            _, pos, vname, tval = c
            dom = domains[vname]
            if tval is None:
                want = True if pos else False
                domains[vname] = [v for v in dom if v is want]
            elif pos:
                domains[vname] = [v for v in dom if v == tval]
            else:
                domains[vname] = [v for v in dom if v != tval]
            if not domains[vname]:
                return False
        else:
            remaining.append(c)

    if not remaining:
        return True

    dom_tuples = {k: tuple(v) for k, v in domains.items()}
    rem_vars = [_collect_vars_in_folded(c) for c in remaining]

    # Connected components across referenced next-state variables via union-find
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    const_conjuncts: list[tuple] = []
    for c, vs in zip(remaining, rem_vars):
        if not vs:
            const_conjuncts.append(c)
        else:
            vs_iter = iter(sorted(vs))
            first = next(vs_iter)
            parent.setdefault(first, first)
            for nxt in vs_iter:
                parent.setdefault(nxt, nxt)
                union(first, nxt)

    if const_conjuncts:
        memo_c: dict[int, bool | None] = {}
        if any(_eval3_folded(c, {}, memo_c) is not True for c in const_conjuncts):
            return False

    comps: dict[str, list[int]] = {}
    for ci, vs in enumerate(rem_vars):
        if vs:
            root_v = find(next(iter(vs)))
            comps.setdefault(root_v, []).append(ci)

    ticks_left = [FIREABLE_MAX_TICKS]
    for root_v in sorted(comps):
        idxs = comps[root_v]
        comp_conjs = [remaining[i] for i in idxs]
        comp_vsets = [rem_vars[i] for i in idxs]
        comp_vars = sorted({v for vs in comp_vsets for v in vs})
        var_order = _order_component_vars(comp_conjs, comp_vars, comp_vsets)
        if not _solve_component(comp_conjs, var_order, dom_tuples, ticks_left):
            return False
    return True


# ------------------------------------------------------------ Trace Conformance
def _check_assume(user_rules: tuple[Any, ...], state: dict[str, Any]) -> bool:
    return all(domain_tv._eval_a(ur, state, None) for ur in user_rules)


def _assign_fair_actions(
    spec: bc.Spec,
    states: list[dict[str, Any]],
    loop_start: int,
    explicit_actions: list[str | None],
    edge_candidates: dict[int, list[str]],
) -> tuple[str, dict[int, str] | None]:
    """Iterative stack search for fair loop action assignment (`fair` | `no_assignment` | `budget_exhausted`)."""
    n_steps = len(states) - 1
    if not spec.justices and not spec.compassions:
        assigned = {
            t: edge_candidates[t][0]
            for t in range(loop_start + 1, n_steps + 1)
            if t in edge_candidates
        }
        return "fair", assigned

    n_j = len(spec.justices)
    n_c = len(spec.compassions)
    full_j = (1 << n_j) - 1

    # step_cands[pos] corresponds to transition `k = loop_start + pos -> k + 1` (step index `t = k + 1`)
    step_cands: list[tuple[int, list[tuple[str | None, int, int, int]]]] = []
    for k in range(loop_start, n_steps):
        step_t = k + 1
        s0, s1 = states[k], states[step_t]
        if not spec.actions:
            cands: list[str | None] = [None]
        elif explicit_actions[step_t] is not None:
            cands = [explicit_actions[step_t]]
        else:
            cands = list(edge_candidates[step_t])

        opts: list[tuple[str | None, int, int, int]] = []
        seen_masks: set[tuple[int, int, int]] = set()
        for act_name in cands:
            jm = 0
            for ji, jexpr in enumerate(spec.justices):
                if domain_tv._eval_a(jexpr, s0, s1, action=act_name):
                    jm |= 1 << ji
            em = 0
            tm = 0
            for ci, (en, tk) in enumerate(spec.compassions):
                if domain_tv._eval_a(en, s0, s1, action=act_name):
                    em |= 1 << ci
                if domain_tv._eval_a(tk, s0, s1, action=act_name):
                    tm |= 1 << ci
            key = (jm, em, tm)
            if key not in seen_masks:
                seen_masks.add(key)
                opts.append((act_name, jm, em, tm))
        step_cands.append((step_t, opts))

    m = len(step_cands)
    suffix_j = [0] * (m + 1)
    suffix_t = [0] * (m + 1)
    for pos in range(m - 1, -1, -1):
        oj = 0
        ot = 0
        for _, jm, _, tm in step_cands[pos][1]:
            oj |= jm
            ot |= tm
        suffix_j[pos] = suffix_j[pos + 1] | oj
        suffix_t[pos] = suffix_t[pos + 1] | ot

    if suffix_j[0] != full_j:
        return "no_assignment", None

    # Iterative DFS using explicit state frames
    nodes = 0
    picked: list[str | None] = [None] * m
    dead_states: set[tuple[int, int, int, int]] = set()
    # Stack frames: (pos, j_mask, e_mask, t_mask, opt_idx)
    stack: list[list[int]] = [[0, 0, 0, 0, 0]]

    while stack:
        frame = stack[-1]
        pos, jm_acc, em_acc, tm_acc, oi = frame
        if oi == 0:
            nodes += 1
            if nodes > FAIRNESS_MAX_NODES:
                return "budget_exhausted", None
            if pos == m:
                if jm_acc == full_j and (em_acc & ~tm_acc) == 0:
                    assigned_out: dict[int, str] = {}
                    for i, (st_idx, _) in enumerate(step_cands):
                        ch = picked[i]
                        if ch is not None and explicit_actions[st_idx] is None:
                            assigned_out[st_idx] = ch
                    return "fair", assigned_out
                stack.pop()
                continue
            if (jm_acc | suffix_j[pos]) != full_j or (em_acc & ~(tm_acc | suffix_t[pos])) != 0:
                stack.pop()
                continue
            state_key = (pos, jm_acc, em_acc, tm_acc)
            if state_key in dead_states:
                stack.pop()
                continue

        _, opts = step_cands[pos]
        if oi >= len(opts):
            dead_states.add((pos, jm_acc, em_acc, tm_acc))
            stack.pop()
            continue

        act_name, jm, em, tm = opts[oi]
        frame[4] = oi + 1
        picked[pos] = act_name
        stack.append([pos + 1, jm_acc | jm, em_acc | em, tm_acc | tm, 0])

    return "no_assignment", None


def _prop_json_item(
    resolved_lines: list[bc.SourceLine],
    line_idx: int,
    entry: PropertyEntry,
    body_expr: str,
    is_inv: bool,
    witness_trigger_step: int | None = None,
    annotations: annotation_reader.SpecAnnotations | None = None,
) -> dict[str, Any]:
    sl = resolved_lines[line_idx]
    ann = annotations.by_property.get((entry.kind, entry.index)) if annotations is not None else None
    return {
        "positional_id": entry.id,
        "id": ann.id if ann is not None else None,
        "kind": "invariant" if is_inv else entry.kind,
        "index": entry.index,
        "expr": body_expr,
        "doc_label": ann.doc_label if ann is not None else None,
        "ref": list(ann.ref) if ann is not None else [],
        "src": list(ann.src) if ann is not None else [],
        "file": sl.file,
        "line": sl.line_no,
        "witness_trigger_step": witness_trigger_step,
    }


def _check_safety_properties(
    spec: bc.Spec,
    states: list[dict[str, Any]],
    prop_meta: list[tuple[int, PropertyEntry, str, bool]],
    resolved_lines: list[bc.SourceLine],
    annotations: annotation_reader.SpecAnnotations | None = None,
) -> tuple[int | None, list[dict[str, Any]]]:
    forbid_meta = [item for item in prop_meta if item[1].kind == "forbid"]
    for t, st in enumerate(states):
        violated: list[dict[str, Any]] = []
        for idx, f_ast in enumerate(spec.forbids):
            if domain_tv._eval_a(f_ast, st, None):
                line_idx, entry, body_expr, is_inv = forbid_meta[idx]
                violated.append(
                    _prop_json_item(
                        resolved_lines,
                        line_idx,
                        entry,
                        body_expr,
                        is_inv,
                        None,
                        annotations=annotations,
                    )
                )
        if violated:
            return t, violated
    return None, []


def _check_liveness_properties(
    spec: bc.Spec,
    states: list[dict[str, Any]],
    loop_start: int,
    prop_meta: list[tuple[int, PropertyEntry, str, bool]],
    resolved_lines: list[bc.SourceLine],
    annotations: annotation_reader.SpecAnnotations | None = None,
) -> list[dict[str, Any]]:
    ev_meta = [item for item in prop_meta if item[1].kind == "eventually"]
    ae_meta = [item for item in prop_meta if item[1].kind == "always_eventually"]
    n_steps = len(states) - 1
    violated: list[dict[str, Any]] = []

    for idx, ev_ast in enumerate(spec.eventuallies):
        if all(not domain_tv._eval_a(ev_ast, st, None) for st in states):
            line_idx, entry, body_expr, is_inv = ev_meta[idx]
            violated.append(
                _prop_json_item(
                    resolved_lines,
                    line_idx,
                    entry,
                    body_expr,
                    is_inv,
                    None,
                    annotations=annotations,
                )
            )

    for idx, (trig, goal) in enumerate(spec.always_eventuallies):
        witness_t0: int | None = None
        for t0 in range(n_steps):
            if domain_tv._eval_a(trig, states[t0], None):
                tail_start = t0 if t0 < loop_start else loop_start
                if all(not domain_tv._eval_a(goal, states[k], None) for k in range(tail_start, n_steps + 1)):
                    witness_t0 = t0
                    break
        if witness_t0 is not None:
            line_idx, entry, body_expr, is_inv = ae_meta[idx]
            violated.append(
                _prop_json_item(
                    resolved_lines,
                    line_idx,
                    entry,
                    body_expr,
                    is_inv,
                    witness_t0,
                    annotations=annotations,
                )
            )

    return violated


def _build_steps_report(
    n_states: int,
    input_actions: list[str | None],
    chosen_actions: list[str | None],
    inferred_flags: list[bool],
    *,
    invalid_step: int | None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i in range(n_states):
        if i == 0:
            out.append({"index": 0, "action": None, "inferred": False})
        elif invalid_step is not None and i >= invalid_step:
            out.append({"index": i, "action": input_actions[i], "inferred": False})
        else:
            out.append({"index": i, "action": chosen_actions[i], "inferred": inferred_flags[i]})
    return out


def _public_view(spec: bc.Spec) -> SimpleNamespace:
    """The declarations of `spec` under their public names (`m[alice]`), for the `--from-cex`
    parser, which reads what `check` printed."""
    return SimpleNamespace(decls=tuple(replace(d, name=bc.public_name(spec, d.name)) for d in spec.decls))


class _InternalNameError(runner.XiryuError):
    """An internal name written in the input: reported as written, never publicized."""


def _to_internal(parsed: _ParsedTrace, spec: bc.Spec) -> _ParsedTrace:
    """Entry conversion (Issue #119): the trace names map cells and indexed-action instances by
    their public names; the checker works on internal names. An internal name written in the
    trace is not a name of the spec."""
    pub = spec.public_names
    to_int = {v: k for k, v in pub.items()}

    def conv(name: str, what: str, t: int) -> str:
        if name in pub:
            raise _InternalNameError(f"step {t}: undeclared {what} {name!r}")
        return to_int.get(name, name)

    steps = []
    for t, (state, act) in enumerate(parsed.steps):
        state = {conv(k, "variable", t): v for k, v in state.items()}
        steps.append((state, None if act is None else conv(act, "action", t)))
    return _ParsedTrace(tuple(steps), parsed.loop_start)


def _to_public(report: dict[str, Any], spec: bc.Spec) -> dict[str, Any]:
    """Exit conversion (Issue #119): action names and messages in public names."""
    pub = spec.public_names
    for step in report.get("steps") or []:
        if step.get("action") is not None:
            step["action"] = pub.get(step["action"], step["action"])
    diag = report.get("diagnostic")
    if diag and isinstance(diag.get("detail"), str):
        diag["detail"] = bc.publicize_text(diag["detail"], pub)
    return report


def check_trace(
    spec_text: str,
    trace_text: str,
    *,
    base_dir: Path | None = None,
    source_name: str | None = None,
    fmt: str = "json",
    expect_violation: bool = False,
    check_init: bool = True,
) -> dict[str, Any]:
    """Check `trace_text` against `.xry` `spec_text` and return JSON-serializable report dict."""
    try:
        resolved_lines = bc.resolve_includes(spec_text, base_dir=base_dir, source_name=source_name)
        spec = bc.parse_resolved(resolved_lines)
    except bc.XrySpecError:
        raise
    except (ValueError, IndexError, KeyError) as e:
        raise bc.XrySpecError(f"malformed spec ({type(e).__name__}: {e})") from e
    if not spec.public_names:
        return _check_trace(spec_text, trace_text, resolved_lines, spec, base_dir, source_name, fmt,
                            expect_violation, check_init)
    try:
        report = _check_trace(spec_text, trace_text, resolved_lines, spec, base_dir, source_name, fmt,
                              expect_violation, check_init)
    except _InternalNameError as e:
        raise runner.XiryuError(str(e)) from None
    except runner.XiryuError as e:
        raise type(e)(bc.publicize_text(str(e), spec.public_names)) from None
    return _to_public(report, spec)


def _check_trace(
    spec_text: str,
    trace_text: str,
    resolved_lines: list,
    spec: bc.Spec,
    base_dir: Path | None,
    source_name: str | None,
    fmt: str,
    expect_violation: bool,
    check_init: bool,
) -> dict[str, Any]:
    prop_meta = _extract_xry_properties(resolved_lines)
    annotations = annotation_reader.read_xry_annotations(spec_text, base_dir=base_dir, source_name=source_name)

    if fmt == "json":
        parsed = _parse_json_trace(trace_text)
    elif fmt == "jsonl":
        parsed = _parse_jsonl_trace(trace_text)
    elif fmt == "cex":
        internal = bc._INTERNAL_NAME_RE.search(trace_text) if spec.public_names else None
        if internal is not None:
            raise _InternalNameError(
                f"{internal.group(0)!r} is an internal name; a trace names map cells `m[key]` and "
                "indexed actions `a(key)`"
            )
        parsed = _parse_cex_trace(trace_text, _public_view(spec) if spec.public_names else spec)
    else:
        raise runner.XiryuError(f"unsupported trace format {fmt!r}")
    if spec.public_names:
        parsed = _to_internal(parsed, spec)

    states, input_actions, loop_start = _validate_states_and_actions(
        parsed, spec, expect_violation=expect_violation
    )
    n_states = len(states)
    n_steps = n_states - 1
    action_inference_used = bool(spec.actions) and (
        fmt == "cex" or any(a is None for a in input_actions[1:])
    )
    is_ltl = spec.mode in ("ltl", "ltl_complete")
    default_liveness = "not_checked" if is_ltl else "not_applicable"

    user_rules = tuple(spec.rules[structure_audit._domain_expr_count(spec) :])
    actions_by_name = {a.name: a for a in spec.actions}

    chosen_actions: list[str | None] = [None] * n_states
    inferred_flags: list[bool] = [False] * n_states
    edge_candidates: dict[int, list[str]] = {}

    def invalid_result(
        reason_code: str,
        invalid_step: int,
        detail: str,
        *,
        guard_holds: bool | None = None,
        fireable: bool | None = None,
        fairness_outcome: str | None = None,
    ) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "status": "INVALID_TRACE",
            "exit_code": 5,
            "reason_code": reason_code,
            "invalid_step": invalid_step,
            "first_bad_step": None,
            "lasso_loop_start": None,
            "lasso_closure_step": None,
            "liveness": default_liveness,
            "check_init": bool(check_init),
            "action_inference_used": action_inference_used,
            "fairness_outcome": fairness_outcome,
            "diagnostic": {
                "guard_holds": guard_holds,
                "fireable": fireable,
                "detail": detail,
            },
            "steps": _build_steps_report(
                n_states, input_actions, chosen_actions, inferred_flags, invalid_step=invalid_step
            ),
            "violated_properties": [],
        }

    # Step 0 checks: assume -> init
    if not _check_assume(user_rules, states[0]):
        return invalid_result(REASON_ASSUME_VIOLATED, 0, "step 0 violates `assume`/`rule` constraints")
    if check_init and any(not domain_tv._eval_a(e, states[0], None) for e in spec.inits):
        return invalid_result(REASON_INIT_VIOLATED, 0, "step 0 does not satisfy `init`")

    # Chronological step & transition validation
    for t in range(1, n_states):
        if not _check_assume(user_rules, states[t]):
            return invalid_result(REASON_ASSUME_VIOLATED, t, f"step {t} violates `assume`/`rule` constraints")

        prev_s, cur_s = states[t - 1], states[t]
        explicit_act = input_actions[t]
        if not spec.actions:
            trans_ok = all(domain_tv._eval_a(tr, prev_s, cur_s) for tr in spec.transitions)
            if not trans_ok:
                fireable = _is_fireable(spec, user_rules, prev_s, None)
                if not fireable:
                    return invalid_result(
                        REASON_DEADLOCKED_STATE,
                        t,
                        f"step {t - 1} has no valid `trans` successor state",
                        guard_holds=True,
                        fireable=False,
                    )
                return invalid_result(
                    REASON_NO_MATCHING_TRANSITION,
                    t,
                    f"transition {t - 1} -> {t} violates `trans`",
                    guard_holds=True,
                    fireable=True,
                )
        elif explicit_act is not None:
            act_obj = actions_by_name[explicit_act]
            if not domain_tv._eval_a(act_obj.guard, prev_s, None):
                return invalid_result(
                    REASON_GUARD_FALSE,
                    t,
                    f"action `{explicit_act}` guard is false at step {t - 1}",
                    guard_holds=False,
                    fireable=False,
                )
            eff_ok = domain_tv._eval_a(act_obj.effect, prev_s, cur_s)
            trans_ok = all(domain_tv._eval_a(tr, prev_s, cur_s) for tr in spec.transitions)
            if eff_ok and trans_ok:
                chosen_actions[t] = explicit_act
                inferred_flags[t] = False
            else:
                fireable = _is_fireable(spec, user_rules, prev_s, act_obj)
                if not fireable:
                    return invalid_result(
                        REASON_DEADLOCKED_ACTION,
                        t,
                        f"action `{explicit_act}` guard holds at step {t - 1} but has no valid successor",
                        guard_holds=True,
                        fireable=False,
                    )
                return invalid_result(
                    REASON_EFFECT_MISMATCH,
                    t,
                    f"step {t - 1} -> {t} does not match `{explicit_act}` effect, auto-frame, or `trans`",
                    guard_holds=True,
                    fireable=True,
                )
        else:
            enabled = [a for a in spec.actions if domain_tv._eval_a(a.guard, prev_s, None)]
            if not enabled:
                return invalid_result(
                    REASON_NO_ENABLED_ACTION,
                    t,
                    f"no action guard holds at step {t - 1}",
                    guard_holds=False,
                    fireable=False,
                )
            matching = [
                a.name
                for a in enabled
                if domain_tv._eval_a(a.effect, prev_s, cur_s)
                and all(domain_tv._eval_a(tr, prev_s, cur_s) for tr in spec.transitions)
            ]
            if matching:
                edge_candidates[t] = matching
                chosen_actions[t] = matching[0]
                inferred_flags[t] = True
            else:
                fireable = any(_is_fireable(spec, user_rules, prev_s, a) for a in enabled)
                if not fireable:
                    return invalid_result(
                        REASON_DEADLOCKED_STATE,
                        t,
                        f"enabled actions at step {t - 1} all deadlock",
                        guard_holds=True,
                        fireable=False,
                    )
                return invalid_result(
                    REASON_NO_MATCHING_TRANSITION,
                    t,
                    f"step {t - 1} -> {t} matches no fireable action",
                    guard_holds=True,
                    fireable=True,
                )

    fairness_outcome: str | None = None
    if loop_start is not None:
        if states[n_steps] != states[loop_start]:
            return invalid_result(
                REASON_LASSO_NOT_CLOSED,
                n_steps,
                f"step {n_steps} state does not equal loop_start step {loop_start}",
                guard_holds=None,
                fireable=None,
                fairness_outcome=None,
            )
        f_status, assigned = _assign_fair_actions(spec, states, loop_start, input_actions, edge_candidates)
        if f_status == "budget_exhausted":
            raise runner.XiryuError(f"fairness assignment exceeded {FAIRNESS_MAX_NODES} search nodes")
        if f_status == "no_assignment":
            return invalid_result(
                REASON_UNFAIR_LASSO,
                loop_start,
                f"lasso steps {loop_start}..{n_steps - 1} cannot satisfy fairness constraints",
                guard_holds=None,
                fireable=None,
                fairness_outcome="no_assignment",
            )
        fairness_outcome = "fair"
        for st_idx, act_name in (assigned or {}).items():
            chosen_actions[st_idx] = act_name
            inferred_flags[st_idx] = True

    steps_rep = _build_steps_report(n_states, input_actions, chosen_actions, inferred_flags, invalid_step=None)

    if not is_ltl:
        bad_step, violated = _check_safety_properties(
            spec, states, prop_meta, resolved_lines, annotations=annotations
        )
        if violated:
            return {
                "schema": SCHEMA_VERSION,
                "status": "PROPERTY_VIOLATED",
                "exit_code": 0 if expect_violation else 1,
                "reason_code": None,
                "invalid_step": None,
                "first_bad_step": bad_step,
                "lasso_loop_start": None,
                "lasso_closure_step": None,
                "liveness": "not_applicable",
                "check_init": bool(check_init),
                "action_inference_used": action_inference_used,
                "fairness_outcome": None,
                "diagnostic": None,
                "steps": steps_rep,
                "violated_properties": violated,
            }
        return {
            "schema": SCHEMA_VERSION,
            "status": "CONFORMS",
            "exit_code": 1 if expect_violation else 0,
            "reason_code": None,
            "invalid_step": None,
            "first_bad_step": None,
            "lasso_loop_start": None,
            "lasso_closure_step": None,
            "liveness": "not_applicable",
            "check_init": bool(check_init),
            "action_inference_used": action_inference_used,
            "fairness_outcome": None,
            "diagnostic": None,
            "steps": steps_rep,
            "violated_properties": [],
        }

    # LTL / LTL_complete
    if loop_start is None:
        return {
            "schema": SCHEMA_VERSION,
            "status": "CONFORMS",
            "exit_code": 0,
            "reason_code": None,
            "invalid_step": None,
            "first_bad_step": None,
            "lasso_loop_start": None,
            "lasso_closure_step": None,
            "liveness": "not_checked",
            "check_init": bool(check_init),
            "action_inference_used": action_inference_used,
            "fairness_outcome": None,
            "diagnostic": None,
            "steps": steps_rep,
            "violated_properties": [],
        }

    violated_l = _check_liveness_properties(
        spec, states, loop_start, prop_meta, resolved_lines, annotations=annotations
    )
    if violated_l:
        return {
            "schema": SCHEMA_VERSION,
            "status": "PROPERTY_VIOLATED",
            "exit_code": 0 if expect_violation else 1,
            "reason_code": None,
            "invalid_step": None,
            "first_bad_step": None,
            "lasso_loop_start": loop_start,
            "lasso_closure_step": n_steps,
            "liveness": "violated",
            "check_init": bool(check_init),
            "action_inference_used": action_inference_used,
            "fairness_outcome": fairness_outcome,
            "diagnostic": None,
            "steps": steps_rep,
            "violated_properties": violated_l,
        }

    return {
        "schema": SCHEMA_VERSION,
        "status": "CONFORMS",
        "exit_code": 1 if expect_violation else 0,
        "reason_code": None,
        "invalid_step": None,
        "first_bad_step": None,
        "lasso_loop_start": loop_start,
        "lasso_closure_step": n_steps,
        "liveness": "satisfied",
        "check_init": bool(check_init),
        "action_inference_used": action_inference_used,
        "fairness_outcome": fairness_outcome,
        "diagnostic": None,
        "steps": steps_rep,
        "violated_properties": [],
    }


def _fmt_opt_bool(v: bool | None) -> str:
    if v is None:
        return "null"
    return "true" if v else "false"


def format_text_report(report: dict[str, Any]) -> str:
    """Format trace check report into human-readable CLI output lines."""
    status = report["status"]
    reason = report["reason_code"]
    header = f"[trace] Result: {status} ({reason})" if reason else f"[trace] Result: {status}"
    n_states = len(report["steps"])
    n_trans = max(0, n_states - 1)
    s_word = "state" if n_states == 1 else "states"
    t_word = "transition" if n_trans == 1 else "transitions"
    lines = [
        header,
        "[trace] Detail: trace conformance "
        f"({n_states} {s_word}, {n_trans} {t_word}; not a proof), "
        f"check_init={'true' if report['check_init'] else 'false'}, "
        f"action_inference_used={'true' if report['action_inference_used'] else 'false'}, "
        f"liveness={report['liveness']}",
    ]

    if status == "INVALID_TRACE":
        diag = report["diagnostic"]
        lines.append(
            f"[trace] Invalid at step {report['invalid_step']} "
            f"({reason}, guard_holds={_fmt_opt_bool(diag['guard_holds'])}, "
            f"fireable={_fmt_opt_bool(diag['fireable'])}): {domain_tv.printable(diag['detail'])}"
        )
    elif status == "PROPERTY_VIOLATED":
        if report["first_bad_step"] is not None:
            lines.append(f"[trace] Violated at step {report['first_bad_step']}:")
        else:
            lines.append(
                f"[trace] Violated on fair lasso "
                f"(loop_start={report['lasso_loop_start']}, closure_step={report['lasso_closure_step']}):"
            )
        for p in report["violated_properties"]:
            parts = [p["positional_id"]]
            if p.get("id"):
                parts.append(f"[{domain_tv.printable(p['id'])}]")
            if p.get("doc_label"):
                parts.append(domain_tv.printable(p["doc_label"]))
            meta: list[str] = []
            if p.get("ref"):
                meta.append("ref: " + ", ".join(domain_tv.printable(r) for r in p["ref"]))
            if p.get("src"):
                meta.append("src: " + ", ".join(domain_tv.printable(s) for s in p["src"]))
            if meta:
                parts.append(f"({'; '.join(meta)})")
            lines.append(f"  {' '.join(parts)} -- {p['kind']} {domain_tv.printable(p['expr'])}")
    return "\n".join(lines) + "\n"


def run_fail_closed(command: str, fn, /, *args: Any, **kwargs: Any) -> int:
    """Run the CLI handler `fn` of `command`; an unexpected exception is an ERROR (exit 2, no verdict).

    A traceback would exit 1, the code of PROPERTY_VIOLATED / REFINEMENT_VIOLATED, so an internal failure would read
    as a verdict (Issue #67). As in `conformance` and `trace refine --concurrent`, it becomes a `runner.XiryuError`
    (one `[xiryu] ERROR:` line, exit 2). The errors the CLI already reports (exit 2) pass through unchanged."""
    try:
        return fn(*args, **kwargs)
    except (runner.XiryuError, bc.XrySpecError, annotation_reader.AnnotationError):
        raise
    except (RecursionError, MemoryError) as e:
        raise runner.XiryuError(f"{command}: resource limit ({type(e).__name__}); no verdict") from e
    except Exception as e:  # noqa: BLE001 - deliberately fail closed
        raise runner.XiryuError(f"{command}: internal error ({type(e).__name__}): {e}; no verdict") from e


def run_trace_check_cli(*args: Any, **kwargs: Any) -> int:
    """CLI handler for `xiryu.py trace check`; returns the exit code of the report (errors raise -> 2)."""
    return run_fail_closed("trace check", _run_trace_check_cli, *args, **kwargs)


def _run_trace_check_cli(
    spec_arg: str,
    trace_arg: str,
    *,
    fmt: str = "json",
    json_out: str | None = None,
    expect_violation: bool = False,
    check_init: bool = True,
    json_compact: bool = False,
) -> int:
    """CLI handler for `xiryu.py trace check`; returns integer exit code (`0` | `1` | `2` | `5`)."""
    if _is_stdin_target(spec_arg) and _is_stdin_target(trace_arg):
        raise runner.XiryuError("SPEC and TRACE cannot both point to stdin")

    spec_path = Path(spec_arg)
    spec_text = runner._read_input(spec_path)
    base_dir, source_name = runner.include_base(spec_path)

    if trace_arg == "-":
        trace_text = _read_stdin_utf8("trace")
    else:
        trace_text = runner._read_input(Path(trace_arg))

    report = check_trace(
        spec_text,
        trace_text,
        base_dir=base_dir,
        source_name=source_name,
        fmt=fmt,
        expect_violation=expect_violation,
        check_init=check_init,
    )

    report = agent_output.with_trace_scope(report)
    json_payload = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if json_compact:
        # `--json`: single-line compact JSON on stdout only (`--json-out PATH` still writes indented JSON).
        if json_out not in (None, "-"):
            _write_json_out(json_out, json_payload)
        sys.stdout.write(agent_output.dumps_compact(report) + "\n")
    elif json_out == "-":
        sys.stdout.write(json_payload)
    else:
        if json_out is not None:
            _write_json_out(json_out, json_payload)
        sys.stdout.write(format_text_report(report))
    return int(report["exit_code"])


def _write_json_out(json_out: str, json_payload: str) -> None:
    out_path = Path(json_out)
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json_payload, encoding="utf-8")
    except OSError as e:
        raise runner.XiryuError(f"cannot write {json_out}: {e.strerror or e}") from e
