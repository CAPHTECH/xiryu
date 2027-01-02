"""Run the frozen checks and list comparison on both sides of every change. Trusted histories only."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import types

from sample import TARGETS

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent / "list-comparison"))
from evaluate import METHODS, comparison_report

EARLIER = "f9fcd107934710ccaa50d61e4295ca2cad3407b7"  # version measured in M39
RESULT_TYPE = "check_result_type(make, %s, exact=False)"
# check -> (report key, method or None for a per-class entry, call)
CHECKS = {method: ("list_comparisons", method, "check(make)") for method in METHODS}
CHECKS |= {
    "self_extend": ("list_comparisons", "extend", "check_self_extend(make)"),
    "reinitialize": ("list_reinitializations", None, "check_reinitialize(make)"),
    "add_value": ("list_result_types", "__add__", RESULT_TYPE % "object"),
    "add_type": ("list_result_types", "__add__", RESULT_TYPE % "cls"),
    "slice_value": ("list_result_types", "__getitem__", RESULT_TYPE % "object"),
    "slice_type": ("list_result_types", "__getitem__", RESULT_TYPE % "cls"),
    "shallow_copy": ("list_shallow_copies", None, "check_shallow_copy(make)"),
    "set_index": ("list_item_edits", "__setitem__", "check(make)"),
    "set_slice": ("list_item_edits", "__setitem__", "check_slices(make)"),
    "delete_index": ("list_item_edits", "__delitem__", "check(make)"),
    "delete_slice": ("list_item_edits", "__delitem__", "check_slices(make)"),
}
FACTORIES = {"mongoengine.BaseList": "lambda items: cls(items, None, 'items')"}


def pick(candidates, name):
    """Map check names to the snippets suggested for one class."""
    found = {}
    for check, (key, method, _) in CHECKS.items():
        field, wanted = ("owner", name) if method is None else ("symbol", f"{name}.{method}")
        for case in candidates.get(key, ()):
            if case[field] == wanted:
                found[check] = case["python"]
    return found


def earlier_modules():
    modules = []
    for name in ("api_coverage", "api_candidates"):
        source = subprocess.check_output(
            ["git", "-C", ROOT, "show", f"{EARLIER}:scripts/source_review/{name}.py"], text=True)
        module = types.ModuleType(name)
        exec(compile(source, name, "exec"), module.__dict__)
        modules.append(module)
    return modules


def earlier_suggestions(modules, text, name):
    """Apply the M39 candidate functions. Without a probe no operation is observed."""
    coverage, candidates = modules
    symbols = coverage.inventory(text, driver=False, include_inherited=True)
    operations = coverage.summarize(symbols, coverage.bind(symbols, {}, None), None)["operations"]
    comparisons = candidates.list_comparisons(operations)
    return pick(dict(list_comparisons=comparisons,
                     list_reinitializations=candidates.list_reinitializations(comparisons),
                     list_result_types=candidates.list_result_types(operations),
                     list_shallow_copies=candidates.list_shallow_copies(operations)), name)


def run(python, mode, folder, key, path, tasks):
    """Return one outcome per task, or None if the class cannot be loaded."""
    top, _, rest = path.partition("/")
    root, module = (folder / top, rest) if top == "src" else (folder, path)
    result = subprocess.run(
        [python, "-I", "-B", "-W", "ignore", HERE / "load.py", root,
         module.removesuffix(".py").replace("/", "."), TARGETS[key][3], mode],
        cwd=folder, input=json.dumps([FACTORIES.get(key, "cls"), tasks]), text=True,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return json.loads(result.stdout.splitlines()[-1]) if result.returncode == 0 else None


def measure(repos, pythons, modules, templates, line):
    key, fix, parent, before, after = line.split()
    repo = f"{repos}/{TARGETS[key][0]}"
    tasks = [(templates[check], call) for check, (_, _, call) in CHECKS.items()]
    compare = (HERE / "operations.py").read_text()
    tasks += [(compare, "differences(make, operations)"), (compare, "differences(make, self_operations)")]
    with TemporaryDirectory() as tmp:
        sides = []
        for label, revision, path in (("parent", parent, before), ("after", fix, after)):
            folder = Path(tmp) / label
            folder.mkdir()
            data = subprocess.run(["git", "-C", repo, "archive", revision, "--", path.split("/")[0]],
                                  check=True, stdout=subprocess.PIPE).stdout
            subprocess.run(["tar", "-x", "-C", folder], input=data, check=True)
            sides.append((folder, path))
        text = (sides[0][0] / before).read_text()
        now = pick(comparison_report(sides[0][0] / before)["test_candidates"], TARGETS[key][3])
        then = earlier_suggestions(modules, text, TARGETS[key][3])
        for found in (now, then):
            if any(templates[check] != code for check, code in found.items()):
                raise ValueError("suggestion differs from the template")
        # Use the first loading mode and environment that work for both sides.
        loaded, results = None, [["setup_error"] * len(tasks)] * 2
        for mode in ("bare", "full"):
            for label, python in pythons.items():
                if loaded is None and all(run(python, mode, folder, key, path, []) == []
                                          for folder, path in sides):
                    loaded = f"{label} {mode}"
                    results = [run(python, mode, folder, key, path, tasks) for folder, path in sides]
    checks = [dict(check=check, earlier=check in then, now=check in now, parent=a, after=b)
              for check, a, b in zip(CHECKS, *results)]
    return dict(target=key, fix=fix, loaded=loaded, checks=checks,
                differences=dict(zip(("parent", "after"), (result[-2:] for result in results))))


def main(repos, new, mixed, old):
    repos = str(Path(repos).resolve())
    pythons = {label: str(Path(path).absolute())
               for label, path in (("3.11-new", new), ("3.11-old", mixed), ("3.9-old", old))}
    with TemporaryDirectory() as tmp:
        source = Path(tmp) / "template.py"
        source.write_text("class Template(list): pass\n")
        templates = pick(comparison_report(source)["test_candidates"], "Template")
    if set(templates) != set(CHECKS):
        raise ValueError("missing templates")
    modules = earlier_modules()
    lines = (HERE / "changes.pairs").read_text().splitlines()
    with ThreadPoolExecutor(16) as pool:
        for row in pool.map(lambda line: measure(repos, pythons, modules, templates, line), lines):
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
