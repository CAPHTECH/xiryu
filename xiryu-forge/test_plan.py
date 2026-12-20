"""Serial plan input, provenance and observations. Transition checks stay in conformance."""
import hashlib
import json
from pathlib import Path

import domain_tv
import runner
import trace_refine as tr
from declarative_schema import resolve_declarative_schema

SCHEMA = "xiryu-test-plan/v1"


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def inputs(domain, spec_text, obs_text, compiled, *, schema=None):
    schema = schema or resolve_declarative_schema(domain)
    return {k: digest(v) for k, v in {
        "domain": runner._read_input(schema.path), "spec": spec_text,
        "obs": obs_text, "model": compiled.xry,
    }.items()}


def _fields(value, required, optional, where):
    if not isinstance(value, dict) or not required <= value.keys() or value.keys() - required - optional:
        raise runner.XiryuError(f"{where}: missing or unknown fields (required {sorted(required)}, optional {sorted(optional)})")


def read(path, domain, names, identity, limits):
    text = runner._read_input(Path(path))
    doc = tr._loads_raw(text, path)
    _fields(doc, {"schema", "domain", "cases"}, {"inputs", "requirements_sha256", "check_properties"}, path)
    if doc["schema"] != SCHEMA or doc["domain"] != domain:
        raise runner.XiryuError(f"{path}: expected {SCHEMA} for domain {domain}")
    if doc.get("inputs", identity) != identity:
        raise runner.XiryuError(f"{path}: inputs changed, regenerate the plan for this model and projection")
    if "requirements_sha256" in doc and not isinstance(doc["requirements_sha256"], str):
        raise runner.XiryuError(f"{path}: invalid requirements digest")
    if not isinstance(doc.get("check_properties", False), bool):
        raise runner.XiryuError(f"{path}: check_properties must be boolean")
    cases = doc["cases"]
    if not isinstance(cases, list) or not 1 <= len(cases) <= limits[0]:
        raise runner.XiryuError(f"{path}: expected 1..{limits[0]} cases")
    ids = set()
    for i, case in enumerate(cases):
        at = f"{path}: cases[{i}]"
        _fields(case, {"id", "purpose", "steps"}, {"requirement", "before"}, at)
        key = case["id"]
        if not isinstance(key, str) or not key.strip() or key in ids:
            raise runner.XiryuError(f"{at}: invalid or duplicate id")
        ids.add(key)
        if "requirement" in case and not isinstance(case["requirement"], str):
            raise runner.XiryuError(f"{at}: invalid requirement")
        if case["purpose"] not in ("probe", "strict_probe", "required_path", "witness", "must_enable", "boundary"):
            raise runner.XiryuError(f"{at}: unknown purpose")
        if ("before" in case) != (case["purpose"] in ("must_enable", "boundary")) or not isinstance(case.get("before", {}), dict):
            raise runner.XiryuError(f"{at}: must_enable and boundary require a before state")
        steps = case["steps"]
        # A property may fail during reset, before a first request exists.
        minimum = 0 if case["purpose"] == "strict_probe" else 1
        if not isinstance(steps, list) or not minimum <= len(steps) <= limits[1]:
            raise runner.XiryuError(f"{at}: expected {minimum}..{limits[1]} steps")
        for j, step in enumerate(steps):
            loc = f"{at}.steps[{j}]"
            _fields(step, {"action"}, set(), loc)
            if not isinstance(step["action"], str) or step["action"] not in names:
                raise runner.XiryuError(f"{loc}: unknown action {step['action']!r}")
    return {**doc, "inputs": identity}, digest(text)


def record(case):
    return {"id": case["id"], "purpose": case["purpose"], "status": "NOT_RUN",
            "planned": len(case["steps"]), "observations": []}


def observe(model, episode, result, check_properties):
    """A belief containing both good and bad explanations cannot establish safety."""
    item = episode.log[-1]
    row = {"op": item["op"], "candidates": len(episode.belief)}
    if item["op"] == "step":
        row.update(action=item["action"], outcome=item["outcome"])
    # Publish only facts shared by every explanation. Never select an arbitrary hidden state.
    states = [model.pub_state(s) for s in episode.belief]
    row["state"] = {k: v for k, v in states[0].items() if all(s[k] == v for s in states)}
    result["observations"].append(row)
    if check_properties:
        bad = [[tr.render_ast(f) for f in model.spec.forbids if domain_tv._eval_a(f, s, None)]
               for s in episode.belief]
        if any(bad):
            row["forbids"] = sorted({f for hits in bad for f in hits})
            return "FORBID_REACHED" if all(bad) else "PROPERTY_UNCERTAIN"
    return None


def summarize(results):
    transitions = set()
    attempts = {}
    for case in results:
        rows = case["observations"]
        for prev, row in zip(rows, rows[1:]):
            a = row["action"]
            counts = attempts.setdefault(a, {"rejected": 0, "applied": 0})
            counts[row["outcome"]] += 1
            if row["outcome"] == "applied" and prev["candidates"] == row["candidates"] == 1:
                transitions.add(json.dumps([prev["state"], a, row["state"]], sort_keys=True))
    return {"requirements": {r["id"]: r["status"] for r in results if r["purpose"] in ("witness", "must_enable")},
            "boundaries": {r["id"]: r["status"] for r in results if r["purpose"] == "boundary"},
            "distinct_confirmed_transitions": len(transitions), "transition_denominator": None,
            "outcomes": attempts, "unmet_cases": [r["id"] for r in results if r["status"] != "PASS"]}


def failure_key(report):
    """Match a specific failure, including which forbidden conditions were observed."""
    v = report.get("violation")
    if report.get("status") != "CONFORMANCE_VIOLATED" or not v or v["episode"] is None:
        raise ValueError("expected a single-episode implementation violation")
    action = v["log"][-1].get("action")
    key = v["reason_code"], action, v["observed"], v["prev_belief_sample"]
    if v["reason_code"] == "FORBID_REACHED":
        row = report["plan"]["results"][v["episode"]]["observations"][-1]
        return (*key, row["forbids"], row["state"])
    return key


def reduce_steps(steps, budget, reproduces):
    """Keep the final trigger. Charge every replay and confirm each accepted deletion twice."""
    calls = 0

    def twice(candidate):
        nonlocal calls
        for _ in range(2):
            calls += 1
            if not reproduces(candidate):
                return False
        return True

    if budget < 2 or not twice(steps):
        return None, calls, "unconfirmed"
    # For long histories try contiguous blocks before the single-step pass.
    # Reserve half the remaining budget for local edits if blocks do not help.
    block = (len(steps) - 1) // 2 if len(steps) >= 16 else 0
    limit = calls + (budget - calls) // 2
    while block > 1 and calls + 2 <= limit:
        i = 0
        while i + block < len(steps) and calls + 2 <= limit:
            candidate = steps[:i] + steps[i + block:]
            if twice(candidate):
                steps = candidate
            else:
                i += block
        block //= 2
    i = 0
    while i < len(steps) - 1 and calls + 2 <= budget:
        candidate = steps[:i] + steps[i+1:]
        if twice(candidate):
            steps = candidate
        else:
            i += 1
    return steps, calls, "budget" if i < len(steps) - 1 else "single deletion pass"
