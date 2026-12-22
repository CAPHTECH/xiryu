"""Search the product before consulting any proposed priority or implementation."""
from collections import deque
from itertools import combinations
import json
from pathlib import Path
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CLI = ROOT / "xiryu-forge-rs/target/release/xiryu"
DOMAIN = ("--domain", "protocol")
TRIGGERS = ("payment.owed", "env.stopped")
DEPTH = 6


def invoke(code, *args):
    p = subprocess.run([CLI, *args], cwd=HERE, capture_output=True, text=True, timeout=45)
    if p.returncode != code:
        raise AssertionError((args, p.returncode, p.stdout[-500:], p.stderr))
    return p.stdout


def histories(graph, depth):
    """Keep paths even when they merge. Bound paths, not just distinct states."""
    if depth < 0:
        raise ValueError("negative search depth")
    initial, = graph["initial"]
    todo = deque([(initial, ())])
    paths = {}
    cutoff = False
    while todo:
        state, path = todo.popleft()
        if path in paths:
            raise ValueError("non-deterministic projection")
        paths[path] = state
        for edge in graph["edges"]:
            if state != edge["from"]:
                continue
            if len(path) == depth:
                cutoff = True
                continue
            action, = edge["actions"]
            todo.append((edge["to"], path + (action.split(".")[1],)))
    return paths, cutoff


def overlaps(paths, conditions):
    return {pair: [seq for seq, state in paths.items() if all(state[k] for k in pair)]
            for pair in combinations(conditions, 2)}


def search(depth=DEPTH):
    graph = json.loads(invoke(0, "compose", "--json", "--graph", "search.toml"))["model"]
    if graph["status"] != "Complete":
        raise ValueError("partial product")
    paths, cutoff = histories(graph["graph"], depth)
    hits = overlaps(paths, TRIGGERS)[TRIGGERS]
    result = dict(states=graph["states"], histories=len(paths), depth=depth, cutoff=cutoff,
                  hits=len(hits), status="REACHED" if hits else "CUTOFF" if cutoff else "UNREACHABLE")
    if hits:
        # A subsequence must still be executable and satisfy both predicates.
        long = max(hits, key=len)
        short = next(p for p in hits if iter_subsequence(p, long))
        result.update(long=long, reduced=short, shortest=hits[0])
    return result


def iter_subsequence(short, long):
    remaining = iter(long)
    return all(a in remaining for a in short)


def interpretations(path):
    if not __debug__:
        raise RuntimeError("run without -O")
    source = (HERE / "alternatives.dsl").read_text()
    inputs = ",".join(line.split()[1].rstrip(":") for line in source.splitlines()
                      if line.startswith("action "))
    witness = [*path, "report"]

    def ambiguity(model, observation, code):
        return json.loads(invoke(code, "ambiguity", *DOMAIN, "--input-actions", inputs,
                                 "--observe", observation, "--depth", str(DEPTH), "--json", model))

    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        model = HERE / "alternatives.dsl"
        local, adopted = tmp/"local.dsl", tmp/"adopted.dsl"
        free = "(next.case_failure -> owed) and ((owed and not stopped) -> next.case_failure)"
        if source.count(free) != 1:
            raise ValueError("unknown report rule")
        local.write_text(source.replace(free, "(next.case_failure <-> (owed and not stopped))"))
        adopted.write_text(source.replace(free, "(next.case_failure <-> owed)") +
                           "invariant done and global_failure -> case_failure\n")
        for spec in (model, local, adopted):
            assert "VERIFIED" in invoke(0, "check", *DOMAIN, spec)
            assert "SATISFIED" in invoke(0, "capability", *DOMAIN, spec,
                                         "--capability", " -> ".join(witness),
                                         "--capability", "submit_payment -> dispatch_async_checks -> report")
        # The two readings satisfy the original rules. Only the adopted one
        # satisfies the additional case attribution obligation.
        negative = tmp/"negative.dsl"
        negative.write_text(local.read_text() + "invariant done and global_failure -> case_failure\n")
        assert "VIOLATION" in invoke(1, "check", *DOMAIN, negative)
        structure = invoke(1, "structure", *DOMAIN, "--strict", model)
        assert "REACHABLE DEADLOCK" in structure and "report: NON-DETERMINISTIC" in structure
        summary = invoke(1, "meta", *DOMAIN, "--strict", "--verify-mutants-tv", "--check-properties", model)
        diverge = ambiguity(model, "case_failure", 1)
        assert diverge["status"] == "DIVERGENT"
        assert [a["action"] for a in diverge["common_inputs"]] == witness
        assert {diverge[k]["case_failure"] for k in ("observation_a", "observation_b")} == {True, False}
        assert ambiguity(model, "global_failure", 0)["status"] == "NO_DIVERGENCE"
        for fixed in (local, adopted):
            assert ambiguity(fixed, "case_failure", 0)["status"] == "NO_DIVERGENCE"
        delta = json.loads(invoke(1, "diff", *DOMAIN, "--json", local, adopted))
        assert delta["status"] == "CHANGED" and delta["step"] == len(witness)
        diff = json.loads(invoke(0, "distinguish", *DOMAIN, "--compare", adopted, "--json", local, "output.toml"))
        assert diff["model"]["input_sequence"] == witness
        return dict(inputs=witness, status=diverge["status"], first_difference=delta["step"],
                    observations=[diverge["observation_a"], diverge["observation_b"]],
                    meta=next(s for s in summary.splitlines() if s.startswith("[meta] Summary:")))


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("run without -O")
    found = search()
    print(json.dumps(found))
    print(json.dumps(interpretations(found["shortest"])))
