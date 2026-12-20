"""Freeze planned traces and oracle before exposing the history."""
from itertools import product
from pathlib import Path
import json
import sys

from hypothesis import given, settings, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probe import run
from discover import plan_adequacy

actions = dict(zip("FGIRCEL", "forward back internal reflexive blocked early late".split()))
model = Path(__file__).with_name("machine.dsl")


def witness(word):
    case = "test: " + " -> ".join(actions[c] for c in word)
    check, = run("capability", model, "--capability", case)["checks"]
    if check["status"] != "SATISFIED":
        raise ValueError(case)
    return [[int(row["state"]["beta"]), row["state"]["rejected"]] for row in check["witness"][1:]]


def direct(word):
    state = 0
    trace = []
    for c in word:
        error = c in "CEL" or c == "F" and state == 1 or c == "G" and state == 0
        state = 1 if c == "F" else 0 if c in "GL" else state
        trace.append([state, error])
    return trace


def coverage(word, trace):
    return {(before[0], c) for before, c in zip([[0, False]] + trace, word)}


def plans():
    ai = json.loads(model.with_name("ai.json").read_text())["words"]
    generated = []

    @settings(max_examples=8, derandomize=True, database=None, deadline=None)
    @given(st.lists(st.sampled_from(list(actions)), min_size=4, max_size=4))
    def sample(seq):
        generated.append("".join(seq))
    sample()
    if len(generated) != 8 or run("check", model)["status"] != "VERIFIED":
        raise ValueError("budget or model check")
    # Select traces covering missing (source state, input) pairs, then adjacent input pairs.
    cf = plan_adequacy.cf
    spec, _, naming, roles, _ = cf.load_declarative_conformance_spec(model.read_text(), "workflow")
    explored, reason = plan_adequacy.explore(cf._Model(spec, None, roles, naming))
    if not explored:
        raise ValueError(reason)
    paths, graph = explored
    start, = [k for k, path in paths.items() if not path]

    def model_edges(word):
        node = start
        visited = set()
        for c in word:
            visited.add((int(json.loads(node)["beta"]), c))
            node, = graph[node][actions[c]]
        return visited

    chosen = ai[:8]
    pool = ["".join(seq) for seq in product(actions, repeat=4)]
    edges, pairs = set(), set()
    traces = {}
    for i in range(16):
        if i >= 8:
            word = max(pool, key=lambda w: (len(model_edges(w) - edges),
                                             len(set(zip(w, w[1:])) - pairs)))
            chosen.append(word)
            pool.remove(word)
        word = chosen[i]
        traces[word] = witness(word)
        if traces[word] != direct(word):
            raise ValueError("contract disagreement")
        edges.update(coverage(word, traces[word]))
        pairs.update(zip(word, word[1:]))
    return {"A": ai, "P": ai[:8] + generated, "X": chosen, "witness": traces}


if __name__ == "__main__":
    print(json.dumps(plans(), indent=2))
