"""Linux-only conformance experiment for the native compose CLI (#474)."""
import itertools
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "xiryu-forge-rs/target/release/xiryu"
EDITOR = ROOT / "research/composition-change"


def compose(*args):
    # A temporary file avoids blocking on a full stdout pipe during wait4.
    with tempfile.TemporaryFile() as output:
        start = time.perf_counter_ns()
        pid = os.posix_spawn(str(CLI), [str(CLI), "compose", "--json", *map(str, args)],
                             os.environ, file_actions=[(os.POSIX_SPAWN_DUP2, output.fileno(), 1)])
        _, status, usage = os.wait4(pid, 0)
        elapsed = time.perf_counter_ns() - start
        output.seek(0)
        result = json.load(output)
    assert os.waitstatus_to_exitcode(status) == result["exit_code"]
    return result, round(elapsed / 1e6, 2), usage.ru_maxrss


def channels(path, n, k, sync):
    # Each channel cycles through k publication phases.
    states = [f"p{i}" for i in range(k)]
    src = ["mode induction", "steps 1", "states " + ", ".join(states), "initial p0"]
    for i in range(k):
        src.append(f"transition advance{i}: p{i} -> p{(i + 1) % k}")
    (path / "channel.dsl").write_text("\n".join(src + ["forbid false", ""]), encoding="utf8")
    components = {f"c{i}": {"domain": "state_machine", "spec": "channel.dsl"} for i in range(n)}
    groups = [[f"{name}.advance{i}" for name in components] for i in range(k)]
    doc = {"components": components, "require": list(itertools.chain.from_iterable(groups)),
           "sync": groups if sync else []}
    manifest = path / "channels.json"
    manifest.write_text(json.dumps(doc), encoding="utf8")
    return manifest


def compare_graph(graph, n, k, sync):
    # Independent enumeration of all tuples (diagonal only when synchronized).
    def state(row):
        return {f"c{i}.state": f"p{phase}" for i, phase in enumerate(row)}

    assert graph["initial"] == [state((0,) * n)]
    expected = set()
    for row in itertools.product(range(k), repeat=n):
        if sync and len(set(row)) != 1:
            continue
        for movers in ([range(n)] if sync else [(i,) for i in range(n)]):
            target = list(row)
            for i in movers:
                target[i] += 1
                if target[i] == k:
                    target[i] = 0
            labels = tuple(f"c{i}.advance{row[i]}" for i in movers)
            expected.add((tuple(state(row).items()), labels, tuple(state(target).items())))
    actual = {(tuple(sorted(e["from"].items())), tuple(sorted(e["actions"])),
               tuple(sorted(e["to"].items()))) for e in graph["edges"]}
    assert len(graph["edges"]) == len(actual) and actual == expected


def measure(path, n, k, sync, status, *limits):
    manifest = channels(path, n, k, sync)
    doc, ms, rss = compose("--graph", *limits, manifest)
    model = doc["model"]
    assert model["status"] == status, doc["result"]
    edges = None
    if doc["result"] == "SAFE":
        assert doc["exit_code"] == 0 and model["status"] == "Complete"
        assert model["states"] == (k if sync else k ** n)
        edges = len(model["graph"]["edges"])
        assert edges == (k if sync else n * k ** n)
        if n <= 4:
            compare_graph(model["graph"], n, k, sync)
    else:
        assert (doc["result"], doc["exit_code"]) == ("INCOMPLETE", 3), doc
        assert "graph" not in model and not model["safe"]
    print(json.dumps(dict(channels=n, phases=k, sync=sync, limits=limits, states=model["states"],
                          edges=edges, status=model["status"], exit=doc["exit_code"],
                          wall_ms=ms, peak_kib=rss)))


def editorial(path):
    """Observe one site field and then distinguish atomic from separate actions."""
    for name in ("draft.dsl", "site.dsl"):
        shutil.copy(EDITOR / name, path)
    baseline = json.loads((EDITOR / "original.json").read_text(encoding="utf8"))
    del baseline["guards"]["draft.reopen"]
    separate = path / "separate.json"
    separate.write_text(json.dumps(baseline), encoding="utf8")
    baseline["sync"] = [["draft.reopen", "site.withdraw"]]
    atomic = path / "atomic.json"
    atomic.write_text(json.dumps(baseline), encoding="utf8")
    report, _, _ = compose(atomic, separate)
    assert (report["result"], report["exit_code"]) == ("CHANGED", 1)
    assert report["old"]["safe"] and not report["model"]["safe"]
    trace = report["delta"]["regressions"]["violations"]["live_draft"]
    assert [s["actions"] for s in trace] == [[], ["draft.approve"], ["site.publish"], ["draft.reopen"]]
    # Replay on the other manifest with the same guards and no ban.
    e1_input = json.loads((EDITOR / "reopened.json").read_text(encoding="utf8"))
    separate_input = json.loads(separate.read_text(encoding="utf8"))
    assert e1_input == {**separate_input, "forbid": {}}
    e1, _, _ = compose("--graph", EDITOR / "reopened.json")
    graph = e1["model"]["graph"]
    assert graph["initial"] == [trace[0]["state"]]
    for prev, step in itertools.pairwise(trace):
        assert {"from": prev["state"], "actions": step["actions"], "to": step["state"]} in graph["edges"]
    before, after = trace[-2]["state"], trace[-1]["state"]
    assert before["site.state"] == after["site.state"] == "online"
    assert (before["draft.state"], after["draft.state"]) == ("approved", "editing")
    print(json.dumps(dict(atomic=report["old"]["safe"], separate=report["model"]["safe"],
                          witness=trace, projection="site.state")))


if __name__ == "__main__":
    if not __debug__ or sys.platform != "linux":
        sys.exit("Run on Linux without -O (checks use assert)")
    if len(sys.argv) == 1:
        # Start a fresh parent for every measurement. A large previously parsed
        # JSON graph can otherwise raise the child's initial RSS before exec.
        def trial(*args):
            subprocess.run([sys.executable, "-B", __file__, json.dumps(args)], check=True)

        for count, phases in [(2, 2), (2, 4), (4, 2), (4, 4), (5, 4), (6, 4)]:
            for locked in [False, True]:
                limit = count == 6 and not locked
                trial(count, phases, locked, "TupleLimit" if limit else "Complete")
        trial(6, 4, False, "Complete", "--max-tuples", "30000")
        trial(2, 2, False, "DepthLimit", "--depth", "1")
        trial(2, 2, False, "TupleLimit", "--max-tuples", "1")
        with tempfile.TemporaryDirectory() as tmp:
            editorial(Path(tmp))
    else:
        with tempfile.TemporaryDirectory() as tmp:
            measure(Path(tmp), *json.loads(sys.argv[1]))
