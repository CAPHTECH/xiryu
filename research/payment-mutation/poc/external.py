"""Normalize only the pinned pilot cohorts. Do not use as a generic tool adapter."""

import csv
import json
import sys
from pathlib import Path

base = Path(sys.argv[1])
rows = []


def read(path):
    return json.loads((base / path).read_bytes())


def entry(engine, mid, spec, u, d, ud, note=""):
    rows.append(dict(engine=engine, id=mid, change=spec, unit=u, dsfl=d, combined=ud, note=note))


def label(failed):
    return "K" if failed else "S"


mutmut = {(mid, arm): (rc, status) for mid, arm, rc, status, _ in read("forced/rows.json")}
for mid in range(70, 81):
    u, d, ud = [mutmut[mid, arm][0] for arm in ("U", "D", "UD")]
    assert ud == (u or d)
    assert mutmut[mid, "D"][1] == mutmut[mid, "UD"][1]
    spec = (base / f"forced/{mid}.txt").read_text()
    if mid in (78, 79):
        assert mutmut[mid, "D"][1] is None
        entry("mutmut forced", mid, spec, "E", "E", "E", "KeyError in unit, CLI exit 2")
    else:
        assert mutmut[mid, "D"][1] == "CONFORMANCE_VIOLATED"
        entry("mutmut forced", mid, spec, label(u), label(d), label(ud))


def mutations(arm):
    report = read(arm + "/stryker.json")
    return {m["id"]: m for m in next(iter(report["files"].values()))["mutants"]}


unit, dsfl, both, merged = map(mutations, ["strU", "Vitest", "strUD", "Merged"])
for mid, m in dsfl.items():
    for run in (unit, both, merged):
        for field in ("mutatorName", "location", "replacement"):
            assert m[field] == run[mid][field]
    u, d, ud = [run[mid]["status"] == "Killed" for run in (unit, dsfl, both)]
    assert ud == (u or d)
    verdict = read(f"Vitest/{mid}.json")["status"]
    assert verdict == read(f"strUD/{mid}.json")["status"]
    if mid == "9":
        assert verdict == "INVALID_TRACE"
        entry(
            "StrykerJS",
            mid,
            m["replacement"],
            label(u),
            "I",
            "K via U",
            "MAP_NOT_TOTAL, excluded from paired score",
        )
    else:
        assert verdict == ("CONFORMANCE_VIOLATED" if d else "CONFORMS")
        entry("StrykerJS", mid, m["replacement"], label(u), label(d), label(ud))
        assert read(f"Merged/{mid}.json")["status"] == "CONFORMANCE_VIOLATED"


def cargo(arm):
    p = Path(arm) / "mutants.out"
    results = read(p / "outcomes.json")["outcomes"]
    assert results[0]["summary"] == "Success"
    return {
        r["scenario"]["Mutant"]["name"]: (r["summary"], (base / p / r["log_path"]).read_text())
        for r in results[1:]
    }


unit, dsfl, both = map(cargo, ["rsU", "rsD", "rsUD"])
assert set(unit) == set(dsfl) == set(both)
for i, key in enumerate(sorted(dsfl)):
    u, d, ud = [run[key][0] == "CaughtMutant" for run in (unit, dsfl, both)]
    if "replace += with -=" in key:
        assert "overflow" in unit[key][1] and "CLI error (exit 2)" in dsfl[key][1]
        entry("cargo-mutants", i, key, "E", "E", "E", "underflow, CLI exit 2")
    else:
        assert "CONFORMANCE_VIOLATED" in dsfl[key][1] and "CONFORMANCE_VIOLATED" in both[key][1]
        entry("cargo-mutants", i, key, label(u), label(d), label(ud))

assert len(rows) == 33
with open(sys.argv[2], "w", newline="") as f:
    writer = csv.DictWriter(f, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
