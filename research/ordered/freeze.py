"""Compact the two clean triage campaigns in seed order before looking at revisions."""
import json
from pathlib import Path
import sys

folder = Path(sys.argv[1])
result = {}
for arm in ("control", "guided"):
    index = json.loads((folder/arm/"findings.json").read_bytes())
    if index["exit_code"] or len(index["runs"]) != 24:
        raise ValueError("need 24 clean runs")
    result[arm] = []
    for i in range(24):
        plan = json.loads((folder/arm/f"seed-{i}/plan.json").read_bytes())
        case, = plan.pop("cases")
        if plan != result.setdefault("header", plan) or len(case["steps"]) != 12:
            raise ValueError("inconsistent model or budget")
        result[arm].append(" ".join(s["action"] for s in case["steps"]))
print(json.dumps(result, indent=2))
