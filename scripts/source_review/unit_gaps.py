"""Compare observed API calls. Never infer which outcomes a unit assertion checked."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

import dsfl_mutate as mutation
from . import driver_review, structure


def profile(args, symbols, sites):
    project = args.project.resolve()
    source = args.source.resolve().relative_to(project)
    ctx = mutation.options(args, project=project, source=source, driver=None, timeout=30,
                           original=mutation.mutations.sha(args.source.read_bytes()))
    with tempfile.TemporaryDirectory() as td:
        if Path(td).resolve().is_relative_to(project):
            raise ValueError("temporary copies must be outside --project")
        root = Path(td)/"unit"
        mutation.mutations.prepare(ctx, root)
        if mutation.unit(ctx, root)["outcome"] != "survived":
            raise ValueError("original unit reporter failed")
        copy = Path(td).resolve()/"traced"
        mutation.mutations.prepare(ctx, copy)
        request = dict(source=str(copy/source), entry=str(copy/args.unit), symbols=symbols, sites=sites)
        proc = subprocess.run([sys.executable, "-B", Path(__file__).with_name("unit_probe.py").resolve()],
                              input=json.dumps(request).encode(), cwd=copy, capture_output=True, timeout=30)
        if proc.returncode:
            raise ValueError("instrumented unit reporter failed")
        return json.loads(proc.stdout)


def classes(calls):
    result = set()
    for call in calls:
        api = call["api"]
        result.add((api, "api", "called"))
        for name, values in call["inputs"].items():
            result.update((api, "argument/"+name, v) for v in values)
        result.update((api, "site/"+k, v) for k, v in call.get("boundaries", {}).items() if v != "unknown")
    return result


def compare(unit, samples, sites, symbols):
    observed = classes(unit["calls"])
    observed.update((a, "next", b) for a, b in unit["pairs"])
    candidates = {(api, "api", "called") for api in symbols}
    for api, rules in sites.items():
        for site in rules:
            candidates.update((api, "site/"+site["id"], v) for v in ("below", "equal", "above")
                              if not (site["measure"] == "length" and site["threshold"] <= 0 and v == "below"))
    for api, key, value in observed:
        if key.startswith("argument/"):
            for group in (("zero", "negative", "positive"), ("true", "false"), ("empty", "nonempty"),
                          ("slice", "open_stop", "negative_step")):
                if value in group:
                    candidates.update((api, key, v) for v in group)
    links = {}
    guidance = {}
    for arm, (plan, traces) in samples.items():
        actions, pairs = set(), set()
        for case, trace in zip(plan["cases"], traces, strict=True):
            previous = None
            for i, event in enumerate(trace[1:], 1):
                for call in event["ordered"]:
                    facts = classes([call])
                    action = event["action"]
                    if facts - observed:
                        actions.add(action)
                    if previous:
                        api, step, prior = previous
                        pair = (api, "next", call["api"])
                        facts.add(pair)
                        # An intervening step without calls still breaks action adjacency.
                        if pair not in observed:
                            if step == i:
                                actions.add(action)
                            elif step == i - 1:
                                pairs.add((prior, action))
                    previous = call["api"], i, action
                    for fact in facts:
                        links.setdefault(fact, {}).setdefault(arm, dict(case=case["id"], step=i,
                                                                       action=event["action"]))
        guidance[arm] = dict(inputs=plan["inputs"], actions=sorted(actions), pairs=sorted(pairs))
    gaps = [dict(api=a, kind=k, value=v, examples=links.get((a, k, v), {}))
            for a, k, v in sorted((candidates | links.keys()) - observed)]
    return dict(status="sampled", scope="entry classes and adjacent calls only; legality and assertions unchecked",
                unit=unit, sites=sites, gaps=gaps, guidance=guidance)


def inspect(args, report, arms):
    mutation.mutations.local_path(args.project, args.unit)
    symbols = structure.python_inputs(args, [])
    sites = {op["symbol"]: [s for s in op.get("boundary_sites", []) if "id" in s]
             for op in report["operations"] if op.get("boundary_sites")}
    try:
        unit = profile(args, symbols, sites)
        if unit != profile(args, symbols, sites):
            return dict(status="unknown", reason="unstable unit sample")
        if not unit["calls"]:
            return dict(status="unknown", reason="no in-process source calls")
        samples = {}
        for label, (trial, path, _) in arms.items():
            plan = json.loads(path.read_bytes())
            traces = structure.collect(trial, symbols, driver_review.paths(plan), paired=True, sites=sites,
                                       extended=True)
            samples[label] = plan, traces
        return compare(unit, samples, sites, symbols.values())
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        return dict(status="unknown", reason="unit or driver sampling failed", error=type(exc).__name__)
