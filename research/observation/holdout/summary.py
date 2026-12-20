"""Recompute all numerators from results, using only complete paired outcomes."""
from pathlib import Path
import json
from collections import Counter

HERE = Path(__file__).resolve().parent


def report(rows):
    selected = {k: r for k, r in rows.items() if "exclude" not in r}
    assert selected
    assert all(r[g]["outcome"] in ("survived", "detected") for r in selected.values() for g in "BQRF")
    hits = {g: {k for k, r in selected.items() if r[g]["outcome"] == "detected"} for g in "BQRF"}
    b, q, r, f = [hits[g] for g in "BQRF"]
    u = {k for k, row in selected.items() if row["unit"] == "detected"}
    plus = u | {k for k, row in selected.items() if row["notification"] == "detected"}
    pbt = {k for k in f if selected[k]["F"]["stage"] == "pbt"}
    groups = dict(U=u, Uplus=plus, **hits, **{"U+"+g: u|v for g, v in hits.items()})
    return dict(n=len(selected), counts={k: len(v) for k, v in groups.items()},
                gains={k: sorted(v) for k,v in {"Q-B": q-b, "R-B": r-b, "F-B": f-b, "B-F": b-f,
                        "F-U": f-u, "F-Uplus": f-plus, "U-F": u-f, "PBT_in_F": pbt}.items()},
                improves=len(f)>len(b) and b<=f, top_wins=len(q-b)>len(r-b))


def summarize(data):
    result = {}
    for name in ("storage", "memory"):
        study = data[name]
        assert study["clean"] == study["restored"]
        rows = study["variants"]
        unique = {}
        for k, row in rows.items():
            if "exclude" in row:
                continue
            key = json.dumps(row["raw"])
            if key in unique:
                other = unique[key][1]
                assert all(other[g]["outcome"] == row[g]["outcome"] for g in "BQRF")
                assert all(other[g] == row[g] for g in ("unit", "notification"))
            else:
                unique[key] = k, row
        result[name] = dict(generated=len(rows), excluded=Counter(r["exclude"] for r in rows.values() if "exclude" in r),
                            paired=report(rows), by_trace=report(dict(unique.values())))
    return result


if __name__ == "__main__":
    assert __debug__
    print(json.dumps(summarize(json.loads((HERE/"results.json").read_bytes())), indent=2))
