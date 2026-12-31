"""Run M14-PROTOCOL.md on Linux. Use --baseline for the M13 CLI."""

import argparse
import csv
import hashlib
import json
from pathlib import Path
import sys
import tempfile

from check import FULL, REFINE, ROOT, manifest, measure


MODES = ("reference", "full", "auto", "refine-cached", "impact")
IMPACT = "xiryu-compose-impact/v1"
CACHED = "xiryu-compose-refinement-cached/v1"
SOURCE = ROOT / "examples/composition"


def stages(pairs):
    if not pairs:
        data = manifest("approved+4")
        data["require"].append("c0.advance3")
        yield "cold", data
        yield "warm", data
        return
    template = json.loads((SOURCE / "checkout.json").read_text())
    data = {"components": {}, "guards": {}, "require": [], "forbid": {}}
    for i in range(pairs):
        names = {"stock": f"s{i}", "payment": f"p{i}"}

        def rename(key):
            owner, suffix = key.split(".")
            return f"{names[owner]}.{suffix}"

        for owner, spec in template["components"].items():
            data["components"][names[owner]] = str(SOURCE / spec)
        for action, guard in template["guards"].items():
            data["guards"][rename(action)] = {rename(k): v for k, v in guard.items()}
        data["require"].extend(map(rename, template["require"]))
        for rule, pattern in template["forbid"].items():
            data["forbid"][f"{rule}_{i}"] = {rename(k): v for k, v in pattern.items()}
    yield "cold", data
    yield "warm", data
    data["guards"]["s0.release"]["s0.reserved"] = True
    yield "local", data
    for i in range(pairs):
        data["guards"][f"p{i}.charge"][f"p{i}.paid"] = False
    yield "broad", data
    del data["guards"]["s0.release"]
    yield "violation", data


def verify(pairs, stage, runs, baseline):
    ref, full, auto, cached, impact = (runs[m] for m in MODES)
    bad = stage == "violation"
    states = 3**pairs if pairs else 8 * 4**4
    assert ref["schema"] == full["schema"] == FULL
    assert ref["model"]["status"] == "Complete"
    assert ref["model"]["states"] == (4 * 3**(pairs - 1) if bad else states)
    assert ref["result"] == ("VIOLATION" if bad else "SAFE")
    traces = ref["model"]["violations"]
    assert {k: [s["actions"] for s in v] for k, v in traces.items()} == (
        {"paid_without_stock_0": [[], ["s0.reserve"], ["p0.charge"], ["s0.release"]]}
        if bad else {})
    for run in runs.values():
        if run["result"] == "INCOMPLETE":
            assert run == full
        else:
            assert (run["result"], run["exit_code"]) == (ref["result"], ref["exit_code"])
            assert run.get("model", run).get("violations", {}) == traces
    if full["result"] != "INCOMPLETE":
        assert full == ref
    if bad:
        assert impact == full
        return True
    if pairs:
        scopes = [([f"p{i}", f"s{i}"], 3) for i in range(pairs)]
    else:
        scopes = [(["c0"], 4), (["draft", "site"], 8)]
        assert auto["schema"] == REFINE and auto["round_states"] == [4, 8, 12, 16, 16]
        assert cached["schema"] == CACHED
        assert cached["reused"] == ([] if stage == "cold" else ["c0", "draft"])
        assert cached["round_states"] == (auto["round_states"] if stage == "cold" else [16])
    fresh = {"warm": 0, "local": 1}.get(stage, len(scopes))
    assert impact["schema"] == IMPACT
    for key, count, expected in (("checked", "checked_states", scopes[:fresh]),
                                 ("reused", "validated_states", scopes[fresh:])):
        assert [(s["owners"], s["states"]) for s in impact[key]] == expected
        assert impact[count] == sum(n for _, n in expected)
    if pairs == 2:
        assert auto == full == ref
    if pairs == 7:
        limited = full["model"]["status"] == "TupleLimit"
        if baseline:
            return limited and auto["result"] == "INCOMPLETE"
        # A cache-free run checks all current scopes, including any revalidated here.
        assert limited and auto == dict(
            impact, checked=impact["checked"] + impact["reused"], reused=[],
            checked_states=impact["checked_states"] + impact["validated_states"], validated_states=0)
    return True


def series(pairs, directory, baseline, writer, rep, first):
    name = f"checkout-{pairs}" if pairs else "approved+4"
    paths = {mode: directory / mode / "model.json" for mode in MODES}
    for path in paths.values():
        path.parent.mkdir()
    eligible = True
    for stage, data in stages(pairs):
        runs = {}
        for mode, path in paths.items():
            path.write_text(json.dumps(data))
            budget = 60000 if mode == "reference" else 10000
            cache = path.parent / ".xiryu-cache"
            run, elapsed, rss = measure(path, mode, budget)
            runs[mode] = run
            assert run == first.setdefault((stage, mode), run), (name, stage, mode, rep)
            if mode in ("reference", "full", "auto"):
                assert not cache.exists()
            files = {p.name: p.read_bytes() for p in cache.iterdir()} if cache.exists() else {}
            if mode == "impact":
                assert set(files) == {"model.json.impact.json"}
                if stage == "violation":
                    assert files == saved
                saved = files
            if mode == "refine-cached":
                assert set(files) <= {"model.json.partitions.json"}
                assert files or run["schema"] != CACHED
            model = run.get("model", {})
            digest = hashlib.sha256(json.dumps(run, sort_keys=True).encode()).hexdigest()
            writer.writerow((name, stage, budget, rep, mode, run["schema"], run["result"],
                             run["exit_code"], model.get("status"), model.get("states"),
                             "+".join(map(str, run.get("round_states", []))),
                             run.get("checked_states"), run.get("validated_states"),
                             *(len(run[k]) if k in run else "" for k in ("checked", "reused")),
                             elapsed, rss, sum(map(len, files.values())), digest))
        eligible &= verify(pairs, stage, runs, baseline)
    return eligible


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", action="store_true", help="evaluate the adoption condition")
    args = parser.parse_args()
    if not sys.platform.startswith("linux") or not __debug__:
        parser.error("use Linux Python without -O (checks require assertions)")
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(("model", "stage", "limit", "rep", "mode", "schema", "result", "exit_code",
                     "status", "full_states", "round_states", "checked_states", "validated_states",
                     "checked", "reused", "elapsed_ns", "maxrss_kib", "cache_bytes", "sha256"))
    eligible = True
    for pairs in (2, 7, 0):
        first = {}
        for rep in range(1, 4):
            with tempfile.TemporaryDirectory() as directory:
                eligible &= series(pairs, Path(directory), args.baseline, writer, rep, first)
    if args.baseline:
        print(f"M14 adoption condition met: {eligible}", file=sys.stderr)


if __name__ == "__main__":
    main()
