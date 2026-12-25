"""Validate findings.json schema and per-spec budget cap (max 18 findings)."""
import json
from pathlib import Path
import sys

MAX_PER_SPEC = 18
VALID_KINDS = {"ambiguity", "contradiction", "unreachable", "missing_case"}
REQUIRED_FIELDS = ("id", "kind", "sections", "scenario", "outcomes_or_conflict", "question")


def validate_data(data: object) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["top-level value must be a JSON object"]
    if set(data.keys()) != {"spec_A", "spec_B"}:
        errors.append(f"top-level keys must be exactly spec_A and spec_B, got {sorted(data.keys())}")
    for key in ("spec_A", "spec_B"):
        items = data.get(key)
        if not isinstance(items, list):
            errors.append(f"{key} must be a list")
            continue
        if len(items) > MAX_PER_SPEC:
            errors.append(f"{key} exceeds budget cap: {len(items)} > {MAX_PER_SPEC}")
        seen_ids: set[str] = set()
        for idx, item in enumerate(items):
            prefix = f"{key}[{idx}]"
            if not isinstance(item, dict):
                errors.append(f"{prefix} must be an object")
                continue
            extra = set(item.keys()) - set(REQUIRED_FIELDS)
            if extra:
                errors.append(f"{prefix} has unexpected keys: {sorted(extra)}")
            for field in REQUIRED_FIELDS:
                if field not in item:
                    errors.append(f"{prefix} missing required key {field!r}")
            fid = item.get("id")
            if not isinstance(fid, str) or not fid.strip():
                errors.append(f"{prefix}.id must be a non-empty string")
            elif fid in seen_ids:
                errors.append(f"{prefix}.id duplicate: {fid!r}")
            else:
                seen_ids.add(fid)
            kind = item.get("kind")
            if kind not in VALID_KINDS:
                errors.append(f"{prefix}.kind invalid: {kind!r}")
            sections = item.get("sections")
            if not isinstance(sections, list) or not sections or not all(
                isinstance(s, str) and s.strip() for s in sections
            ):
                errors.append(f"{prefix}.sections must be a non-empty list of strings")
            for text_field in ("scenario", "outcomes_or_conflict", "question"):
                val = item.get(text_field)
                if not isinstance(val, str) or not val.strip():
                    errors.append(f"{prefix}.{text_field} must be a non-empty string")
    return errors


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: validate.py FINDINGS.json", file=sys.stderr)
        return 2
    path = Path(argv[1])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ERROR: {path}: {exc}", file=sys.stderr)
        return 1
    errors = validate_data(data)
    if errors:
        for err in errors:
            print(f"INVALID: {path}: {err}", file=sys.stderr)
        return 1
    print(f"OK: {path} (spec_A={len(data['spec_A'])}, spec_B={len(data['spec_B'])})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
