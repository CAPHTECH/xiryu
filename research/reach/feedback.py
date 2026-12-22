"""Compare a proposed prefix with a single observed run, without executing it."""
import argparse
import json
from pathlib import Path


def equal(left, right):
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(
        right, sort_keys=True, allow_nan=False)


def assess(goal, events):
    if not isinstance(goal, dict) or set(goal) != {"steps", "expect"}:
        raise ValueError("supply steps and expect")
    steps, expect = goal["steps"], goal["expect"]
    if not isinstance(steps, list) or not steps or not isinstance(expect, dict) or not expect:
        raise ValueError("empty steps or expectations")
    if not isinstance(events, list):
        raise ValueError("expected an event list")
    for step in steps:
        if (not isinstance(step, dict) or not {"call", "args"} <= step.keys()
                or step.keys() - {"call", "args", "before"}
                or not isinstance(step["call"], str) or not step["call"]
                or not isinstance(step["args"], dict) or not isinstance(step.get("before", {}), dict)):
            raise ValueError("expected call, args and optional before")
    for i, step in enumerate(steps):
        progress = dict(matched=i, step=i + 1)
        if i >= len(events):
            return dict(progress, status="STOPPED", needed=step)
        event = events[i]
        if not isinstance(event, dict):
            raise ValueError("expected an event object")
        if "error" in event:
            return dict(progress, status="ERROR", error=event["error"])
        before = event.get("before", {})
        if not isinstance(before, dict):
            raise ValueError("expected before object")
        for source, required in ((event, {k: step[k] for k in ("call", "args")}),
                                 (before, step.get("before", {}))):
            for name, value in required.items():
                field = ("before." if source is before else "") + name
                if name not in source:
                    return dict(progress, status="UNKNOWN", missing=[field])
                if not equal(value, source[name]):
                    return dict(progress, status="DIVERGED", field=field,
                                needed=value, actual=source[name])
    observed = event.get("after", {})
    if not isinstance(observed, dict):
        raise ValueError("expected after object")
    missing = sorted(expect.keys() - observed.keys())
    differences = {k: dict(expected=v, actual=observed[k]) for k, v in expect.items()
                   if k in observed and not equal(v, observed[k])}
    return dict(matched=len(steps), step=len(steps), missing=missing, differences=differences,
                status="MISMATCH" if differences else "UNOBSERVED" if missing else "MATCH")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("goal", type=Path)
    parser.add_argument("events", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(assess(json.loads(args.goal.read_text()), json.loads(args.events.read_text())),
                         ensure_ascii=False, allow_nan=False))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
