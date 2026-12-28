"""Compare incremental effort under mutually exclusive futures, without probabilities."""
import json
import math
from pathlib import Path
import sys
import tomllib


def minimax(regrets, worlds):
    worst = {s: max(row[w] for w in worlds) for s, row in regrets.items() if set(worlds) <= row.keys()}
    if not worst:
        raise ValueError("no strategy meets the hard constraints across these futures")
    value = min(worst.values())
    return {"worst": worst, "value": value, "choices": [s for s, n in worst.items() if n == value]}


def evaluate(plan, context, case, lost):
    now = plan["now"]
    later = dict(plan["later"])
    if "later_roles" in case:
        later["roles"] = case["later_roles"]
    values = [*now.values(), *later.values(), case.get("loss", 0)]
    values.extend(spec.get("per_unit", 0) for spec in plan["future"].values())
    if now.keys() != later.keys() or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0
                                         for v in values):
        raise ValueError("invalid cost assumptions")
    worlds = plan["future"]
    costs, excluded = {}, {}
    for name, (db, *features) in plan["strategies"].items():
        passed = set(context[db])
        if not {"integrity", "existing"} <= passed:
            raise ValueError(f"baseline obligations failed for {db}")
        installed = set(features)
        if {"scoped", "offboard", "promotion"} <= passed:
            installed.add("roles")
        if "report" in installed and "capture" not in installed:
            raise ValueError("report needs capture")
        row = {}
        for world, spec in worlds.items():
            needs, remove = set(spec["needs"]), set(spec.get("remove", []))
            if needs & remove or not (needs | remove) <= now.keys():
                raise ValueError(f"invalid future {world}")
            missing = lost and "capture" in needs - installed
            if missing and case.get("require_history"):
                excluded.setdefault(name, []).append(world)
                continue
            parts = dict(upfront=sum(now[f] for f in installed),
                         adaptation=sum(later[f] for f in needs - installed),
                         removal=len(installed & remove) * spec.get("per_unit", 0),
                         history_loss=case["loss"] if missing else 0)
            total = sum(parts.values())
            if not math.isfinite(total):
                raise ValueError(f"non-finite total for {name} in {world}")
            row[world] = dict(**parts, total=total)
        costs[name] = row
    # Hindsight can choose any strategy feasible in this particular world.
    best = {}
    for w in worlds:
        totals = [row[w]["total"] for row in costs.values() if w in row]
        if not totals:
            raise ValueError(f"no feasible strategy in {w}")
        best[w] = min(totals)
    regrets = {s: {w: parts["total"] - best[w] for w, parts in row.items()} for s, row in costs.items()}
    result = minimax(regrets, worlds)
    questions = {}
    for question, yes in plan["questions"].items():
        if not set(yes) < set(worlds) or not yes:
            raise ValueError(f"invalid partition {question}")
        positive = minimax(regrets, yes)
        negative = minimax(regrets, set(worlds) - set(yes))
        bound = max(positive["value"], negative["value"])
        questions[question] = dict(yes=positive, no=negative, reduction=result["value"] - bound)
    return dict(**result, costs=costs, best=best, regrets=regrets, excluded=excluded, questions=questions)


def compare(folder, plan_path):
    plan = tomllib.loads(plan_path.read_text())
    paths = json.loads((folder / "histories.json").read_text())
    lost = paths["early"]["historical_grant"] and not paths["late"]["historical_grant"]
    if not lost:
        raise ValueError("unexpected grant history, review the model before ranking")
    context = json.loads((folder / "context.json").read_text())["context"]["incidences"]
    results = {}
    for name, case in plan["case"].items():
        result = evaluate(plan, context, case, lost)
        results[name] = result
        print(name, result["choices"], result["value"], result["worst"])
    (folder / "regret.json").write_text(json.dumps(results, indent=2) + "\n")
    (folder / "assumptions.json").write_text(json.dumps(plan, indent=2) + "\n")
    # Inclusion order applies only to additive futures. Removal paths need a different model.
    additive = {w: set(v["needs"]) for w, v in plan["future"].items() if not v.get("remove")}
    pairs = [dict(lower=a, upper=b) for a in additive for b in additive if additive[a] < additive[b]]
    (folder / "order.json").write_text(json.dumps({"pairs": pairs}, indent=2) + "\n")

if __name__ == "__main__":
    compare(Path(sys.argv[1]), Path(sys.argv[2]) if len(sys.argv) > 2 else Path(__file__).with_name("paths.toml"))
