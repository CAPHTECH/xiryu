"""Ask about the first positional disagreement without consulting a fixed version."""
import json
from pathlib import Path
import sys

from summarize import positions

HERE = Path(__file__).resolve().parent


def review(rows):
    conflicts = positions(rows)
    if not conflicts:
        return {"conflicts": 0}
    index = min(conflicts, key=conflicts.get)
    step = conflicts[index]
    plan = json.loads((HERE / "transfer/plan.json").read_text())[index]
    trace = rows[index]["trace"][step - 1]
    return {"conflicts": len(conflicts), "class": plan["cls"], "steps": plan["steps"][:step],
            "items": trace["forward"], "keys": trace["held_keys"], "values": trace["held_values"],
            "question": "同じ時点で keys と values を順番に組にすると items と一致する必要がありますか？"}


if __name__ == "__main__":
    saved = json.loads((HERE / "transfer/views.json").read_text())
    print(json.dumps(review(saved[sys.argv[1]]), ensure_ascii=False))
