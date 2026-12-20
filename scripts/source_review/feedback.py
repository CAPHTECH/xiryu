"""Compare a separately authored protocol against the same concrete requests."""
import json
import tempfile
import tomllib
from pathlib import Path

import dsfl_mutate as mutation
import dsfl_plan as plans
from . import iterations, preservation, structure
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
                             boundaries=None, timeout=30)
    trial.req.write_text(text + (more.read_text(encoding="utf-8") if more.exists() else ""), encoding="utf-8")
    mapping = tomllib.loads(trial.obs.read_text(encoding="utf-8-sig")).get("map", {})
    rule = {}
    if "$.review_length" in mapping.values():
        if not args.watch_sequence:
            raise ValueError("review_length requires --watch-sequence")
        rule = dict(kind="count", field="review_length", watch=args.watch_sequence)
    row["command"] = command(args, write(folder/"rule.json", rule))
    row["preservation"] = preservation.compare(args, trial)
    audit = structure.audit(trial)
    write(folder/"structure.json", audit)
    row["structure"] = audit["result"]
    row["check"] = check_model(trial, folder)
    fixed = generate(trial)
    write(folder/"plan.json", fixed)
    plan = combined(folder, fixed, probe, sample)
    row["replay"] = replay(trial, plan, row["command"])
    if row["preservation"]["status"] != "preserved":
        raise ValueError("original contract changed, inspect alternative.preservation")
    row["status"] = "review"
    return trial, plan, folder/"rule.json"


def compare(args, arms):
    project = args.project.resolve()
    source = args.source.resolve().relative_to(project)
    driver = args.driver.resolve().relative_to(project)
    edits = mutation.mutations
    ctx = mutation.options(args, project=project, source=source, driver=driver,
                           original=edits.sha(args.source.read_bytes()))
    rows, truncated = edits.manifest(args.source, args.function, 8)
    with tempfile.TemporaryDirectory() as td:
        if Path(td).resolve().is_relative_to(project):
            raise ValueError("temporary copies must be outside --project")
        for row in [None] + rows:
            root = Path(td)/("original" if row is None else row["id"])
            try:
                edits.prepare(ctx, root, row)
            except SyntaxError:
                if row is None:
                    raise
                row["build"] = "invalid"
                continue
            for label, (trial, plan, rule) in arms.items():
                cmd = command(mutation.options(args, driver=root/driver), rule)
                if row is None:
                    replay(trial, plan, cmd)
                else:
                    row[label] = mutation.measure(lambda: mutation.probe(trial, cmd, plan))
    valid = [r for r in rows if all(r.get(k, {}).get("outcome") in ("killed", "survived") for k in arms)]
    detected = {k: [r["id"] for r in valid if r[k]["outcome"] == "killed"] for k in arms}
    result = dict(comparable=[r["id"] for r in valid], excluded=[r["id"] for r in rows if r not in valid],
                  truncated=truncated, detected=detected, original=ctx.original, variants=rows,
                  scores={k: len(v)/len(valid) if valid else None for k, v in detected.items()},
                  survived={k: [r["id"] for r in valid if r["id"] not in v] for k, v in detected.items()})
    if "alternative" in arms:
        before, after = map(set, (detected["baseline"], detected["alternative"]))
        result.update(added=sorted(after-before), lost=sorted(before-after))
    return result


def evaluate(args, result, probe, requirements):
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
    if args.project:
        result["mutations"] = compare(args, arms)
    if args.candidate:
        iterations.record(args, result)


def summary(args, result, report):
    probe = report["probe"]
    rows = result["candidates"]
    ready = [r for r in rows if r["status"] == "review"]
    lines = ["# DSFL review", f"Model `{args.spec}` · source `{args.source}` · driver `{args.driver}`",
             f"Structure {result['baseline']['structure']} · {len(probe['differences'])}/{probe['compared']} differing comparisons · "
             f"{len(probe['no_path'])} without paths · {len(probe['rejected'])} rejected cases",
             f"Mechanical proposals {len(ready)}/{len(rows)} replayed · {len(result['drafts'])} API drafts need review"]
    if result["truncated"]:
        lines.append("Only the first eight differences were used.")
    for r in rows[:3]:
        status = r.get("reason", "replayed · structure " + r.get("structure", "unknown"))
        lines.append(f"- {r['directory']} · {r['field']} · {status[:155]}")
    for gap in probe["differences"][:2]:
        lines.append(f"- {gap['law']} · {', '.join(gap['actions'])} · probe cases {gap['cases']}")
    for draft in result["drafts"][:3]:
        lines.append(f"- {draft['symbol']} · {draft['finding']} · check {draft['boundary']}")
    if "pbt" in result:
        lines.append(f"PBT · {result['pbt']['episodes']} original episodes · seed 7")
    alt = result.get("alternative")
    if alt:
        lines.append(f"Alternative · {alt['status']} · check {alt.get('check', 'unknown')} · structure {alt.get('structure', 'unknown')} · "
                     + alt.get("reason", alt.get("replay", ""))[:200])
        current = result["history"][-1]
        lines.append(f"Round {current['round']} · original protocol checks {current['preservation']}")
        if current.get("removed_requirements"):
            lines.append(f"Review {len(current['removed_requirements'])} removed or rewritten requirements in history.")
        if "delta" in current:
            d = current["delta"]
            lines.append(f"Since round {d['previous']} · added {d['added']} · lost {d['lost']} · unresolved {d['unresolved']}")
    if "mutations" in result:
        m = result["mutations"]
        lines.append(f"Mutations · comparable {len(m['comparable'])} · excluded {m['excluded']} · truncated {m['truncated']}")
        for label, ids in m["detected"].items():
            lines.append(f"- {label} · detected {len(ids)} · survived {m['survived'][label]}")
        if "added" in m:
            lines.append(f"- Added {m['added']} · lost {m['lost']}")
    if alt and alt["status"] == "unconfirmed":
        lines.append("Revise the alternative before comparing detection rates.")
    elif result.get("mutations", {}).get("lost") or (alt and current.get("delta", {}).get("lost")):
        lines.append("Investigate lost detections before adoption.")
    else:
        lines.append("Check the intended contract and use fresh examples before adoption.")
    lines.append(f"Evidence in `{args.propose}` · source.json, report.json, structure.json and candidate directories.")
    return "\n".join(lines) + "\n"


def review(args, report, model, text, obs):
    result, requirements = proposals(args, report, model, text, obs)
    if args.candidate or args.project:
        evaluate(args, result, report["probe"]["plan"], requirements)
    write(args.propose/"report.json", result)
    (args.propose/"review.md").write_text(summary(args, result, report), encoding="utf-8")
    return result
