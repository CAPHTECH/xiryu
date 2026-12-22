"""Separate API condition coverage from detection at identical inputs."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "reach"))
from feedback import assess, equal


def report(goal, event):
    # Evaluate the oracle even for a graph outside the target stratum.
    call, = goal["steps"]
    plain = dict(goal, steps=[{"call": call["call"], "args": call["args"]}])
    result = assess(plain, [event])
    reach = assess(goal, [event])
    return dict(result=result, reach=reach)


def compare(goals, runs):
    if len(runs) != 2 or any(len(batch) != len(goals) for batch in runs):
        raise ValueError("two complete runs required")
    records = []
    for goal, first, second in zip(goals, *runs, strict=True):
        if not equal(first, second):
            records.append(dict(status="UNSTABLE", reached=False))
            continue
        pair = report(goal, first)
        records.append(dict(status=pair["result"]["status"], reached=pair["reach"]["matched"] == 1))
    return records


def metrics(parent, fix):
    groups = {k: [] for k in ("reached", "candidate", "warning", "unknown")}
    for i, (a, b) in enumerate(zip(parent, fix, strict=True)):
        if a["reached"]:
            groups["reached"].append(i)
        if a["status"] == "MISMATCH" and b["status"] == "MATCH":
            groups["candidate"].append(i)
        if b["status"] == "MISMATCH":
            groups["warning"].append(i)
        if any(x["status"] not in ("MATCH", "MISMATCH") for x in (a, b)):
            groups["unknown"].append(i)
    return groups
