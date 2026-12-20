"""Summarize frozen evidence, independently of model inference and historical execution."""
import hashlib
import json
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent


def audit():
    for entry in (HERE/"freeze.sha256").read_text().splitlines():
        digest, name = entry.split()
        if hashlib.sha256((HERE/name).read_bytes()).hexdigest() != digest:
            raise ValueError(name)
    plans, trial, post = [json.loads((HERE/name).read_bytes())
                          for name in ("plans.json", "results.json", "posthoc.json")]
    if [r[:2] for r in trial["changes"]] != [r[:2] for r in post["changes"]]:
        raise ValueError("unpaired revisions")
    stats = {}
    for arm in "APX":
        words = plans[arm]
        if len(words) != 16 or not all(re.fullmatch("[FGIRCEL]{4}", w) for w in words):
            raise ValueError("invalid schedule")
        edges = set()
        for word in words:
            state = "A"
            for c in word:
                edges.add((state, c))
                state = "B" if c == "F" else "A" if c in "GL" else state
        stats[arm] = dict(unique=len(set(words)), edges=len(edges),
                          any_failure=any(r[arm] for r in trial["outcomes"]))
    changes = {}
    for _, rev, before, after in post["changes"]:
        a, b = post["outcomes"][before], post["outcomes"][after]
        if a != b:
            changes[rev[:7]] = {key: [a[key], b[key]] for key in a if a[key] != b[key]}
    return dict(revisions=len(trial["changes"]), arms=stats, posthoc=changes)


def source_gaps(spec):
    if hashlib.sha256(spec).hexdigest() != "9e4a02a9e9603d469286f615afd2a58fb7bc73f2dc2f5723964b2f11cca998a4":
        raise ValueError("unexpected source")
    extract = json.loads((HERE/"ai.json").read_bytes())["extract"]
    lines = spec.decode().splitlines()
    # Only exact, uniquely anchored names. No assertion about the meaning of the prose.
    return {name: [i for i, line in enumerate(lines, 236) if token in line]
            for token, name in re.findall(r"(`'([a-z_]+\.[a-z_]+)'`)", extract)
            if sum(token in line for line in lines) == 1}


if __name__ == "__main__":
    print(json.dumps(audit(), indent=2))
    if len(sys.argv) > 1:
        print(source_gaps(Path(sys.argv[1]).read_bytes()))
