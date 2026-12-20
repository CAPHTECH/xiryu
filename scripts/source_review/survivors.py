"""Explanatory replays only. Never change a scored outcome."""
import ast
import json
from pathlib import Path
import subprocess
import sys
import tempfile

import implementation_mutations as edits


def replay(ctx, row, edit, entry, cases, wrap=True):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()/"copy"
        edits.prepare(ctx, root, edit)
        unit = cases is None
        request = dict(source=str(root/ctx.source), entry=str(root/entry), offset=row["offset"],
                       size=len(row["after" if edit else "before"].encode()), unit=unit,
                       cases=cases, watch=ctx.watch_sequence, wrap=wrap)
        proc = subprocess.run([sys.executable if unit else ctx.probe_python, "-B",
                               Path(__file__).with_name("site_probe.py").resolve()],
                              input=json.dumps(request).encode(), cwd=root if unit else None,
                              capture_output=True, timeout=ctx.timeout)
        if proc.returncode:
            raise ValueError("instrumented replay failed")
        return json.loads(proc.stdout)


def checks(project, file, lines):
    text = edits.local_path(project, Path(file)).read_text(encoding="utf-8-sig")
    return [dict(file=file, line=n.lineno, kind=type(n).__name__, expression=ast.unparse(n.test)[:180])
            for n in ast.walk(ast.parse(text)) if isinstance(n, (ast.Assert, ast.If)) and n.lineno in lines]


def compare(before, after, cases):
    events = list(zip(before["events"], after["events"], strict=True))
    where = ([("unit", None, 0, None)] if cases is None else
             [(c["id"], c.get("requirement"), i, s.get("action"))
              for c in cases for i, s in enumerate([{}]+c["steps"])])
    hits, links = 0, []
    infection = propagation = None
    unknown = False
    for (a, b), (case, req, step, action) in zip(events, where, strict=True):
        loc = dict(case=case, requirement=req, step=step, action=action)
        if a["hits"] or b["hits"]:
            hits += len(a["hits"])
            loc["phase"] = ("unit" if cases is None else "snapshot" if a["calls"] == 0
                            else "driver" if len(a["hits"]) == a["calls"] else "driver+snapshot")
            links.append(loc)
        aligned = len(a["hits"]) == len(b["hits"]) and a.get("calls") == b.get("calls")
        if not aligned:
            unknown = True
        for index, (x, y) in enumerate(zip(a["hits"], b["hits"])):
            if x is None or y is None:
                unknown = True
            elif aligned and x != y and infection is None:
                infection = dict(loc, call=index+1, before=x, after=y)
                if cases is not None:
                    infection["phase"] = "snapshot" if index >= a["calls"] else "driver"
        if cases is not None and propagation is None:
            fields = [k for k in a["fields"].keys() | b["fields"].keys()
                      if a["fields"].get(k) != b["fields"].get(k)]
            changed = [key for key in ("sequence", "outcome") if a.get(key) != b.get(key)]
            if fields or changed:
                propagation = dict(loc, fields=sorted(fields), other=changed)
    reach = "observed" if hits else "unobserved" if cases is not None else "unknown"
    internal = ("changed" if infection else "unknown" if unknown or not hits else "no_difference_seen")
    output = "unknown" if cases is None else "changed" if propagation else "no_difference_seen"
    phases = {item["phase"] for item in links}
    scope = "snapshot_only" if phases == {"snapshot"} else "driver" if any(
        "driver" in p for p in phases) else "unit" if phases else "unknown"
    return dict(hit_scope=scope, change_scope="instrumented_expression", reach=reach, evaluations=hits, expression=before["kind"], infection=internal,
                propagation=output, reveal="survived", first_change=infection, first_output=propagation, links=links)


def diagnose(ctx, row, entry, cases):
    try:
        def pair():
            return [replay(ctx, row, edit, entry, cases) for edit in (None, row)]
        original, mutant = pair()
        if [original, mutant] != pair():
            raise ValueError("unstable instrumented replay")
        if cases is not None:
            for edit, measured in ((None, original), (row, mutant)):
                control = replay(ctx, row, edit, entry, cases, wrap=False)
                for raw, traced in zip(control["events"], measured["events"], strict=True):
                    if any(raw.get(k) != traced.get(k) for k in ("fields", "outcome", "sequence")):
                        raise ValueError("instrumented observations differ from plain replay")
        evidence = compare(original, mutant, cases)
        if cases is None:
            conditions = []
            for file, lines in original["lines"].items():
                for item in checks(ctx.project, file, lines):
                    item["also_on_edit"] = item["line"] in mutant["lines"].get(file, [])
                    conditions.append(item)
            evidence["reporter_conditions"] = conditions
        return evidence
    except (subprocess.TimeoutExpired, ValueError, OSError, SyntaxError, LookupError) as exc:
        return dict(reach="unknown", infection="unknown", propagation="unknown", reveal="survived",
                    reason=type(exc).__name__ if not isinstance(exc, ValueError) else str(exc)[:120], links=[])


def advice(trace):
    if trace["reach"] == "unknown":
        return "check instrumentation or child processes"
    if trace["reach"] == "unobserved":
        return "exercise the target expression"
    if trace["propagation"] == "changed":
        return "review observation mapping and expectations"
    if trace["infection"] == "changed":
        if trace["first_change"]["phase"] == "snapshot":
            return "inspect snapshot calls and masking"
        return "check masking and try a distinguishing continuation"
    if trace["infection"] == "unknown":
        return "inspect unsupported values or unmatched calls"
    return "vary inputs at the boundary"


def explain(ctx, result, arms, drivers):
    plans = {name: json.loads(plan.read_bytes())["cases"] for name, (_, plan, _) in arms.items()}
    targets = {name: (drivers[name], cases) for name, cases in plans.items()}
    if ctx.unit:
        targets["unit"] = (ctx.unit, None)
    text = (ctx.project/ctx.source).read_text(encoding="utf-8-sig").splitlines()
    explanations = {}
    for row in result["variants"]:
        if row["id"] not in result["comparable"]:
            continue
        traces = {}
        for label, (entry, cases) in targets.items():
            if row[label]["outcome"] == "survived":
                trace = diagnose(ctx, row, entry, cases)
                trace["next"] = advice(trace)
                traces[label] = trace
        if traces:
            line = row["line"]
            explanations[row["id"]] = dict(line=line, offset=row["offset"], sha256=row["sha256"], before=row["before"], after=row["after"],
                                           code={str(i): text[i-1] for i in range(max(1, line-2), min(len(text), line+2)+1)},
                                           arms=traces)
    return explanations


def priorities(mutations):
    """First show gaps shared with the unit suite, then DSFL-only gaps."""
    arm = "alternative" if "alternative" in mutations["detected"] else "baseline"
    rows = []
    for key, info in mutations["explanations"].items():
        traces = info["arms"]
        if arm not in traces:
            continue
        rows.append(dict(id=key, arm=arm, shared_miss="unit" in traces, next=traces[arm]["next"]))
    return sorted(rows, key=lambda row: not row["shared_miss"])
