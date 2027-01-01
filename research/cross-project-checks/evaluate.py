"""Run the frozen M31 checks against trusted local histories."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from source_review import api_candidates


def extract(repo, revision, package, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    archive = subprocess.check_output(["git", "-C", repo, "archive", revision, "--", package])
    subprocess.run(["tar", "-xf", "-", "-C", directory], input=archive, check=True)


def candidates(source):
    example = ROOT / "examples/api/coverage"
    run = subprocess.run([
        ROOT / "xiryu-forge-rs/target/release/xiryu", "test", "source",
        "--api-coverage", "--select-checks", "--suggest-sequences",
        "--domain", "protocol", "--source", source, example / "model.dsl", example / "obs.toml",
    ], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    if run.returncode != 3:
        raise ValueError(f"unexpected source exit {run.returncode}")
    report = json.loads(run.stdout)
    if report["result"] != "COVERAGE_INSUFFICIENT":
        raise ValueError(report["result"])
    operations = report["operations"]
    sequences = api_candidates.sequences(operations)
    selection = api_candidates.select_checks(operations)
    actual = report["test_candidates"]
    if actual["sequences"] != sequences or actual["selection"] != selection:
        raise ValueError("candidate templates or selection differ")
    status = {case["symbol"]: group for group, cases in selection.items()
              for case in cases if case["kind"] == "sequence"}
    return {case["symbol"]: (status[case["symbol"]], case["python"]) for case in sequences}


RUN_CHECK = """
import importlib, json, sys
from pathlib import Path
owner = sys.argv[1].split('.')[0]
expected = (3, 9, 25) if owner == 'setlist' else (3, 11, 17)
if sys.implementation.name != 'cpython' or sys.version_info[:3] != expected:
    raise RuntimeError(f'expected CPython {expected}')
if owner != 'setlist':
    from importlib.metadata import version
    if version('typing_extensions') != '4.16.0':
        raise RuntimeError('expected typing_extensions 4.16.0')
name = 'collections_extended.setlists' if owner == 'setlist' else 'python_utils.containers'
sys.path.insert(0, str(Path.cwd()))
module = importlib.import_module(name)
if Path(module.__file__).resolve() != Path.cwd() / (name.replace('.', '/') + '.py'):
    raise ImportError(module.__file__)
cls = getattr(module, owner)
make = (lambda values: cls(*values)) if owner == 'UniqueList' else cls
exec(sys.stdin.read())
try:
    check(make)
except Exception as error:
    print(json.dumps(repr(error)))
else:
    print(json.dumps('pass'))
"""


def trial(python, directory, symbol, code):
    try:
        run = subprocess.run([python, "-I", "-B", "-c", RUN_CHECK, symbol], cwd=directory,
                             input=code, text=True, stdout=subprocess.PIPE, check=True)
        return json.loads(run.stdout)
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        print(directory, symbol, error, file=sys.stderr)
        return "setup_error"


def evaluate(project, repo, python, package, filename, symbols):
    lines = (HERE / f"{project}.pairs").read_text().splitlines()
    if len(lines) != {"extended": 8, "utils": 12}[project] or len(set(lines)) != len(lines):
        raise ValueError(f"unexpected {project} sample")
    for line in lines:
        fix, parent = line.split()
        with TemporaryDirectory() as tmp:
            before, after = Path(tmp) / "parent", Path(tmp) / "after"
            try:
                extract(repo, parent, package, before)
                checks = candidates(before / package / filename)
            except (OSError, subprocess.CalledProcessError, ValueError, KeyError) as error:
                print(project, fix, error, file=sys.stderr)
                checks = None
            try:
                extract(repo, fix, package, after)
            except (OSError, subprocess.CalledProcessError) as error:
                print(project, fix, error, file=sys.stderr)
                after = None
            for symbol in symbols:
                selection = old = new = "setup_error" if checks is None else "missing"
                if checks and symbol in checks:
                    selection, code = checks[symbol]
                    old = trial(python, before, symbol, code)
                    new = trial(python, after, symbol, code) if after else "setup_error"
                print(json.dumps(dict(project=project, fix=fix, symbol=symbol,
                                      selection=selection, parent=old, after=new)), flush=True)


if __name__ == "__main__":
    extended, utils, py39, py311 = sys.argv[1:]
    evaluate("extended", extended, py39, "collections_extended", "setlists.py",
             ["setlist.__setitem__", "setlist.add", "setlist.discard"])
    evaluate("utils", utils, py311, "python_utils", "containers.py",
             ["UniqueList.__setitem__", "SlicableDeque.__getitem__"])
