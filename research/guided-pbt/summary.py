"""Summarize bench.py JSONL and check the cohort and evidence across runs."""
import json
from pathlib import Path
from statistics import median

HERE = Path(__file__).parent
SEEDS = (7, 42, 101)
MODES = ("unit", "fixed", "random", "coverage", "mutation")


def summarize():
    signatures = {}
    trials = {}
    for seed in SEEDS:
        rows = [json.loads(line) for line in (HERE / f"seed{seed}.jsonl").read_text().splitlines()]
        assert len(rows) == 16 * len(MODES)
        for row in rows:
            name = row["id"]
            key = (seed, row["mode"], name)
            assert key not in trials and row["budget"] == 1
            assert signatures.setdefault(name, row["digest"]) == row["digest"]
            assert 0 < row["batches"][-1]["seconds"] <= row["budget"]
            trials[key] = row["batches"]
    assert len(set(signatures.values())) == len(signatures) == 16

    def success(mode, seed, batch=-1):
        return {name for name in signatures if trials[seed, mode, name][batch]["detected"]}

    def stats(mode):
        hits = [success(mode, seed) for seed in SEEDS]
        detections = [trials[seed, mode, name][-1] for seed, names in zip(SEEDS, hits) for name in names]
        extra = [names - success("unit", seed) for seed, names in zip(SEEDS, hits)]
        return dict(detected=list(map(len, hits)), first_batch=[len(success(mode, s, 0)) for s in SEEDS],
                    score=sum(map(len, hits)) / 48, additional_to_unit=list(map(len, extra)),
                    additional_to_fixed=[len(names - success("fixed", s)) for s, names in zip(SEEDS, hits)],
                    missed=[sorted(signatures.keys() - names) for names in hits],
                    median_ms=round(median(d["seconds"] for d in detections) * 1000, 1),
                    median_steps=median(d["steps"] for d in detections) if mode != "unit" else None)

    result = {mode: stats(mode) for mode in MODES}
    for mode in ("coverage", "mutation"):
        result[mode]["added_to_random"] = [sorted(success(mode, s) - success("random", s)) for s in SEEDS]
        result[mode]["lost_vs_random"] = [sorted(success("random", s) - success(mode, s)) for s in SEEDS]
    return result


if __name__ == "__main__":
    print(json.dumps(summarize(), indent=2))
