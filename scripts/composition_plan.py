"""Compile a complete deterministic product into a replayable protocol fixture."""
import json
import re
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import bmc_compiler as bc
import conformance as cf
import domain_tv
import test_plan as tp


def identifier(name):
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name) or "__" in name:
        raise ValueError(f"unsupported protocol identifier {name!r}")
    return name


def flatten(graph):
    if len(graph["initial"]) != 1:
        raise ValueError("a fixed plan needs a unique reset state")
    fields = {key: identifier(key.replace(".", "_")) for key in graph["initial"][0]}
    actions = {tuple(group): identifier("_and_".join(op.replace(".", "_") for op in group))
               for group in graph["groups"]}
    names = [*fields.values(), *actions.values()]
    if len(set(names)) != len(names) or not fields:
        raise ValueError("empty or colliding protocol names")

    def state(raw):
        return tuple(raw[key] for key in fields)

    start = state(graph["initial"][0])
    edges = {}
    for row in graph["edges"]:
        key = state(row["from"]), actions[tuple(row["actions"])]
        target = state(row["to"])
        if key in edges and edges[key] != target:
            raise ValueError("a fixed plan needs deterministic transitions")
        edges[key] = target
    return fields, actions, start, edges


def protocol(fields, actions, start, edges, domains):
    lines = ["mode bmc", "steps 1"]
    for i, (key, name) in enumerate(fields.items()):
        if type(start[i]) is bool:
            lines.append(f"var {name}")
        elif type(start[i]) is int:
            lines.append(f"int {name} {min(domains[key])}..{max(domains[key])}")
        else:
            lines.append(f"enum {name} = " + " | ".join(map(identifier, domains[key])))

    def condition(state, prefix="", written=None):
        parts = []
        for key, value in zip(fields.values(), state, strict=True):
            if written is not None and key not in written:
                continue
            name = prefix + key
            if type(value) is bool:
                parts.append(name if value else f"not {name}")
            else:
                parts.append(f"{name} == {value}")
        return "(" + " and ".join(parts) + ")" if parts else "true"

    lines.append("init " + condition(start))
    for action in actions.values():
        # Frame a field only if it is unchanged on every edge of this action.
        transitions = [(src, dst) for (src, op), dst in edges.items() if op == action]
        written = {name for i, name in enumerate(fields.values())
                   if any(src[i] != dst[i] for src, dst in transitions)}
        pairs = [(condition(src), condition(dst, "next.", written)) for src, dst in transitions]
        guard = " or ".join(src for src, _ in pairs) or "false"
        effect = " or ".join(f"({src} and {dst})" for src, dst in pairs) or "true"
        lines.append(f"action {action}: {guard} => {effect}")
    lines.append("forbid false")
    obs = ['schema = "xiryu-obs/v1"', '[map]', *(f'{name} = "$.{name}"' for name in fields.values())]
    return "\n".join(lines) + "\n", "\n".join(obs) + "\n"


def only_start(model):
    """The initial state of a generated protocol, whose init fixes every field."""
    state, todo = {}, list(model.spec.inits)
    while todo:
        node = todo.pop()
        if isinstance(node, bc.AndNode):
            todo.extend(node.items)
        elif isinstance(node, bc.LitNode) and not node.is_next and (node.positive or node.atom[1] is None):
            name, value = node.atom
            state.setdefault(name, node.positive if value is None else value)
        else:
            raise ValueError("the generated init does not fix every field")
    legal = set(state) == set(model.names) and model.rules_hold(state)
    if not legal or not all(domain_tv._eval_a(x, state, None) for x in model.spec.inits):
        raise ValueError("the generated init has no unique state")
    return state


def checked_cases(model, fields, actions, start, edges):
    # Check the parsed protocol independently, including disabled state/action pairs.
    def key(state):
        public = model.pub_state(state)
        return tuple(public[k] for k in fields.values())

    initial = only_start(model)
    replay = cf._Model(model.spec, model.obs, model.roles, naming=model.naming)
    if key(initial) != start:
        raise ValueError("generated protocol reset mismatch")
    queue = [(initial, [], 0)]
    seen = {start}
    cases = []
    for i, (s, prefix, prefix_cost) in enumerate(queue):
        for action in actions.values():
            if len(cases) >= cf.MAX_EPISODES or len(prefix) >= cf.MAX_DEPTH:
                raise ValueError("product exceeds plan limits")
            dst = edges.get((key(s), action))
            internal = model.to_internal[action]
            successors = model.successors(internal, s)
            if [key(n) for n in successors] != ([] if dst is None else [dst]):
                raise ValueError(f"generated transition mismatch for {action}")
            # Mirror serial conformance on a correct, fully observed target.
            # Each fresh case pays for its entire path, even on cache hits.
            remaining = replay.budget[0]
            try:
                replay._tick(prefix_cost)
                enabled = replay.can_fire(internal, s)
                if enabled != bool(successors) or (enabled and not replay.step_ok(internal, s, successors[0])):
                    raise ValueError(f"generated replay mismatch for {action}")
            except cf._BudgetExceeded as exc:
                raise ValueError(f"plan replay at product/{i}/{action}: {exc}") from exc
            steps = prefix + [{"action": action}]
            cases.append(dict(id=f"product/{i}/{action}", purpose="strict_probe", steps=steps))
            if dst is not None and dst not in seen:
                seen.add(dst)
                queue.append((successors[0], steps, remaining - replay.budget[0]))
    if seen != {start, *edges.values()}:
        raise ValueError("unreachable exported states")
    return cases


def generate(cli, args, load_model):
    if not args.out or any(x is not None for x in (args.domain, args.req, args.spec, args.obs, args.boundaries)):
        raise ValueError("use generate --compose MODEL --out NEW_DIRECTORY")
    command = [cli, "compose", "--json", "--graph"]
    for flag, value in (("--depth", args.depth), ("--max-tuples", args.max_tuples)):
        if value is not None:
            command.extend([flag, str(value)])
    proc = subprocess.run([*command, "--", args.compose], stdout=subprocess.PIPE)
    if proc.returncode:
        if proc.stdout:
            print(proc.stdout.decode(), end="")
        return proc.returncode
    doc = json.loads(proc.stdout)
    if doc["schema"] != "xiryu-compose/v1" or doc["result"] != "SAFE" or not doc["model"]["safe"]:
        raise ValueError("expected complete SAFE product")
    graph = doc["model"]["graph"]
    fields, actions, start, edges = flatten(graph)
    spec, obs = protocol(fields, actions, start, edges, graph["domains"])
    with tempfile.TemporaryDirectory() as td:
        config = SimpleNamespace(domain="protocol", spec=Path(td)/"model.dsl", obs=Path(td)/"obs.toml")
        config.spec.write_text(spec, encoding="utf8")
        config.obs.write_text(obs, encoding="utf8")
        model, identity = load_model(config)
        cases = checked_cases(model, fields, actions, start, edges)
        plan = dict(schema=tp.SCHEMA, domain="protocol", inputs=identity, cases=cases)
        path = Path(td)/"plan.json"
        path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf8")
        tp.read(path, "protocol", model.to_internal, identity, (cf.MAX_EPISODES, cf.MAX_DEPTH))
        mapping = {"fields": fields, "actions": {v: list(k) for k, v in actions.items()}}
        args.out.mkdir()
        for file in (config.spec, config.obs, path):
            (args.out/file.name).write_bytes(file.read_bytes())
        (args.out/"mapping.json").write_text(json.dumps(mapping, indent=2) + "\n", encoding="utf8")
    print(json.dumps({"states": doc["model"]["states"], "edges": len(edges), "cases": len(cases)}))
    return 0
