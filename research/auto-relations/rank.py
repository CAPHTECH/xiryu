"""Order diagnostics without changing their verdicts or applying suggested rules."""
from tempfile import TemporaryDirectory
from pathlib import Path

from infer import infer, measure
from review import prove, review


def rank(rows, model=None, source=None):
    fields = review(rows, {}, model, source, inventory=True)
    candidates = infer(rows, fields)
    reports = []
    text = model.read_text() if model else ""
    with TemporaryDirectory() as tmp:
        for hypothesis, reason in candidates.items():
            kind, *names = hypothesis
            logs = measure(rows, hypothesis)
            formal = {"status": "UNMODELED"}
            if all(fields[n]["flag"] for n in names):
                formal = prove(text, kind, names, Path(tmp) / "candidate.dsl")
            if logs["conflicts"]:
                priority = "observed"
            elif formal["status"] == "VIOLATION":
                priority = "model"
            elif logs["missing"] or not logs["checked"]:
                priority = "coverage"
            else:
                priority = "checked"
            question = logs.pop("question")
            if reason == "shared outcome" and all(n.endswith("_killed") for n in names):
                question = "同じ変異に対して検出結果が違う理由は、操作列と観測のどちらにありますか？"
            reports.append(dict(priority=priority, kind=kind, names=names, reason=reason,
                                logs=logs, model=formal, question=question,
                                source_lines={n: fields[n]["source_lines"] for n in names
                                              if fields[n]["source_lines"]}))
    order = ["observed", "model", "coverage", "checked"]
    return sorted(reports, key=lambda r: (order.index(r["priority"]), -r["logs"]["conflicts"],
                                           r["kind"], r["names"]))
