"""Run the frozen checks on both sides of every change. Use trusted histories only."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from select_pairs import TARGETS

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "list-comparison"))
from evaluate import METHODS, comparison_report

# check name -> (report key, method or None for a per-class entry, call)
CHECKS = {method: ("list_comparisons", method, "check(make)") for method in METHODS}
CHECKS |= {
    "self_extend": ("list_comparisons", "extend", "check_self_extend(make)"),
    "reinitialize": ("list_reinitializations", None, "check_reinitialize(make)"),
    "add_value": ("list_result_types", "__add__", "check_result_type(make, object, exact=False)"),
    "add_type": ("list_result_types", "__add__", "check_result_type(make, make, exact=False)"),
    "slice_value": ("list_result_types", "__getitem__", "check_result_type(make, object, exact=False)"),
    "slice_type": ("list_result_types", "__getitem__", "check_result_type(make, make, exact=False)"),
    "shallow_copy": ("list_shallow_copies", None, "check_shallow_copy(make)"),
}

WORKER = """
import importlib, json, pathlib, resource, sys
root, module, name = sys.argv[1:]
sys.path.insert(0, root)
target = importlib.import_module(module)
if not pathlib.Path(target.__file__).is_relative_to(root):
    raise ImportError(target.__file__)
make = getattr(target, name)
code, call = json.load(sys.stdin)
limit = 1024 ** 3
resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
if code is None:
    sys.exit()
try:
    exec(code)
    eval(call)
except MemoryError:
    print("resource_limit")
except Exception as error:
    print(repr(error))
else:
    print("pass")
"""


def suggestions(source, name):
    """Map check names to snippets suggested for the class by the CLI."""
    report = comparison_report(source)["test_candidates"]
    found = {}
    for check, (key, method, _) in CHECKS.items():
        field, wanted = ("owner", name) if method is None else ("symbol", f"{name}.{method}")
        for case in report[key]:
            if case[field] == wanted:
                found[check] = case["python"]
    return found


def checkout(repo, project, revision, python, dest):
    """Unpack one revision. Build the extension modules persistent needs to import."""
    dest.mkdir()
    data = subprocess.run(["git", "-C", repo, "archive", revision], check=True, stdout=subprocess.PIPE).stdout
    subprocess.run(["tar", "-x", "-C", dest], input=data, check=True)
    if project == "persistent":
        subprocess.run([python, "setup.py", "-q", "build_ext", "--inplace"], cwd=dest,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def run(python, folder, project, code, call):
    _, path, name = TARGETS[project]
    top, _, rest = path.partition("/")
    root, module = (folder / top, rest) if top in ("src", "lib") else (folder, path)
    try:
        result = subprocess.run(
            [python, "-I", "-B", "-c", WORKER, root, module.removesuffix(".py").replace("/", "."), name],
            cwd=folder, env=dict(os.environ, PURE_PYTHON="1"), input=json.dumps([code, call]),
            text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
    except subprocess.TimeoutExpired:
        return "resource_limit"
    if result.returncode:
        return "setup_error"
    return re.sub(r" at 0x[0-9a-f]+", "", result.stdout.strip())[:400]


def measure(repos, pythons, templates, pair):
    project, fix, parent = pair
    _, path, name = TARGETS[project]
    with TemporaryDirectory() as tmp:
        # Use the first interpreter that can import both sides.
        for python in pythons:
            sides = [Path(tmp) / f"{Path(python).parents[1].name}-{side}" for side in ("parent", "after")]
            for revision, folder in zip((parent, fix), sides):
                checkout(f"{repos}/{project}", project, revision, python, folder)
            ready = all(run(python, folder, project, None, None) == "" for folder in sides)
            if ready:
                break
        version = subprocess.check_output([python, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                                          text=True).strip()
        suggested = suggestions(sides[0] / path, name)
        rows = []
        for check, (_, _, call) in CHECKS.items():
            if suggested.get(check, templates[check]) != templates[check]:
                raise ValueError(f"{check} differs from the template")
            before, after = (run(python, folder, project, templates[check], call) if ready else "setup_error"
                             for folder in sides)
            rows.append(dict(project=project, fix=fix, check=check, python=version,
                             suggested=check in suggested, parent=before, after=after))
    return rows


def main(repos, *pythons):
    repos = str(Path(repos).resolve())
    pythons = [str(Path(python).absolute()) for python in pythons]
    pairs = [line.split() for line in (HERE / "changes.pairs").read_text().splitlines()]
    with TemporaryDirectory() as tmp:
        source = Path(tmp) / "template.py"
        source.write_text("class Template(list): pass\n")
        templates = suggestions(source, "Template")
    if set(templates) != set(CHECKS):
        raise ValueError("missing templates")
    with ThreadPoolExecutor(8) as pool:
        for rows in pool.map(lambda pair: measure(repos, pythons, templates, pair), pairs):
            for row in rows:
                print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
