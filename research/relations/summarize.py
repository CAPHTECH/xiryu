"""Summarize paired replays. A change in warnings still needs a causal review."""
import json
from pathlib import Path
import sys

from relations import inspect_rows

KINDS = ("correspondence", "agreement", "inverse", "order", "aggregate")


def stable(samples):
    if len(samples) != 2 or any(p["exit"] != 0 for p in samples):
        raise ValueError("probe unavailable")
    rows = samples[0]["rows"]
    if len(rows) != 12 or rows != samples[1]["rows"]:
        raise ValueError("incomplete or unstable histories")
    return rows


def warnings(cases, common):
    base, extra, first = [], [], {}
    for index in common:
        case = cases[index]
        base.extend([index, label] for label in case["base"])
        for step, row in enumerate(case["rows"]):
            for kind, report in inspect_rows([row], KINDS).items():
                if report["missing"]:
                    raise ValueError(f"incompatible {kind} input")
                if report["conflicts"]:
                    extra.append([index, step, kind])
                    first.setdefault(kind, report["first"])
    return dict(base=base, extra=extra, first=first)


def summarize(data):
    output = {}
    for fix, pair in data.items():
        left, right = (stable(pair[k]["probes"]) for k in ("parent", "fix"))
        common = []
        for i, (a, b) in enumerate(zip(left, right, strict=True)):
            if "error" in a or "error" in b:
                continue
            if len(a["rows"]) != 6 or [r["path"] for r in a["rows"]] != [r["path"] for r in b["rows"]]:
                raise ValueError("mismatched histories")
            common.append(i)
        item = output[fix] = {"common": common}
        for side, rows in (("parent", left), ("fix", right)):
            record = item[side] = warnings(rows, common)
            record["errors"] = {i: c["error"] for i, c in enumerate(rows) if "error" in c}
            record["regression_exit"] = [r["exit"] for r in pair[side]["tests"]]
            for group in ("probes", "tests"):
                record[group + "_seconds"] = round(sum(r["seconds"] for r in pair[side][group]), 3)
        item["cleared"] = [w for w in item["parent"]["extra"] if w not in item["fix"]["extra"]]
    return output


if __name__ == "__main__":
    result = summarize(json.loads(Path(sys.argv[1]).read_text()))
    print("{\n" + ",\n".join(f'  "{key}": {json.dumps(row)}' for key, row in result.items()) + "\n}")
