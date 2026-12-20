"""Score distinct first-failure histories; never fit the order to the holdout."""
from fractions import Fraction
import hashlib
import json


def history(doc):
    """Hash only the failing episode. Model-inferred hidden fields are not observations."""
    violation = doc["violation"]
    plan = doc["plan"]
    hidden = set(plan["hidden"])
    rows = plan["results"][violation["episode"]]["observations"]
    # A rejected transition can stop before its observation is appended to rows.
    events = []
    for i, request in enumerate(violation["log"]):
        state = rows[i]["state"] if i < len(rows) else violation["observed"]
        visible = {k: v for k, v in state.items() if k not in hidden} if state is not None else None
        events.append((request["op"], request.get("action"), request.get("outcome"), visible))
    data = json.dumps([events, violation["reason_code"]], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def prioritize(report, importance, costs, training=None):
    excluded = set(report["excluded"])
    known = set(report["baseline_detected"])
    n = report["comparable"]
    remaining = {}
    for field, run in report["candidates"].items():
        remaining[field] = {name: row["history"] for name, row in run["variants"].items()
                            if name not in excluded and row["outcome"] == "detected"}
    seen = set()
    ranking, metrics = [], {}
    fixed = iter(training["ranking"]) if training is not None else None

    def score(field):
        by_name = remaining[field]
        count = len({h for k, h in by_name.items() if k not in seen})
        return Fraction(count * importance.get(field, 1), costs.get(field, 1))

    while remaining:
        if fixed is None:
            field = min(remaining, key=lambda f: (-score(f), -len(set(remaining[f].values())), f))
        else:
            field = next(fixed)["field"]
        by_name = remaining[field]
        additional = by_name.keys() - seen
        traces = set(by_name.values())
        metrics[field] = dict(histories=len(traces), additional_histories=len({by_name[n] for n in additional}),
                              importance=importance.get(field, 1), cost=costs.get(field, 1),
                              detection_rate=len(by_name)/n if n else None,
                              additional_rate=len(additional)/n if n else None, score=float(score(field)))
        if training is not None:
            prior = training["candidates"][field]["variants"]
            observed = {row["history"] for row in prior.values() if row["outcome"] == "detected"}
            metrics[field]["unseen_histories"] = len(traces - observed)
        ranking.append(dict(field=field, detected=sorted(by_name), additional=sorted(additional)))
        seen.update(by_name)
        del remaining[field]
    report.update(ranking=ranking, priority=metrics, additional_detected=sorted(seen),
                  baseline_rate=len(known)/n if n else None, additional_rate=len(seen)/n if n else None)
