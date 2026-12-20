"""Compare a separately authored protocol against the same concrete requests."""
import json
import shlex
import tempfile
import tomllib
from pathlib import Path

import dsfl_mutate as mutation
import dsfl_plan as plans
from . import driver_review, iterations, preservation, structure
from .proposals import check_model, command, generate, proposals, replay, write


def combined(folder, fixed, probes, sample):
    # Reuse actions, never the previous model's expected states.
    cases = list(fixed["cases"])
    for group, plan in (("structure", probes), ("sample", sample)):
        for i, case in enumerate(plan["cases"]):
            cases.append(dict(id=f"review/{group}/{i}", purpose="strict_probe", steps=case["steps"]))
    return write(folder/"combined.json", dict(fixed, cases=cases))


def alternative(args, text, probe, sample, row):
    folder = args.propose/"alternative"
    folder.mkdir()
    for name in ("model.dsl", "obs.toml"):
        (folder/name).write_bytes((args.candidate/name).read_bytes())
    more = args.candidate/"required.txt"
    trial = mutation.options(args, spec=folder/"model.dsl", obs=folder/"obs.toml", req=folder/"required.txt",
                             driver=args.candidate_driver or args.driver, boundaries=None, timeout=30)
    trial.req.write_text(text + (more.read_text(encoding="utf-8") if more.exists() else ""), encoding="utf-8")
    mapping = tomllib.loads(trial.obs.read_text(encoding="utf-8-sig")).get("map", {})
    rule = {}
    if "$.review_length" in mapping.values():
        if not args.watch_sequence:
            raise ValueError("review_length requires --watch-sequence")
        rule = dict(kind="count", field="review_length", watch=args.watch_sequence)
    row["command"] = command(trial, write(folder/"rule.json", rule))
    row["preservation"] = preservation.compare(args, trial)
    extra = preservation.load(trial)[1] - preservation.load(args)[1]
    if extra:
        row["extra_properties"] = sorted(extra)
    audit = structure.audit(trial)
    write(folder/"structure.json", audit)
    row["structure"] = audit["result"]
    row["check"] = check_model(trial, folder)
    fixed = generate(trial)
    write(folder/"plan.json", fixed)
    if row["preservation"]["status"] == "preserved":
        added = row["preservation"].get("added", [])
        row["sources"] = driver_review.sources(args.candidate, fixed, added)
        if args.candidate_driver or added:
            driver_review.check(args, trial, fixed, row)
    plan = combined(folder, fixed, probe, sample)
    row["replay"] = replay(trial, plan, row["command"])
    if row["preservation"]["status"] != "preserved":
        reason = row["preservation"].get("reason", "original contract changed")
        raise ValueError(f"{reason}, inspect alternative.preservation")
    row["status"] = "review"
    return trial, plan, folder/"rule.json"


def compare(args, arms):
    project = args.project.resolve()
    source = args.source.resolve().relative_to(project)
    driver = args.driver.resolve().relative_to(project)
    edits = mutation.mutations
    ctx = mutation.options(args, project=project, source=source, driver=driver, timeout=30,
                           original=edits.sha(args.source.read_bytes()))
    drivers = {name: trial.driver.resolve().relative_to(project) for name, (trial, _, _) in arms.items()}
    methods = list(arms)
    if args.unit:
        edits.local_path(project, args.unit)
        methods.append("unit")
    rows, truncated = edits.manifest(args.source, args.function, 8)
    with tempfile.TemporaryDirectory() as td:
        if Path(td).resolve().is_relative_to(project):
            raise ValueError("temporary copies must be outside --project")
        for index, row in enumerate([None] + rows + ([None] if args.verify_target else [])):
            root = Path(td)/(f"control{index}" if row is None else row["id"])
            try:
                for label in methods:
                    edits.prepare(ctx, root/label, row)
            except SyntaxError:
                if row is None:
                    raise
                row["build"] = "invalid"
                continue
            if args.unit:
                unit = mutation.measure(lambda: mutation.unit(ctx, root/"unit", row))
                if row is None:
                    if unit["outcome"] != "survived":
                        raise ValueError("unit reporter must pass on original")
                else:
                    row["unit"] = unit
            for label, (trial, plan, rule) in arms.items():
                cmd = command(mutation.options(args, driver=root/label/drivers[label]), rule)
                argv = edits.instrument(shlex.split(cmd), root/label, ctx, row)
                cmd = shlex.join(argv)
                if row is None:
                    edits.checked(argv, lambda: dict(status=replay(trial, plan, cmd)))
                else:
                    row[label] = mutation.measure(lambda: mutation.probe(trial, cmd, plan))
    valid = [r for r in rows if all(r.get(k, {}).get("outcome") in ("killed", "survived") for k in methods)]
    detected = {k: [r["id"] for r in valid if r[k]["outcome"] == "killed"] for k in methods}
    result = dict(comparable=[r["id"] for r in valid], excluded=[r["id"] for r in rows if r not in valid],
                  truncated=truncated, detected=detected, original=ctx.original, variants=rows,
                  scores={k: len(v)/len(valid) if valid else None for k, v in detected.items()},
                  survived={k: [r["id"] for r in valid if r["id"] not in v] for k, v in detected.items()})
    if args.verify_target:
        result["target_controls"] = dict(before=ctx.original, restored=ctx.original, status="passed")
    if args.unit:
        unit = set(detected["unit"])
        result["unit_comparison"] = {}
        for label in arms:
            kills = set(detected[label])
            result["unit_comparison"][label] = dict(
                shared=sorted(unit & kills), additional=sorted(kills-unit), unit_only=sorted(unit-kills),
                missed=sorted(set(result["comparable"])-unit-kills),
                combined_score=len(unit | kills)/len(valid) if valid else None)
    if "alternative" in arms:
        before, after = map(set, (detected["baseline"], detected["alternative"]))
        result.update(added=sorted(after-before), lost=sorted(before-after))
    if args.explain_survivors:
        from . import survivors
        result["explanations"] = survivors.explain(ctx, result, arms, drivers)
    return result


def evaluate(args, result, report, requirements):
    probe = report["probe"]["plan"]
    out = args.propose
    base = mutation.options(args, out=out, cmd=result["baseline"]["command"],
                            seed=7, depth=12, episodes=8, timeout=30)
    sample = json.loads(mutation.generate_sample(base).read_bytes())
    plan = combined(out, json.loads((out/"plan.json").read_bytes()), probe, sample)
    result["baseline"]["combined"] = replay(base, plan, base.cmd)
    result["pbt"] = dict(seed=base.seed, episodes=len(sample["cases"]), depth=base.depth)
    arms = dict(baseline=(base, plan, out/"original.json"))
    if args.candidate:
        row = result["alternative"] = {"status": "unconfirmed", "preservation": {"status": "unchecked"}}
        try:
            arms["alternative"] = alternative(args, requirements, probe, sample, row)
        except (OSError, ValueError, plans.runner.XiryuError) as exc:
            row["reason"] = str(exc)[:500]
    if args.function:
        result["mutations"] = compare(args, arms)
    if args.explain_survivors:
        from . import survivors
        result["priorities"] = survivors.priorities(result["mutations"])
    if args.unit_gaps:
        from . import unit_gaps
        result["unit_gaps"] = unit_gaps.inspect(args, report, arms)


def summary(args, result, report):
    probe = report["probe"]
    rows = result["candidates"]
    ready = [r for r in rows if r["status"] == "review"]
    lines = ["# DSFL review", f"Model `{args.spec}` · source `{args.source}` · driver `{args.driver}`",
             f"Structure {result['baseline']['structure']} · {len(probe['differences'])}/{probe['compared']} differing comparisons · "
             f"{len(probe['no_path'])} without paths · {len(probe['rejected'])} rejected cases",
             f"Mechanical proposals {len(ready)}/{len(rows)} replayed · {len(result['drafts'])} API drafts need review"]
    if "unit_gaps" in result:
        sample = result["unit_gaps"]
        lines.append(f"Unit calls · {sample['status']} · --focus unit-gaps · assertions unchecked")
    decision = result["diagnosis"]["decision"]
    detail = ", ".join(decision["reasons"]) or "manual review required"
    lines.append(f"Decision {decision['status']} · {detail} · --focus decision or gaps")
    if "priorities" in result:
        lines.append("Survivors · --focus priorities or survivor/ID · sampled, equivalence unknown")
        for entry in result["priorities"][:3]:
            lines.append(f"- {entry['id']} · {entry['arm']} · {entry['next']}")
    if result["truncated"]:
        lines.append("Only the first eight differences were used.")
    indirect = [op for op in report["operations"] if "missing_action" in op and op.get("observed_via")]
    for op in indirect[:3]:
        lines.append(f"- {op['symbol']} · missing action · observed via {op['observed_via']}")
    for r in rows[:3]:
        status = r.get("reason", "replayed · structure " + r.get("structure", "unknown"))
        lines.append(f"- {r['directory']} · {r['field']} · {status[:155]}")
    for gap in probe["differences"][:2]:
        lines.append(f"- {gap['law']} · {', '.join(gap['actions'])} · probe cases {gap['cases']}")
    for draft in result["drafts"][:3]:
        hint = ""
        if draft["finding"] == "input_not_sampled":
            gap = draft["evidence"]
            hint = f" · {gap['parameter']} in case {gap['case']} step {gap['step']}"
        lines.append(f"- {draft['symbol']} · {draft['finding']} · check {draft['boundary']}{hint}")
    if "pbt" in result:
        lines.append(f"PBT · {result['pbt']['episodes']} original episodes · seed 7")
    alt = result.get("alternative")
    if alt:
        lines.append(f"Alternative · {alt['status']} · check {alt.get('check', 'unknown')} · structure {alt.get('structure', 'unknown')} · "
                     + alt.get("reason", alt.get("replay", ""))[:200])
        if "driver_check" in alt:
            check = alt["driver_check"]
            lines.append(f"Driver {check['status']} · {check['cases']} shared cases · inspect alternative for API evidence")
        if "sources" in alt:
            count = sum(r["kind"] == "hypothesis" for r in alt["sources"]["requirements"].values())
            lines.append(f"Requirements · {count} hypotheses · all sources unverified")
        current = result["history"][-1]
        lines.append(f"Round {current['round']} · original protocol checks {current['preservation']}")
        guard = result["retention"]
        lines.append(f"Retention {guard['status']} · reference round {guard['compared_to']} · "
                     f"lost {guard['lost']} · unchecked {guard['unchecked']}")
        if guard["lost_cases"]:
            case = guard["lost_cases"][0]
            actions = [s["action"] for s in case["steps"]]
            lines.append(f"Missing {len(guard['lost_cases'])} fixed cases · {case['id']} · {actions[:8]}")
        if current.get("removed_requirements"):
            lines.append(f"Review {len(current['removed_requirements'])} removed or rewritten requirements in history.")
        if "delta" in current:
            d = current["delta"]
            lines.append(f"Since round {d['previous']} · added {d['added']} · lost {d['lost']} · unresolved {d['unresolved']}")
    if "mutations" in result:
        m = result["mutations"]
        lines.append(f"Mutations · comparable {len(m['comparable'])} · excluded {m['excluded']} · truncated {m['truncated']}")
        if not m["comparable"]:
            lines.append("No comparable edits · scores unavailable")
        for label, ids in m["detected"].items():
            lines.append(f"- {label} · detected {len(ids)} · survived {m['survived'][label]}")
        for label, delta in m.get("unit_comparison", {}).items():
            lines.append(f"- {label} vs unit · additional {delta['additional']} · missed by both {delta['missed']}")
        if "added" in m:
            lines.append(f"- Added {m['added']} · lost {m['lost']}")
    if alt and alt["status"] == "unconfirmed":
        lines.append("Revise the alternative before comparing detection rates.")
    elif alt and guard["status"] == "hold":
        lines.append("Hold adoption. Inspect --focus retention, restore lost checks and rerun.")
    elif result.get("mutations", {}).get("lost") or (alt and current.get("delta", {}).get("lost")):
        lines.append("Investigate lost detections before adoption.")
    else:
        lines.append("Check the intended contract and use fresh examples before adoption.")
    lines.append(f"Evidence in `{args.propose}` · source.json, report.json, structure.json and candidate directories.")
    return "\n".join(lines) + "\n"


def review(args, report, model, text, obs):
    result, requirements = proposals(args, report, model, text, obs)
    if args.unit_gaps:
        result["baseline"]["mapped_fields"] = len(tomllib.loads(obs.lstrip("\ufeff")).get("map", {}))
    if args.candidate or args.project:
        evaluate(args, result, report, requirements)
    if args.explain_survivors:
        symbol = next((op["symbol"] for op in report["operations"]
                       if op["symbol"].split(".")[-1] == args.function), args.function)
        for value in result["mutations"]["explanations"].values():
            value["symbol"] = symbol
    from .diagnosis import integrate
    reference = iterations.record(args, result) if args.candidate else None
    integrate(args, result, report)
    if (reference is not None and result["diagnosis"]["decision"]["status"] == "hold"
            and (args.max_rounds or args.unit_gaps or result["alternative"].get("sources", {}).get("observations"))):
        result["retention"]["reference"] = reference
    write(args.propose/"report.json", result)
    (args.propose/"review.md").write_text(summary(args, result, report), encoding="utf-8")
    return result
