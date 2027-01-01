"""Run the frozen holdout against a trusted local repository. Emit JSON Lines."""
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MODEL = ROOT / "examples/api/coverage"
SOURCE = Path("sortedcontainers/sortedlist.py")
INPUTS = {"SortedList.count": [7, 7], "SortedList.extend": [1],
          "SortedList.__setitem__": [1]}


def extract(repo, revision, directory):
    archive = subprocess.check_output(
        ["git", "-C", repo, "archive", "--format=tar", revision, "sortedcontainers"])
    subprocess.run(["tar", "-xf", "-"], cwd=directory, input=archive, check=True)


def generate(parent):
    proc = subprocess.run([
        ROOT / "xiryu-forge-rs/target/release/xiryu", "test", "source",
        "--api-coverage", "--suggest-tests", "--domain", "protocol",
        "--source", parent / SOURCE, MODEL / "model.dsl", MODEL / "obs.toml",
    ], cwd=ROOT, stdout=subprocess.PIPE)
    if proc.returncode != 3:
        raise ValueError(f"unexpected CLI exit {proc.returncode}")
    report = json.loads(proc.stdout)
    if report["result"] != "COVERAGE_INSUFFICIENT":
        raise ValueError(report["result"])
    examples = runpy.run_path(str(ROOT / "scripts/source_review/api_candidates.py"))["_EXAMPLES"]
    checks = {}
    for item in report["test_candidates"]["items"]:
        symbol = item["symbol"]
        if symbol in INPUTS and item["status"] == "UNMODELED" and item["python"] is not None:
            template = examples[symbol.rsplit(".", 1)[1]][1]
            if item["python"] != template or symbol in checks:
                raise ValueError(f"unexpected or duplicate template for {symbol}")
            checks[symbol] = template
    return checks


# Separate interpreter per check. Only exceptions from check(subject) count.
WORKER = """
import json, sys
from pathlib import Path
if sys.implementation.name != "cpython" or sys.version_info[:3] != (3, 9, 25):
    raise RuntimeError("expected CPython 3.9.25")
sys.path.insert(0, str(Path.cwd()))
from sortedcontainers import sortedlist
if Path(sortedlist.__file__).resolve() != Path.cwd() / "sortedcontainers/sortedlist.py":
    raise ImportError(sortedlist.__file__)
subject = sortedlist.SortedList(json.loads(sys.argv[1]))
exec(sys.stdin.read())
try:
    check(subject)
except Exception as exc:
    print(json.dumps(dict(status="exception", error=repr(exc))))
else:
    print(json.dumps(dict(status="pass")))
"""


def evaluate(python, directory, code, values):
    try:
        proc = subprocess.run(
            [python, "-I", "-B", "-c", WORKER, json.dumps(values)],
            cwd=directory, input=code, text=True, capture_output=True)
        if proc.returncode:
            return dict(status="setup_error", exit=proc.returncode, error=proc.stderr)
        return json.loads(proc.stdout)
    except (OSError, ValueError) as exc:
        return dict(status="setup_error", error=repr(exc))


def run(repo, python, fix, parent):
    error = None
    for version, revision in (("parent", parent), ("fix", fix)):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            try:
                if error is None:
                    extract(repo, revision, directory)
                    if version == "parent":
                        checks = generate(directory)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
                error = repr(exc)
            for symbol, values in INPUTS.items():
                if error is not None:
                    result = dict(status="setup_error", error=error)
                elif symbol not in checks:
                    result = dict(status="missing")
                else:
                    result = evaluate(python, directory, checks[symbol], values)
                print(json.dumps(dict(fix=fix, version=version, revision=revision,
                                      operation=symbol, **result)), flush=True)


if __name__ == "__main__":
    _, repo, python = sys.argv
    if "/" in python:
        python = str(Path(python).absolute())
    for pair in (HERE / "pairs").read_text().splitlines():
        run(repo, python, *pair.split())
