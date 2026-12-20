"""Verify paired trials and summarize confirmed violations. Run with assertions enabled."""
from pathlib import Path
from statistics import median
import json

HERE = Path(__file__).parent
assert __debug__


def load(version, split):
    rows = {}
    for line in (HERE/f"{version}-{split}.jsonl").read_text().splitlines():
        row = json.loads(line)
        key = row["project"], row.get("mutant"), row["seed"], row["mode"]
        assert key not in rows
        rows[key] = row
    assert len(rows) == 138
    return rows


for split in ("dev", "holdout"):
    base = load("base", split)
    for version in ("base", "candidate", "final"):
        rows = load(version, split)
        assert rows.keys() == base.keys()
        for k, row in rows.items():
            assert row.get("sha256") == base[k].get("sha256")
            if version == "final" or row["mode"] == "random":
                assert {**row, "seconds": 0} == {**base[k], "seconds": 0}, (k, row, base[k])
        for mode in ("random", "coverage", "mutation"):
            targets = [r for r in rows.values() if r["mode"] == mode and "mutant" in r]
            hits = [r for r in targets if r["status"] == "detected"]
            print(split, version, mode, len(hits), len(targets), "shipping",
                  sum(r["project"] == "shipping" for r in hits), "queue",
                  sum(r["project"] == "queue" for r in hits),
                  "median_ms", round(1000*median(r["seconds"] for r in targets), 1),
                  "steps_to_hit", median(r["steps"] for r in hits))
