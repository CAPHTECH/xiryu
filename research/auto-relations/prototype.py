"""Checkout-only prototype of the test relations command. No verdict changes."""
import argparse
import json
from pathlib import Path
import reprlib

from rank import rank
from signals import extract


def analyze(doc, model=None, source=None):
    if isinstance(doc, dict) and "schema" in doc:
        data = extract(doc)
    else:
        data = {"rows": doc["rows"], "evidence": []}
    rows = data["rows"]
    if not isinstance(rows, list) or any(not isinstance(row, dict)
            or not isinstance(row.get("observations"), dict)
            or not isinstance(row.get("path"), list) for row in rows):
        raise ValueError("expected an array of observation rows with paths")
    return {"evidence": data["evidence"], "candidates": rank(rows, model, source)}


def display(result, limit):
    reports = result["candidates"]
    print(f"{len(reports)} candidates, {len(result['evidence'])} evidence records")
    for item in result["evidence"][:1]:
        print("evidence", reprlib.repr(item))
    for r in reports[:limit]:
        logs, model = r["logs"], r["model"]
        print(r["priority"], r["kind"], *r["names"], "-", r["reason"])
        print(" ", logs["status"], f'{logs["conflicts"]}/{logs["checked"]}',
              "missing", logs["missing"], "model", model["status"])
        if "first" in logs:
            print(" ", logs["first"]["path"], reprlib.repr(logs["first"]["observations"]))
        if "path" in model:
            print("  model", model["path"])
        if r["priority"] != "checked":
            print(" ", r["question"])
    if len(reports) > limit:
        print(f"{len(reports) - limit} more (--json)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", choices=["test"])
    parser.add_argument("command", choices=["relations"])
    parser.add_argument("input", type=Path)
    parser.add_argument("--model", type=Path)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    try:
        result = analyze(json.loads(args.input.read_text()), args.model, args.source)
    except (OSError, ValueError, KeyError, TypeError, SyntaxError) as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    else:
        display(result, args.limit)
