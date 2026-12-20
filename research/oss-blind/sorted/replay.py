"""Second independent cohort, using the previously frozen process runner."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from run import checkout, invoke, ROOT, CLI

TEST = """
import json, os, random, sys
import pytest
random.seed(7)
sys.path.insert(0, os.getcwd())
import sortedcontainers
assert os.path.realpath(sortedcontainers.__file__) == os.path.abspath("sortedcontainers/__init__.py")
class Results:
    def __init__(self):
        self.failed, self.errors, self.n, self.skipped = [], [], 0, 0

    def pytest_runtest_logreport(self, report):
        if report.when == "call":
            self.n += 1
        if report.skipped:
            self.skipped += 1
        if report.failed:
            (self.failed if report.when == "call" else self.errors).append(report.nodeid)

r = Results()
sys.stdout = sys.stderr
code = pytest.main(["-q", "-p", "no:cacheprovider", "tests/test_coverage_sortedlist.py"], plugins=[r])
print(json.dumps(dict(vars(r), ok=code == 0)), file=sys.__stdout__)
"""


def main(repo, out):
    for line in (HERE/"frozen.sha256").read_text().splitlines():
        digest, path = line.split()
        if hashlib.sha256((ROOT/path).read_bytes()).hexdigest() != digest:
            raise ValueError(f"changed frozen input {path}")
    out.mkdir()
    results = {}
    python = os.environ["BLIND_PYTHON"]
    for i, line in enumerate((HERE/"pairs").read_text().splitlines(), 1):
        fixed, parent = line.split()
        if subprocess.check_output(["git", "-C", repo, "rev-parse", fixed+"^"], text=True).strip() != parent:
            raise ValueError("unexpected parent")
        results[fixed] = {}
        for side, rev in (("parent", parent), ("fixed", fixed)):
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                checkout(repo, rev, "sortedcontainers", tmp)
                for name in ("driver.py", "stdio_driver.py"):
                    shutil.copy(HERE / name, tmp)
                record = results[fixed][side] = {}

                def repeat(label, cmd, unit=False):
                    record[label] = []
                    for n in range(2):
                        row, log = invoke(cmd, tmp, unit)
                        record[label].append(row)
                        (out / f"{i}-{side}-{label}-{n}.log").write_text(log)

                for label, tests in (("old", parent), ("new", fixed)):
                    checkout(repo, tests, "tests", tmp)
                    repeat(label, [python, "-I", "-B", "-c", TEST], True)
                for arm in ("fixed", "selected", "sample"):
                    obs = "selected.toml" if arm == "selected" else "obs.toml"
                    repeat(arm, [CLI, "conformance", "--domain", "protocol",
                                 HERE/"model.dsl", HERE/obs, "--plan", HERE/f"{arm}.json",
                                 "--check-properties", "--cmd", shlex.join([python, "-B", str(tmp/"driver.py")]),
                                 "--timeout", "5", "--json"])
        (out/"raw.json").write_text(json.dumps(results, indent=2) + "\n")
        print(i, flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
