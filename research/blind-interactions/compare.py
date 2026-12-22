"""Report reproducible differences; cause and upstream-test review remain manual."""
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent


def failures(runs):
    if len(runs) != 2 or any(r["exit"] != 0 for r in runs):
        return None
    rows = runs[0]["rows"]
    if len(rows) != 4 or rows != runs[1]["rows"]:
        return None
    return [i for i, row in enumerate(rows) if row["failures"]]


def compare(pair):
    result = {}
    for arm in ("U", "R", "base", "extra", "pairs"):
        before, after = (pair[key][arm] for key in ("parent", "fix"))
        cost = round(sum(r["seconds"] for r in before + after), 3)
        if arm in ("U", "R"):
            result[arm] = {"exit": [r["exit"] for r in before + after], "seconds": cost}
        else:
            old, new = failures(before), failures(after)
            result[arm] = dict(seconds=cost, parent=old, fix=new,
                               cleared=None if old is None or new is None else sorted(set(old) - set(new)))
    return result


if __name__ == "__main__":
    data = json.loads(Path(sys.argv[1]).read_text())
    for target in ("cache", "retry"):
        for pair in json.loads((HERE / target / "selected.json").read_text()):
            key = pair["fix"]
            print(key[:7], json.dumps(compare(data[key])))
