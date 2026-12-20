"""Exercise the frozen SortedList.add extension in a disposable checkout."""
import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from evaluate import CLI, FIX, PYTHON, SOURCE, START, UNIT, checkout


def main(repo, out, function="add", explain=False):
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp)
        for subtree in ("sortedcontainers", "tests"):
            checkout(repo, START, subtree, project)
        for file in (FIX/"driver.py", FIX/"stdio_driver.py", HERE/"extended.py", HERE/"unit.py"):
            shutil.copy(file, project)
        (project/"suite.txt").write_text(UNIT)
        proc = subprocess.run([CLI, "test", "source", "--domain", "protocol", "--structure",
                               "--source", project/SOURCE, "--driver", project/"driver.py",
                               "--probe-python", PYTHON, "--watch-sequence", "data",
                               "--operation", "SortedList.add", "--req", FIX/"required.txt",
                               "--candidate", HERE, "--candidate-driver", project/"extended.py",
                               "--project", project, "--function", function, "--unit", "unit.py",
                               "--propose", out, *(["--explain-survivors"] if explain else []), FIX/"model.dsl", FIX/"obs.toml"])
        if proc.returncode != 3:
            raise SystemExit("review failed")
        report = json.loads((out/"report.json").read_bytes())
        if report["alternative"]["status"] != "review":
            raise SystemExit("alternative not confirmed")
        print(json.dumps(report["mutations"]["unit_comparison"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("function", nargs="?", default="add")
    parser.add_argument("--explain-survivors", action="store_true")
    args = parser.parse_args()
    main(args.repo.resolve(), args.out.resolve(), args.function, args.explain_survivors)
