"""Run the M11 matrix on Linux. Use --baseline for the pre-retry CLI."""

import argparse
import csv
import json
import os
from pathlib import Path
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[2]
CLI = str(ROOT / "xiryu-forge-rs/target/release/xiryu")
CHANNELS = ROOT / "examples/composition/channels"
ABSTRACTION = ROOT / "research/composition-abstraction"
MODES = ("reference", "full", "auto", "refine", "cold", "warm")
FULL = "xiryu-compose/v1"
REFINE = "xiryu-compose-refinement/v1"
LOCAL = "xiryu-compose-reachability/v1"
INCREMENTAL = "xiryu-compose-incremental/v1"


def manifest(name):
    source = CHANNELS if name == "independent" else ABSTRACTION
    data = json.loads((source / (name.split("+")[0] + ".json")).read_text())
    for component in data["components"].values():
        component["spec"] = str((source / component["spec"]).resolve())
    if name.endswith("+4"):
        for i in range(4):
            data["components"][f"c{i}"] = {
                "domain": "state_machine", "spec": str(CHANNELS / "channel.dsl")
            }
    return data


def measure(path, mode, limit):
    strategy = "full" if mode == "reference" else mode
    flags = ["--incremental"] if mode in ("cold", "warm") else ["--strategy", strategy]
    args = [CLI, "compose", "--json", "--max-tuples", str(limit), *flags, str(path)]
    with tempfile.TemporaryFile() as output:
        redirect = [(os.POSIX_SPAWN_DUP2, output.fileno(), 1)]
        start = time.perf_counter_ns()
        pid = os.posix_spawn(CLI, args, os.environ, file_actions=redirect)
        _, status, usage = os.wait4(pid, 0)
        elapsed = time.perf_counter_ns() - start
        output.seek(0)
        result = json.load(output)
    code = os.waitstatus_to_exitcode(status)
    assert code == result["exit_code"] == {"SAFE": 0, "VIOLATION": 1, "INCOMPLETE": 3}[
        result["result"]
    ], (args, code, result)
    return result, elapsed, usage.ru_maxrss


def verify(name, limit, runs, baseline, expected_states):
    ref, full, auto, refine, cold, warm = (runs[mode] for mode in MODES)
    pending = name.startswith("pending")
    assert ref["schema"] == full["schema"] == FULL
    assert ref["model"]["status"] == "Complete"
    assert ref["model"]["states"] == expected_states
    assert ref["result"] == ("VIOLATION" if pending else "SAFE")
    traces = ref["model"]["violations"]
    assert {k: len(v) - 1 for k, v in traces.items()} == ({"live_draft": 3} if pending else {})
    for run in runs.values():
        if run["result"] == "INCOMPLETE":
            assert run == full
        else:
            assert run["result"] == ref["result"]
            # Entire traces include actions, concrete valuations and rule names.
            assert run.get("model", run).get("violations", {}) == traces
    if name in ("approved", "pending") and limit > 1:
        assert full == ref
    else:
        assert full["result"] == "INCOMPLETE" and full["model"]["status"] == "TupleLimit"
        assert 1 <= full["model"]["states"] <= limit
    if name == "independent":
        assert refine == full and auto["schema"] == LOCAL
        owners = [f"c{i}" for i in range(6)]
        for run in (auto, cold, warm):
            assert run["strategy"] == "local" and run["required_actions"] == 24
        assert auto["checked_states"] == cold["checked_states"] == 24
        assert warm["checked_states"] == 0
        assert cold["schema"] == warm["schema"] == INCREMENTAL
        assert cold["checked"] == warm["reused"] == owners
        assert cold["reused"] == warm["checked"] == []
    else:
        assert cold == warm == full
        if limit == 1:
            assert refine == full
        else:
            assert refine["schema"] == REFINE
            assert refine["round_states"] == ([4] if pending else [4, 4])
        assert auto == (refine if name.endswith("+4") and not baseline else full)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", action="store_true", help="expect pre-retry auto")
    baseline = parser.parse_args().baseline
    if not sys.platform.startswith("linux") or not __debug__:
        parser.error("use Linux Python without -O (checks require assertions)")
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(("model", "limit", "rep", "mode", "schema", "result", "exit_code",
                     "full_states", "prior_full_states", "round_states", "checked_states",
                     "checked", "reused", "elapsed_ns", "maxrss_kib"))
    for name, limit, expected_states in (
        ("independent", 10000, 4**6), ("approved", 10000, 8), ("pending", 10000, 12),
        ("approved+4", 10000, 8 * 4**4), ("pending+4", 10000, 12 * 4**4),
        ("pending", 1, 12),
    ):
        data = manifest(name)
        label = "pending-1" if limit == 1 else name
        for rep in range(1, 4):
            runs = {}
            rows = []
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "model.json"
                path.write_text(json.dumps(data))
                for mode in MODES:
                    budget = 30000 if mode == "reference" else limit
                    run, elapsed, rss = measure(path, mode, budget)
                    runs[mode] = run
                    cached = name == "independent" and mode in ("cold", "warm")
                    assert (path.parent / ".xiryu-cache").exists() == cached
                    # Auto's refinement JSON omits the first search. Pair it with
                    # the separate full observation at exactly the same budget.
                    retry = mode == "auto" and run["schema"] == REFINE
                    prior = runs["full"]["model"]["states"] if retry else ""
                    rows.append((label, budget, rep, mode, run["schema"], run["result"],
                                 run["exit_code"], run.get("model", {}).get("states"), prior,
                                 "+".join(map(str, run.get("round_states", []))),
                                 run.get("checked_states"), *(
                                     len(run[k]) if k in run else "" for k in ("checked", "reused")
                                 ), elapsed, rss))
            verify(name, limit, runs, baseline, expected_states)
            if rep == 1:
                first = runs
            else:
                assert runs == first, (name, limit, rep)
            writer.writerows(rows)


if __name__ == "__main__":
    main()
