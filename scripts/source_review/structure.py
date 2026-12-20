"""Combine the native structural audit with optional concrete Python witnesses."""
import ast
import json
from pathlib import Path
import re
import subprocess

import dsfl_plan as plans
from .python import body_nodes, functions


def audit(args):
    proc = subprocess.run([plans.CLI, "structure", "--domain", args.domain, "--strict", args.spec],
                          text=True, capture_output=True)
    expected = {0: "PASS", 1: "FAIL"}.get(proc.returncode)
    if not expected or f"[structure] Result: {expected}" not in proc.stdout.splitlines():
        raise ValueError(f"structure did not finish: {proc.stderr or proc.stdout}")
    lines = proc.stdout.splitlines()
    repeats = re.findall(r"^  action (.+?): IDEMPOTENT \(stutter:", proc.stdout, re.M)
    pairs = re.findall(r"^  pair \(([^,]+), ([^)]+)\): COMMUTES \(", proc.stdout, re.M)
    return dict(result=expected, summary=[s for s in lines if s.startswith("[structure]")],
                repeatable=repeats, commuting=pairs)


def boundary_sites(fn):
    """Syntactic sites, not a claim that an input reaches them unguarded."""
    params = {p.arg for p in [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]} - {"self", "cls"}
    for node in body_nodes(fn):
        if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
                and node.value.id in params and ast.unparse(node.slice) in ("0", "-1")):
            yield dict(line=node.lineno, parameter=node.value.id, kind="endpoint", review="empty input")
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "isinstance"
              and len(node.args) == 2 and isinstance(node.args[0], ast.Name) and node.args[0].id in params
              and isinstance(node.args[1], ast.Name) and node.args[1].id == "slice"):
            yield dict(line=node.lineno, parameter=node.args[0].id, kind="slice", review="start > stop")
        elif (isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id in params
              and any(isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)) for op in node.ops)):
            yield dict(line=node.lineno, parameter=node.left.id, kind="comparison", review="below, equal, above")


def python_inputs(args, operations):
    tree = ast.parse(plans.runner._read_input(args.source))
    symbols = {}
    definitions = dict(functions(tree))
    for symbol, fn in definitions.items():
        first = min([fn.lineno] + [d.lineno for d in fn.decorator_list])
        symbols[first] = symbol
    for op in operations:
        sites = list(boundary_sites(definitions[op["symbol"]]))
        if sites:
            op["boundary_sites"] = sites
        method = op["symbol"].split(".")[-1]
        if method in ("__setitem__", "__getitem__", "__delitem__"):
            op["review_inputs"] = ["negative index", "empty slice", "start > stop", "non-unit stride"]
        elif method in ("extend", "update"):
            op["review_inputs"] = ["empty iterable", "duplicate elements", "self alias"]
    return symbols


def paths_for(model, audit):
    """One reachable prefix per enabled action and per jointly executable law."""
    cf = plans.cf
    names = model.to_internal
    if len(names) > 16 or any(role != "input" for role in model.roles.values()):
        raise ValueError("probes require at most 16 input actions and no environment actions")
    states = model.all_states(1024)
    if states is None:
        raise ValueError("probe model exceeds 1024 state assignments")
    queue = [(s, ()) for s in states if all(cf.domain_tv._eval_a(i, s, None) for i in model.spec.inits)]
    if len(queue) != 1:
        raise ValueError("probes require one initial state")
    seen = {cf._key(queue[0][0], model.names)}
    paths, laws = {}, {}

    def add(path):
        if len(path) > cf.MAX_DEPTH or len(paths) >= cf.MAX_EPISODES:
            raise ValueError("probe paths exceed plan limits")
        return paths.setdefault(path, len(paths))

    targets = [(a, a) for a in audit["repeatable"]] + audit["commuting"]
    if any(a not in names or b not in names for a, b in targets):
        raise ValueError("structure and conformance action names differ")
    first = set()
    for state, prefix in queue:
        enabled = {}
        for label, act in names.items():
            successors = model.successors(act, state)
            if len(successors) > 1:
                raise ValueError("probes require deterministic actions")
            if not successors:
                continue
            nxt = enabled[label] = successors[0]
            key = cf._key(nxt, model.names)
            path = prefix + (label,)
            if label not in first:
                add(path)
                first.add(label)
            if key not in seen:
                seen.add(key)
                queue.append((nxt, path))
        for a, b in targets:
            if (a, b) in laws or a not in enabled or b not in enabled:
                continue
            if not (model.successors(names[b], enabled[a]) and model.successors(names[a], enabled[b])):
                continue
            left = prefix + ((a,) if a == b else (a, b))
            right = prefix + ((a, a) if a == b else (b, a))
            laws[a, b] = (add(left), add(right))
    if not paths:
        raise ValueError("no executable probes")
    return list(paths), laws, [pair for pair in targets if pair not in laws]


def collect(args, symbols, paths, paired=False):
    req = dict(driver=str(args.driver.resolve()), source=str(args.source.resolve()),
               symbols=symbols, paths=paths, watch=args.watch_sequence, paired=paired)

    def replay():
        try:
            proc = subprocess.run([args.probe_python, "-B", Path(__file__).with_name("probe.py")],
                                  input=json.dumps(req), text=True, capture_output=True, timeout=30)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("driver probe timeout") from exc
        if proc.returncode:
            raise ValueError(f"driver probe failed: {proc.stderr[-800:]}")
        return json.loads(proc.stdout)

    traces = replay()
    if traces != replay():
        raise ValueError("driver probe results differ between runs")
    return traces


def run(args, model, audit, symbols, operations, inputs):
    paths, laws, skipped = paths_for(model, audit)
    traces = collect(args, symbols, paths)
    calls = {}
    rejected, gaps = [], []
    for i, trace in enumerate(traces):
        for event in trace[1:]:
            calls.setdefault(event["action"], set()).update(event["calls"])
            if event["outcome"] != "applied":
                rejected.append(i)
    for (a, b), (left, right) in laws.items():
        if left in rejected or right in rejected:
            continue
        x, y = traces[left], traces[right]
        common = len(x) - (1 if a == b else 2)
        if x[:common] != y[:common]:
            raise ValueError("driver reset or shared prefix differs")
        if x[-1]["state"] != y[-1]["state"]:
            gaps.append(dict(law="idempotence" if a == b else "commutativity",
                             actions=[a, b], cases=[left, right],
                             review="check whether the differing state belongs in the model"))
    for op in operations:
        via = sorted(a for a, targets in calls.items() if op["symbol"] in targets)
        if via:
            op["observed_via"] = via
        if "missing_action" not in op:
            observed = calls.get(op["action"])
            op["dispatch"] = ("not_exercised" if observed is None else
                              "observed" if op["symbol"] in observed else "not_observed")
            op["observed_inputs"] = sorted({shape for trace in traces for event in trace[1:]
                                            if event["action"] == op["action"]
                                            for shape in event["calls"].get(op["symbol"], [])})
            missing = []
            for site in op.get("boundary_sites", []):
                expected = {"endpoint": "empty", "slice": "start > stop"}.get(site["kind"])
                if expected:
                    missing.extend(unseen_inputs(traces, op, site["parameter"], expected))
            if op["symbol"].split(".")[-1] in ("extend", "update"):
                missing.extend(unseen_inputs(traces, op, None, "empty"))
            if missing:
                op["input_gaps"] = missing
    cases = [dict(id=f"structure/{i}", purpose="strict_probe", steps=[dict(action=a) for a in path])
             for i, path in enumerate(paths)]
    plan = dict(schema=plans.tp.SCHEMA, domain=args.domain, inputs=inputs, cases=cases, check_properties=True)
    return dict(plan=plan, traces=traces, rejected=rejected, differences=gaps,
                compared=len(laws)-sum(i in rejected or j in rejected for i, j in laws.values()),
                no_path=skipped, calls={a: sorted(s) for a, s in calls.items()})


def unseen_inputs(traces, op, parameter, expected):
    """Report gaps per sampled pre-state, retaining the call and argument identity."""
    grouped = {}
    for i, trace in enumerate(traces):
        for j, (before, event) in enumerate(zip(trace, trace[1:])):
            if event["action"] != op["action"] or event["outcome"] != "applied":
                continue
            for call in event["ordered"]:
                if call["api"] != op["symbol"]:
                    continue
                state = before.get("state", before)
                for name, shapes in call["inputs"].items():
                    if parameter is not None and name != parameter:
                        continue
                    if parameter is None and not {"empty", "nonempty"}.intersection(shapes):
                        continue
                    key = (name, state["snapshot"], state.get("sequence"))
                    row = grouped.setdefault(key, dict(parameter=name, before=state, case=i, step=j+1,
                                                        missing=expected, seen=False))
                    row["seen"] |= expected in shapes
    return [row for row in grouped.values() if not row.pop("seen")]
