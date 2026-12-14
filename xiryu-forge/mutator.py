from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
import secrets
from typing import Any

import bmc_compiler as compiler
from bmc_compiler import XrySpecError
import domain_tv
import runner
from runner import InputFileError, XiryuError, _read_input, verify_text


_ALLOW_STRONGER_RE = re.compile(r"(?<![A-Za-z0-9_:-])meta:allow-stronger(?![A-Za-z0-9_-])")
_ALLOW_REDUNDANT_RE = re.compile(r"(?<![A-Za-z0-9_:-])meta:allow-redundant(?![A-Za-z0-9_-])")
_INT_CMP_RE = re.compile(r"(?<![A-Za-z0-9_.])([A-Za-z_][A-Za-z0-9_]*)\s*(>=|<=|>|<)\s*(-?\d+)(?![A-Za-z0-9_])")
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class PropertyEntry:
    id: str
    kind: str  # "forbid" | "eventually" | "always_eventually"
    index: int
    label: str
    allow_stronger: bool = False


@dataclass(frozen=True)
class PropertyCheckOutcome:
    prop_id: str
    label: str
    kind: str  # "conjunct_split" | "drop_when" | "int_boundary" | "antecedent_reachability" | "trigger_weaken" | "invariant_split"
    status: str  # "NON_TRIVIAL" | "REACHABLE" | "STRENGTHENED_SURVIVED" | "ANTECEDENT_FAILURE" | "STRONGER_ALLOWED" | "INCONCLUSIVE"
    raw_status: str
    allow_stronger: bool = False
    detail: str = ""


def summarize_property_non_triviality(checks: list[PropertyCheckOutcome]) -> tuple[bool | None, str]:
    """Summarize property non-triviality checks into `(non_trivial_bool, non_trivial_status)`."""
    if not checks:
        return None, "not_checked"
    if any(c.status in ("STRENGTHENED_SURVIVED", "ANTECEDENT_FAILURE") for c in checks):
        return False, "vacuity_risk"
    if any(c.status == "INCONCLUSIVE" for c in checks):
        return None, "inconclusive"
    if any(c.status == "STRONGER_ALLOWED" for c in checks):
        return None, "waived"
    return True, "non_trivial"


def has_allow_stronger(text: str) -> bool:
    text = text.split("#:", 1)[0]
    return bool(_ALLOW_STRONGER_RE.search(text))


def has_allow_redundant(text: str) -> bool:
    text = text.split("#:", 1)[0]
    return bool(_ALLOW_REDUNDANT_RE.search(text))


def strip_outer_parens(expr: str) -> str:
    s = expr.strip()
    while len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        depth = 0
        wraps_all = True
        for i, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < len(s) - 1:
                    wraps_all = False
                    break
        if wraps_all and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    return s


def extract_negated_group(expr: str) -> str | None:
    """Return the inner expression if `expr` is strictly `not (<inner>)`, respecting precedence."""
    s = strip_outer_parens(expr)
    if not s.startswith("not"):
        return None
    if len(s) > 3 and (s[3].isalnum() or s[3] == "_"):
        return None
    rest = s[3:].lstrip()
    if len(rest) < 2 or rest[0] != "(" or rest[-1] != ")":
        return None
    depth = 0
    for i, ch in enumerate(rest):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0 and i < len(rest) - 1:
                return None
    if depth != 0:
        return None
    return rest[1:-1].strip()


def split_top_level_and(expr: str) -> list[str]:
    """Split a boolean expression into top-level `and` conjuncts outside parens/brackets."""
    s = strip_outer_parens(expr)
    if not s:
        return [s]

    pdepth = 0
    bdepth = 0
    split_spans: list[tuple[int, int]] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "(":
            pdepth += 1
            i += 1
        elif ch == ")":
            if pdepth > 0:
                pdepth -= 1
            i += 1
        elif ch == "[":
            bdepth += 1
            i += 1
        elif ch == "]":
            if bdepth > 0:
                bdepth -= 1
            i += 1
        elif pdepth == 0 and bdepth == 0:
            if s.startswith("<->", i) or s.startswith("->", i):
                return [s]
            if ch.isalpha() or ch == "_":
                j = i
                while j < n and (s[j].isalnum() or s[j] == "_"):
                    j += 1
                word = s[i:j]
                if word == "or":
                    return [s]
                if word == "and":
                    split_spans.append((i, j))
                i = j
            else:
                i += 1
        else:
            i += 1

    if not split_spans:
        return [s]

    parts: list[str] = []
    prev = 0
    for start, end in split_spans:
        chunk = s[prev:start].strip()
        if not chunk:
            return [s]
        parts.append(chunk)
        prev = end
    tail = s[prev:].strip()
    if not tail:
        return [s]
    parts.append(tail)
    return parts


def split_top_level_imp(expr: str) -> tuple[str, str] | None:
    """Split `lhs -> rhs` when there is exactly one top-level `->` and no `<->`."""
    s = strip_outer_parens(expr)
    pdepth = 0
    bdepth = 0
    arrows: list[int] = []
    i = 0
    n = len(s)
    while i < n - 1:
        ch = s[i]
        if ch == "(":
            pdepth += 1
        elif ch == ")" and pdepth > 0:
            pdepth -= 1
        elif ch == "[":
            bdepth += 1
        elif ch == "]" and bdepth > 0:
            bdepth -= 1
        elif pdepth == 0 and bdepth == 0:
            if s.startswith("<->", i):
                return None
            if s.startswith("->", i):
                arrows.append(i)
                i += 1
        i += 1
    if len(arrows) != 1:
        return None
    idx = arrows[0]
    lhs = s[:idx].strip()
    rhs = s[idx + 2 :].strip()
    if not lhs or not rhs:
        return None
    return lhs, rhs


def _positive_cmp_spans(expr: str) -> list[tuple[int, int, str, str, int]]:
    """Find `<var> <op> <int>` matches occurring in guaranteed positive polarity."""
    results: list[tuple[int, int, str, str, int]] = []

    def walk(seg_start: int, seg_end: int, pol: bool) -> None:
        raw = expr[seg_start:seg_end]
        trimmed = raw.strip()
        if not trimmed:
            return
        lead_ws = len(raw) - len(raw.lstrip())
        trail_ws = len(raw) - len(raw.rstrip())
        s0 = seg_start + lead_ws
        s1 = seg_end - trail_ws
        if len(expr[s0:s1]) >= 2 and expr[s0] == "(" and expr[s1 - 1] == ")":
            depth = 0
            wraps = True
            for k in range(s0, s1):
                if expr[k] == "(":
                    depth += 1
                elif expr[k] == ")":
                    depth -= 1
                    if depth == 0 and k < s1 - 1:
                        wraps = False
                        break
            if wraps and depth == 0:
                walk(s0 + 1, s1 - 1, pol)
                return

        # Scan top-level operators at depth 0 within [s0, s1)
        pdepth = 0
        bdepth = 0
        has_iff = False
        imp_pos: int | None = None
        split_ands: list[tuple[int, int]] = []
        split_ors: list[tuple[int, int]] = []
        i = s0
        while i < s1:
            ch = expr[i]
            if ch == "(":
                pdepth += 1
                i += 1
            elif ch == ")" and pdepth > 0:
                pdepth -= 1
                i += 1
            elif ch == "[":
                bdepth += 1
                i += 1
            elif ch == "]" and bdepth > 0:
                bdepth -= 1
                i += 1
            elif pdepth == 0 and bdepth == 0:
                if expr.startswith("<->", i):
                    has_iff = True
                    break
                if expr.startswith("->", i):
                    if imp_pos is not None:
                        has_iff = True
                        break
                    imp_pos = i
                    i += 2
                elif ch.isalpha() or ch == "_":
                    j = i
                    while j < s1 and (expr[j].isalnum() or expr[j] == "_"):
                        j += 1
                    w = expr[i:j]
                    if w == "and":
                        split_ands.append((i, j))
                    elif w == "or":
                        split_ors.append((i, j))
                    i = j
                else:
                    i += 1
            else:
                i += 1

        if has_iff:
            return
        if imp_pos is not None:
            walk(s0, imp_pos, not pol)
            walk(imp_pos + 2, s1, pol)
            return
        if split_ors or split_ands:
            seps = sorted(split_ors + split_ands)
            prev = s0
            for a, b in seps:
                walk(prev, a, pol)
                prev = b
            walk(prev, s1, pol)
            return

        if not pol:
            return
        sub = expr[s0:s1]
        if sub.startswith("not ") or sub.startswith("!"):
            return
        m = _INT_CMP_RE.fullmatch(sub)
        if m:
            results.append((s0, s1, m.group(1), m.group(2), int(m.group(3))))

    walk(0, len(expr), True)
    return results


def strengthen_int_comparisons(
    expr: str,
    int_domains: dict[str, tuple[int, ...]],
    *,
    is_invariant: bool,
) -> list[tuple[str, str]]:
    """Strengthen bounded integer comparisons in positive polarity (`forbid x >= k` -> `x >= k-1`)."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for start, end, var_name, op, val in _positive_cmp_spans(expr):
        dom = int_domains.get(var_name)
        if not dom:
            continue
        lo, hi = min(dom), max(dom)
        new_val: int | None = None
        if not is_invariant:
            if op == ">=":
                if val > hi:
                    new_val = hi
                elif lo < val <= hi:
                    new_val = val - 1
            elif op == ">":
                if val >= hi:
                    new_val = hi - 1 if hi - 1 >= lo else None
                elif lo < val < hi:
                    new_val = val - 1
            elif op == "<=":
                if val < lo:
                    new_val = lo
                elif lo <= val < hi:
                    new_val = val + 1
            elif op == "<":
                if val <= lo:
                    new_val = lo + 1 if lo + 1 <= hi else None
                elif lo < val < hi:
                    new_val = val + 1
        else:
            if op == "<=":
                if val >= hi:
                    new_val = hi - 1 if hi - 1 >= lo else None
                elif lo < val < hi:
                    new_val = val - 1
            elif op == "<":
                if val > hi:
                    new_val = hi
                elif lo + 1 < val <= hi:
                    new_val = val - 1
            elif op == ">=":
                if val <= lo:
                    new_val = lo + 1 if lo + 1 <= hi else None
                elif lo < val < hi:
                    new_val = val + 1
            elif op == ">":
                if val < lo:
                    new_val = lo
                elif lo <= val < hi - 1:
                    new_val = val + 1
        if new_val is None:
            continue
        new_cmp = f"{var_name} {op} {new_val}"
        mutated = expr[:start] + new_cmp + expr[end:]
        if mutated not in seen and mutated != expr:
            seen.add(mutated)
            out.append((f"{var_name} {op} {val} -> {new_cmp}", mutated))
    return out


def identify_violated_properties(
    spec: compiler.Spec,
    entries: list[PropertyEntry],
    trace: list[dict] | None,
    loop_start: int | None,
) -> list[str]:
    """Identify which property IDs are falsified by a concrete counterexample / lasso trace."""
    if not trace or not entries:
        return []
    violated: list[str] = []
    last = trace[-1]
    n = len(trace)
    for ent in entries:
        if ent.kind == "forbid":
            if 0 <= ent.index < len(spec.forbids) and domain_tv._eval_a(spec.forbids[ent.index], last, None):
                violated.append(ent.id)
        elif ent.kind == "eventually":
            if 0 <= ent.index < len(spec.eventuallies):
                goal = spec.eventuallies[ent.index]
                if all(not domain_tv._eval_a(goal, st, None) for st in trace):
                    violated.append(ent.id)
        elif ent.kind == "always_eventually" and loop_start is not None and 0 <= loop_start < n - 1:
            if 0 <= ent.index < len(spec.always_eventuallies):
                trig, goal = spec.always_eventuallies[ent.index]
                for t0 in range(n - 1):
                    if not domain_tv._eval_a(trig, trace[t0], None):
                        continue
                    tail_start = t0 if t0 < loop_start else loop_start
                    if all(not domain_tv._eval_a(goal, trace[t], None) for t in range(tail_start, n)):
                        violated.append(ent.id)
                        break
    return violated


def check_antecedent_reachability(
    base_spec: compiler.Spec,
    trig_ast: object,
    *,
    depth: int | None = None,
) -> tuple[str, str]:
    """Check whether LTL `always_eventually (T -> G)` trigger `T` is reachable from init."""
    bmc_steps = max(base_spec.steps, depth or 0, 1)
    bmc_probe = compiler.Spec(
        mode="bmc",
        steps=bmc_steps,
        decls=base_spec.decls,
        atoms=base_spec.atoms,
        inits=base_spec.inits,
        rules=base_spec.rules,
        transitions=base_spec.transitions,
        forbids=[trig_ast],
        eventuallies=[],
        always_eventuallies=[],
        actions=base_spec.actions,
        justices=[],
        compassions=[],
        # A derived Spec keeps the name and origin tables of the spec it probes (Issue #119).
        maps=base_spec.maps,
        public_names=base_spec.public_names,
        action_origins=base_spec.action_origins,
        init_origins=base_spec.init_origins,
    )
    bmc_res = runner.verify_spec(bmc_probe)
    if bmc_res.status == "VIOLATION":
        return "REACHABLE", "VIOLATION"
    if bmc_res.status == "REJECTED":
        raise XiryuError(f"antecedent reachability proof rejected: {bmc_res.detail}")
    if bmc_res.status != "VERIFIED":
        return "INCONCLUSIVE", bmc_res.status

    if base_spec.mode == "ltl":
        return "ANTECEDENT_FAILURE", "VERIFIED"

    # `ltl_complete`: verify unbounded unreachability via k-induction (and optional --depth).
    start_k = max(base_spec.steps, 1)
    end_k = max(start_k, depth) if depth is not None else start_k
    for cur in range(start_k, end_k + 1):
        ind_probe = replace(bmc_probe, mode="induction", steps=cur)
        ind_res = runner.verify_spec(ind_probe)
        if ind_res.status == "VERIFIED":
            return "ANTECEDENT_FAILURE", "VERIFIED"
        if ind_res.status == "VIOLATION":
            return "REACHABLE", "VIOLATION"
        if ind_res.status == "REJECTED":
            raise XiryuError(f"antecedent reachability proof rejected: {ind_res.detail}")
        if ind_res.status == "INCONCLUSIVE" and cur < end_k:
            continue
        return "INCONCLUSIVE", ind_res.status
    return "INCONCLUSIVE", "INCONCLUSIVE"


def check_xry_action_reachability(
    base_spec: compiler.Spec,
    *,
    depth: int | None = None,
) -> dict[str, Any]:
    """DRAT-certified bounded reachability check for every declared `.xry` action."""
    if not base_spec.actions or (base_spec.mode == "bmc" and base_spec.steps == 0):
        return {"checked": False, "steps": base_spec.steps, "dead_actions": [], "reachable_actions": []}
    k = max(base_spec.steps, depth or 0, 1)
    reachable: list[str] = []
    dead: list[str] = []
    for act in base_spec.actions:
        next_id, _lit_id, clauses, act_id = compiler._build_base_system(k, base_spec, include_init=True)
        clauses.append([act_id(t, compiler.ActionTaken(True, act.name)) for t in range(k)])
        st, _, _, detail = runner._solve_and_certify(compiler._compiled(base_spec, k, next_id, clauses))
        if st == "SAT":
            reachable.append(act.name)
        elif st == "UNSAT":
            dead.append(act.name)
        else:
            # Exit point of the action name: the public name `a(key)` of an instance (Issue #119).
            raise XiryuError(
                f"action reachability check for {compiler.public_name(base_spec, act.name)!r} failed ({st}): {detail}"
            )
    return {"checked": True, "steps": k, "dead_actions": dead, "reachable_actions": reachable}


def format_traceability_lines(
    properties: list[PropertyEntry],
    weakening_rows: list[dict[str, Any]],
    strengthening_rows: list[PropertyCheckOutcome],
) -> list[str]:
    lines: list[str] = ["[meta] Traceability (Constraint -> Witnessed Violated Requirements):"]
    prop_by_id: dict[str, list[str]] = {p.id: [] for p in properties}
    st_by_id: dict[str, list[PropertyCheckOutcome]] = {p.id: [] for p in properties}
    for sr in strengthening_rows:
        st_by_id.setdefault(sr.prop_id, []).append(sr)

    any_constraint = False
    for row in weakening_rows:
        vprops = row.get("violated_properties") or []
        if vprops:
            any_constraint = True
            lines.append(f"[meta]   {row['label']}  ->  {', '.join(vprops)}")
            for pid in vprops:
                prop_by_id.setdefault(pid, []).append(str(row["label"]))
    if not any_constraint:
        lines.append("[meta]   (no constraint mapped to a violated requirement)")

    status_labels = {
        "not_checked": "not checked",
        "vacuity_risk": "VACUITY RISK",
        "inconclusive": "INCONCLUSIVE",
        "waived": "STRONGER (allowed)",
        "non_trivial": "NON-TRIVIAL",
    }
    lines.append("[meta] Traceability (Requirement -> Witnessed Protecting Constraints & Non-Triviality):")
    for p in properties:
        prots = prop_by_id.get(p.id, [])
        prot_txt = ", ".join(prots) if prots else "(none)"
        _, nt_code = summarize_property_non_triviality(st_by_id.get(p.id, []))
        nt_txt = status_labels[nt_code]
        lines.append(f"[meta]   {p.id} ({p.kind}: {p.label}): non_trivial={nt_txt}; protected_by=[{prot_txt}]")
    return lines


def write_json_report(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".tmp_{path.name}_{os.getpid()}_{secrets.token_hex(4)}"
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        raise InputFileError(f"cannot write JSON report {path}: {e.strerror or e}") from e


def _extract_xry_properties(resolved_lines: list[compiler.SourceLine]) -> list[tuple[int, PropertyEntry, str, bool]]:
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


def _run_xry_text_with_depth(mutated: str, depth: int | None) -> tuple[str, list[dict] | None, int | None]:
    try:
        res = verify_text(mutated)
        status, trace, loop_start = res.status, res.trace, res.loop_start
        if status == "INCONCLUSIVE" and res.mode == "induction" and depth is not None:
            mspec = compiler.parse_spec(mutated)
            for d in range(mspec.steps + 1, depth + 1):
                st, btrace, _, _ = runner._solve_and_certify(compiler._build_safety(mspec, d, True, False))
                if st == "SAT":
                    return "VIOLATION", btrace, None
                if st == "REJECTED":
                    return "REJECTED", None, None
        return status, trace, loop_start
    except XrySpecError as e:
        return f"SPEC ERROR: {e}", None, None


def run_meta_verification(
    xry_path: Path,
    depth: int | None = None,
    *,
    check_properties: bool = False,
    traceability: bool = False,
    json_out: Path | None = None,
    check_liveness_support: bool = False,
    check_reachability: bool = False,
) -> bool:
    """Weaken the spec one line at a time, plus optional property strengthening,
    traceability, LTL liveness-support, and action-reachability checks.

    Preserves exact default stdout and exit behaviour when optional flags are off."""
    if depth is not None and depth < 0:
        raise XiryuError("--depth must be a non-negative integer")

    text = _read_input(xry_path)
    base_dir, source_name = runner.include_base(xry_path)
    try:
        resolved_lines = compiler.resolve_includes(text, base_dir=base_dir, source_name=source_name)
    except XrySpecError:
        raise
    except (ValueError, IndexError, KeyError) as e:  # same mapping as runner._parse
        raise XrySpecError(f"malformed spec ({type(e).__name__}: {e})") from e

    if (
        runner._forge_hooks_unpatched()
        and verify_text is _REAL_VERIFY_TEXT
        and runner.verify_spec is _REAL_VERIFY_SPEC
        and compiler._build_safety is _REAL_BUILD_SAFETY
        and compiler._compiled is _REAL_COMPILED
        and compiler.parse_spec is _REAL_PARSE_SPEC
        and compiler.parse_resolved is _REAL_PARSE_RESOLVED
        and _extract_xry_properties is _REAL_EXTRACT_XRY_PROPS
        and identify_violated_properties is _REAL_IDENTIFY_VIOLATED
        and strengthen_int_comparisons is _REAL_STRENGTHEN_INT
        and format_traceability_lines is _REAL_FORMAT_TRACE
        and write_json_report is _REAL_WRITE_JSON
        and _run_xry_text_with_depth is _REAL_RUN_XRY_DEPTH
        and check_antecedent_reachability is _REAL_CHECK_ANT
        and check_xry_action_reachability is _REAL_CHECK_ACT_REACH
        and domain_tv._eval_a is _REAL_EVAL_A
    ):
        try:
            base_spec = compiler.parse_resolved(resolved_lines)
        except XrySpecError:
            raise
        except (ValueError, IndexError, KeyError) as e:  # same mapping as runner._parse
            raise XrySpecError(f"malformed spec ({type(e).__name__}: {e})") from e
        if check_liveness_support and base_spec.mode not in ("ltl", "ltl_complete"):
            raise XiryuError("--check-liveness-support requires mode ltl or ltl_complete")

        import rust_bridge

        forge_bin = rust_bridge.active_forge_bin()
        if forge_bin is not None:
            cadical_path = runner.find_cadical()
            kernel_path = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
            data = rust_bridge.meta_xry_rust(
                resolved_lines,
                cadical_path,
                kernel_path,
                depth=depth,
                check_properties=check_properties,
                traceability=traceability,
                include_json_report=json_out is not None,
                check_liveness_support=check_liveness_support,
                check_reachability=check_reachability,
                forge_bin_path=forge_bin,
            )
            for ln in data.get("logs", ()):
                print(ln)
            jrep = data.get("json_report")
            if json_out is not None and jrep is not None:
                write_json_report(json_out, jrep)
            return bool(data["ok"])

    try:
        base_spec = compiler.parse_resolved(resolved_lines)
    except XrySpecError:
        raise
    except (ValueError, IndexError, KeyError) as e:  # same mapping as runner._parse
        raise XrySpecError(f"malformed spec ({type(e).__name__}: {e})") from e
    if check_liveness_support and base_spec.mode not in ("ltl", "ltl_complete"):
        raise XiryuError("--check-liveness-support requires mode ltl or ltl_complete")

    original_lines = [sl.text for sl in resolved_lines]

    base = runner.verify_spec(base_spec)
    print(f"[meta] Base spec: {base.status}")
    if base.status != "VERIFIED":
        print("[meta] FAIL: Base spec must be VERIFIED before meta-check.")
        return False

    extra_active = bool(check_properties or traceability or json_out is not None or check_liveness_support or check_reachability)
    prop_meta = _extract_xry_properties(resolved_lines)
    prop_entries = [p for _, p, _, _ in prop_meta]

    # Action reachability sanity pass (Phase 3B)
    all_caught = True
    reach_report: dict[str, Any] | None = None
    if check_reachability:
        reach_report = check_xry_action_reachability(base_spec, depth=depth)
        # Exit point of the action names (text and --json-out): instances of an indexed action
        # are reported one by one under their public names `a(key)` (Issue #119).
        reach_report = {
            **reach_report,
            "dead_actions": [compiler.public_name(base_spec, a) for a in reach_report["dead_actions"]],
            "reachable_actions": [compiler.public_name(base_spec, a) for a in reach_report["reachable_actions"]],
        }
        if not reach_report["checked"]:
            print("[meta] Reachability: skipped (no declared actions or steps=0)")
        elif reach_report["dead_actions"]:
            print("[meta] Reachability warnings:")
            for aname in reach_report["dead_actions"]:
                print(f"[meta]   WARN: DEAD ACTION (within {reach_report['steps']} steps): {aname} never fires")
            all_caught = False
        else:
            print(
                f"[meta] Reachability: all {len(reach_report['reachable_actions'])} action(s) "
                f"reachable within {reach_report['steps']} steps"
            )

    mutants: list[tuple[str, str, bool]] = []  # (description, mutated text, allow_redundant)
    liveness_mutants: list[tuple[str, str, bool]] = []
    pending_red = False
    for idx, sl in enumerate(resolved_lines):
        raw = sl.text
        hash_idx = raw.find("#")
        comment_part = raw[hash_idx:] if hash_idx >= 0 else ""
        stripped = (raw[:hash_idx] if hash_idx >= 0 else raw).strip()
        if not stripped and not comment_part:
            pending_red = False
            continue
        if not stripped:
            pending_red = pending_red or has_allow_redundant(comment_part)
            continue
        allow_r = pending_red or has_allow_redundant(comment_part)
        pending_red = False

        loc = f"{sl.file}:{sl.line_no}: " if sl.file is not None else ""
        if stripped.startswith(("rule ", "assume ", "trans ", "fair ", "weak_fair ", "strong_fair ")):
            body = original_lines[:idx] + original_lines[idx + 1 :]
            mutants.append((f"{loc}{stripped}", "\n".join(body) + "\n", allow_r))
        elif stripped.startswith("action ") and ":" in stripped and "=>" in stripped:
            head, rest = stripped.split(":", 1)
            guard, effect = rest.split("=>", 1)
            if guard.strip() != "true":
                weakened = f"{head}: true => {effect.strip()}"
                body = original_lines[:idx] + [weakened] + original_lines[idx + 1 :]
                mutants.append((f"{loc}{stripped}  [guard -> true]", "\n".join(body) + "\n", allow_r))
            if check_liveness_support and guard.strip() != "false":
                disabled = f"{head}: false => {effect.strip()}"
                body_l = original_lines[:idx] + [disabled] + original_lines[idx + 1 :]
                liveness_mutants.append((f"{loc}{stripped}  [guard -> false]", "\n".join(body_l) + "\n", allow_r))

    if not mutants and not (check_properties or check_liveness_support):
        print("[meta] FAIL: no mutants generated (no rule / assume / trans / action / fairness lines); "
              "nothing was shown to matter.")
        return False

    weakening_rows: list[dict[str, Any]] = []
    for removed, mutated, _allow_r in mutants:
        status, trace, loop_start = _run_xry_text_with_depth(mutated, depth)
        vprops: list[str] = []
        if status == "VIOLATION":
            if traceability or json_out is not None:
                vprops = identify_violated_properties(compiler.parse_spec(mutated), prop_entries, trace, loop_start)
            print(f"[meta] PASS (caught): '{removed}'")
            weakening_rows.append({"label": removed, "status": "CAUGHT", "raw_status": status, "violated_properties": vprops})
        elif status == "VERIFIED":
            print(f"[meta] WARN (redundant or weak check -> VERIFIED): '{removed}'")
            all_caught = False
            weakening_rows.append({"label": removed, "status": "SURVIVED", "raw_status": status, "violated_properties": []})
        else:
            # INCONCLUSIVE / VACUOUS / REJECTED / SPEC ERROR: no counterexample from
            # init, so the deletion was not shown to matter.
            print(f"[meta] UNDECIDED (mutant -> {status}; not counted as caught): '{removed}'")
            all_caught = False
            weakening_rows.append({"label": removed, "status": "UNDECIDED", "raw_status": status, "violated_properties": []})

    # Phase 1: Property strengthening & antecedent vacuity
    strengthening_rows: list[PropertyCheckOutcome] = []
    if check_properties:
        int_domains = {d.name: d.values for d in base_spec.decls if d.kind == "int"}
        prop_jobs: list[tuple[PropertyEntry, str, str, str]] = []
        # ("mutant", mutated_text) or ("antecedent", "")
        ae_trigger_idx = 0
        for line_idx, entry, body, is_inv in prop_meta:
            def _rep_prop(new_line: str, idx: int = line_idx) -> str:
                return "\n".join([*original_lines[:idx], new_line, *original_lines[idx + 1 :]]) + "\n"

            if entry.kind == "forbid":
                if is_inv:
                    imp_parts = split_top_level_imp(body)
                    if imp_parts is not None:
                        lhs_p, rhs_q = imp_parts
                        prop_jobs.append((entry, "invariant_split", f"{entry.id} ({entry.label}) [check antecedent reachable: {lhs_p}]", _rep_prop(f"forbid {lhs_p}")))
                        prop_jobs.append((entry, "invariant_split", f"{entry.id} ({entry.label}) [strengthen to: invariant {rhs_q}]", _rep_prop(f"invariant {rhs_q}")))
                    else:
                        neg_inner = extract_negated_group(body)
                        if neg_inner is not None:
                            conjs = split_top_level_and(neg_inner)
                            if len(conjs) >= 2:
                                for c in conjs:
                                    prop_jobs.append((entry, "conjunct_split", f"{entry.id} ({entry.label}) [strengthen conjunct: invariant not ({c})]", _rep_prop(f"invariant not ({c})")))
                    for desc, mut_e in strengthen_int_comparisons(body, int_domains, is_invariant=True):
                        prop_jobs.append((entry, "int_boundary", f"{entry.id} ({entry.label}) [{desc}]", _rep_prop(f"invariant {mut_e}")))
                else:
                    conjs = split_top_level_and(body)
                    if len(conjs) >= 2:
                        for c in conjs:
                            prop_jobs.append((entry, "conjunct_split", f"{entry.id} ({entry.label}) [strengthen conjunct: forbid {c}]", _rep_prop(f"forbid {c}")))
                    for desc, mut_e in strengthen_int_comparisons(body, int_domains, is_invariant=False):
                        prop_jobs.append((entry, "int_boundary", f"{entry.id} ({entry.label}) [{desc}]", _rep_prop(f"forbid {mut_e}")))
            elif entry.kind == "always_eventually":
                trig_ast, _goal_ast = base_spec.always_eventuallies[ae_trigger_idx]
                ae_trigger_idx += 1
                ant_st, ant_raw = check_antecedent_reachability(base_spec, trig_ast, depth=depth)
                if ant_st == "REACHABLE":
                    print(f"[meta] PASS (property non-trivial): '{entry.id}: {entry.label} [antecedent reachable]'")
                elif entry.allow_stronger:
                    print(f"[meta] STRONGER (allowed): '{entry.id}: {entry.label} [antecedent unreachable]'")
                    ant_st = "STRONGER_ALLOWED"
                elif ant_st == "ANTECEDENT_FAILURE":
                    print(f"[meta] WARN (antecedent failure -> unreachable trigger): '{entry.id}: {entry.label}'")
                    all_caught = False
                else:
                    print(f"[meta] UNDECIDED (antecedent -> {ant_raw}): '{entry.id}: {entry.label}'")
                    all_caught = False
                strengthening_rows.append(
                    PropertyCheckOutcome(entry.id, f"{entry.id}: {entry.label} [antecedent]", "antecedent_reachability", ant_st, ant_raw, entry.allow_stronger)
                )
                imp_parts = split_top_level_imp(body)
                if imp_parts is not None:
                    t_str, g_str = imp_parts
                    t_conjs = split_top_level_and(t_str)
                    if len(t_conjs) >= 2:
                        for ci, tc in enumerate(t_conjs):
                            kept_t = " and ".join(c for j, c in enumerate(t_conjs) if j != ci)
                            prop_jobs.append((
                                entry,
                                "trigger_weaken",
                                f"{entry.id} ({entry.label}) [drop trigger conjunct: {tc}]",
                                _rep_prop(f"always_eventually {kept_t} -> {g_str}"),
                            ))

        for entry, kind, lbl, m_text in prop_jobs:
            st, _tr, _ls = _run_xry_text_with_depth(m_text, depth)
            if st == "VIOLATION":
                p_st = "NON_TRIVIAL"
                print(f"[meta] PASS (property non-trivial): '{lbl}'")
            elif st == "VERIFIED":
                if entry.allow_stronger:
                    p_st = "STRONGER_ALLOWED"
                    print(f"[meta] STRONGER (allowed): '{lbl}'")
                else:
                    p_st = "STRENGTHENED_SURVIVED"
                    print(f"[meta] WARN (strengthened -> VERIFIED; vacuity/redundancy risk): '{lbl}'")
                    all_caught = False
            else:
                p_st = "INCONCLUSIVE"
                print(f"[meta] UNDECIDED (strengthened -> {st}): '{lbl}'")
                all_caught = False
            strengthening_rows.append(PropertyCheckOutcome(entry.id, lbl, kind, p_st, st, entry.allow_stronger))

    # Phase 3A: LTL Liveness-supporting action checks
    liveness_rows: list[dict[str, Any]] = []
    if check_liveness_support:
        ae_entries = [p for p in prop_entries if p.kind == "always_eventually"]
        base_reachable_ae: list[tuple[int, PropertyEntry]] | None = None

        def _get_base_reachable_ae() -> list[tuple[int, PropertyEntry]]:
            nonlocal base_reachable_ae
            if base_reachable_ae is None:
                base_reachable_ae = []
                for ae_i, pe in enumerate(ae_entries):
                    trig_ast, _ = base_spec.always_eventuallies[ae_i]
                    ast_st, _ = check_antecedent_reachability(base_spec, trig_ast, depth=depth)
                    if ast_st == "REACHABLE":
                        base_reachable_ae.append((ae_i, pe))
            return base_reachable_ae

        if not liveness_mutants:
            print("[meta] Liveness support: (no mutable actions found)")
        for lbl, m_text, allow_r in liveness_mutants:
            st, tr, ls = _run_xry_text_with_depth(m_text, depth)
            vprops: list[str] = []
            if st == "VIOLATION":
                if traceability or json_out is not None:
                    vprops = identify_violated_properties(compiler.parse_spec(m_text), prop_entries, tr, ls)
                print(f"[meta] PASS (liveness-supporting action -> VIOLATION): '{lbl}'")
                liveness_rows.append({"label": lbl, "status": "LIVENESS_REQUIRED", "raw_status": st, "violated_properties": vprops})
            elif st == "VACUOUS":
                print(f"[meta] UNDECIDED (liveness-support -> VACUOUS; fair run eliminated, not counted as supporting): '{lbl}'")
                all_caught = False
                liveness_rows.append({"label": lbl, "status": "VACUOUS", "raw_status": st, "violated_properties": []})
            elif st == "VERIFIED":
                broken_aes: list[str] = []
                if ae_entries:
                    reach_aes = _get_base_reachable_ae()
                    if reach_aes:
                        m_parsed = compiler.parse_spec(m_text)
                        for ae_i, pe in reach_aes:
                            m_trig, _ = m_parsed.always_eventuallies[ae_i]
                            m_ant, _ = check_antecedent_reachability(m_parsed, m_trig, depth=depth)
                            if m_ant == "ANTECEDENT_FAILURE":
                                broken_aes.append(pe.id)
                if broken_aes:
                    print(f"[meta] PASS (liveness-supporting action -> trigger unreachable): '{lbl}'")
                    liveness_rows.append({
                        "label": lbl,
                        "status": "LIVENESS_TRIGGER_REQUIRED",
                        "raw_status": "VERIFIED (trigger unreachable)",
                        "violated_properties": broken_aes if (traceability or json_out is not None) else [],
                    })
                elif allow_r:
                    print(f"[meta] REDUNDANT (allowed): '{lbl}'")
                    liveness_rows.append({"label": lbl, "status": "REDUNDANT_ALLOWED", "raw_status": st, "violated_properties": []})
                else:
                    print(f"[meta] WARN (liveness-redundant action -> VERIFIED): '{lbl}'")
                    all_caught = False
                    liveness_rows.append({"label": lbl, "status": "LIVENESS_REDUNDANT", "raw_status": st, "violated_properties": []})
            else:
                print(f"[meta] UNDECIDED (liveness-support -> {st}): '{lbl}'")
                all_caught = False
                liveness_rows.append({"label": lbl, "status": "INCONCLUSIVE", "raw_status": st, "violated_properties": []})

    if traceability:
        for ln in format_traceability_lines(prop_entries, weakening_rows + liveness_rows, strengthening_rows):
            print(ln)

    if json_out is not None:
        prot_by_prop: dict[str, list[str]] = {p.id: [] for p in prop_entries}
        for row in weakening_rows + liveness_rows:
            for pid in row.get("violated_properties") or []:
                prot_by_prop.setdefault(pid, []).append(str(row["label"]))
        st_by_prop: dict[str, list[PropertyCheckOutcome]] = {p.id: [] for p in prop_entries}
        for sr in strengthening_rows:
            st_by_prop.setdefault(sr.prop_id, []).append(sr)
        prop_json_rows: list[dict[str, Any]] = []
        for p in prop_entries:
            nt_val, nt_status = summarize_property_non_triviality(st_by_prop.get(p.id, []))
            prop_json_rows.append({
                "id": p.id,
                "kind": p.kind,
                "label": p.label,
                "allow_stronger": p.allow_stronger,
                "protecting_constraints": prot_by_prop.get(p.id, []),
                "non_trivial": nt_val,
                "non_trivial_status": nt_status,
            })
        write_json_report(
            json_out,
            {
                "base_status": base.status,
                "mode": base_spec.mode,
                "traceability_scope": "single_counterexample_witness",
                "properties": prop_json_rows,
                "weakening_mutants": weakening_rows,
                "property_strengthening": [
                    {
                        "prop_id": c.prop_id,
                        "label": c.label,
                        "kind": c.kind,
                        "status": c.status,
                        "raw_status": c.raw_status,
                        "allow_stronger": c.allow_stronger,
                    }
                    for c in strengthening_rows
                ],
                "liveness_support": liveness_rows,
                "reachability": reach_report,
            },
        )

    if extra_active and not mutants and not strengthening_rows and not liveness_rows:
        print("[meta] FAIL: no checks executed; nothing was shown to matter.")
        return False

    return all_caught


_REAL_VERIFY_TEXT = verify_text
_REAL_VERIFY_SPEC = runner.verify_spec
_REAL_BUILD_SAFETY = compiler._build_safety
_REAL_COMPILED = compiler._compiled
_REAL_PARSE_SPEC = compiler.parse_spec
_REAL_PARSE_RESOLVED = compiler.parse_resolved
_REAL_EXTRACT_XRY_PROPS = _extract_xry_properties
_REAL_IDENTIFY_VIOLATED = identify_violated_properties
_REAL_STRENGTHEN_INT = strengthen_int_comparisons
_REAL_FORMAT_TRACE = format_traceability_lines
_REAL_WRITE_JSON = write_json_report
_REAL_RUN_XRY_DEPTH = _run_xry_text_with_depth
_REAL_CHECK_ANT = check_antecedent_reachability
_REAL_CHECK_ACT_REACH = check_xry_action_reachability
_REAL_EVAL_A = domain_tv._eval_a
