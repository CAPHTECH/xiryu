"""Construct short paired continuations using a finite deterministic workflow."""
from collections import deque
import json
from pathlib import Path
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from discover import plan_adequacy
from probe import run

CONFIG = {
    "listener": {
        "slots": ["original","replacement"], "effects": ["delivered"],
        "extend": ["subscribe","notify"], "pairs": [["bind nested","bind sequential"]]
    },
    "cache": {
        "slots": ["a","b","c"], "effects": ["a","b","c"],
        "extend": ["add_a","add_b","put_a","put_b","put_c"],
        "pairs": [
            ["lease_a tick", ""], ["lease_b tick", ""],
            ["put_a lease_b tick","put_a"], ["put_b lease_a tick","put_b"],
            ["lease_a put_b tick","put_b"], ["lease_b put_a tick","put_a"],
            ["lease_a lease_b tick",""], ["lease_a drop_a",""],
            ["lease_b flush",""], ["put_a put_b drop_b","put_a"],
            ["lease_a put_a tick","put_a"], ["lease_b put_b tick","put_b"]
        ]
    }
}


def successors(graph, origin, path):
    for action in path:
        dest = graph[origin].get(action, ())
        if len(dest) != 1:
            raise ValueError(f"unavailable or ambiguous action {action}")
        origin, = dest
    return origin


def project(state, fields):
    return {k: json.loads(state)[k] for k in fields}


def occupied(state, config):
    return sum(project(state, config["slots"]).values())


def continuations(graph, source, config, depth):
    """Preserve action aliases. Effects are full expected projections at the endpoint."""
    baseline = project(source, config["effects"])
    queue = deque([(source, [])])
    while queue:
        state, path = queue.popleft()
        if len(path) >= depth:
            continue
        for action in config["extend"]:
            if action not in graph[state]:
                continue
            target = successors(graph, state, [action])
            extension = path + [action]
            observed = project(target, config["effects"])
            if occupied(target,config) > occupied(source,config) and observed != baseline:
                yield extension, observed
            elif target != state:
                queue.append((target, extension))


def compile_campaign(name, config):
    model = HERE/f"{name}.dsl"
    if run("check", model)["status"] != "VERIFIED":
        raise ValueError("invalid baseline")
    cf = plan_adequacy.cf
    spec, _, naming, roles, _ = cf.load_declarative_conformance_spec(model.read_text(), "workflow")
    explored, reason = plan_adequacy.explore(cf._Model(spec, None, roles, naming))
    if not explored:
        raise ValueError(reason)
    paths, graph = explored
    start, = [k for k,p in paths.items() if not p]
    seeds, candidates, checks = {}, {}, {}
    for i, pair in enumerate(config["pairs"]):
        source, control = (path.split() for path in pair)
        state = successors(graph, start, source)
        if source == control or successors(graph,start,control) != state:
            raise ValueError("need different paths to the same full model state")
        key = f"s{i}"
        seeds[key] = dict(paths=[source,control], slots=occupied(state,config),
                          expected=project(state,config["effects"]))
        for suffix, expected in continuations(graph,state,config,2):
            label = f"c{len(candidates)}"
            candidates[label] = dict(seed=key,suffix=suffix,expected=expected)
            for side, prefix in enumerate([source,control]):
                checks[f"{label}_{side}"] = prefix + suffix
    if not checks:
        raise ValueError("no executable extensions")
    with tempfile.TemporaryDirectory() as tmp:
        req = Path(tmp)/"req.txt"
        req.write_text("".join(f"capability {k}: {' -> '.join(v)}\n" for k,v in checks.items()))
        doc = run("capability",model,"--req",req)
    if doc["status"] != "SATISFIED" or {r["name"] for r in doc["checks"]} != checks.keys():
        raise ValueError("incomplete replay")
    for row in doc["checks"]:
        path = checks[row["name"]]
        if [w["action"] for w in row["witness"][1:]] != path:
            raise ValueError("witness disagreement")
        state = row["witness"][-1]["state"]
        expected = candidates[row["name"].split("_")[0]]["expected"]
        if any(state[k] != v for k,v in expected.items()):
            raise ValueError("native effect disagreement")
    return dict(seeds=seeds, candidates=candidates)


if __name__ == "__main__":
    print(json.dumps({k:compile_campaign(k,v) for k,v in CONFIG.items()},indent=2))
