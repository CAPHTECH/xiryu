"""Agent-oriented output contract for `check` / `trace check` (Issue #26).

Three pieces, shared by the human output and the compact `--json` output:

* Counterexample diff compression: Step 0 is printed in full, every later step lists only the
  variables whose value changed (`!v` = bool `v` became false, `(no change)` = stutter step).
  `--full-trace` restores the full state on every step. The compression is lossless: the
  renderer re-expands what it printed and refuses (internal error) if that does not reproduce
  the original trace, and `trace check --from-cex` accepts both forms.
* The scope contract: every verdict carries exactly one `[xiryu] Scope: <scope>; unmodeled: <...>`
  line (JSON: `scope` / `unmodeled`). It states the bound that was actually checked and says
  `not a proof` for every non-proof outcome, so a terse output can never read as more than it is.
* Versioned single-line JSON (`xiryu-check/v1`); `xiryu-trace-check/v1` gains `scope` / `unmodeled`.

This module has no import-time dependency on `runner` (runner imports it for printing).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

CHECK_SCHEMA = "xiryu-check/v1"

DIFF_LEGEND = (
    "[diff: Step 0 is the full state, later steps list only changed variables, "
    "!v = v became false; --full-trace for full states]"
)
NO_CHANGE = "(no change)"

# Trace kinds by (status, phase) for the JSON `trace.kind` field.
TRACE_KIND_COUNTEREXAMPLE = "counterexample"
TRACE_KIND_CTI = "cti"
TRACE_KIND_COMPLETENESS = "completeness_witness"


class DiffError(ValueError):
    """A diff-compressed step does not denote a well-defined change of the previous state."""


# ------------------------------------------------------------------ diff compression
def _fmt_value(name: str, value: Any) -> str:
    if isinstance(value, bool):
        return name if value else f"!{name}"
    return f"{name}=={value}"


def format_full_state(state: dict) -> str:
    """The pre-#26 full-state rendering (false bools omitted, `(none)` = all false)."""
    shown = []
    for name, value in state.items():
        if isinstance(value, bool):
            if value:
                shown.append(name)
        else:
            shown.append(f"{name}=={value}")
    return ", ".join(shown) if shown else "(none)"


def state_changes(prev: dict, cur: dict) -> dict:
    """The variables of `cur` whose value differs from `prev` (declaration order kept)."""
    if list(prev) != list(cur):
        raise DiffError("consecutive trace states declare different variables")
    return {name: value for name, value in cur.items() if prev[name] != value or type(prev[name]) is not type(value)}


def format_state_diff(prev: dict, cur: dict) -> str:
    changes = state_changes(prev, cur)
    if not changes:
        return NO_CHANGE
    return ", ".join(_fmt_value(n, v) for n, v in changes.items())


def apply_diff_body(prev: dict, body: str) -> dict:
    """Re-expand one rendered diff body against the previous full state.

    Value types come from `prev` (the spec-typed re-expansion used by `trace check --from-cex`
    lives in trace_check.py). Every token must name a known variable, appear once and change it.
    """
    nxt = dict(prev)
    if body == NO_CHANGE:
        return nxt
    seen: set[str] = set()
    for tok in body.split(", "):
        if not tok or tok != tok.strip():
            raise DiffError(f"malformed diff token {tok!r}")
        if "==" in tok:
            name, raw = tok.split("==", 1)
            if name not in prev or isinstance(prev[name], bool):
                raise DiffError(f"`==` on unknown or bool variable {name!r}")
            value: Any = int(raw) if isinstance(prev[name], int) else raw
        elif tok.startswith("!"):
            name, value = tok[1:], False
            if not isinstance(prev.get(name), bool):
                raise DiffError(f"`!` on unknown or non-bool variable {name!r}")
        else:
            name, value = tok, True
            if not isinstance(prev.get(name), bool):
                raise DiffError(f"bare token on unknown or non-bool variable {name!r}")
        if name in seen:
            raise DiffError(f"variable {name!r} listed twice in one diff step")
        seen.add(name)
        if prev[name] == value:
            raise DiffError(f"diff token {tok!r} does not change {name!r}")
        nxt[name] = value
    return nxt


def reconstruct_from_changes(initial: dict, changes: list[dict]) -> list[dict]:
    """Full states from the JSON diff form (`initial` + per-step `changes`)."""
    states = [dict(initial)]
    for ch in changes:
        cur = dict(states[-1])
        for name, value in ch.items():
            if name not in cur:
                raise DiffError(f"change names unknown variable {name!r}")
            if cur[name] == value and type(cur[name]) is type(value):
                raise DiffError(f"change of {name!r} does not change it")
            cur[name] = value
        states.append(cur)
    return states


def format_trace(
    trace: list[dict],
    loop_start: int | None = None,
    title: str = "Counterexample Trace:",
    *,
    full: bool = False,
) -> str:
    """Render a trace. Diff form (default) unless `full` or the trace has a single state."""
    diff = not full and len(trace) >= 2
    lines = [f"{title} {DIFF_LEGEND}" if diff else title]
    bodies: list[str] = []
    for t, state in enumerate(trace):
        body = format_full_state(state) if (t == 0 or not diff) else format_state_diff(trace[t - 1], state)
        bodies.append(body)
        prefix = "  [LOOP START] " if loop_start == t else "               "
        lines.append(f"{prefix}Step {t}: {body}")
    if diff:
        # Lossless self-check: what was printed must re-expand to exactly the solver trace.
        rebuilt = [dict(trace[0])]
        for body in bodies[1:]:
            rebuilt.append(apply_diff_body(rebuilt[-1], body))
        if rebuilt != [dict(s) for s in trace]:
            raise DiffError("internal error: counterexample diff compression is not lossless")
    if loop_start is not None:
        last = len(trace) - 1
        # The lasso is closed by state equality, not by an extra transition: the final
        # state *is* the loop-start state, so Steps loop_start..last-1 repeat forever.
        lines.append(
            f"  ---> Step {last} equals Step {loop_start}: Steps {loop_start}..{last - 1} "
            "repeat forever (Liveness violated)"
        )
    return "\n".join(lines)


def trace_json(trace: list[dict], loop_start: int | None, kind: str, *, full: bool) -> dict:
    if full:
        return {"kind": kind, "format": "full", "loop_start": loop_start, "states": [dict(s) for s in trace]}
    changes = [state_changes(trace[t - 1], trace[t]) for t in range(1, len(trace))]
    return {"kind": kind, "format": "diff", "loop_start": loop_start, "initial": dict(trace[0]), "changes": changes}


def trace_kind(status: str, phase: str) -> str:
    if status == "INCONCLUSIVE":
        return TRACE_KIND_COMPLETENESS if phase == "ltl_completeness" else TRACE_KIND_CTI
    return TRACE_KIND_COUNTEREXAMPLE


# ------------------------------------------------------------------ scope contract
_NOT_DECLARED = "anything not declared in the spec"


def scope_contract(
    status: str,
    mode: str | None,
    steps: int | None,
    phase: str | None = "",
    trace_len: int | None = None,
) -> tuple[str, str]:
    """(scope, unmodeled) for one verdict. Never claims more than the verdict establishes."""
    n = str(steps) if steps is not None else "`steps`"
    phase = phase or ""
    if status == "VERIFIED":
        if mode == "bmc":
            return (
                f"bounded: runs of <= {n} steps from init (BMC, kernel-certified), not a proof beyond {n} steps",
                f"runs longer than {n} steps, {_NOT_DECLARED}",
            )
        if mode == "induction":
            k = str(steps + 1) if steps is not None else "`steps`+1"
            return (
                f"unbounded: every reachable state (k-induction, k={k}, kernel-certified)",
                f"{_NOT_DECLARED}, rule/assume are assumed, not checked",
            )
        if mode == "ltl":
            return (
                f"bounded: fair lassos of exactly {n} steps (bounded LTL, kernel-certified), not a proof for longer lassos",
                f"lassos longer than {n} steps, finite (deadlocking) runs, {_NOT_DECLARED}",
            )
        if mode == "ltl_complete":
            return (
                f"unbounded: every fair run (complete LTL, completeness bound {n}, kernel-certified)",
                f"finite (deadlocking) runs, {_NOT_DECLARED}, rule/assume/fairness are assumed, not checked",
            )
        return (f"mode {mode}: see Detail", _NOT_DECLARED)
    if status == "VIOLATION":
        k = str(trace_len - 1) if trace_len else "?"
        what = f"one fair {k}-step lasso" if mode in ("ltl", "ltl_complete") else f"one {k}-step run from init"
        return (
            f"{what} in the model (solver model checked against the CNF, not kernel-checked)",
            f"whether the implementation can take this run, {_NOT_DECLARED}",
        )
    if status == "INCONCLUSIVE":
        if phase == "ltl_completeness":
            return (
                f"not a proof (bounded only): no fair lasso of {n} steps (kernel-certified), completeness bound not reached",
                f"fair runs needing more than {n} steps, {_NOT_DECLARED}",
            )
        return (
            f"not a proof (bounded only): no violation within {n} steps from init (kernel-certified), induction step failed",
            f"states first reachable after {n} steps, {_NOT_DECLARED}",
        )
    if status == "VACUOUS":
        if phase == "fair_run":
            return (
                f"not a proof (nothing checked): no fair infinite run of {n} steps exists",
                "everything: the properties were never evaluated",
            )
        return (
            "not a proof (nothing checked): init + rule/assume admit no initial state",
            "everything: the properties were never evaluated",
        )
    if status == "REJECTED":
        return ("not a proof (no conclusion): xiryu-kernel rejected a solver certificate", "everything")
    return ("not a proof (no verdict)", "everything")


def scope_line(scope: str, unmodeled: str) -> str:
    return f"[xiryu] Scope: {scope}; unmodeled: {unmodeled}"


def check_hint(status: str, mode: str | None, phase: str | None) -> str | None:
    """One-line next step for an agent's self-correction loop (JSON `hint`)."""
    phase = phase or ""
    if status == "VERIFIED":
        if mode == "bmc":
            return "bounded result: raise `steps`, or use `mode induction` for an unbounded proof"
        if mode == "ltl":
            return "bounded result: use `mode ltl_complete` (or raise `steps`) for an unbounded proof"
        return None
    if status == "VIOLATION":
        if mode in ("ltl", "ltl_complete"):
            return (
                "the loop repeats forever without the goal: fix the actions so the goal is reached, or add "
                "fairness only if the environment guarantees it; replay with `trace check --from-cex`"
            )
        return (
            "fix the guard/effect of the transition into the last step, or the property if the run is legitimate; "
            "replay with `trace check --from-cex`"
        )
    if status == "INCONCLUSIVE":
        if phase == "ltl_completeness":
            return "raise `steps` or pass `--auto-steps`"
        return "add a helper `invariant` excluding the CTI's Step 0 (never as rule/assume), or raise `steps` / `--auto-steps`"
    if status == "VACUOUS":
        if phase == "fair_run":
            return "fix fairness / deadlocks or raise `steps`: no fair infinite run exists, nothing was verified"
        return "fix the contradictory init / rule / assume lines: nothing was verified"
    if status == "REJECTED":
        return "tool problem (kernel refused the certificate): report it, no conclusion either way"
    if status == "SPEC ERROR":
        return "fix the spec at the reported file:line"
    return "fix the environment or arguments (see references/troubleshooting.md)"


# ------------------------------------------------------------------ check --json
def _attribute_violation(
    text: str, base_dir: Path | None, source_name: str | None, trace: list[dict], loop_start: int | None, kind: str
) -> list[dict] | None:
    """Which properties the trace violates, with their `#:` annotations, by replaying the full
    trace through the independent pure-Python trace checker. None = not attributed."""
    if kind == TRACE_KIND_COMPLETENESS:
        return None
    import trace_check  # noqa: PLC0415 (lazy: heavy imports)

    cex = format_trace(trace, loop_start, "Counterexample Trace:", full=True)
    try:
        rep = trace_check.check_trace(
            text,
            cex + "\n",
            base_dir=base_dir,
            source_name=source_name,
            fmt="cex",
            check_init=(kind == TRACE_KIND_COUNTEREXAMPLE),
        )
    except Exception:  # annotation / replay errors must not turn a verdict into an error
        return None
    if rep.get("status") != "PROPERTY_VIOLATED":
        return None
    return rep.get("violated_properties")


def _printable(x: str) -> str:
    import domain_tv  # noqa: PLC0415

    return domain_tv.printable(x)


def check_result_record(
    spec_label: str,
    res: Any,
    *,
    full: bool,
    text: str | None = None,
    base_dir: Path | None = None,
    source_name: str | None = None,
) -> dict:
    steps = getattr(res, "steps", None)
    trace = res.trace or None
    kind = trace_kind(res.status, res.phase) if trace else None
    scope, unmodeled = scope_contract(res.status, res.mode, steps, res.phase, len(trace) if trace else None)
    violated: list[dict] | None = None
    if trace and kind != TRACE_KIND_COMPLETENESS and text is not None:
        violated = _attribute_violation(text, base_dir, source_name, trace, res.loop_start, kind)
    import runner  # noqa: PLC0415

    return {
        "spec": spec_label,
        "status": res.status,
        "exit_code": runner.CHECK_EXIT_CODES[res.status],
        "mode": res.mode,
        "steps": steps,
        "phase": res.phase or None,
        "detail": res.detail,
        "scope": scope,
        "unmodeled": unmodeled,
        "trace": trace_json(trace, res.loop_start, kind, full=full) if trace else None,
        "violated": violated,
        "hint": check_hint(res.status, res.mode, res.phase),
        "error": None,
    }


def error_record(spec_label: str, status: str, message: str) -> dict:
    scope, unmodeled = scope_contract(status, None, None)
    return {
        "spec": spec_label,
        "status": status,
        "exit_code": 2,
        "mode": None,
        "steps": None,
        "phase": None,
        "detail": "",
        "scope": scope,
        "unmodeled": unmodeled,
        "trace": None,
        "violated": None,
        "hint": check_hint(status, None, None),
        "error": message,
    }


def dumps_compact(obj: Any) -> str:
    """Single-line, whitespace-free JSON (UTF-8 kept; key order as built)."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def check_document(records: list[dict]) -> dict:
    return {
        "schema": CHECK_SCHEMA,
        "exit_code": max((r["exit_code"] for r in records), default=0),
        "results": records,
    }


def run_check_cli(
    specs: list[Path],
    *,
    auto_steps: int | None,
    full_trace: bool,
    json_stdout: bool,
    json_out: str | None,
    one_line,
) -> int:
    """`check` on core `.xry` specs with `--json` and/or `--json-out`.

    Human output (when not `--json`) is byte-identical to the plain `check` path; per-spec
    SPEC ERROR / ERROR become JSON records (and keep their usual stderr/stdout line).
    """
    import runner  # noqa: PLC0415
    from bmc_compiler import XrySpecError  # noqa: PLC0415

    to_stdout = json_stdout or json_out == "-"
    file_out = json_out if json_out not in (None, "-") else None
    human = not to_stdout
    multi = len(specs) > 1
    records: list[dict] = []
    summary: list[tuple[str, str, int]] = []
    pending_error: BaseException | None = None

    for spec_path in specs:
        label = _printable(str(spec_path))
        if multi and human:
            print(f"=== {label} ===")
        try:
            text = runner._read_input(spec_path)
            base_dir, source_name = runner.include_base(spec_path)
            res = runner.verify_text(text, base_dir=base_dir, source_name=source_name, auto_steps=auto_steps)
            rec = check_result_record(
                label, res, full=full_trace, text=text, base_dir=base_dir, source_name=source_name
            )
            if human:
                runner.print_check_result(res, full_trace=full_trace)
        except XrySpecError as e:
            rec = error_record(label, "SPEC ERROR", one_line(e))
            if human and multi:
                print(f"[xiryu] SPEC ERROR: {one_line(e)}")
            elif not multi:
                pending_error = e
        except runner.XiryuError as e:
            rec = error_record(label, "ERROR", one_line(e))
            if human and multi:
                print(f"[xiryu] ERROR: {one_line(e)}")
            elif not multi:
                pending_error = e
        records.append(rec)
        summary.append((label, rec["status"], rec["exit_code"]))

    if human and multi:
        for label, status_label, code in summary:
            print(f"[xiryu] Summary: exit {code} {status_label}: {label}")
    doc = check_document(records)
    payload = dumps_compact(doc) + "\n"
    if file_out is not None:
        out_path = Path(file_out)
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(payload, encoding="utf-8")
        except OSError as e:
            raise runner.XiryuError(f"cannot write {file_out}: {e.strerror or e}") from e
    if to_stdout:
        sys.stdout.write(payload)
    if pending_error is not None:
        # Single spec: keep the one-line stderr error of the plain CLI (exit 2).
        raise pending_error
    return doc["exit_code"]


# ------------------------------------------------------------------ trace check
def trace_scope_contract(report: dict) -> tuple[str, str]:
    n = len(report.get("steps") or [])
    status = report.get("status")
    unmodeled = "runs other than this trace, anything not declared in the spec"
    if not report.get("check_init", True) and status in ("CONFORMS", "PROPERTY_VIOLATED"):
        # --no-check-init: the first state was not checked against `init`, so the trace is
        # only a path of the transition relation, not an established (reachable) run.
        unmodeled = "whether the first state satisfies init or is reachable, " + unmodeled
        if status == "CONFORMS":
            return (
                f"this one trace ({n} states) follows the spec's transitions from an unchecked first state "
                "(--no-check-init: init and reachability not established), not a proof about other runs",
                unmodeled,
            )
        return (
            f"this one trace ({n} states) follows the spec's transitions from an unchecked first state "
            "(--no-check-init: init and reachability not established) and violates a property, "
            "not a proof about other runs",
            unmodeled,
        )
    if status == "CONFORMS":
        return (f"this one trace ({n} states) conforms to the spec, not a proof about other runs", unmodeled)
    if status == "PROPERTY_VIOLATED":
        return (f"this one trace ({n} states) is a run of the spec that violates a property, not a proof about other runs", unmodeled)
    if status == "INVALID_TRACE":
        return (
            f"not a proof: this trace is not a run of the spec (invalid at step {report.get('invalid_step')}), properties not judged",
            unmodeled,
        )
    return ("not a proof (no verdict)", "everything")


def with_trace_scope(report: dict) -> dict:
    scope, unmodeled = trace_scope_contract(report)
    return {**report, "scope": scope, "unmodeled": unmodeled}
