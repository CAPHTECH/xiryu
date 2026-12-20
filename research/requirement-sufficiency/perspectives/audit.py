"""Summarize raw evidence. Never promote an exception or a passing change to a bug verdict."""
import json
from pathlib import Path
from hashlib import sha256
from collections import Counter

HERE = Path(__file__).resolve().parent


def load(name):
    return json.loads((HERE/name).read_bytes())


def summarize():
    for line in (HERE/"freeze.sha256").read_text().splitlines():
        digest, name = line.split()
        if sha256((HERE/name).read_bytes()).hexdigest() != digest:
            raise ValueError(name)
    diag = load("diagnosis.json")
    data = load("results.json")
    cases = load("cases.json")
    if set(cases) != set(diag) or any(set(x["cases"]) != set(cases) for x in data["outcomes"]):
        raise ValueError("missing case")
    changes = {}
    for _, rev, a, b in data["changes"]:
        before, after = [data["outcomes"][i] for i in (a,b)]
        diff = {k: [before["cases"][k], after["cases"][k]] for k in cases
                if before["cases"][k] != after["cases"][k]}
        if diff:
            changes[rev[:7]] = diff
    groups = {}
    for name in ("plans.json", "reverse.json"):
        groups[name] = {}
        for seed, arms in load(name).items():
            groups[name][seed] = {}
            for arm, selection in arms.items():
                if len(set(selection)) != 6 or len(selection) != 6:
                    raise ValueError("wrong budget")
                rows = [diag[k] for k in selection]
                improved = [k for diff in changes.values() for k in selection
                            if diff.get(k) == ["mismatch","pass"]]
                groups[name][seed][arm] = dict(
                    unchecked=sum(r["effect"] == "unchecked" for r in rows),
                    aspects=len({r["aspect"] for r in rows}), improved=improved)
    return dict(models=Counter(r["model"] for r in diag.values()),
                unobserved=sum(bool(r["unobserved"]) for r in diag.values()),
                unexecuted=sum(not r["executed"] for r in diag.values()),
                changes=changes, groups=groups)


if __name__ == "__main__":
    print(json.dumps(summarize(), indent=2))
