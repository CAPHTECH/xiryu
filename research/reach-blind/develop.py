"""Produce the two information sets from one development run."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from score import report

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "blind-interactions"))
from run import extract, read, run


def develop(repo, revision, folder):
    with TemporaryDirectory() as root:
        extract(repo, revision, "networkx", root)
        batch = run(root, [HERE / "probe.py"], read(HERE / "initial.json"))
        if batch["exit"]:
            raise ValueError(batch)
    reports = [report(g, e) for g, e in zip(read(HERE / "goals.json"), batch["rows"], strict=True)]
    for arm in ("B", "R"):
        shown = reports if arm == "R" else [dict(result=r["result"]) for r in reports]
        (folder / (arm + "-input.json")).write_text(json.dumps(shown, indent=2) + "\n")


if __name__ == "__main__":
    develop(Path(sys.argv[1]).resolve(), sys.argv[2], Path(sys.argv[3]))
