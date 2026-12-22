"""Count distinct detected fixes per proposer from the revision grid. summarize.py GRID.json"""
import json
from pathlib import Path
import sys


def summarize(grid):
    known = set(grid["candidates"])
    people = {}
    for name, row in grid["cases"].items():
        who, case = name.split("/")
        p = people.setdefault(who, dict(cases=0, invalid=0, unstable=0, violated_on_base=0, still_on_head=0,
                                        broken_later=0, fixes=set(), round1=set(), other=set(), moved=set()))
        p["cases"] += 1
        p["invalid"] += row["base"] == "invalid"
        p["unstable"] += row["unstable"]
        p["violated_on_base"] += isinstance(row["base"], list)
        p["still_on_head"] += isinstance(row["base"], list) and isinstance(row["head"], list)
        p["broken_later"] += row["base"] is None and isinstance(row["head"], list)
        fixed = set(row["fixed_by"])
        p["fixes"] |= fixed & known
        p["other"] |= fixed - known
        p["moved"] |= set(row["moved_by"]) & known
        if who != "initial" and int(case[1:]) <= 20:
            p["round1"] |= fixed & known
    shared = people.pop("initial")["fixes"] if "initial" in people else set()
    for p in people.values():
        p["fixes"] -= shared
        p["round1"] -= shared
        p["moved"] -= shared | p["fixes"]
    arms = {}
    for who, p in people.items():
        arms.setdefault(who[0], {})[who] = p["fixes"]
    union = {arm: set().union(*rows.values()) for arm, rows in arms.items()}
    b, r = union.get("B", set()), union.get("R", set())
    counts = {arm: sorted(len(x) for x in rows.values()) for arm, rows in arms.items()}
    if counts.get("B") and counts.get("R"):
        verdict = ("increase observed" if counts["R"][0] > counts["B"][-1] else
                   "decrease observed" if counts["R"][-1] < counts["B"][0] else "no difference established")
    else:
        verdict = "incomplete"
    show = lambda p: {k: sorted(v) if isinstance(v, set) else v for k, v in p.items()}
    return dict(population=len(known), initial=sorted(shared), people={w: show(p) for w, p in sorted(people.items())},
                counts=counts, union={k: len(v) for k, v in union.items()},
                only_R=sorted(r - b), only_B=sorted(b - r), both=sorted(b & r),
                missed_by_all=len(known - shared - b - r), verdict=verdict)


if __name__ == "__main__":
    print(json.dumps(summarize(json.loads(Path(sys.argv[1]).read_bytes())), indent=1))
