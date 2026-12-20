"""Find departures from example laws on deterministic, small workflow graphs."""
import argparse
from itertools import combinations
import json
from pathlib import Path
import tempfile

from discover import plan_adequacy
from probe import HERE, edit, run

DATA = HERE/"laws"


def facts(before, action, after, flags, counts, previous):
    """A template only participates on steps that exercise its antecedent."""
    for left, right in combinations(flags, 2):
        if after[left] or after[right]:
            yield ("exclusive", left, right), not (after[left] and after[right])
    for flag in flags:
        if before[flag]:
            yield ("irreversible", flag), after[flag]
        yield ("requires", action, flag), before[flag]
    for field in counts:
        yield ("unchanged", action, field), before[field] == after[field]
        others = [c for c in counts if c != field]
        for a, b in combinations(others, 2):
            if after[field] or after[a] or after[b]:
                yield ("balance", field, a, b), after[field] == after[a]+after[b]
    if action == previous:
        yield ("idempotent", action), before == after


def mine(folder, name, text, req):
    path = folder/f"{name}.dsl"
    path.write_text(text)
    base = run("check", path)
    caps = run("capability", path, "--req", req)
    if base["status"] != "VERIFIED" or caps["status"] != "SATISFIED":
        raise ValueError("baseline or positive sequence failed")
    cf = plan_adequacy.cf
    spec, decl, naming, roles, _ = cf.load_declarative_conformance_spec(text, "workflow")
    explored, reason = plan_adequacy.explore(cf._Model(spec, None, roles, naming))
    if not explored:
        raise ValueError(reason)
    paths, graph = explored
    start, = [key for key, steps in paths.items() if not steps]
    if any(len(dests) != 1 for edges in graph.values() for dests in edges.values()):
        raise ValueError("need deterministic actions")
    flags = [d.domain_name for d in decl.decls if d.kind == "flag"]
    counts = [d.domain_name for d in decl.decls if d.kind == "counter"]
    states = {key: json.loads(key) for key in graph}
    supported, contradicted = {}, set()
    for check in caps["checks"]:
        if check["kind"] != "capability":
            raise ValueError("expected exact sequences")
        previous = None
        key = start
        for row in check["witness"][1:]:
            action = row["action"]
            target, = graph[key][action]
            if states[target] != row["state"]:
                raise ValueError("graph and native witness disagree")
            for law, ok in facts(states[key], action, states[target], flags, counts, previous):
                if ok:
                    supported.setdefault(law, set()).add(check["name"])
                else:
                    contradicted.add(law)
            previous, key = action, target
    hypotheses = supported.keys() - contradicted
    violations = {}
    for key, edges in graph.items():
        for action, destinations in edges.items():
            target, = destinations
            # Cover every edge and every pair of consecutive applications,
            # including histories that merge into a shorter path.
            for n in (1, 2):
                if n == 2 and action not in graph[target]:
                    continue
                src = key if n == 1 else target
                dst, = graph[src][action]
                steps = paths[key] + [action]*n
                for law, ok in facts(states[src], action, states[dst], flags, counts, action if n == 2 else None):
                    if ok or law not in hypotheses:
                        continue
                    if law not in violations or len(steps) < len(violations[law]):
                        violations[law] = steps
    # Check every proposed counterexample as an executable path in the native implementation.
    examples = []
    for law, steps in sorted(violations.items()):
        witness = run("capability", path, "--capability", "test: " + " -> ".join(steps))
        if witness["status"] != "SATISFIED":
            raise ValueError("unreplayable witness")
        rows = witness["checks"][0]["witness"]
        replayed = dict(facts(rows[-2]["state"], steps[-1], rows[-1]["state"], flags, counts,
                              steps[-2] if len(steps) >= 2 else None))
        if replayed.get(law) is not False:
            raise ValueError("native path does not violate candidate")
        examples.append(dict(law=list(law), examples=sorted(supported[law]), path=steps,
                             before=rows[-2]["state"], after=rows[-1]["state"]))
    return dict(model=name, states=len(paths), hypotheses=len(hypotheses), questions=examples)


def experiment(folder):
    flow = (DATA/"fulfillment.dsl").read_text()
    orders = (HERE/"identity/orders.dsl").read_text()
    orders = edit(orders, "forbid sent_a > 1 or sent_b > 1\nforbid total != sent_a + sent_b\n", "")
    # Keep the basic safety condition. Deliberately leave per-order accounting open.
    original = "next.sent_a == 1 and next.total == sent_b + 1"
    variants = {
        "fulfillment": flow,
        "overlap": edit(flow, "when not sent set cancelled", "set cancelled"),
        "authorization": edit(flow, "when approved and not cancelled", "when not cancelled"),
        "forget": edit(flow, "set cancelled", "set cancelled clear approved"),
    }
    notifications = {
        "orders": orders,
        "accounting": edit(orders, original, "next.sent_a == 1 and next.total == 1"),
        "interference": edit(orders, original, "next.sent_a == 1 and next.sent_b == 0 and next.total == 1"),
        "replay": edit(orders, original, "((sent_b == 1 and sent_a == 1 and next.sent_a == 2) or "
                       "((sent_b != 1 or sent_a != 1) and next.sent_a == 1)) and next.total == sent_b + 1"),
    }
    clarified = folder/"clarified.txt"
    clarified.write_text((DATA/"fulfillment.txt").read_text() +
                         "capability cancel_approved: approve -> cancel -> finish\n")
    return ([mine(folder, k, v, DATA/"fulfillment.txt") for k, v in variants.items()] +
            [mine(folder, k+"_clarified", variants[k], clarified) for k in ("fulfillment", "overlap")] +
            [mine(folder, k, v, DATA/"notify.txt") for k, v in notifications.items()])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        result = experiment(Path(tmp))
    if args.verify:
        if result != json.loads((DATA/"results.json").read_bytes()):
            raise SystemExit("law results changed")
        print("Matched law controls.")
    else:
        print(json.dumps(result, indent=2))
