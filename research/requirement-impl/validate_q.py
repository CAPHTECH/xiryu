"""Validate questions.json schema and question cap."""
import json
from pathlib import Path
import sys

REQUIRED_FIELDS = ("id", "sections", "scenario", "question")


def validate_questions(data: object, max_q: int) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, dict) or set(data.keys()) != {"questions"}:
        return ["top-level value must be an object with exact key 'questions'"]
    items = data["questions"]
    if not isinstance(items, list):
        return ["'questions' must be a list"]
    if len(items) > max_q:
        errors.append(f"too many questions: {len(items)} > {max_q}")
    seen: set[str] = set()
    for idx, item in enumerate(items):
        pfx = f"questions[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{pfx} must be an object")
            continue
        extra = set(item.keys()) - set(REQUIRED_FIELDS)
        if extra:
            errors.append(f"{pfx} unexpected keys: {sorted(extra)}")
        for field in REQUIRED_FIELDS:
            if field not in item:
                errors.append(f"{pfx} missing key {field!r}")
        qid = item.get("id")
        if not isinstance(qid, str) or not qid.strip():
            errors.append(f"{pfx}.id must be a non-empty string")
        elif qid in seen:
            errors.append(f"{pfx}.id duplicate: {qid!r}")
        else:
            seen.add(qid)
        secs = item.get("sections")
        if not isinstance(secs, list) or not secs or not all(isinstance(s, str) and s.strip() for s in secs):
            errors.append(f"{pfx}.sections must be a non-empty list of strings")
        for tf in ("scenario", "question"):
            val = item.get(tf)
            if not isinstance(val, str) or not val.strip():
                errors.append(f"{pfx}.{tf} must be a non-empty string")
    return errors


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: validate_q.py QUESTIONS.json MAX_Q", file=sys.stderr)
        return 2
    path = Path(argv[1])
    max_q = int(argv[2])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ERROR: {path}: {exc}", file=sys.stderr)
        return 1
    errs = validate_questions(data, max_q)
    if errs:
        for e in errs:
            print(f"INVALID: {path}: {e}", file=sys.stderr)
        return 1
    print(f"OK: {path} (questions={len(data['questions'])}, max={max_q})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
