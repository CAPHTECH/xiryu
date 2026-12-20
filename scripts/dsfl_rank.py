"""Rank static observation hints by additional confirmed detections on fixed plans."""
import argparse
from pathlib import Path
import json
import sys
import time
import tomllib

import dsfl_diagnose as diagnosis
import dsfl_plan as plans
import dsfl_source as source
from observation_priority import history, prioritize


def select(review, obs):
    ignored = tomllib.loads(obs.read_text(encoding="utf-8-sig")).get("ignore", [])
    sites, deferred = {}, []
    for op in review["operations"]:
        if "missing_action" in op:
            deferred.append(dict(symbol=op["symbol"], reason="missing_action"))
            continue
        for signal in op["signals"]:
            for hint in signal["candidates"]:
                field = hint["field"]
                origin = dict(symbol=op["symbol"], action=op["action"], lines=signal["lines"])
                if hint["review"] == "observe_hidden" and "$."+field in ignored and "mapping_example" in hint:
                    sites.setdefault(field, []).append(origin)
                elif hint["review"] != "check_semantics":
                    reason = "manual_projection" if hint["review"] == "observe_hidden" else hint["review"]
                    deferred.append(dict(origin, field=field, reason=reason))
    return sites, deferred


def evaluate(args, obs, inputs, variants, folder):
    """Only a confirmed single-case violation earns credit. Save each witness separately."""
    start = time.perf_counter()
    folder.mkdir()
    local = argparse.Namespace(**{**vars(args), "out": folder})
    result = dict(checks={}, variants={})
    paths = {}
    for stage, doc in inputs.items():
        path = diagnosis.write(folder/(stage+".json"), doc)
        ref = diagnosis.drive(local, args.cmd, path, obs)
        result["checks"][stage] = diagnosis.evidence(ref)
        if ref["status"] != "CONFORMS":
            return result, ref["exit_code"]
        paths[stage] = path
    for index, (name, cmd) in enumerate(variants, 1):
        row = result["variants"][name] = dict(outcome="survived", attempts=[])
        for stage, path in paths.items():
            doc = diagnosis.drive(local, cmd, path, obs)
            item = dict(stage=stage, **diagnosis.evidence(doc))
            row["attempts"].append(item)
            if doc["status"] == "CONFORMS":
                continue
            row["outcome"] = "unresolved"
            v = doc.get("violation") or {}
            if (doc["status"] == "CONFORMANCE_VIOLATED" and v.get("episode") is not None
                    and v["reason_code"] != "IMPLEMENTATION_ERROR"):
                witness = diagnosis.verified_case(local, index, cmd, obs, plans.extract(doc), doc, history_key=history)
                if witness:
                    row.update(outcome="detected", stage=stage, witness=witness, history=history(doc))
            break
    result["elapsed_ms"] = round((time.perf_counter() - start) * 1000, 2)
    return result, 0


def cohort(args, review, sites, deferred, inputs, training=None):
    args.out.mkdir()
    diagnosis.write(args.out/"source.json", review)
    report = dict(order="fixed" if training is not None else "greedy",
                  schema="xiryu-ranking/v1", source="source.json", deferred=deferred,
                  candidates={}, scope="Fixed variants and plans. Individual observation gains only.")
    base, code = evaluate(args, args.obs, inputs, args.variant, args.out/"baseline")
    report["baseline"] = base
    if code:
        return report, code
    rows = base["variants"]
    survivors = [(name, cmd) for name, cmd in args.variant if rows[name]["outcome"] == "survived"]
    excluded = {k for k, row in rows.items() if row["outcome"] == "unresolved"}
    known = sorted(k for k, row in rows.items() if row["outcome"] == "detected")
    if training is not None:
        deferred.extend(dict(field=f, reason="no_training_order") for f in sites if f not in training["priority"])
        sites = {f: sites[f] for f in training["priority"]}
    if sites and (survivors or training is not None):
        for obs in diagnosis.suggest_projections(args.obs, args.out):
            field, = diagnosis.check_projection(args.obs, obs)
            if field not in sites:
                continue
            digest = plans.tp.digest(plans.runner._read_input(obs))
            rebound = {stage: dict(doc, inputs=dict(doc["inputs"], obs=digest))
                       for stage, doc in inputs.items()}
            run, code = evaluate(args, obs, rebound, survivors, args.out/obs.stem)
            report["candidates"][field] = dict(run, sites=sites[field], projection=obs.name,
                                               directory=obs.stem)
            if code:
                return report, code
            for name, row in run["variants"].items():
                if row["outcome"] == "unresolved":
                    excluded.add(name)
    elif sites:
        deferred.extend(dict(field=f, reason="no_survivors") for f in sites)
    report.update(baseline_detected=known, excluded=sorted(excluded), comparable=len(rows)-len(excluded))
    prioritize(report, args.importance, args.cost, training)
    return report, 3 if deferred or excluded or survivors else 0


def weights(entries, fields):
    result = {}
    for field, value in entries:
        if field not in fields or field in result or not 1 <= int(value) <= 1_000_000:
            raise ValueError("use each eligible observation once per option with weight 1..1000000")
        result[field] = int(value)
    return result


def rank(args):
    review = source.inspect(args)
    sites, deferred = select(review, args.obs)
    args.importance = weights(args.importance, sites)
    args.cost = weights(args.cost, sites)
    plan = plans.generate(args)
    plan["check_properties"] = True
    inputs = dict(requirements=plan, pbt=diagnosis.load_pbt(args.pbt_plan, plan))
    report, code = cohort(args, review, sites, deferred.copy(), inputs)
    if args.holdout and "ranking" in report:
        # Only the development set chooses the order. Evaluate the same cases separately.
        validate = argparse.Namespace(**{**vars(args), "out": args.out/"holdout", "variant": args.holdout})
        held, status = cohort(validate, review, sites, deferred, inputs, report)
        held["exit_code"] = status
        report["holdout"] = held
        if status:
            code = status
    return report, code


def main():
    p = argparse.ArgumentParser(description=__doc__)
    source.source_options(p)
    p.add_argument("--req", type=Path, required=True)
    p.add_argument("--cmd", required=True, help="original disposable driver")
    p.add_argument("--variant", nargs=2, action="append", required=True, metavar=("NAME", "COMMAND"))
    p.add_argument("--holdout", nargs=2, action="append", default=[], metavar=("NAME", "COMMAND"),
                   help="evaluate separate variants after fixing the ranking")
    p.add_argument("--importance", nargs=2, action="append", default=[], metavar=("FIELD", "WEIGHT"))
    p.add_argument("--cost", nargs=2, action="append", default=[], metavar=("FIELD", "UNITS"))
    p.add_argument("--pbt-plan", type=Path, required=True, help="fixed strict PBT plan")
    p.add_argument("--out", type=Path, required=True, help="new directory")
    p.add_argument("--timeout", type=int, default=30)
    p.add_argument("--boundaries", metavar="ACTION")
    args = p.parse_args()
    all_trials = args.variant + args.holdout
    if not 1 <= args.timeout <= 3600 or len({name for name, _ in all_trials}) != len(all_trials):
        p.error("use unique variant names and a timeout in 1..3600 seconds")
    try:
        if args.holdout:
            used = {tuple(plans.runner.split_llm_cmd(cmd)) for _, cmd in args.variant}
            if any(tuple(plans.runner.split_llm_cmd(cmd)) in used for _, cmd in args.holdout):
                raise ValueError("holdout commands must differ from development commands")
        report, code = rank(args)
        report["exit_code"] = code
        diagnosis.write(args.out/"report.json", report)
        print(json.dumps(report, indent=2))
        return code
    except (ValueError, OSError, SyntaxError, KeyError, TypeError, IndexError, AttributeError,
            plans.runner.XiryuError) as exc:
        print(f"dsfl_rank: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
