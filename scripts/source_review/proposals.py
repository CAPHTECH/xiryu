"""Bounded protocol review candidates. Never replace user inputs."""
import argparse
import json
from pathlib import Path
import re
import shlex
import subprocess
import tomllib

import dsfl_plan as plans
from . import structure


def write(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    return path


def parity_effects(probe, actions):
    """Prefer a single measured bit when all observed updates agree."""
    table = {a: {} for a in actions}
    for trace in probe["traces"]:
        previous = trace[0].get("length")
        if previous is None or previous % 2:
            return None
        for event in trace[1:]:
            if event["outcome"] != "applied":
                continue
            current = event["state"]["length"]
            row = table[event["action"]]
            if row.setdefault(previous % 2, current % 2) != current % 2:
                return None
            previous = current
    effects = {}
    for name, row in table.items():
        if not row:
            return None
        if len(set(row.values())) == 1:
            effects[name] = "odd" if next(iter(row.values())) else "even"
        else:
            effects[name] = "toggle" if row[0] else "keep"
    return effects


def rule_for(probe, gap, watch, effects):
    paths, states = [], []
    for index in gap["cases"]:
        trace = probe["traces"][index]
        paths.append([s["action"] for s in trace[1:]])
        states.append(trace[-1]["state"])
    x, y = states
    if effects and x["length"] % 2 != y["length"] % 2:
        field = "review_odd_length"
        extra = dict(kind="parity", effects=effects)
    elif x.get("length") != y.get("length"):
        minimum = min(x["length"], y["length"]) + 1
        field = f"review_length_ge_{minimum}"
        extra = dict(kind="length", minimum=minimum, positive=int(y["length"] > x["length"]))
    else:
        kind = "sequence" if x.get("sequence") != y.get("sequence") else "snapshot"
        field = "review_" + kind + "_matches"
        extra = dict(kind=kind, equals=x[kind], positive=0)
    return dict(field=field, paths=paths, watch=watch, **extra)


def extend(text, rule, actions):
    """Add one parity bit or track proper prefixes starting only at reset."""
    path = [] if rule["kind"] == "parity" else rule["paths"][rule["positive"]]
    flags = [f"review_prefix_{i}" for i in range(len(path))]
    if flags:
        flags[0] = "review_started"
    field = rule["field"]
    result, seen = [], set()
    initialized = False
    for line in text.splitlines():
        code = line.partition("#")[0].strip()
        if not code or code.split()[0] in ("mode", "steps", "flags", "var", "invariant", "never"):
            result.append(line)
        elif code.startswith("init ") and not initialized:
            initialized = True
            result.append("flags " + ", ".join(flags + [field]))
            initial = ["not " + f for f in flags + [field]]
            result.append("init (" + code[5:] + ") and " + " and ".join(initial))
        else:
            match = re.fullmatch(r"action\s+(\w+)\s*:\s*(.+?)\s*=>\s*(.+)", code)
            if not match:
                raise ValueError("expected a simple protocol with one init and one statement per line")
            name, guard, effect = match.groups()
            seen.add(name)
            terms = [f"({effect})"]
            if flags:
                terms.append("next." + flags[0])
            else:
                terms.append({"toggle": f"(next.{field} <-> not {field})",
                              "keep": f"(next.{field} <-> {field})",
                              "odd": f"next.{field}", "even": f"not next.{field}"}[rule["effects"][name]])
            for label, previous, target in zip(path, flags, flags[1:] + [field]):
                if previous == flags[0]:
                    previous = "not " + previous
                terms.append(f"(next.{target} <-> {previous})" if name == label else f"not next.{target}")
            result.append(f"action {name}: {guard} => " + " and ".join(terms))
    if not initialized or seen != set(actions):
        raise ValueError("expected one init and explicit protocol actions")
    return "\n".join(result) + "\n", flags


def projection(obs, flags, field):
    data = tomllib.loads(obs)
    if set(data) - {"schema", "map", "ignore", "hidden"} or not all(
            isinstance(v, str) for v in data.get("map", {}).values()):
        raise ValueError("proposals require a flat observation map")
    data["hidden"] = data.get("hidden", []) + flags
    mapping = data.pop("map", {})
    mapping[field] = "$." + field
    lines = [f"{key} = {json.dumps(value)}" for key, value in data.items()]
    lines.append("[map]")
    lines.extend(f"{json.dumps(key)} = {json.dumps(value)}" for key, value in mapping.items())
    return "\n".join(lines) + "\n"


def replay(args, plan, cmd):
    try:
        proc = subprocess.run([plans.CLI, "conformance", "--domain", args.domain, args.spec, args.obs,
                               "--plan", plan, "--cmd", cmd, "--check-properties", "--json"],
                              capture_output=True, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("proposal replay timeout") from exc
    if proc.returncode not in (0, 1):
        raise ValueError("proposal replay error: " + proc.stderr.decode(errors="replace")[-500:])
    doc = json.loads(proc.stdout)
    if proc.returncode != 0 or doc["status"] != "CONFORMS":
        from dsfl_diagnose import evidence
        write(plan.with_suffix(".failure.json"), doc)
        failure = evidence(doc)
        raise ValueError(f"{failure.get('reason', doc['status'])} in {failure.get('case', '?')} "
                         f"step {failure.get('step', '?')}: " + " -> ".join(failure.get("actions", [])))
    return doc["status"]


def generate(trial):
    try:
        plan = plans.generate(trial)
    except SystemExit as exc:
        raise ValueError("could not establish the supplied or generated requirements") from exc
    plan["check_properties"] = True
    return plan


def command(args, witness):
    return shlex.join([args.probe_python, "-B", str(Path(__file__).with_name("witness.py")),
                       str(witness), str(args.driver)])


def check_model(args, folder):
    try:
        proc = subprocess.run([plans.CLI, "check", "--domain", args.domain, args.spec, "--json"],
                              capture_output=True, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("model check timeout") from exc
    if not proc.stdout:
        raise ValueError(proc.stderr.decode(errors="replace")[:300])
    doc = json.loads(proc.stdout)
    write(folder/"check.json", doc)
    if (proc.returncode or doc.get("schema") != "xiryu-domain-check/v1"
            or doc.get("exit_code") != 0 or not doc.get("results")):
        raise ValueError("model check failed, see check.json")
    return doc["results"][0]["status"]


def candidate(args, folder, report, rule, actions, text, obs, requirements):
    probe = report["probe"]
    spec, flags = extend(text, rule, actions)
    trial = argparse.Namespace(domain=args.domain, spec=folder/"model.dsl", obs=folder/"obs.toml",
                               req=folder/"required.txt", boundaries=None)
    trial.spec.write_text(spec, encoding="utf-8")
    trial.obs.write_text(projection(obs, flags, rule["field"]), encoding="utf-8")
    extra = [f"capability review_path_{i}: " + " -> ".join(path) for i, path in enumerate(rule["paths"])]
    trial.req.write_text(requirements + "\n".join(extra) + "\n", encoding="utf-8")
    audit = structure.audit(trial)
    write(folder/"structure.json", audit)
    checked = check_model(trial, folder)
    plan = generate(trial)
    path = write(folder/"plan.json", plan)
    witness = write(folder/"rule.json", rule)
    cmd = command(args, witness)
    result = replay(trial, path, cmd)
    original = write(folder/"probes.json", dict(probe["plan"], inputs=plan["inputs"]))
    probes = replay(trial, original, cmd)
    return dict(directory=folder.name, field=rule["field"], kind=rule["kind"], evidence=rule["evidence"],
                structure=audit["result"], check=checked, replay=result, probes=probes, command=cmd, status="review")


def drafts(operations):
    rows = []
    for op in operations:
        if op.get("dispatch") == "observed" and op.get("input_gaps"):
            for gap in op["input_gaps"]:
                rows.append(dict(symbol=op["symbol"], finding="input_not_sampled", boundary=gap["missing"],
                                 status="needs_contract_and_driver", evidence=gap))
            continue
        if "missing_action" not in op and op.get("dispatch") not in ("not_observed", "not_exercised"):
            continue
        sites = op.get("boundary_sites", [])
        hints = op.get("review_inputs", [])
        if not sites and not hints:
            continue
        index = len(rows) + 1
        kind = op["symbol"].split(".")[-1]
        if kind in ("__setitem__", "__getitem__", "__delitem__"):
            boundary = "reversed_bounds"
        elif kind in ("extend", "update"):
            boundary = "empty_iterable"
        else:
            boundary = sites[0]["kind"]
        action = f"review_op_{index}_" + re.sub("[^a-zA-Z0-9_]", "_", op["symbol"]) + "_" + boundary
        field = f"review_called_{index}"
        rows.append(dict(symbol=op["symbol"], action=action, sites=sites, inputs=hints, boundary=boundary,
                         finding=op.get("dispatch", "missing_action"),
                         status="needs_contract_and_driver",
                         declaration=f"var {field}", initial=f"not {field}",
                         operation=f"action {action}: not {field} => next.{field}",
                         requirement=f"must_enable review_accept_{index}: {action} when not {field}"))
    return rows


def proposals(args, report, model, text, obs):
    requirements = plans.runner._read_input(args.req) if args.req else ""
    if requirements:
        requirements = requirements.rstrip() + "\n"
    reserved = r"\breview_(?:odd_length|started|prefix_\d+|length_ge_\d+|(?:sequence|snapshot)_matches|path_\d+)\b"
    if any(re.search(reserved, s) for s in (text, obs, requirements)):
        raise ValueError("generated name already used in the model, observations or requirements")
    out = args.propose
    if args.project and out.resolve().is_relative_to(args.project.resolve()):
        raise ValueError("--propose must be outside --project")
    out.mkdir()
    write(out/"source.json", report)
    probe = report["probe"]
    cmd = command(args, write(out/"original.json", {}))
    write(out/"structure.json", report["structure"])
    baseline = dict(structure=report["structure"]["result"], command=cmd, check=check_model(args, out))
    baseline["probes"] = replay(args, write(out/"probes.json", probe["plan"]), cmd)
    if args.req:
        trial = argparse.Namespace(**vars(args), boundaries=None)
        baseline["requirements"] = replay(args, write(out/"plan.json", generate(trial)), cmd)
    effects = parity_effects(probe, model.to_internal)
    rules = []
    for gap in probe["differences"][:8]:
        rule = rule_for(probe, gap, args.watch_sequence, effects)
        if rule["kind"] == "parity" and rules and rules[0]["kind"] == "parity":
            rules[0]["paths"].extend(rule["paths"])
            rules[0]["evidence"].append(gap)
        else:
            rule["evidence"] = [gap]
            if rule["kind"] == "parity":
                rules.insert(0, rule)
            else:
                rules.append(rule)
    rows = []
    for i, rule in enumerate(rules, 1):
        folder = out / f"candidate-{i}"
        folder.mkdir()
        try:
            rows.append(candidate(args, folder, report, rule, model.to_internal, text, obs, requirements))
        except (ValueError, plans.runner.XiryuError) as exc:
            rows.append(dict(directory=folder.name, field=rule["field"], kind=rule["kind"],
                             status="unconfirmed", reason=str(exc), evidence=rule["evidence"]))
    result = dict(baseline=baseline, candidates=rows, drafts=drafts(report["operations"]),
                  truncated=len(probe["differences"]) > 8,
                  scope="Review only. Fit and replay use the same observations. Drafts have no driver binding.")
    return result, requirements
