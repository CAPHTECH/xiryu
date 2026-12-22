"""Replay trusted bidict sources in temporary directories. No network."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "blind-interactions"))
from run import extract, read, run


def evaluate(repo, pair, mode):
    plan = read(HERE / "transfer/plan.json")
    actual = subprocess.check_output(["git", "-C", repo, "rev-parse", pair["fix"] + "^"], text=True)
    if actual.strip() != pair["parent"]:
        raise ValueError("parent mismatch")
    result = {}
    for side in ("parent", "fix"):
        probes, tests = [], []
        for _ in range(2):
            with TemporaryDirectory() as root:
                extract(repo, pair[side], "bidict", root)
                probes.append(run(root, [HERE / "transfer/probe.py"], plan))
            with TemporaryDirectory() as root:
                extract(repo, pair[side], "bidict", root)
                extract(repo, pair["fix"], "tests", root)
                command = ["-m", "pytest", "-p", "_hypothesis_pytestplugin",
                           "--hypothesis-seed=38", "-q", "--tb=short", pair["test"]]
                if mode == "focused" and "BidictStateMachineTest" in pair["test"]:
                    command = [HERE / "invariant.py"]
                tests.append(run(root, command, timeout=120))
        result[side] = {"probes": probes, "regression": tests}
    return result


if __name__ == "__main__":
    repo = Path(sys.argv[1]).resolve() / "bidict.git"
    pairs = read(HERE / "transfer/selected.json")
    for pair in pairs:
        ancestry = subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor",
                                   pair["fix"], pairs[0]["parent"]])
        if ancestry.returncode != 1:
            raise ValueError("unexpected development history")
    mode = "focused" if "--focused" in sys.argv else "upstream"
    print(json.dumps({"mode": mode, "pairs": {p["fix"]: evaluate(repo, p, mode) for p in pairs}}))
