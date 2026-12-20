"""Check a trusted candidate driver on original requests and explicit new API bindings."""
import json
import tomllib

from . import structure


def sources(folder, fixed, added):
    path = folder/"sources.toml"
    doc = tomllib.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    bindings = doc.get("bindings", {})
    inputs = doc.get("inputs", {})
    stated = doc.get("requirements", {})
    labels = {c["requirement"] for c in fixed["cases"]}
    if (set(doc)-{"bindings", "requirements", "inputs"} or not isinstance(bindings, dict)
            or not isinstance(stated, dict) or stated.keys()-labels):
        raise ValueError("unknown sources.toml section or requirement")
    if set(bindings) != set(added) or not all(isinstance(v, str) and v for v in bindings.values()):
        raise ValueError(f"sources.toml needs one API binding per added action: {added}")
    if (not isinstance(inputs, dict) or inputs.keys()-bindings.keys()
            or any(not isinstance(row, dict) or not row
                   or not all(isinstance(v, str) and v for v in row.values()) for row in inputs.values())):
        raise ValueError("inputs must map bound actions and parameters to input classes")
    evidence = {}
    for label in sorted(labels):
        entry = stated.get(label, {})
        if not isinstance(entry, dict) or set(entry)-{"kind", "reference"}:
            raise ValueError(f"invalid source for {label}")
        kind, ref = entry.get("kind", "hypothesis"), entry.get("reference", "")
        if (kind not in ("user", "spec", "test", "implementation", "mutation", "hypothesis")
                or not isinstance(ref, str) or (kind != "hypothesis" and not ref.strip())):
            raise ValueError(f"invalid source kind or missing reference for {label}")
        evidence[label] = dict(kind=kind, reference=ref, verified=False)
    return dict(bindings=bindings, inputs=inputs, requirements=evidence)


def paths(plan):
    return [[s["action"] for s in c["steps"]] for c in plan["cases"]]


def changes(left, right):
    for i, (a, b) in enumerate(zip(left, right, strict=True)):
        if a.get("outcome") != b.get("outcome"):
            return i, "outcome"
        if a.get("ordered") != b.get("ordered"):
            return i, "calls or inputs"
        old, new = a.get("state", a), b.get("state", b)
        if old.get("sequence") != new.get("sequence"):
            return i, "watched sequence"
        for key, value in old["keys"].items():
            if new["keys"].get(key) != value:
                return i, "snapshot."+key
    return None


def check(args, trial, fixed, row):
    bindings = row["sources"]["bindings"]
    symbols = structure.python_inputs(args, [])
    original = json.loads((args.propose/"combined.json").read_bytes())
    shared = paths(original)
    evidence = row["driver_check"] = dict(status="unchecked", cases=len(shared))
    before = structure.collect(args, symbols, shared, paired=True)
    after = structure.collect(trial, symbols, shared+paths(fixed), paired=True)
    for case, left, right in zip(original["cases"], before, after[:len(shared)], strict=True):
        difference = changes(left, right)
        if difference:
            step, reason = difference
            evidence.update(status="changed", case=case["id"], step=step, reason=reason)
            raise ValueError(f"driver changed {reason} in {case['id']} step {step}")
    hits = evidence["bindings"] = {action: [] for action in bindings}
    for case, trace in zip(fixed["cases"], after[len(shared):], strict=True):
        for index, (prior, event) in enumerate(zip(trace, trace[1:]), 1):
            action = event["action"]
            if action not in bindings:
                continue
            calls = [c["inputs"] for c in event["ordered"] if c["api"] == bindings[action]]
            expected = row["sources"]["inputs"].get(action, {})
            matches = any(all(shape in call.get(name, []) for name, shape in expected.items()) for call in calls)
            if not matches or event["outcome"] != "applied":
                evidence.update(status="unconfirmed", case=case["id"], step=index, action=action,
                                expected_inputs=expected, actual_inputs=calls, outcome=event["outcome"])
                raise ValueError(f"unconfirmed API binding for {action} in {case['id']} step {index}")
            state = prior.get("state", prior)
            hits[action].append(dict(case=case["id"], step=index, before=state["snapshot"],
                                     length=state.get("length"), inputs=calls, outcome=event["outcome"]))
    missing = [action for action, rows in hits.items() if not rows]
    if missing:
        raise ValueError(f"added actions need fixed cases: {missing}")
    evidence["status"] = "matched"
