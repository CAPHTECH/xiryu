"""Run protocol.md on trusted local Git histories. Write one JSON line per method."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CLI = ROOT / "xiryu-forge-rs/target/release/xiryu"
MODEL = ROOT / "examples/api/coverage"
METHODS = ("extend", "insert", "pop", "reverse")
sys.path.insert(0, str(ROOT / "scripts"))
from source_review.api_candidates import list_comparisons


WORKER = """
import importlib, pathlib, sys
module, name, source = sys.argv[1:]
sys.path.insert(0, str(pathlib.Path.cwd()))
target = importlib.import_module(module)
if pathlib.Path(target.__file__).resolve() != pathlib.Path.cwd() / source:
    raise ImportError(target.__file__)
make = getattr(target, name)
exec(sys.stdin.read())
try:
    check(make)
except Exception as error:
    print(repr(error))
else:
    print("pass")
"""


def archive(repo, revision, package, dest):
    data = subprocess.check_output(["git", "-C", repo, "archive", revision, "--", package])
    with tarfile.open(fileobj=io.BytesIO(data)) as files:
        files.extractall(dest, filter="data")


def comparison_report(source):
    result = subprocess.run(
        [CLI, "test", "source", "--api-coverage", "--compare-list", "--domain", "protocol",
         "--source", source, MODEL / "model.dsl", MODEL / "obs.toml"],
        cwd=ROOT, stdout=subprocess.PIPE)
    if result.returncode != 3:
        raise RuntimeError(f"unexpected coverage exit {result.returncode}")
    report = json.loads(result.stdout)
    if report["result"] != "COVERAGE_INSUFFICIENT":
        raise ValueError(report["result"])
    return report


def candidates(source):
    report = comparison_report(source)
    cases = report["test_candidates"]["list_comparisons"]
    if cases != list_comparisons(report["operations"]):
        raise ValueError("unexpected comparison templates")
    return {case["symbol"]: case["python"] for case in cases}


def run(python, folder, module, name, source, code):
    if code is None:
        return "missing"
    result = subprocess.run(
        [python, "-I", "-S", "-B", "-c", WORKER, module, name, source],
        cwd=folder, env=dict(os.environ, FROZENLIST_NO_EXTENSIONS="1"),
        input=code, stdout=subprocess.PIPE, text=True)
    return "setup_error" if result.returncode else result.stdout.strip()


def main(frozenlist, box, python):
    subprocess.run([python, "-I", "-S", "-B", "-c",
                    "import sys; sys.exit(sys.implementation.name != 'cpython' or "
                    "sys.version_info[:3] != (3, 11, 17))"], check=True)
    projects = [
        ("frozenlist", frozenlist, 33, "frozenlist", "FrozenList", "frozenlist/__init__.py"),
        ("box", box, 14, "box.box_list", "BoxList", "box/box_list.py"),
    ]
    seen = set()
    for project, repo, count, module, name, source in projects:
        pairs = [line.split() for line in (HERE / f"{project}.pairs").read_text().splitlines()]
        fixes = {fix for fix, parent in pairs}
        if len(pairs) != count or len(fixes) != count or fixes & seen:
            raise ValueError(f"invalid pairs for {project}")
        seen.update(fixes)
        for fix, parent in pairs:
            with tempfile.TemporaryDirectory() as tmp:
                folders = {"parent": Path(tmp) / "parent", "after": Path(tmp) / "after"}
                archive(repo, parent, project, folders["parent"])
                checks = candidates(folders["parent"] / source)
                archive(repo, fix, project, folders["after"])
                for method in METHODS:
                    code = checks.get(f"{name}.{method}")
                    row = dict(project=project, fix=fix, method=method)
                    for side, folder in folders.items():
                        row[side] = run(python, folder, module, name, source, code)
                    print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
