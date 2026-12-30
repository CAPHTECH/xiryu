"""Finite conformance checks for the three fixed partitions in PROTOCOL.md."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
XIRYU = HERE.parents[1] / "xiryu-forge-rs/target/release/xiryu"


def invoke(code, *args):
    start = time.perf_counter_ns()
    run = subprocess.run([XIRYU, *args], capture_output=True, text=True, encoding="utf8")
    ms = (time.perf_counter_ns() - start) / 1e6
    assert run.returncode == code, run
    return run.stdout, round(ms, 2)


def bad(state):
    return state["draft.state"] == "editing" and state["site.state"] == "online"


def image(state, variant):
    stage = state["draft.state"]
    if variant == "coarse" and stage in ("pending", "approved"):
        stage = "submitted"
    return {"draft.state": stage, "site.state": state["site.state"]}


def product(root, guard, variant):
    # Q1: the same guard image applies to either input on the coarse model.
    manifest = root / "model.json"
    model = {
        "components": {
            "draft": {"domain": "state_machine", "spec": variant + ".dsl"},
            "site": {"domain": "state_machine", "spec": "site.dsl"},
        },
        "guards": {
            "draft.reopen": {"site.state": "offline"},
            "site.publish": {"draft.state": "submitted" if variant == "coarse" else guard},
        },
        "require": ["draft.submit"],
        "forbid": {"live_draft": {"draft.state": "editing", "site.state": "online"}},
    }
    manifest.write_text(json.dumps(model), encoding="utf8")
    code = int(guard == "pending" or variant == "coarse")
    out, ms = invoke(code, "compose", "--json", manifest)
    report = json.loads(out)
    assert report["result"] == ("VIOLATION" if code else "SAFE")
    assert report["exit_code"] == code and report["model"]["status"] == "Complete"

    # Q3: compose only exports graphs of safe models. Forbidden patterns never prune.
    del model["forbid"]
    manifest.write_text(json.dumps(model), encoding="utf8")
    raw, graph_ms = invoke(0, "compose", "--json", "--graph", manifest)
    exported = json.loads(raw)
    assert exported["result"] == "SAFE"
    graph = exported["model"]["graph"]
    states = graph["initial"] + [edge["to"] for edge in graph["edges"]]
    count = len({tuple(sorted(s.items())) for s in states})
    assert count == report["model"]["states"] == exported["model"]["states"]
    assert any(map(bad, states)) == bool(code)
    # Regression counts from the first run after freezing PROTOCOL.md.
    reference = {
        "approved": {"concrete": (8, 14), "coarse": (4, 12), "split": (4, 7)},
        "pending": {"concrete": (12, 26), "coarse": (4, 12), "split": (6, 13)},
    }
    assert (count, len(graph["edges"])) == reference[guard][variant]
    print(guard, variant, report["result"], code, count, len(graph["edges"]), ms, graph_ms)
    trace = report["model"]["violations"].get("live_draft")
    if code:
        assert [s["actions"] for s in trace] == [
            [], ["draft.submit"], ["site.publish"], ["draft.reject"]]
        assert trace[0]["state"] in graph["initial"] and bad(trace[-1]["state"])
        for prev, step in zip(trace, trace[1:]):
            assert {"from": prev["state"], "actions": step["actions"],
                    "to": step["state"]} in graph["edges"]
    return graph, trace


def check_projection(concrete, abstract, variant):
    # Q2: labelled forward simulation on the entire reachable product graph.
    for state in concrete["initial"]:
        assert image(state, variant) in abstract["initial"]
        assert bad(state) == bad(image(state, variant))
    for edge in concrete["edges"]:
        target = image(edge["to"], variant)
        assert bad(edge["to"]) == bad(target)
        assert {"from": image(edge["from"], variant), "actions": edge["actions"],
                "to": target} in abstract["edges"], edge


def check_guard(root, guard):
    concrete, _ = product(root, guard, "concrete")
    assert concrete["initial"] == [
        {"draft.state": "editing", "draft.styled": False, "site.state": "offline"}]
    coarse, trace = product(root, guard, "coarse")
    check_projection(concrete, coarse, "coarse")

    # Q3: follow every possible concrete continuation of the coarse trace.
    candidates = [s for s in concrete["initial"] if image(s, "coarse") == trace[0]["state"]]
    assert candidates
    for i, step in enumerate(trace[1:], 1):
        candidates = [e["to"] for e in concrete["edges"]
                      if e["from"] in candidates and e["actions"] == step["actions"]
                      and image(e["to"], "coarse") == step["state"]]
        if not candidates:
            assert guard == "approved" and i == 2
            print("spurious", i, step["actions"])
            break
    else:
        assert guard == "pending" and all(map(bad, candidates))
        print("concrete", len(trace) - 1, candidates)
    split, _ = product(root, guard, "split")
    check_projection(concrete, split, "split")


if __name__ == "__main__":
    if not __debug__:
        sys.exit("Run without -O (checks use assert)")
    print(invoke(0, "--version")[0].strip())
    for name in ("coarse", "split"):
        output, elapsed = invoke(0, "refine", "--domain", "state_machine", HERE / "concrete.dsl",
                                 HERE / (name + ".dsl"), HERE / (name + ".map"))
        assert output.strip() == "REFINES", output
        print(name, output.strip(), elapsed, "ms")
    print("publish_guard variant verdict exit states edges check_ms graph_ms")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for variant in ("concrete", "coarse", "split"):
            shutil.copy(HERE / (variant + ".dsl"), root)
        shutil.copy(HERE.parent / "composition-change/site.dsl", root)
        for guard in ("approved", "pending"):
            check_guard(root, guard)
