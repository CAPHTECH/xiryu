"""Compare independent replays to the stored per-commit observations, ignoring time."""
import argparse
import json
from pathlib import Path
from statistics import median


def stable(value):
    return {key: val for key, val in value.items() if key != "ms"}


def verify(folder, data):
    expected = [line.split()[0] for line in (folder / "pairs").read_text().splitlines()]
    if list(data) != expected:
        raise ValueError("cohort changed")
    times = {}
    for sha, sides in data.items():
        if set(sides) != {"fixed", "parent"}:
            raise ValueError(f"missing version for {sha}")
        for side, arms in sides.items():
            required = {"old", "new"}
            if folder.name == "sorted":
                required.update(("fixed", "selected", "sample"))
            else:
                required.update("TTLCache-" + k for k in ("fixed", "selected", "sample"))
            if not required <= arms.keys():
                raise ValueError(f"missing comparison for {sha}")
            for name, rows in arms.items():
                if len(rows) != 2 or stable(rows[0]) != stable(rows[1]):
                    raise ValueError(f"unstable {sha} {side} {name}")
                times.setdefault(name, []).extend(row["ms"] for row in rows if "ms" in row)
    return {name: median(values) if values else None for name, values in times.items()}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("cohort", choices=("cachetools", "sorted"))
    p.add_argument("replay", type=Path)
    args = p.parse_args()
    folder = Path(__file__).resolve().parent
    if args.cohort == "sorted":
        folder /= "sorted"
    recorded = folder/"results.json"
    data = json.loads(args.replay.read_bytes())
    print("median ms", verify(folder, data))
    if json.loads(recorded.read_bytes(), object_hook=stable) != json.loads(args.replay.read_bytes(), object_hook=stable):
        raise SystemExit("replay differs")
    print(f"matched {len(data)} pairs")


if __name__ == "__main__":
    main()
