"""Read bounded excerpts from a saved review without running the driver."""
import argparse
import json
from pathlib import Path


def excerpt(folder, focus):
    if focus == "summary":
        return (folder/"review.md").read_text(encoding="utf-8")
    name, _, key = focus.partition("/")
    if name in ("trace", "operation"):
        source = json.loads((folder/"source.json").read_bytes())
        if name == "trace" and key.isdecimal():
            return source["probe"]["traces"][int(key)]
        if name == "operation":
            return next(row for row in source["operations"] if row["symbol"] == key)
    report = json.loads((folder/"report.json").read_bytes())
    if focus in ("sources", "driver_check"):
        return report["alternative"][focus]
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
                        help="summary, history, alternative, sources, driver_check, unit, drafts, candidate/NAME, mutation/ID, operation/SYMBOL, trace/INDEX")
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
