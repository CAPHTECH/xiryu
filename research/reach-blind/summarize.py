"""Keep comparable evidence and timing separate from manual attribution."""
import json
from pathlib import Path
import sys


def summarize(data):
    times = {"probes": 0, "test": 0}
    results = {}
    for revision, data_by_arm in data.items():
        row = results[revision] = {arm: data_by_arm[arm] for arm in ("initial", "B", "R")}
        for side, expected in (("parent", 1), ("fix", 0)):
            runs = data_by_arm[side]
            exits = [run["test"]["exit"] for run in runs]
            if exits != [expected, expected]:
                raise ValueError(f"{revision} {side} regression exits {exits}")
            row[side] = exits
            for run in runs:
                for key in times:
                    times[key] += run[key]["seconds"]
        row["persistent"] = []
        for i, (a, b) in enumerate(zip(data_by_arm["parent"][0]["probes"]["rows"],
                                       data_by_arm["fix"][0]["probes"]["rows"], strict=True)):
            if a == b and a.get("after", {}).get("correct") is False:
                row["persistent"].append(dict(index=i, event=a))
    return dict(results=results, seconds={k: round(v, 3) for k, v in times.items()})


if __name__ == "__main__":
    print(json.dumps(summarize(json.loads(Path(sys.argv[1]).read_text()))))
