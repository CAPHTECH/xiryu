"""Read bounded excerpts from a saved review without running the driver."""
import argparse
import json
from pathlib import Path


def excerpt(folder, focus):
    if focus == "summary":
        return (folder/"review.md").read_text(encoding="utf-8")
    name, _, key = focus.partition("/")
    if focus == "decision" or ((focus == "gaps" or name == "gap") and not (folder/"analysis.json").exists()):
        diagnosis = json.loads((folder/"report.json").read_bytes())["diagnosis"]
        if focus == "decision":
            return diagnosis["decision"]
        if focus == "gaps":
            return [{k: g[k] for k in ("id", "kind", "target")} for g in diagnosis["gaps"]]
        return next(g for g in diagnosis["gaps"] if g["id"] == key)
    if focus == "gaps" or name == "gap":
        analysis = json.loads((folder/"analysis.json").read_bytes())
        if analysis["schema"] != "xiryu-adequacy/v1":
            raise ValueError("unsupported analysis")
        if focus == "gaps":
            return dict(scope=analysis["scope"], metrics=analysis["metrics"],
                        examples=[(g["id"], g["target"].get("name", g["target"]["kind"])) for g in analysis["gaps"]])
        return next(g for g in analysis["gaps"] if g["id"] == key)
    if name in ("trace", "operation"):
        source = json.loads((folder/"source.json").read_bytes())
        if name == "trace" and key.isdecimal():
            return source["probe"]["traces"][int(key)]
        if name == "operation":
            return next(row for row in source["operations"] if row["symbol"] == key)
    report = json.loads((folder/"report.json").read_bytes())
    if focus == "retention":
        return {k: v for k, v in report["retention"].items() if k != "reference"}
    if focus == "priorities":
        return report["priorities"]
    if name in ("survivor", "links", "code", "conditions", "evidence"):
        item = report["mutations"]["explanations"][key]
        arms = item["arms"]
        if name == "code":
            return item["code"]
        if name == "links":
            return {arm: trace["links"] for arm, trace in arms.items()}
        if name == "conditions":
            return arms["unit"]["reporter_conditions"]
        if name == "evidence":
            return item
        return dict(symbol=item["symbol"], line=item["line"], before=item["before"], after=item["after"],
                    arms={arm: {k: v for k, v in trace.items() if k not in
                                ("links", "reporter_conditions", "next")}
                          for arm, trace in arms.items()})
    if name in ("requirement", "action", "api"):
        matches = []
        for edit, item in report["mutations"]["explanations"].items():
            for arm, trace in item["arms"].items():
                hits = [link for link in trace["links"]
                        if (item["symbol"] if name == "api" else link[name]) == key]
                if hits:
                    matches.append(dict(id=edit, symbol=item["symbol"], arm=arm, hits=len(hits), first=hits[0]))
        for row in report["mutations"]["variants"]:
            for arm in ("baseline", "alternative"):
                result = row.get(arm, {})
                if result.get("outcome") != "killed":
                    continue
                actions = result.get("actions") or []
                if ((name == "action" and key in actions)
                        or (name == "requirement" and result.get("requirement") == key)):
                    matches.append(dict(id=row["id"], arm=arm, finding="failure_path",
                                        case=result.get("case"), actions=actions))
        return matches
    if focus in ("sources", "driver_check"):
        return report["alternative"][focus]
    if focus == "unit-gaps":
        return report["unit_gaps"]
    if focus == "unit":
        return report["mutations"]["unit_comparison"]
    if focus in ("history", "alternative", "drafts"):
        return report[focus]
    if name == "mutation":
        return next(row for row in report["mutations"]["variants"] if row["id"] == key)
    if name == "candidate":
        return next(row for row in report["candidates"] if row["directory"] == key)
    raise ValueError("unknown focus")


def triage_excerpt(folder, directory, focus):
    """Correlate saved evidence only. Never run a command from either artifact."""
    review = json.loads((folder/"report.json").read_bytes())
    index = json.loads((directory/"findings.json").read_bytes())
    if index["schema"] != "xiryu-test-triage/v1" or not index["inputs"]:
        raise ValueError("unsupported triage index")
    models = {arm: json.loads((base/"combined.json").read_bytes())["inputs"]
              for arm, base in (("baseline", folder), ("alternative", folder/"alternative"))
              if (base/"combined.json").is_file()}
    hints = index.get("unit_guidance")
    if hints:
        arm = hints["arm"]
        sample = review["unit_gaps"]
        if (arm not in ("baseline", "alternative") or sample["status"] != "sampled"
                or hints != dict(sample["guidance"][arm], arm=arm)):
            raise ValueError("unit guidance differs from review")
    else:
        matches = [arm for arm, inputs in models.items() if inputs == index["inputs"]]
        if len(matches) != 1:
            raise ValueError("need a unique matching review arm")
        arm = matches[0]
    if models[arm] != index["inputs"] or (hints and hints["inputs"] != index["inputs"]):
        raise ValueError("triage model differs from review")
    diagnosis = review["diagnosis"]
    decision = diagnosis["decision"]
    result = dict(arm=arm, decision=decision["status"], reasons=decision["reasons"],
                  scope="Saved model match only. Check target revision, driver and contract before attribution.")
    if "mutations" in review:
        mutations = review["mutations"]
        result["mutations"] = dict(comparable=len(mutations["comparable"]),
                                   survived=len(mutations["survived"][arm]), excluded=len(mutations["excluded"]))
    if focus == "findings":
        runs = index["runs"]
        unresolved = [r for r in runs if r["exit_code"] and not r.get("finding")]
        result.update(exit_code=index["exit_code"], completed=len(runs), requested=index["requested"],
                      unresolved=len(unresolved), first_unresolved=unresolved[:1],
                      reproduced=len(index["findings"]),
                      next="Inspect finding/ID, unresolved reports and untried state examples before revising.")
        remaining = [r for r in runs if r.get("untried_state_actions")]
        if remaining:
            result["untried_example_report"] = remaining[0]["report"]
        result["findings"] = [dict(id=f["id"], reason=f["key"][0], action=f["key"][1],
                                   runs=len(f["seeds"]), steps=f["steps"]) for f in index["findings"]]
        return result
    if not focus.startswith("finding/"):
        raise ValueError("use --focus findings or finding/ID with --triage")
    item = next(f for f in index["findings"] if f["id"] == focus.split("/", 1)[1])
    seed = next(s for s in item["seeds"] if type(s) is int and item["plan"] == f"seed-{s}/regression.json")
    run = next(r for r in index["runs"] if r["seed"] == seed)
    import test_plan
    saved = directory/f"seed-{seed}"
    report = json.loads((saved/"report.json").read_bytes())
    plan = json.loads((saved/"regression.json").read_bytes())
    case, = plan["cases"]
    actions = [step["action"] for step in case["steps"]]
    if (run.get("finding") != item["id"] or run["shrink"] != "reproduced"
            or report["pbt"]["shrink"]["status"] != "reproduced"
            or report["settings"]["seed"] != seed or list(test_plan.failure_key(report)) != item["key"]
            or report["plan"]["document"]["inputs"] != index["inputs"]
            or plan["inputs"] != index["inputs"] or len(actions) != item["steps"]
            or (actions[-1] if actions else None) != item["key"][1]):
        raise ValueError("inconsistent regression evidence")
    if len(item["key"]) > 4:
        result.update(forbids=item["key"][4], state=item["key"][5])
    result.update(id=item["id"], plan=item["plan"], reason=item["key"][0], actions=actions,
                  observed=item["key"][2], prior_sample=item["key"][3],
                  next="Replay the Plan on both targets. Inspect gap/ID and verify the observation independently.",
                  related_by_action=[dict(id=g["id"], target=g["target"])
                                     for g in diagnosis["gaps"] if g["kind"] == "unit_gap"
                                     and g["fact"].get(arm, {}).get("action") in actions])
    return result


def read(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--read-review", required=True, type=Path)
    parser.add_argument("--triage", type=Path, help="saved test triage directory for findings or finding/ID")
    parser.add_argument("--focus", default="summary",
                        help="summary, decision, gaps, gap/ID, history, retention, alternative, sources, driver_check, unit, unit-gaps, drafts, candidate/NAME, "
                             "mutation/ID, operation/SYMBOL, trace/INDEX, priorities, survivor/ID, links/ID, "
                             "code/ID, conditions/ID, evidence/ID, api/SYMBOL, action/NAME, requirement/NAME")
    parser.add_argument("--chars", type=int, default=1200)
    parser.add_argument("--offset", type=int, default=0)
    args = parser.parse_args(argv)
    if args.chars < 80 or args.offset < 0:
        parser.error("use at least 80 characters and a nonnegative offset")
    try:
        value = (triage_excerpt(args.read_review, args.triage, args.focus) if args.triage
                 else excerpt(args.read_review, args.focus))
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (ValueError, OSError, LookupError, StopIteration, TypeError, AttributeError) as exc:
        parser.error(f"unavailable review evidence {args.focus}: {exc}")
    if args.offset >= len(text):
        parser.error("offset outside excerpt")
    rest = text[args.offset:]
    if len(rest) > args.chars:
        count = args.chars - 45
        rest = rest[:count] + f"\n… truncated, resume --offset {args.offset+count}\n"
    print(rest, end="")
    return 0
