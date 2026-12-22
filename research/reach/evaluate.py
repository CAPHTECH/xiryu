"""Post-disclosure replay, using the same revisions as #40."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from feedback import assess

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "blind-interactions"))
from run import extract, read, run


def evaluate(root):
    results = {}
    for name, goal in read(HERE / "goals.json").items():
        package = "anytree" if name == "glob" else "treelib"
        pairs = read(HERE.parent / "auto-relations/trees" / (package + ".json"))
        pair, = [p for p in pairs if name in p["test"]]
        record = results[name] = dict(fix=pair["fix"])
        for side in ("parent", "fix"):
            runs = []
            for _ in range(2):
                with TemporaryDirectory() as folder:
                    extract(root / (package + ".git"), pair[side], package, folder)
                    proc = run(folder, [HERE / "probe.py", package], [goal["steps"]])
                    if proc["exit"]:
                        raise RuntimeError(proc)
                    events, = proc["rows"]
                    runs.append(events)
            if runs[0] != runs[1]:
                raise ValueError("unstable trace")
            record[side] = dict(events=runs[0], feedback=assess(goal, runs[0]))
    return results


if __name__ == "__main__":
    print(json.dumps(evaluate(Path(sys.argv[1]).resolve()), indent=2))
