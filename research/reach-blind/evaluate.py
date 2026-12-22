"""Replay both arms and verify fixes from trusted local NetworkX history."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import sys

from paths import validate
from score import compare, metrics

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "blind-interactions"))
from run import extract, read, run


def trial(repo, pair, side, cases):
    with TemporaryDirectory() as root:
        extract(repo, pair[side], "networkx", root)
        probes = run(root, [HERE / "probe.py"], cases)
    with TemporaryDirectory() as root:
        extract(repo, pair[side], "networkx", root)
        extract(repo, pair["fix"], pair["test"].split("::")[0], root)
        test = run(root, ["-m", "pytest", "-q", "--tb=short", pair["test"]])
    if probes["exit"]:
        raise ValueError(probes)
    return dict(probes=probes, test=test)


def evaluate(repo):
    pairs = read(HERE / "selected.json")
    goals = read(HERE / "goals.json")
    arms = ("initial", "B", "R")
    inputs = [read(HERE / (key + ".json")) for key in arms]
    if any(len(batch) != len(goals) for batch in inputs):
        raise ValueError("different budgets")
    for batch in inputs:
        validate(inputs[0], batch)
    cases = sum(inputs, [])
    result = {}
    for pair in pairs:
        parent = subprocess.check_output(["git", "-C", repo, "rev-parse", pair["fix"] + "^"],
                                         text=True).strip()
        if parent != pair["parent"]:
            raise ValueError("unexpected parent")
        record = result[pair["fix"]] = {}
        observations = {}
        for side in ("parent", "fix"):
            runs = record[side] = [trial(repo, pair, side, cases) for _ in range(2)]
            observations[side] = compare(goals * len(arms), [r["probes"]["rows"] for r in runs])
        for index, arm in enumerate(arms):
            span = slice(index * len(goals), (index + 1) * len(goals))
            record[arm] = metrics(observations["parent"][span], observations["fix"][span])
    return result


if __name__ == "__main__":
    print(json.dumps(evaluate(Path(sys.argv[1]).resolve())))
