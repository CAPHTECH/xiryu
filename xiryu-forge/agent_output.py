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
) -> tuple[list[dict] | None, str | None]:
    """Which properties the trace violates, with their `#:` annotations, by replaying the full
    trace through the independent pure-Python trace checker: (violated, annotation error).
    violated None = not attributed; the annotation error (one line) is set when the `#:` annotations
    do not parse, which is also what makes `trace check --from-cex` stop with ANNOTATION ERROR."""
    if kind == TRACE_KIND_COMPLETENESS:
        return None, None
    import annotation_reader  # noqa: PLC0415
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
    except annotation_reader.AnnotationError as e:  # must not turn a verdict into an error, but is reported
        return None, _printable(" ".join(str(e).split()))
    except Exception:  # replay errors must not turn a verdict into an error
        return None, None
    if rep.get("status") != "PROPERTY_VIOLATED":
        return None, None
    return rep.get("violated_properties"), None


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
    # Public names (`m[alice]`) on every output, including the replay through `trace check`.
    trace = (res.public_trace() if hasattr(res, "public_trace") else res.trace) or None
    kind = trace_kind(res.status, res.phase) if trace else None
    scope, unmodeled = scope_contract(res.status, res.mode, steps, res.phase, len(trace) if trace else None)
    violated: list[dict] | None = None
    annotation_error: str | None = None
    if trace and kind != TRACE_KIND_COMPLETENESS and text is not None:
        violated, annotation_error = _attribute_violation(text, base_dir, source_name, trace, res.loop_start, kind)
    hint = check_hint(res.status, res.mode, res.phase)
    if annotation_error is not None:
        # Issue #75: say why `violated` is null, and do not send the agent to a `trace check --from-cex`
        # that stops with ANNOTATION ERROR before the annotation is fixed. The verdict is unchanged.
        print(
            f"[xiryu] WARNING: {spec_label}: the violation is not attributed (`violated` is null): "
            f"`#:` annotation error {annotation_error}",
            file=sys.stderr,
        )
        hint = (
            f"fix the `#:` annotation first ({annotation_error}), else `trace check --from-cex` stops with "
            "ANNOTATION ERROR" + (f"; then {hint}" if hint else "")
        )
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
        "hint": hint,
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


def _stdout_hook(name: str) -> None:
    """`commit_unit` / `abort_unit` of xiryu-forge/delegate.py's stdout gate (Issue #137), when stdout is that gate."""
    hook = getattr(sys.stdout, name, None)
    if callable(hook):
        hook()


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
    if file_out is not None:
        check_json_out_writable(file_out)

    for spec_path in specs:
        if multi and human:
            _stdout_hook("commit_unit")  # the previous spec's outcome is final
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
                _stdout_hook("abort_unit")  # this spec has no verdict: nothing it printed stays
                print(f"[xiryu] SPEC ERROR: {one_line(e)}")
            elif not multi:
                pending_error = e
        except runner.XiryuError as e:
            rec = error_record(label, "ERROR", one_line(e))
            if human and multi:
                _stdout_hook("abort_unit")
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
        out_path = _make_json_out_parent(file_out)
        try:
            out_path.write_text(payload, encoding="utf-8")
        except OSError as e:
            raise runner.XiryuError(f"cannot write {file_out}: {e.strerror or e}") from e
    if to_stdout:
        sys.stdout.write(payload)
    if pending_error is not None:
        # Single spec: keep the one-line stderr error of the plain CLI (exit 2). With `--json` the document
        # just written holds this error as the spec's result (no verdict), so xiryu-forge/delegate.py keeps it on stdout.
        if to_stdout:
            pending_error.report_on_stdout = True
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


# ------------------------------------------------------------------ check --domain (Issue #36)
DOMAIN_CHECK_SCHEMA = "xiryu-domain-check/v1"

DOMAIN_DIFF_LEGEND = (
    "[diff: Step 0 is the full state, later steps list only changed fields; --full-trace for full states]"
)
# Keys of a reference-witness step that describe the step, not the state.
WITNESS_META_KEYS = ("step", "transition", "role", "user", "loop_start")
# Printed as fields but describing the step (sql_migration's `action=...`, absent on Step 0):
# always shown in the diff form and never diffed.
WITNESS_DESCRIPTOR_KEYS = ("action",)
_WITNESS_STEP_KEYS = WITNESS_META_KEYS + WITNESS_DESCRIPTOR_KEYS

# assurance level -> (what backs the verdict, the shared mistake it cannot catch)
_DOMAIN_EVIDENCE = {
    "tv+reference": (
        "the translator's .xry passed 1-step translation validation against semantics() (DRAT-certified) "
        "and the independent reference evaluate() agrees",
        "a mistake shared by translator, semantics() and evaluate()",
    ),
    "reference": (
        "the independent reference evaluate() agrees (cross-check only; translation not validated)",
        "a mistake shared by translator and evaluate()",
    ),
    "tv": (
        "the translator's .xry passed 1-step translation validation against semantics() (DRAT-certified) only; "
        "the explicit reference evaluate() did not run to completion",
        "a mistake shared by translator and semantics()",
    ),
    "declarative_tv_explore": (
        "the lowered .xry passed 1-step translation validation against BSemantics (DRAT-certified) "
        "and explicit-state explore() agrees",
        "a mistake in the shared declarative frontend (both sides come from one parse)",
    ),
    "declarative_tv": (
        "the lowered .xry passed 1-step translation validation against BSemantics (DRAT-certified) only; "
        "explicit-state explore() skipped or over budget",
        "a mistake in the shared declarative frontend (both sides come from one parse)",
    ),
}
_DOMAIN_NOT_MODELED = "anything not declared in the spec or not modeled by the DSFL"


def domain_scope_contract(
    status: str,
    mode: str | None,
    steps: int | None,
    phase: str | None,
    assurance: str | None,
    trace_len: int | None = None,
) -> tuple[str, str]:
    """(scope, unmodeled) for one `check --domain` result. Never claims more than the verdict and its
    assurance establish: a verdict names its evidence and the shared mistake it cannot catch; every
    non-verdict (assurance `none`, budgets, INCONCLUSIVE / VACUOUS / REJECTED) starts with `not a proof`."""
    phase = phase or ""
    n = str(steps) if steps is not None else "`steps`"
    if phase == "reference_budget":
        return (
            "not a proof (no verdict): the independent reference could not confirm within its budget",
            "everything: no verdict was reported",
        )
    if phase == "explicit_budget":
        return (
            "not a proof (no verdict): explicit-state search over budget under --require-reference",
            "everything: no verdict was reported",
        )
    if phase == "bounded_ltl_beyond_bound":
        return (
            f"not a proof (no verdict): no fair lasso of exactly {n} steps, but explicit search found a fair "
            "counterexample beyond this bound",
            f"fair runs longer than {n} steps, {_DOMAIN_NOT_MODELED}",
        )
    scope, unmodeled = scope_contract(status, mode, steps, phase, trace_len)
    unmodeled = unmodeled.replace(_NOT_DECLARED, _DOMAIN_NOT_MODELED)
    if status not in ("VERIFIED", "VIOLATION"):
        return scope, unmodeled
    evidence = _DOMAIN_EVIDENCE.get(assurance or "")
    if evidence is None:  # assurance `none` (or unknown) on a verdict status: never a proof
        return ("not a proof (no verdict): no independent assurance", "everything")
    return f"{scope}; evidence: {evidence[0]}", f"{unmodeled}, {evidence[1]}"


def _witness_state_items(step: dict) -> list[tuple[str, Any]]:
    """The state fields of a witness step (step descriptors excluded)."""
    return [(k, v) for k, v in step.items() if k not in _WITNESS_STEP_KEYS]


def _witness_value_str(v: Any) -> str:
    if isinstance(v, list):
        return "{" + ", ".join(str(x) for x in v) + "}"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{a}={b}" for a, b in v.items()) + "}"
    return str(v)


def _witness_via(step: dict) -> str | None:
    if step.get("transition") is None:
        return None
    via = f"--{step['transition']}"
    if step.get("user") is not None and step.get("role") is not None:
        via += f" by {step['user']} ({step['role']})"
    elif step.get("user") is not None:
        via += f" by {step['user']}"
    elif step.get("role") is not None:
        via += f" by {step['role']}"
    return via + "-->"


def _witness_same(a: Any, b: Any) -> bool:
    """Value equality that also tells types apart at every depth (`True` vs `1`, `1` vs `1.0`,
    list vs tuple) and compares dict keys in order; mirrors `Json`'s derived `PartialEq` in
    xiryu-forge-rs. Python's `==` treats `[True] == [1]` as equal, which would drop a change."""
    if type(a) is not type(b):
        return False
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(_witness_same(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return list(a.keys()) == list(b.keys()) and all(_witness_same(a[k], b[k]) for k in a)
    return a == b


def witness_diffable(witness: list[dict]) -> bool:
    """Diff form needs >= 2 steps that all list the same state fields in the same order, and no
    field whose value changes while its printed form stays the same (e.g. `["a", "b"]` and
    `["a, b"]` both print `{a, b}`): such a change would read as `(no change)`, so the witness is
    printed in full instead."""
    if len(witness) < 2:
        return False
    keys0 = [k for k, _ in _witness_state_items(witness[0])]
    if not all([k for k, _ in _witness_state_items(s)] == keys0 for s in witness[1:]):
        return False
    for prev, cur in zip(witness, witness[1:]):
        for k, v in _witness_state_items(cur):
            if not _witness_same(prev[k], v) and _witness_value_str(prev[k]) == _witness_value_str(v):
                return False
    return True


def _witness_shown(prev: list[tuple[str, str]], cur: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The fields of `cur` whose rendered value differs from `prev` (same field order)."""
    before = dict(prev)
    return [(k, s) for k, s in cur if before[k] != s]


def format_domain_witness(witness: list[dict], title: str, *, full: bool = False) -> str:
    """Render a domain-terms witness. `full` (or a witness that cannot be diffed) gives the
    pre-#36 rendering byte for byte; otherwise Step 0 is full and later steps list the transition
    and only the fields whose rendered value changed (`(no change)` if none)."""
    diff = not full and witness_diffable(witness)
    lines = [f"{title} {DOMAIN_DIFF_LEGEND}" if diff else title]
    loop_start: int | None = None
    full_tokens: list[list[tuple[str, str]]] = []
    shown_tokens: list[list[tuple[str, str]]] = []
    for i, step in enumerate(witness):
        n = step.get("step", i)
        if step.get("loop_start"):
            loop_start = i
        tokens = [(k, _witness_value_str(v)) for k, v in _witness_state_items(step)]
        full_tokens.append(tokens)
        descriptors = [(k, _witness_value_str(step[k])) for k in step if k in WITNESS_DESCRIPTOR_KEYS]
        shown = _witness_shown(full_tokens[i - 1], tokens) if diff and i > 0 else tokens
        shown_tokens.append(shown)
        parts: list[str] = []
        via = _witness_via(step)
        if via is not None:
            parts.append(via)
        if diff:
            parts.extend(f"{k}={s}" for k, s in descriptors)
            parts.extend(f"{k}={s}" for k, s in shown)
        else:  # the pre-#36 rendering: every non-meta field in step order
            parts.extend(f"{k}={_witness_value_str(v)}" for k, v in step.items() if k not in WITNESS_META_KEYS)
        if diff and i > 0 and not shown:
            parts.append(NO_CHANGE)
        prefix = "  [LOOP START] " if step.get("loop_start") else "  "
        lines.append(f"{prefix}Step {n}: " + " ".join(parts))
    if diff:
        # Lossless self-check: re-expanding the shown fields must give every full step.
        rebuilt = [list(full_tokens[0])]
        for shown in shown_tokens[1:]:
            cur = dict(rebuilt[-1])
            cur.update(shown)
            rebuilt.append(list(cur.items()))
        if rebuilt != full_tokens:
            raise DiffError("internal error: witness diff compression is not lossless")
        # Printed equality must mean value equality, or `(no change)` could hide a change.
        for prev, cur in zip(witness, witness[1:]):
            for k, v in _witness_state_items(cur):
                if not _witness_same(prev[k], v) and _witness_value_str(prev[k]) == _witness_value_str(v):
                    raise DiffError("internal error: witness diff hides a change with an equal printed value")
    if loop_start is not None and len(witness) > 1:
        last = len(witness) - 1
        lines.append(
            f"  ---> Step {last} equals Step {loop_start}: Steps {loop_start}..{last - 1} "
            "repeat forever (Liveness violated)"
        )
    return "\n".join(lines)


def witness_json(witness: list[dict], title: str, *, full: bool) -> dict:
    """JSON form of a domain witness: `full` lists every step; `diff` gives `initial` (Step 0) and,
    per later step, its step fields (`step`, `transition`, `user`, `role`, `loop_start`, `action`
    when present) plus `set`, the state fields whose value changed."""
    loop_start = next((i for i, s in enumerate(witness) if s.get("loop_start")), None)
    if full or not witness_diffable(witness):
        return {"title": title, "format": "full", "loop_start": loop_start, "steps": [dict(s) for s in witness]}
    changes = []
    for prev, cur in zip(witness, witness[1:]):
        entry = {k: cur[k] for k in _WITNESS_STEP_KEYS if k in cur}
        entry["set"] = {
            k: v for k, v in _witness_state_items(cur) if not _witness_same(prev[k], v)
        }
        changes.append(entry)
    return {"title": title, "format": "diff", "loop_start": loop_start, "initial": dict(witness[0]), "changes": changes}


def reconstruct_witness(doc: dict) -> list[dict]:
    """Full witness steps from `witness_json` output (either format)."""
    if doc["format"] == "full":
        return [dict(s) for s in doc["steps"]]
    steps = [dict(doc["initial"])]
    for ch in doc["changes"]:
        prev_state = {k: v for k, v in steps[-1].items() if k not in _WITNESS_STEP_KEYS}
        for k, v in ch["set"].items():
            if k not in prev_state:
                raise DiffError(f"witness change names unknown field {k!r}")
            if _witness_same(prev_state[k], v):
                raise DiffError(f"witness change of {k!r} does not change it")
            prev_state[k] = v
        step = {k: v for k, v in ch.items() if k != "set"}
        step.update(prev_state)
        steps.append(step)
    return steps


def domain_assurance_level(res: Any) -> str | None:
    """The machine-greppable level of the `[xiryu] Assurance:` line (None: no such line)."""
    import domain_engine  # noqa: PLC0415

    if not isinstance(res, domain_engine.DomainVerifyResult):
        return None
    line = domain_engine.ASSURANCE_LINES.get(res.assurance, res.assurance)
    return line.split(" (", 1)[0]


def domain_trace_len(res: Any) -> int | None:
    tt = getattr(res, "translator_trace", None) or getattr(res, "trace", None)
    if tt:
        return len(tt)
    w = getattr(res, "reference_witness", None)
    return len(w) if w else None


def domain_result_scope(res: Any) -> tuple[str, str]:
    return domain_scope_contract(
        res.status, res.mode, getattr(res, "steps", None), res.phase, getattr(res, "assurance", None),
        domain_trace_len(res),
    )


def domain_hint(status: str, mode: str | None, phase: str | None) -> str | None:
    phase = phase or ""
    if phase in ("reference_budget", "explicit_budget"):
        return "no verdict: raise --reference-timeout (and --reference-memory for Python DSFLs) and rerun"
    if phase == "bounded_ltl_beyond_bound":
        return "raise `steps` or use `mode ltl_complete`: a fair counterexample exists beyond the bound"
    if status == "VERIFIED" and mode in ("bmc", "ltl"):
        return (
            "bounded result: raise the spec's step bound (the DSFL's `steps` keyword, e.g. `horizon`), or use an "
            "unbounded mode if the DSFL offers one"
        )
    if status == "VIOLATION":
        return (
            "read the witness (domain terms): fix the spec so its last transition is not allowed, or the property "
            "if the run is legitimate; rerun"
        )
    if status == "DOMAIN MISMATCH":
        return "tool/DSFL problem: two independent implementations disagree; report it, no verdict either way"
    return check_hint(status, mode, phase)


def domain_result_record(spec_label: str, res: Any, *, full: bool, verbose: bool) -> dict:
    import runner  # noqa: PLC0415

    scope, unmodeled = domain_result_scope(res)
    witness = getattr(res, "reference_witness", None)
    title = getattr(res, "witness_title", None)
    if witness and not title:
        import domain_engine  # noqa: PLC0415

        title = domain_engine.REFERENCE_WITNESS_TITLE
    ttrace = getattr(res, "translator_trace", None)
    tloop = getattr(res, "translator_loop_start", None)
    if ttrace is None and not hasattr(res, "translator_trace"):
        ttrace, tloop = res.trace, res.loop_start
    translator = None
    if verbose and ttrace:
        translator = trace_json(ttrace, tloop, trace_kind(res.status, res.phase), full=full)
    return {
        "spec": spec_label,
        "status": res.status,
        "exit_code": runner.CHECK_EXIT_CODES[res.status],
        "mode": res.mode,
        "steps": getattr(res, "steps", None),
        "phase": res.phase or None,
        "detail": res.detail,
        "assurance": domain_assurance_level(res),
        "scope": scope,
        "unmodeled": unmodeled,
        "witness": witness_json(witness, title, full=full) if witness else None,
        "translator_trace": translator,
        "hint": domain_hint(res.status, res.mode, res.phase),
        "error": None,
    }


def domain_error_record(spec_label: str, status: str, message: str) -> dict:
    return {
        "spec": spec_label,
        "status": status,
        "exit_code": 2,
        "mode": None,
        "steps": None,
        "phase": None,
        "detail": "",
        "assurance": None,
        "scope": "not a proof (no verdict)",
        "unmodeled": "everything",
        "witness": None,
        "translator_trace": None,
        "hint": domain_hint(status, None, None),
        "error": message,
    }


def domain_check_document(domain: str, records: list[dict]) -> dict:
    return {
        "schema": DOMAIN_CHECK_SCHEMA,
        "exit_code": max((r["exit_code"] for r in records), default=0),
        "domain": domain,
        "results": records,
    }


def _make_json_out_parent(file_out: str) -> Path:
    """Create the parent directories of `--json-out PATH`; an error names the directory that cannot be made."""
    import runner  # noqa: PLC0415

    out_path = Path(file_out)
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise runner.XiryuError(
            f"cannot write {file_out}: cannot create directory {out_path.parent}: {e.strerror or e}"
        ) from e
    return out_path


def check_json_out_writable(file_out: str) -> None:
    """Fail (XiryuError, exit 2) before anything is checked or printed when `--json-out PATH` cannot be
    written, so that no `[xiryu] Result:` line is printed by a run that then exits 2 (Issue #75).

    PATH is opened for appending, which does not change an existing file; the file and the directories the
    probe created are removed again, so a run that stops before its report leaves nothing behind. The final
    write can still fail (e.g. a full disk); that stays an exit-2 error."""
    import runner  # noqa: PLC0415

    created_dirs: list[Path] = []
    d = Path(file_out).parent
    while d != d.parent and not d.exists():
        created_dirs.append(d)  # deepest first
        d = d.parent
    out_path = Path(file_out)
    existed = out_path.exists()
    try:
        _make_json_out_parent(file_out)
        with out_path.open("a", encoding="utf-8"):
            pass
    except OSError as e:
        raise runner.XiryuError(f"cannot write {file_out}: {e.strerror or e}") from e
    finally:
        try:
            if not existed and out_path.is_file():
                out_path.unlink()
            for c in created_dirs:
                c.rmdir()
        except OSError:
            pass


def write_json_outputs(doc: dict, *, to_stdout: bool, file_out: str | None) -> None:
    import runner  # noqa: PLC0415

    payload = dumps_compact(doc) + "\n"
    if file_out is not None:
        out_path = _make_json_out_parent(file_out)
        try:
            out_path.write_text(payload, encoding="utf-8")
        except OSError as e:
            raise runner.XiryuError(f"cannot write {file_out}: {e.strerror or e}") from e
    if to_stdout:
        sys.stdout.write(payload)
