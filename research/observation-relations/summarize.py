"""Keep the frozen comparison separate from the post-hoc positional question."""
import json
from pathlib import Path
import sys


def positions(rows):
    # Compare order within one state. No assumption about order across mutations.
    conflicts = {}
    for index, row in enumerate(rows):
        for step, trace in enumerate(row["trace"], 1):
            keys, values = trace["held_keys"], trace["held_values"]
            items = trace["forward"]
            if not all(isinstance(x, list) for x in (keys, values, items)):
                raise ValueError("missing observation")
            if [[k, v] for k, v in zip(keys, values, strict=True)] != items:
                conflicts[index] = step
                break
    return conflicts


def summarize(runs):
    if len(runs) != 2 or any(run["exit"] for run in runs):
        raise ValueError("probe not evaluable")
    rows = runs[0]["rows"]
    if rows != runs[1]["rows"] or len(rows) != 12 or any(len(r["trace"]) != 3 for r in rows):
        raise ValueError("incomplete or unstable replay")
    return {"base": [i for i, r in enumerate(rows) if r["base"]],
            "combined": [i for i, r in enumerate(rows) if r["base"] or r["extra"]],
            "posthoc_first_step": positions(rows)}


def compare(data):
    summary = {}
    for fix, pair in data["pairs"].items():
        item = summary[fix] = {}
        for side in ("parent", "fix"):
            samples = pair[side]
            item[side] = summarize(samples["probes"])
            item[side]["regression_exit"] = [r["exit"] for r in samples["regression"]]
            for group in ("probes", "regression"):
                item[side][group + "_seconds"] = round(sum(r["seconds"] for r in samples[group]), 3)
    return {"mode": data["mode"], "pairs": summary}


if __name__ == "__main__":
    print(json.dumps(compare(json.loads(Path(sys.argv[1]).read_text())), indent=2))
