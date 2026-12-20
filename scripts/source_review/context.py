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


def read(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--read-review", required=True, type=Path)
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
        value = excerpt(args.read_review, args.focus)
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
