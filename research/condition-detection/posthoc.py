"""Post hoc step-level credit: the step that disagreed on the base agrees after the revision,
whether or not a later step of the same case then disagrees. posthoc.py REPO SEALED GRID NAME=CASES..."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor

from evaluate import replay
from select_fixes import extract


def main():
    repo, sealed, grid, *sets = sys.argv[1:]
    grid = json.loads(Path(grid).read_bytes())
    known = set(grid["candidates"])
    with TemporaryDirectory() as temp:
        temp, cases = Path(temp), []
        for entry in sets:
            name, path = entry.split("=", 1)
            for case in json.loads(Path(path).read_bytes()):
                base = grid["cases"][f"{name}/{case['id']}"]["base"]
                if isinstance(base, list):  # cut the case at the step that disagreed on the base
                    cases.append(dict(case, id=f"{name}/{case['id']}", steps=case["steps"][:base[0]]))
        (temp / "cases.json").write_text(json.dumps(cases))
        for rev in grid["revisions"]:
            (temp / rev).mkdir()
            extract(repo, rev, "tomlkit", temp / rev)
        with ThreadPoolExecutor(14) as pool:
            runs = list(pool.map(lambda rev: replay(temp / rev, temp / "cases.json"), grid["revisions"]))
    credit, remains = {}, {}
    for case in cases:
        who = case["id"].split("/")[0]
        first = next((i for i, run in enumerate(runs) if run[case["id"]] is None), None)
        fixes = credit.setdefault(who, {})
        if first is None:
            remains.setdefault(who, []).append(case["id"])
        else:
            fixes.setdefault(grid["revisions"][first], []).append(case["id"])
    shared = set(credit.pop("initial", {}))
    out = {}
    for who, fixes in credit.items():
        found = {f for f in fixes if f in known} - shared
        out[who] = dict(fixes=sorted(found), other=sorted(set(fixes) - known),
                        round1=len({f for f in found if any(int(c[-2:]) <= 20 for c in fixes[f])}),
                        remains=remains.get(who, []), cases={f: fixes[f] for f in sorted(found)})
    b = set().union(*(out[w]["fixes"] for w in out if w[0] == "B"))
    r = set().union(*(out[w]["fixes"] for w in out if w[0] == "R"))
    print(json.dumps(dict(people=out, union=dict(B=len(b), R=len(r)), only_R=sorted(r - b), only_B=sorted(b - r),
                          both=len(b & r)), indent=1))


if __name__ == "__main__":
    main()
