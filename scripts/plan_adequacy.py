"""Read-only analysis of one successful serial run. No proof or mutation verdicts."""
from collections import deque
import json

import conformance as cf

MAX_ASSIGNMENTS = 1024
MAX_ACTIONS = 16
MAX_EXAMPLES = 16  # per metric, independent of the counts


def state_key(state):
    # Public values can include both integers and booleans. Python equates 1 and True.
    return json.dumps(state, sort_keys=True, separators=(",", ":"), allow_nan=False)


def observed(model, report):
    """Only count fully known states and consecutive, unambiguous applied steps."""
    domains = {}
    for name in model.names:
        for value in model._domain(name):
            for key, public in model.pub_state({name: value}).items():
                domains.setdefault(key, set()).add(state_key(public))
    states, edges, pairs, rejected = set(), set(), set(), set()
    starts = set()
    ambiguous = 0
    for case in report["plan"]["results"]:
        previous = last_edge = None
        for index, row in enumerate(case["observations"]):
            state = row["state"]
            count = row["candidates"]
            if (type(count) is not int or count < 1 or not isinstance(state, dict)
                    or any(k not in domains or state_key(v) not in domains[k] for k, v in state.items())):
                raise ValueError("invalid observation in conformance evidence")
            current = None
            if count == 1:
                if state.keys() != domains.keys():
                    raise ValueError("singleton observation missing state fields")
                current = state_key(state)
                states.add(current)
            else:
                ambiguous += 1
            if not index and current is not None:
                starts.add(current)
            if index:
                if row["op"] != "step" or row["outcome"] not in ("applied", "rejected"):
                    raise ValueError("invalid step in conformance evidence")
                action = row["action"]
                if row["outcome"] == "rejected" and previous is not None:
                    if current != previous:
                        raise ValueError("rejected action changed confirmed state")
                    rejected.add((previous, action))
                if row["outcome"] == "applied" and previous is not None and current is not None:
                    edges.add((previous, action, current))
                    if last_edge:
                        pairs.add((*last_edge, action))
                    last_edge = (previous, action)
                else:
                    last_edge = None
            previous = current
    return dict(states=states, transitions=edges, ordered_pairs=pairs), ambiguous, rejected, starts


def explore(model):
    """BFS from all valid starts. Do not publish partial graphs as denominators."""
    if any(role != "input" for role in model.roles.values()):
        return None, "environment_actions"
    if len(model.actions) > MAX_ACTIONS:
        return None, "action_limit"
    states = model.all_states(MAX_ASSIGNMENTS)
    if states is None:
        return None, "assignment_limit"
    queue = deque()
    paths = {}
    for s in states:
        if all(cf.domain_tv._eval_a(i, s, None) for i in model.spec.inits):
            key = state_key(model.pub_state(s))
            queue.append((key, s))
            paths[key] = []
    if not queue:
        return None, "no_initial_state"
    graph = {}
    # Avoid keeping a copy of a long public state for every incoming edge.
    keys = {cf._key(s, model.names): state_key(model.pub_state(s)) for s in states}
    try:
        while queue:
            src, state = queue.popleft()
            graph[src] = {}
            for action, internal in model.to_internal.items():
                for target in model.successors(internal, state):
                    dst = keys[cf._key(target, model.names)]
                    if dst not in paths:
                        paths[dst] = paths[src] + [action]
                        queue.append((dst, target))
                    graph[src].setdefault(action, set()).add(dst)
    except (cf._EnumTooLarge, cf._BudgetExceeded):
        return None, "successor_limit"
    return (paths, graph), None


def targets(graph):
    # Project away the intermediate and final states only for the order metric.
    for src, outgoing in graph.items():
        yield "states", src, src, []
        for first, destinations in outgoing.items():
            seconds = set()
            for dst in sorted(destinations):
                yield "transitions", (src, first, dst), src, [first]
                seconds.update(graph[dst])
            for second in sorted(seconds):
                yield "ordered_pairs", (src, first, second), src, [first, second]


def analyze(model, report, outcomes):
    settings = report["settings"]
    plan = report["plan"]
    if (settings.get("check_init") is not True or settings.get("parallel_rate") != 0
            or report.get("violation") is not None or type(report["exit_code"]) is not int
            or report.get("roles") != {model.pub(k): v for k, v in model.roles.items()}):
        raise ValueError("analysis needs a serial conformance run with initial checks and matching roles")
    if "pbt" in report or report.get("spec_domain") != plan["document"]["domain"]:
        raise ValueError("replay a fixed plan with the same domain for analysis")
    confirmed, ambiguous, rejected, starts = observed(model, report)
    closure, reason = explore(model)
    gaps = []
    metrics = {name: [len(items), None] for name, items in confirmed.items()}
    if closure:
        paths, graph = closure
        if not starts <= {s for s, path in paths.items() if not path}:
            raise ValueError("reset outside the model initial states")
        for counts in metrics.values():
            counts[1] = 0
        missing = dict.fromkeys(metrics, 0)
        for kind, item, src, suffix in targets(graph):
            metrics[kind][1] += 1
            if item in confirmed[kind]:
                confirmed[kind].remove(item)
                continue
            missing[kind] += 1
            if missing[kind] <= MAX_EXAMPLES:
                target = dict(kind=kind, start=json.loads(src), actions=suffix)
                if kind == "transitions":
                    target["end"] = json.loads(item[2])
                gaps.append(dict(target=target, fact="not_confirmed", path_hint=paths[src] + suffix))
        if any(confirmed.values()):
            raise ValueError("confirmed observations outside the reachable graph")
    action_gaps = []
    for action, internal in model.to_internal.items():
        counts = outcomes.get(action)
        if model.roles[internal] != "input" or (counts and counts["applied"]):
            continue
        pointer = action.replace("~", "~0").replace("/", "~1")
        gap = dict(target=dict(kind="action", name=action), fact="rejected_only" if counts else "not_attempted",
                   evidence=[f"run.json#/coverage/actions/{pointer}"])
        if closure:
            start = next((s for s in graph if action in graph[s]), None)
            if start is None:
                gap["reachability"] = "unreachable_in_model"
            else:
                gap["path_hint"] = paths[start] + [action]
        action_gaps.append(gap)
    gaps = action_gaps + gaps
    for i, gap in enumerate(gaps, 1):
        gap["id"] = f"G{i}"
        if "path_hint" in gap:
            gap["estimated_steps"] = len(gap["path_hint"])
    rates = {name: n / total if total else None for name, (n, total) in metrics.items()}
    return dict(schema="xiryu-adequacy/v1",
                scope=dict(domain=plan["document"]["domain"], execution="serial",
                           exploration="complete" if closure else "incomplete", reason=reason,
                           formal_verification="not_evaluated", mutation_detection="not_evaluated"),
                model_settings=dict(mode=model.spec.mode, steps=model.spec.steps,
                                    assumptions=len(model.user_rules), properties=plan.get("properties")),
                evidence=dict(source="run.json", status=report["status"], settings=settings,
                              inputs=plan["document"]["inputs"], plan_sha256=plan["sha256"],
                              version=plan.get("version"), assurance=report.get("assurance"),
                              runtime_identity="unverified"),
                metrics=metrics, rates=rates, ambiguous_observations=ambiguous, outcomes=outcomes,
                rejected_pairs=[dict(state=json.loads(s), action=a) for s, a in sorted(rejected)],
                example_limit_per_metric=MAX_EXAMPLES, gaps=gaps)


def save(folder, analysis, report):
    lines = ["# Serial plan analysis", "CONFORMS applies only to the supplied run. No formal or mutation verdict."]
    if analysis["scope"]["reason"]:
        lines.append("Denominators unavailable: " + analysis["scope"]["reason"])
    for name, (count, total) in analysis["metrics"].items():
        lines.append(f"- {name}: {count}/{total if total is not None else '?'}")
    lines.append("Model paths are hints only. See analysis.json for examples and run.json for observations.")
    folder.mkdir()
    for filename, doc in (("analysis.json", analysis), ("run.json", report)):
        (folder/filename).write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (folder/"review.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
