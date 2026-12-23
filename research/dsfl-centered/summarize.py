"""Apply the preregistered scoring to grid.json. summarize.py GRID FAULTS

FAULTS: {"A": {"f01": {"kind": ...}, "m01": {...}, "v1": {...}, ...}, "B": ...} with only the eligible entries.
"""
import json
from pathlib import Path
import sys


def reading(dsfl, unit):
    if min(dsfl) > max(unit):
        return "increase observed"
    if max(dsfl) < min(unit):
        return "decrease observed"
    return "no difference established"


def summarize(grid, faults):
    people = {}
    for key, row in grid.items():
        who, target, part, name = key.split("/")
        people.setdefault(who, {}).setdefault((target, part), {})[name] = row["status"]
    failed = lambda status: all(s != 0 for s in status)
    result = {}
    for who, parts in people.items():
        valid = {k: v for k, v in parts.items() if v["service"] == [0, 0]}
        invalid = sorted("/".join(k) for k in parts.keys() - valid.keys())
        hits = {}
        for (target, part), cells in valid.items():
            for name in faults[target]:
                if failed(cells[name]):
                    hits.setdefault(f"{target}/{name}", []).append(part)
        unstable = sum(1 for cells in valid.values() for s in cells.values() if (s[0] == 0) != (s[1] == 0))
        pick = lambda letter: {k: v for k, v in hits.items() if k.split("/")[1][0] == letter}
        kinds = {}
        for name in pick("f"):
            target, fault = name.split("/")
            kind = faults[target][fault]["kind"]
            kinds[kind] = kinds.get(kind, 0) + 1
        result[who] = dict(faults=len(pick("f")), mutants=len(pick("m")), overspecified=sorted(pick("v")),
                           by_target={t: sum(k[0] == t for k in pick("f")) for t in faults}, by_kind=kinds,
                           only_dsfl=sum(v == ["dsfl"] for v in pick("f").values()),
                           only_unit=sum(v == ["unit"] for v in pick("f").values()),
                           invalid_parts=invalid, unstable=unstable, missed=sorted(
                               f"{t}/{n}" for t in faults for n in faults[t] if n[0] == "f" and f"{t}/{n}" not in hits))
    arm = lambda a, f: [f(result[w]) for w in sorted(result) if w[0] == a]
    compare = {}
    for name, f in (("faults", lambda p: p["faults"]), ("mutants", lambda p: p["mutants"]),
                    ("overspecified", lambda p: len(p["overspecified"]))):
        d, u = arm("D", f), arm("U", f)
        compare[name] = dict(D=d, U=u, reading=reading(d, u))
    total = {letter: sum(n[0] == letter for t in faults.values() for n in t) for letter in "fmv"}
    return dict(eligible=dict(faults=total["f"], mutants=total["m"], variants=total["v"]), compare=compare, people=result)


if __name__ == "__main__":
    print(json.dumps(summarize(*(json.loads(Path(p).read_bytes()) for p in sys.argv[1:3])), indent=1, ensure_ascii=False))
