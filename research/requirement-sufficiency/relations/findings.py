"""Report the shortest saved witness per relation and mode for manual review."""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(name):
    return json.loads((HERE / name).read_bytes())


def candidates(history):
    plan = load("plan.json")
    rules = {row[1]: row for row in load("relations.json")}
    for parent, rev, before, after in history["changes"]:
        if any(history["units"][i]["issues"] for i in (before[1], after[1])):
            continue
        old, new = [history["trials"][i] for i in (before[0], after[0])]
        groups = {}
        for idx, differences in old.items():
            case = plan[int(idx)]
            if "base" in differences or "base" in new.get(idx, {}):
                continue
            for name, diff in differences.items():
                if "error" in diff or name in new.get(idx, {}):
                    continue
                groups.setdefault((name, case["mode"]), []).append(idx)
        for (name, mode), ids in groups.items():
            i = min(ids, key=lambda k: (len(plan[int(k)]["items"]), int(k)))
            _, _, left, right, source, *_ = rules[name]
            yield dict(parent=parent, change=rev, relation=name, mode=mode,
                       inputs=len(ids), example=plan[int(i)]["items"], source=source,
                       endpoints=[left, right], observed=old[i][name])


if __name__ == "__main__":
    for candidate in candidates(load("results.json")):
        print(json.dumps(candidate))
