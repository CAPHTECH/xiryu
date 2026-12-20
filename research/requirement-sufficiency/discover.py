"""Discover counter bounds in small workflow fixtures. No automated adoption."""
import argparse
import json
from pathlib import Path
import sys
import tempfile

from probe import API, HERE, ROOT, edit, run

sys.path[:0] = [str(ROOT/"scripts"), str(ROOT/"xiryu-forge")]
import plan_adequacy


def minimum_peak(paths, graph, values, actions):
    """Smallest possible peak along any realization of an exact positive sequence."""
    peaks = {state: values[state] for state, path in paths.items() if not path}
    for action in actions:
        successors = {}
        for state, peak in peaks.items():
            for target in graph[state].get(action, ()):
                cost = max(peak, values[target])
                successors[target] = min(cost, successors.get(target, cost))
        if not successors:
            raise ValueError("explicit graph disagrees with capability witness")
        peaks = successors
    return min(peaks.values())


def discover(folder, name, text, requirements, partition=()):
    path = folder / f"{name}.dsl"
    path.write_text(text, encoding="utf-8")
    baseline = run("check", path)
    result = dict(model=name, baseline=baseline["status"], candidates=[])
    if baseline["status"] != "VERIFIED":
        return dict(result, stop="existing_violation")

    cf = plan_adequacy.cf
    spec, decl, naming, roles, _ = cf.load_declarative_conformance_spec(text, "workflow")
    model = cf._Model(spec, None, roles, naming)
    explored, reason = plan_adequacy.explore(model)
    if explored is None:
        return dict(result, stop=reason)
    paths, graph = explored
    states = {key: json.loads(key) for key in paths}
    result["states"] = len(paths)
    caps = run("capability", path, "--req", requirements)
    result["requirements"] = {c["name"]: c["status"] for c in caps["checks"]}
    if caps["status"] != "SATISFIED":
        return dict(result, stop="existing_requirement_loss")
    sequences = {c["name"]: [e["action"] for e in c["witness"][1:]]
                 for c in caps["checks"] if c["kind"] == "capability"}
    if not sequences:
        return dict(result, stop="no_positive_sequences")
    result["separate_checks"] = [c["name"] for c in caps["checks"] if c["kind"] != "capability"]
    result["counters"] = {}
    for var in decl.decls:
        if var.kind != "counter" or var.is_internal:
            continue
        field = var.domain_name
        values = {key: state[field] for key, state in states.items()}
        levels = sorted(set(values.values()))
        peaks = {rule: minimum_peak(paths, graph, values, actions) for rule, actions in sequences.items()}
        result["counters"][field] = dict(reachable=levels, minimum_peaks=peaks)
        start = max(values[key] for key, path_steps in paths.items() if not path_steps)
        pair = None
        # Skip bounds that prevent all progress or merely restate the reachable maximum.
        for limit in levels[:-1]:
            if limit <= start:
                continue
            prop = f"{field} > {limit}"
            trial = folder / "candidate.dsl"
            trial.write_text(text + "\nforbid " + prop + "\n", encoding="utf-8")
            check = run("check", trial)
            if check["status"] != "VIOLATION":
                raise ValueError("explicit graph and independent check disagree on " + prop)
            blocked = [rule for rule, peak in peaks.items() if peak > limit]
            row = dict(forbid=prop, violated_by=check["witness"]["changes"],
                       incompatible_sequences=blocked,
                       decision="protect_sequence" if blocked else "ask")
            if partition:
                if pair is None:
                    pair = run("ambiguity", path, *partition, "--observe", field)
                row["comparison"] = pair["status"]
                if pair["status"] == "DIVERGENT":
                    outcomes = sorted(pair["observation_"+side][field] for side in ("a", "b"))
                    row["same_input"] = dict(inputs=[e["action"] for e in pair["common_inputs"]],
                                             outcomes=outcomes, separates=outcomes[0] <= limit < outcomes[1])
            result["candidates"].append(row)
    return result


def experiment(folder):
    webhook = (API/"payment_webhook_ambiguity.dsl").read_text()
    partition = ("--input-actions", "recv_payment_ok", "--internal-actions", "ship_order,dedup_ignore")
    req = HERE/"webhook.txt"
    reship = folder / "reship.txt"
    reship.write_text(req.read_text() + """
capability reship: recv_payment_ok -> ship_order -> recv_payment_ok -> ship_order
""")
    safe = edit(webhook, "when shipments < 2", "when shipments < 2 and not already_shipped")
    blocked = edit(webhook, "when payments_received < 2", "when payments_received < 1")
    retry = (API/"payment_v2_design.dsl").read_text()
    return [
        discover(folder, "webhook", webhook, req, partition),
        discover(folder, "reship_required", webhook, reship, partition),
        discover(folder, "guarded", safe, req, partition),
        discover(folder, "blocked", blocked, req, partition),
        discover(folder, "assertion_only", webhook+"\nforbid shipments > 1\n", req, partition),
        discover(folder, "retry", retry, API/"payment_v2_capabilities.txt"),
        discover(folder, "quota", (HERE/"quota.dsl").read_text(), HERE/"quota.txt"),
    ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        results = experiment(Path(tmp))
    if args.verify:
        if results != json.loads((HERE/"discovery.json").read_bytes()):
            raise SystemExit("discovery results changed")
        print(f"Matched {len(results)} discovery fixtures.")
    else:
        print(json.dumps(results, indent=2))
