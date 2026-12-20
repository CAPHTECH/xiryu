"""Opt-in serial selection and replay-based suite reduction."""
from fractions import Fraction
import json
from pathlib import Path
import tempfile
import time

import plan_adequacy as coverage

AXES = ("required", "detections", "disabled", "ordered_pairs", "transitions", "actions")


def predicted(case, start, graph, seen, rejected, targets, required):
    gains = {k: set() for k in AXES}
    if case["id"] in required:
        gains["required"].add(case["id"])
    state, prior = start, None
    for step in case["steps"]:
        action = step["action"]
        destinations = graph[state].get(action, set())
        if not destinations:
            if (state, action) not in rejected:
                gains["disabled"].add((state, action))
            prior = None
            continue
        if len(destinations) != 1:
            break
        dst, = destinations
        if prior and (*prior, action) not in seen["ordered_pairs"]:
            gains["ordered_pairs"].add((*prior, action))
        edge = state, action, dst
        if edge not in seen["transitions"]:
            gains["transitions"].add(edge)
        if action in targets:
            gains["actions"].add(action)
        prior, state = (state, action), dst
    return gains


def choose(choices, room, slots):
    selected, reasons = [], []
    covered = {k: set() for k in AXES}
    while choices:
        ranked = []
        for case, gains in choices:
            cost = len(case["steps"])
            counts = {k: len(gains[k]-covered[k]) for k in AXES}
            if cost <= room and any(counts.values()) and len(selected) < slots:
                score = tuple(Fraction(n, cost) for n in counts.values())
                ranked.append((score, -cost, case, counts, gains))
        if not ranked:
            break
        score, _, case, counts, gains = max(ranked, key=lambda x: x[:2])
        selected.append(case)
        room -= len(case["steps"])
        reasons.append(dict(id=case["id"], gain=counts, remaining=room,
                            tied=[x[2]["id"] for x in ranked if x[0] == score]))
        for k in AXES:
            covered[k].update(gains[k])
        choices.remove((case, gains))
    for case, gains in choices:
        reasons.append(dict(id=case["id"], skipped="no_gain" if all(
            gains[k] <= covered[k] for k in AXES) else "budget"))
    return selected, covered, reasons


def replay(args, plan, variants):
    from dsfl_diagnose import drive
    from test_plan import failure_key

    with tempfile.TemporaryDirectory() as td:
        path = Path(td)/"trial.json"
        path.write_text(json.dumps(plan))
        def once(cmd):
            doc = drive(args, cmd, path, args.obs)
            if doc["status"] == "CONFORMS":
                return None
            key = failure_key(doc)
            v = doc["violation"]
            if key[0] == "IMPLEMENTATION_ERROR" or not v["step"]:
                raise ValueError("unconfirmed failure")
            return (plan["cases"][v["episode"]]["id"], v["step"], key)

        detected = {}
        for name, cmd in [("original", args.cmd), *variants.items()]:
            result = once(cmd)
            if once(cmd) != result or (name == "original" and result is not None):
                raise ValueError("unstable replay or original failure")
            if result is not None:
                detected[name] = result
        return detected


def commands(args):
    variants = dict(args.variant)
    if (len(variants) != len(args.variant) or "original" in variants or
            bool(args.cmd) != bool(variants) or args.timeout < 1):
        raise ValueError("pair --cmd with distinct --variant NAME COMMAND")
    return variants


def select(args, base, model, report, outcomes, candidates, targets, room, slots, result):
    started = time.monotonic()
    coverage.analyze(model, report, outcomes)
    closure, reason = coverage.explore(model)
    if not closure:
        raise ValueError(reason)
    paths, graph = closure
    starts = [s for s in paths if not paths[s]]
    if len(starts) != 1:
        raise ValueError("selection requires one initial state")
    seen, _, rejected, _ = coverage.observed(model, report)
    required = set(args.require_case)
    if required - {case["id"] for case in candidates}:
        raise ValueError("unknown or duplicate required probe")
    variants = commands(args)
    prior = replay(args, base, variants) if variants else {}
    choices = []
    replays = int(bool(variants))
    for case in candidates:
        gains = predicted(case, starts[0], graph, seen, rejected, targets, required)
        if variants and len(case["steps"]) <= room:
            replays += 1
            gains["detections"] = replay(args, dict(base, cases=[case]), variants).keys() - prior.keys()
        choices.append((case, gains))
    selected, covered, reasons = choose(choices, room, slots)
    result.update(strategy="adequacy", reasons=reasons, missing_required=sorted(required-covered["required"]),
                  scope="Model predictions. Disabled inputs are not measured argument boundaries.",
                  resets_added=len(selected), extra_steps=sum(len(c["steps"]) for c in selected))
    if variants and selected:
        replays += 1
        after = replay(args, dict(base, cases=base["cases"]+selected), variants)
        if any(after.get(k) != v for k, v in prior.items()) or covered["detections"] - after.keys():
            raise ValueError("suite did not reproduce protected or selected detections")
        result["replayed"] = sorted(after)
    result["cost"] = dict(elapsed_ms=round((time.monotonic()-started)*1000),
                          runs=replays*2*(1+len(variants)), ai_usage=None)
    return selected, targets-covered["actions"]


def reduce_suite(args, plan):
    variants = commands(args)
    allowed = {c["id"] for c in plan["cases"] if c["purpose"] == "strict_probe" and "requirement" not in c}
    if set(args.exploratory)-allowed or args.budget < 1 or not variants:
        raise ValueError("name exploratory strict probes, variants and a positive trial budget")
    current = dict(plan, check_properties=True)
    prior = replay(args, current, variants)
    trials = []
    for key in dict.fromkeys(args.exploratory):
        if len(trials) >= args.budget or len(current["cases"]) <= 1:
            break
        trial = dict(current, cases=[c for c in current["cases"] if c["id"] != key])
        try:
            after = replay(args, trial, variants)
        except ValueError:
            trials.append(dict(id=key, kept="unconfirmed"))
            continue
        if after != prior:
            trials.append(dict(id=key, kept="changed_detection", detected=sorted(after)))
        else:
            trials.append(dict(id=key, removed=True, detected=sorted(after)))
            current = trial
    changed = len(current["cases"]) < len(plan["cases"])
    if changed:
        with args.out.open("x", encoding="utf-8") as f:
            print(json.dumps(current, indent=2), file=f)
    print(json.dumps(dict(status="review" if changed else "hold", written=changed,
                          protected=sorted(prior), trials=trials,
                          untried=sorted(set(args.exploratory)-{t["id"] for t in trials}))))
    return 0 if changed else 3
