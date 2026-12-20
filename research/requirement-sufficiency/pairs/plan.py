"""Generate feasible interaction coverage targets, not business obligations."""
from itertools import combinations, product
import json
from pathlib import Path
import random
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from probe import run

AXES = {
    "blinker": {"scope": ["temporary", "muted"], "exit": ["normal", "exception", "abort"]},
    "pyee": {"event": ["ordinary", "empty", "error_event"], "listener": ["persistent", "once"],
             "removal": ["keep", "remove_one", "remove_event", "remove_all"],
             "callback": ["normal", "throwing"]},
}


def feasible(name):
    model = HERE/f"{name}.dsl"
    if run("check", model)["status"] != "VERIFIED":
        raise ValueError("unsafe campaign model")
    suffix = ("emit",) if name == "blinker" else ()
    candidates = {"c"+str(i): path for i, path in enumerate(product(*AXES[name].values()))}
    with tempfile.TemporaryDirectory() as tmp:
        req = Path(tmp)/"paths.txt"
        req.write_text("".join(f"capability {key}: {' -> '.join(path + suffix)}\n"
                               for key, path in candidates.items()))
        checks = run("capability", model, "--req", req)["checks"]
    if {c["name"] for c in checks} != candidates.keys() or len(checks) != len(candidates):
        raise ValueError("incomplete assessment")
    accepted, rejected = [], []
    for row in checks:
        path = candidates[row["name"]]
        if row["status"] == "SATISFIED":
            if tuple(w["action"] for w in row["witness"][1:]) != path + suffix:
                raise ValueError("different witness")
            accepted.append(path)
        elif row["status"] == "UNSATISFIED":
            rejected.append(path)
        else:
            raise ValueError(row["status"])
    return accepted, rejected


def targets(paths, strength):
    return {pair for path in paths for pair in combinations(enumerate(path), strength)}


def extend(paths, prefix, budget, strength):
    if not set(prefix) <= set(paths) or len(set(prefix)) != len(prefix):
        raise ValueError("invalid initial evidence")
    selected = list(prefix)
    covered = targets(selected, strength)
    for _ in range(budget):
        options = [p for p in paths if p not in selected]
        if not options:
            break
        choice = max(options, key=lambda p: len(targets([p], strength) - covered))
        covered.update(targets([choice], strength))
        selected.append(choice)
    return selected


def report(name):
    paths, excluded = feasible(name)
    singles, pairs = targets(paths, 1), targets(paths, 2)
    result = dict(feasible=paths, excluded=excluded, singles=len(singles), pairs=len(pairs))
    if name == "blinker":
        # Third path is an added control so every individual value is represented.
        prefix = [("temporary","normal"), ("muted","exception"), ("muted","abort")]
        result["initial"] = prefix
        result["missing"] = extend(paths, prefix, len(paths), 2)[len(prefix):]
        return result
    groups = {}
    for seed in (7, 19, 31):
        order = paths.copy()
        random.Random(seed).shuffle(order)
        for strength in (0, 1, 2):
            chosen = extend(order, [], 12, strength)
            groups[f"{seed}-{strength}"] = dict(
                ids=[paths.index(p) for p in chosen], singles=len(targets(chosen, 1)),
                pairs=len(targets(chosen, 2)))
    result["groups"] = groups
    return result


if __name__ == "__main__":
    print(json.dumps({name: report(name) for name in AXES}, indent=2))
