"""Select complete histories without loading either library."""
import json
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "interactions"))
from search import CLI, histories, overlaps


def plan(target):
    terminal, flags, variants = {
        "cache": ("txn.ended", ("entry.large", "txn.aborted"),
                  ("replace", "delete", "pop", "evict")),
        "retry": ("policy.ended", ("call.explicit", "policy.expired"),
                  ("fixed_raise", "linear_return", "fixed_return", "linear_raise")),
    }[target]
    output = subprocess.check_output(
        [CLI, "compose", "--json", "--graph", "search.toml"], cwd=HERE / target, timeout=45)
    model = json.loads(output)["model"]
    if model["status"] != "Complete":
        raise ValueError(model["status"])
    paths, cutoff = histories(model["graph"], 4)
    complete = {p: s for p, s in paths.items() if s[terminal]}
    arms = {"base": [], "extra": [], "pairs": overlaps(complete, flags)[flags]}
    for path, state in complete.items():
        if sum(state[k] for k in flags) == 1:
            first_half = path[2] in variants[:2]
            arm = "base" if first_half == state[flags[0]] else "extra"
            arms[arm].append(path)
    if cutoff or len(complete) != 16 or any(
        len(paths) != 4 or {p[2] for p in paths} != set(variants)
        for paths in arms.values()
    ):
        raise ValueError("unexpected terminal coverage")
    return {arm: sorted(paths) for arm, paths in arms.items()}


if __name__ == "__main__":
    print(json.dumps(plan(sys.argv[1]), indent=2))
