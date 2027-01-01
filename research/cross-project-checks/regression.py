"""Replay the four M31 misses with M32 checks on trusted repositories."""
from pathlib import Path
import subprocess
import sys
import json
from tempfile import TemporaryDirectory

from evaluate import HERE, ROOT, api_candidates, extract, trial


def generate(source, symbol):
    example = ROOT / "examples/api/coverage"
    proc = subprocess.run([
        ROOT / "xiryu-forge-rs/target/release/xiryu", "test", "source", "--api-coverage",
        "--compare-list", "--domain", "protocol", "--source", source,
        example / "model.dsl", example / "obs.toml",
    ], cwd=ROOT, stdout=subprocess.PIPE)
    if proc.returncode != 3:
        raise ValueError(f"unexpected exit {proc.returncode}")
    doc = json.loads(proc.stdout)
    cases = doc["test_candidates"]["list_comparisons"]
    if doc["result"] != "COVERAGE_INSUFFICIENT" or cases != api_candidates.list_comparisons(doc["operations"]):
        raise ValueError("unexpected verdict or template")
    case, = [c for c in cases if c["symbol"] == symbol]
    return case["python"]


def verify(project, repo, python, package, module, targets):
    pairs = [line.split() for line in (HERE / f"{project}.pairs").read_text().splitlines()]
    for key, symbol in targets.items():
        (fix, parent), = [(f, p) for f, p in pairs if f.startswith(key)]
        for revision in (parent, fix):
            with TemporaryDirectory() as tmp:
                extract(repo, revision, package, tmp)
                if revision == parent:
                    code = generate(Path(tmp) / package / module, symbol)
                result = trial(python, tmp, symbol, code)
                print(revision[:8], symbol, result)
                expected = {
                    "setlist.reverse": ("size or iteration differs from list; expected (None, None), "
                                        "got (<class 'ValueError'>, None)"),
                    "setlist.extend": "index differs for 2",
                    "UniqueList.pop": "membership differs for 2",
                    "UniqueList.insert": "membership differs for 3",
                }[symbol]
                want = repr(AssertionError(f"step 1: {expected}")) if revision == parent else "pass"
                if result != want:
                    raise SystemExit(f"expected {want}")


if __name__ == "__main__":
    extended, utils, py39, py311 = sys.argv[1:]
    verify("extended", extended, py39, "collections_extended", "setlists.py",
           {"7a02ba08": "setlist.reverse", "976fcb21": "setlist.extend"})
    verify("utils", utils, py311, "python_utils", "containers.py",
           {"0af99360": "UniqueList.pop", "3e81909f": "UniqueList.insert"})
