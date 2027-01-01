"""Replay trusted M29 snippets on trusted historical archives, never in the CLI."""
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
PREVIOUS = HERE.parent / "candidate-holdout"
sys.path.insert(0, str(PREVIOUS))
from run import MODEL, ROOT, extract

WORKER = """
import sys
from pathlib import Path
import runpy
if sys.implementation.name != 'cpython' or sys.version_info[:3] != (3, 9, 25):
    raise RuntimeError('expected CPython 3.9.25')
sys.path.insert(0, str(Path.cwd()))
import sortedcontainers
if Path(sortedcontainers.__file__).resolve() != Path.cwd() / 'sortedcontainers/__init__.py':
    raise ImportError(sortedcontainers.__file__)
factory = getattr(sortedcontainers, sys.argv[1])
exec(sys.stdin.read())
try:
    check(factory)
except Exception as exc:
    print(repr(exc))
else:
    print('pass')
"""


def generate(directory, owner):
    source = directory / "sortedcontainers" / (owner.lower() + ".py")
    proc = subprocess.run([ROOT / "xiryu-forge-rs/target/release/xiryu", "test", "source",
                           "--api-coverage", "--suggest-sequences", "--domain", "protocol",
                           "--source", source, MODEL / "model.dsl", MODEL / "obs.toml"],
                          cwd=ROOT, stdout=subprocess.PIPE)
    if proc.returncode != 3:
        return None
    report = json.loads(proc.stdout)
    if report["result"] != "COVERAGE_INSUFFICIENT":
        raise ValueError(report["result"])
    templates = runpy.run_path(str(ROOT / "scripts/source_review/api_candidates.py"))["_SEQUENCES"]
    checks = {}
    for case in report["test_candidates"]["sequences"]:
        name = case["symbol"]
        if case["python"] != templates[name.rsplit(".", 1)[1]][1] or name in checks:
            raise ValueError(name)
        checks[name] = case["python"]
    return checks


def trial(python, directory, owner, code):
    proc = subprocess.run([python, "-I", "-B", "-c", WORKER, owner],
                          input=code, text=True, cwd=directory, stdout=subprocess.PIPE)
    return "setup_error" if proc.returncode else proc.stdout.strip()


def replay(repo, python, owner, fix, parent, methods):
    for version, revision in (("parent", parent), ("fix", fix)):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            extract(repo, revision, directory)
            if version == "parent":
                checks = generate(directory, owner)
            for method in methods:
                symbol = owner + "." + method
                if checks is None:
                    result = "setup_error"
                elif symbol not in checks:
                    result = "missing"
                else:
                    result = trial(python, directory, owner, checks[symbol])
                print(json.dumps(dict(fix=fix, version=version, symbol=symbol, result=result)))


if __name__ == "__main__":
    _, repo, interpreter = sys.argv
    python = str(Path(interpreter).absolute())
    regression = {"1764ddda": "__getitem__", "367c64a0": "__setitem__", "970f93fb": "add"}
    for line in (PREVIOUS / "pairs").read_text().splitlines():
        fix, parent = line.split()
        if fix[:8] in regression:
            replay(repo, python, "SortedList", fix, parent, [regression[fix[:8]]])
    for line in (HERE / "pairs").read_text().splitlines():
        replay(repo, python, "SortedSet", *line.split(), ["__getitem__", "add", "discard"])
