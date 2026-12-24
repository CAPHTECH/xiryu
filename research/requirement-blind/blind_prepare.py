"""Anonymize, sanitize, and shuffle reviewer proposals for blind grading."""
import json
from pathlib import Path
import random
import re
import sys

from validate import REQUIRED_FIELDS, validate_data

ARMS = ["P1", "P2", "P3", "D1", "D2", "D3"]
SEED = 20261224
REDACT_PATTERNS = [
    (re.compile(r"\bxiryu\b", re.IGNORECASE), "[tool]"),
    (re.compile(r"\bDSFL\b", re.IGNORECASE), "[model]"),
    (re.compile(r"\b[\w./-]+\.dsl\b", re.IGNORECASE), "[model-file]"),
    (re.compile(r"\b[\w./-]+\.xry\b", re.IGNORECASE), "[model-file]"),
    (re.compile(r"\b(NO_DIVERGENCE|DIVERGENT|VERIFIED|UNSATISFIED|SATISFIED|VACUOUS|INCONCLUSIVE)\b"), "[status]"),
]


def sanitize_text(text: str) -> tuple[str, int]:
    hits = 0
    out = text
    for pat, repl in REDACT_PATTERNS:
        out, n = pat.subn(repl, out)
        hits += n
    return out, hits


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: blind_prepare.py PROPOSALS_DIR OUT_DIR", file=sys.stderr)
        return 2
    proposals_dir = Path(argv[1])
    out_dir = Path(argv[2])
    out_dir.mkdir(parents=True, exist_ok=True)

    loaded: dict[str, dict] = {}
    redactions: dict[str, int] = {}
    for arm in ARMS:
        path = proposals_dir / arm / "findings.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        errs = validate_data(data)
        if errs:
            raise SystemExit(f"invalid {path}: {errs}")
        loaded[arm] = data
        redactions[arm] = 0

    rng = random.Random(SEED)
    mapping: dict[str, dict[str, str]] = {}
    for spec_key, spec_id in (("spec_A", "A"), ("spec_B", "B")):
        order = list(ARMS)
        rng.shuffle(order)
        mapping[spec_id] = {}
        submissions = {}
        for idx, arm in enumerate(order, 1):
            label = f"S{idx}"
            mapping[spec_id][label] = arm
            cleaned = []
            for item in loaded[arm][spec_key]:
                row = {}
                for field in REQUIRED_FIELDS:
                    val = item[field]
                    if isinstance(val, str):
                        val, n = sanitize_text(val)
                        redactions[arm] += n
                    elif isinstance(val, list):
                        new_list = []
                        for s in val:
                            cs, n = sanitize_text(s)
                            redactions[arm] += n
                            new_list.append(cs)
                        val = new_list
                    row[field] = val
                cleaned.append(row)
            submissions[label] = cleaned
        packet = {"spec_id": spec_id, "submissions": submissions}
        (out_dir / f"blind_packet_{spec_id}.json").write_text(
            json.dumps(packet, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    blind_map = {"seed": SEED, "mapping": mapping, "redactions": redactions}
    (out_dir / "blind_map.json").write_text(json.dumps(blind_map, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(blind_map, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
