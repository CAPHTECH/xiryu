"""Compare the two arms from the revision grid and the blind judgement. summarize.py GRID JUDGEMENT"""
import json
from pathlib import Path
import sys


def verdict(ordinary, model):
    """The preregistered reading: only full separation of all proposers counts as a difference."""
    if min(model) > max(ordinary):
        return "increase observed"
    if max(model) < min(ordinary):
        return "decrease observed"
    return "no difference established"


def summarize(grid, judgement):
    people = {}
    for name, row in grid["cases"].items():
        p = people.setdefault(name.split("/")[0], dict(failed_on_base=0, fixes=set(), other=set(), false_alarm=0,
                                                       undetermined=0, still_wrong=0, unstable=0))
        p["failed_on_base"] += row["base"] is not None
        p["unstable"] += row["unstable"]
        p["fixes"] |= set(row["fixes"])
        p["other"] |= set(row["other"])
        if row["head"] is not None:
            p[{"TESTER_WRONG": "false_alarm", "UNDETERMINED": "undetermined",
               "LIBRARY_WRONG": "still_wrong"}[judgement["cases"][name]]] += 1
    arms = {a: {w: p for w, p in people.items() if w[0] == a} for a in "TM"}
    counts = {a: [len(p["fixes"]) for p in ps.values()] for a, ps in arms.items()}
    alarms = {a: [p["false_alarm"] for p in ps.values()] for a, ps in arms.items()}
    t, m = (set().union(*(p["fixes"] for p in arms[a].values())) for a in "TM")
    return dict(population=len(grid["candidates"]),
                people={w: {k: sorted(v) if isinstance(v, set) else v for k, v in p.items()} for w, p in people.items()},
                detected=counts, detection=verdict(counts["T"], counts["M"]), only_T=sorted(t - m), only_M=sorted(m - t),
                both=sorted(t & m), missed_by_all=len(set(grid["candidates"]) - t - m),
                false_alarms=alarms, false_alarm_reading=verdict(alarms["T"], alarms["M"]))


if __name__ == "__main__":
    print(json.dumps(summarize(*(json.loads(Path(p).read_bytes()) for p in sys.argv[1:3])), indent=1))
