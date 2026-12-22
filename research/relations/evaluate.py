"""Replay pinned public versions in isolated trees. Only run with trusted code."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "blind-interactions"))
from run import extract, read, run


def evaluate(repo, pair):
    result = {}
    parent = subprocess.check_output(["git", "-C", repo, "rev-parse", pair["fix"] + "^"], text=True)
    if parent.strip() != pair["parent"]:
        raise ValueError("parent mismatch")
    for side in ("parent", "fix"):
        probes, tests = [], []
        for _ in range(2):
            with TemporaryDirectory() as root:
                extract(repo, pair[side], "networkx", root)
                probes.append(run(root, [HERE / "networkx/probe.py"], list(range(12))))
            with TemporaryDirectory() as root:
                extract(repo, pair[side], "networkx", root)
                extract(repo, pair["fix"], pair["test"].split("::")[0], root)
                tests.append(run(root, ["-m", "pytest", "-q", "--tb=short", pair["test"]]))
        result[side] = {"probes": probes, "tests": tests}
    return result


if __name__ == "__main__":
    repo = Path(sys.argv[1]).resolve()
    pairs = read(HERE / "networkx/selected.json")
    for pair in pairs:
        if subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor",
                           pair["fix"], pairs[0]["parent"]]).returncode != 1:
            raise ValueError("development source may contain a selected fix")
    print(json.dumps({p["fix"]: evaluate(repo, p) for p in pairs}))
