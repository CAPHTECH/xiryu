"""Compare externally supplied outcomes against all branches of small workflows."""
import json
from pathlib import Path
import tempfile

from discover import plan_adequacy
from probe import HERE, edit, run


def compare(text, cases):
    cf = plan_adequacy.cf
    spec, _, naming, roles, _ = cf.load_declarative_conformance_spec(text, "workflow")
    explored, reason = plan_adequacy.explore(cf._Model(spec, None, roles, naming))
    if not explored:
        raise ValueError(reason)
    paths, graph = explored
    start, = [k for k, path in paths.items() if not path]
    fields = json.loads(start)
    vocabulary = {action for edges in graph.values() for action in edges}
    results = []
    for case in cases:
        expected = case.get("expect", {})
        if not case["source"] or not case["steps"]:
            raise ValueError("need source and exact actions")
        if set(case["steps"]) - vocabulary:
            raise ValueError("unrecognized or globally unreachable input")
        if any(type(expected[k]) != type(fields[k]) for k in expected.keys() & fields.keys()):
            raise ValueError("incompatible expectation type")
        frontier = {start}
        for step in case["steps"]:
            frontier = {dst for k in frontier for dst in graph[k].get(step, ())}
        missing = sorted(expected.keys() - fields.keys())
        observed = sorted(expected.keys() & fields.keys())
        outcomes = [json.loads(k) for k in sorted(frontier)]
        projections = sorted({tuple(row[f] for f in observed) for row in outcomes})
        matches = tuple(expected[f] for f in observed) in projections
        if not frontier:
            status = "unreachable"
        elif not expected:
            status = "path_only"
        elif not matches:
            status = "conflict"
        elif missing:
            status = "missing_observation"
        elif len(projections) > 1:
            status = "alternative"
        else:
            status = "match"
        results.append(dict(case=case, status=status, missing=missing,
                            actual=[dict(zip(observed, row)) for row in projections]))
    return results


def experiment(folder):
    orders = (HERE/"identity/orders.dsl").read_text()
    flow = (HERE/"laws/fulfillment.dsl").read_text()
    weak = (HERE/"identity/aggregate.dsl").read_text()
    # Same accounting mutation used by law_study, with a separate oracle.
    broken = edit(orders, "forbid sent_a > 1 or sent_b > 1\nforbid total != sent_a + sent_b\n", "")
    broken = edit(broken, "next.total == sent_b + 1", "next.total == 1")
    delayed = edit(broken, "counter total 3", "counter total 3\nflags last_b")
    delayed = edit(delayed, "next.sent_a == 1 and next.total == 1",
                   "not next.last_b and ((last_b and sent_a == 1 and next.sent_a == 2 and next.total == 3) or "
                   "((not last_b or sent_a != 1) and next.sent_a == 1 and next.total == sent_b + 1))")
    delayed = edit(delayed, "next.sent_b == 1", "next.last_b and next.sent_b == 1")
    cases = json.loads((HERE/"external.json").read_text())
    result = {}
    for name, text, group in (("orders", orders, "orders"), ("accounting", broken, "orders"),
                              ("delayed", delayed, "orders"), ("aggregate", weak, "orders"), ("normal", flow, "cancel"),
                              ("overlap", edit(flow, "when not sent set cancelled", "set cancelled"), "cancel")):
        path = folder/f"{name}.dsl"
        path.write_text(text)
        if run("check", path)["status"] != "VERIFIED":
            raise ValueError(name)
        rows = compare(text, cases[group])
        for row in rows:
            steps = row["case"]["steps"]
            cap = run("capability", path, "--capability", "example: " + " -> ".join(steps))
            if (cap["status"] == "SATISFIED") != (row["status"] != "unreachable"):
                raise ValueError("native reachability disagrees")
        result[name] = rows
    return result


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        print(json.dumps(experiment(Path(tmp)), indent=2))
