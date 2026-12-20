"""Find feasible but uncovered pairs and a concrete next scenario."""
import json
from pathlib import Path
import sys

from plan import AXES, HERE, extend, targets


def propose(axes, feasible, tested):
    paths = list(map(tuple, feasible))
    prefix = list(map(tuple, tested))
    if any(len(p) != len(axes) or any(x not in options for x,options in zip(p,axes.values()))
           for p in paths):
        raise ValueError("inconsistent axes")
    # Replays do not add coverage.
    prefix = list(dict.fromkeys(prefix))
    choice = extend(paths, prefix, 1, 2)
    missing = targets(paths, 2) - targets(prefix, 2)
    if not missing:
        return None
    next_case = choice[-1]
    new = targets([next_case], 2) & missing
    labels = list(axes)
    seen = targets(prefix, 1)
    return dict(remaining=len(missing), next=list(next_case), pairs=[
        dict(values={labels[i]: v for i,v in pair},
             seen_separately=all((value,) in seen for value in pair))
        for pair in sorted(new)])


def summary():
    plan = json.loads((HERE/"plan.json").read_bytes())
    results = json.loads((HERE/"results.json").read_bytes())
    known = plan["blinker"]
    initial = known["initial"]
    proposals = []
    # Only propose from gaps. Read outcomes separately, after selection.
    while gap := propose(AXES["blinker"], known["feasible"], initial):
        proposals.append(gap)
        initial = initial + [gap["next"]]
    campaign = plan["pyee"]
    paths = campaign["feasible"]
    diff = {}
    for parent, revision, a, b in results["changes"]:
        before, after = [results["outcomes"][i] for i in (a,b)]
        if before["cases"] != after["cases"]:
            diff[revision] = {
                "resolved_candidates": [i for i, (x,y) in enumerate(zip(before["cases"], after["cases"]))
                                        if x and "execution_error" not in x and not y],
                "unit_before": before["unit"], "unit_after": after["unit"]}
    groups = {}
    for key, group in campaign["groups"].items():
        prefix = [paths[i] for i in group["ids"]]
        gaps = propose(AXES["pyee"], paths, prefix)
        hits = {r: sorted(set(group["ids"]) & set(row["resolved_candidates"])) for r,row in diff.items()}
        groups[key] = dict(covered=group["pairs"], resolved=hits, proposal=gaps)
    return dict(blinker=proposals, pyee_changes=diff, groups=groups)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        report = summary()
    else:
        if len(sys.argv) != 3 or sys.argv[1] not in AXES:
            raise SystemExit("usage: gaps.py [blinker|pyee TESTED.json]")
        name = sys.argv[1]
        campaign = json.loads((HERE/"plan.json").read_bytes())[name]
        report = propose(AXES[name], campaign["feasible"], json.loads(Path(sys.argv[2]).read_bytes()))
    print(json.dumps(report, indent=2))
