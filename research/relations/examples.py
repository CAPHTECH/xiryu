"""Project the existing #38 evidence without rerunning external packages."""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
STUDY = HERE.parent / "observation-relations"


def disk():
    rows = json.loads((STUDY / "observations.json").read_text())["rows"]
    return {"source": "../observation-relations/capture.py",
            "model": "../observation-relations/rollback.dsl",
            "bindings": {"left": "member", "right": "original"},
            "rows": [{"path": [f'seed({r["length"]})', "mark_delete",
                                "abort" if r["abort"] else "commit", "reopen"],
                      "observations": r} for r in rows]}


def views(side):
    rows = json.loads((STUDY / "transfer/views.json").read_text())[side]
    plans = json.loads((STUDY / "transfer/plan.json").read_text())
    return {"bindings": {"count": "size", "keys": "held_keys", "values": "held_values", "items": "forward"},
            "rows": [{"path": [plan["cls"], *plan["steps"][:i]], "observations": state}
                     for plan, row in zip(plans, rows, strict=True)
                     for i, state in enumerate(row["trace"], 1)]}


if __name__ == "__main__":
    from review import review
    for name, data in (("disk", disk()), ("parent", views("parent")), ("fix", views("fix"))):
        files = {k: HERE / data[k] for k in ("model", "source") if k in data}
        print(name, json.dumps(review(data["rows"], data["bindings"], **files), ensure_ascii=False))
