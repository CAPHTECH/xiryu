"""Anonymize, sanitize, and shuffle questions.json files for blind stakeholder oracle."""
import json
from pathlib import Path
import random
import re
import sys

from validate_q import REQUIRED_FIELDS, validate_questions

ARMS = ["P1", "P2", "P3", "D1", "D2", "D3"]
SEEDS = {"v1": 202612241, "v2": 202612242}
REDACT_PATTERNS = [
    (re.compile(r"\bxiryu\b", re.IGNORECASE), "[tool]"),
    (re.compile(r"\bDSFL\b", re.IGNORECASE), "[model]"),
    (re.compile(r"\b[\w./-]+\.dsl\b", re.IGNORECASE), "[model-file]"),
    (re.compile(r"\b[\w./-]+\.xry\b", re.IGNORECASE), "[model-file]"),
    (re.compile(r"\b(NO_DIVERGENCE|DIVERGENT|VERIFIED|UNSATISFIED|SATISFIED|VACUOUS|INCONCLUSIVE)\b"), "[status]"),
]


def sanitize(text: str) -> tuple[str, int]:
    hits = 0
    out = text
    for pat, repl in REDACT_PATTERNS:
        out, n = pat.subn(repl, out)
        hits += n
    return out, hits


def main(argv: list[str]) -> int:
    if len(argv) != 5:
        print("usage: blind_q.py STAGE MAX_Q PROPOSALS_DIR OUT_DIR", file=sys.stderr)
        return 2
    stage = argv[1]
    max_q = int(argv[2])
    proposals_dir = Path(argv[3])
    out_dir = Path(argv[4])
    out_dir.mkdir(parents=True, exist_ok=True)

    order = list(ARMS)
    random.Random(SEEDS[stage]).shuffle(order)
    mapping = {}
    redactions = {}
    submissions = {}
    for idx, arm in enumerate(order, 1):
        label = f"S{idx}"
        mapping[label] = arm
        path = proposals_dir / arm / stage / "questions.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        errs = validate_questions(data, max_q)
        if errs:
            raise SystemExit(f"invalid {path}: {errs}")
        r_count = 0
        cleaned = []
        for q in data["questions"]:
            row = {}
            for field in REQUIRED_FIELDS:
                val = q[field]
                if isinstance(val, str):
                    val, n = sanitize(val)
                    r_count += n
                elif isinstance(val, list):
                    nl = []
                    for s in val:
                        cs, n = sanitize(s)
                        r_count += n
                        nl.append(cs)
                    val = nl
                row[field] = val
            cleaned.append(row)
        redactions[arm] = r_count
        submissions[label] = cleaned

    pkt = {"stage": stage, "submissions": submissions}
    bmap = {"stage": stage, "seed": SEEDS[stage], "mapping": mapping, "redactions": redactions}
    (out_dir / f"{stage}_q_blind.json").write_text(json.dumps(pkt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (out_dir / f"{stage}_q_map.json").write_text(json.dumps(bmap, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(bmap))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
