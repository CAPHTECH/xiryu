"""Post-opening search that replaces the frozen comparison where iteration itself fails.

operations.py aborts when list(sequence) raises. This version records that state,
accepts subclasses of the exception list raises, and keeps every argument apart.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from measure import HERE, TARGETS, run

COMPARE = (HERE / "operations.py").read_text() + '''
def state(sequence):
    try:
        return repr(list(sequence))
    except Exception as error:
        return "broken: " + type(error).__name__


def attempt(operation, sequence):
    try:
        result = operation(sequence)
    except Exception as error:
        return error, state(sequence)
    if result is not None and type(result) not in (str, int, bool, list, tuple):
        result = type(result).__name__
    return repr(result), state(sequence)


def tolerant(make, operations):
    found = []
    for initial in ([], [1], [3, 1, 2], [1, 2, 1, 3]):
        for number, (name, operation) in enumerate(operations()):
            wanted = attempt(operation, list(initial))
            actual = attempt(operation, make(list(initial)))
            same = (isinstance(actual[0], type(wanted[0])) if isinstance(wanted[0], Exception)
                    else actual[0] == wanted[0]) and actual[1] == wanted[1]
            if not same:
                found.append([f"{name} #{number} {initial}", repr(wanted)[:120], repr(actual)[:160]])
    return found
'''


def explore(repos, pythons, loaded, line):
    key, fix, parent, before, after = line.split()
    if loaded[key, fix] is None:
        return None
    label, mode = loaded[key, fix].split()
    sides = []
    with TemporaryDirectory() as tmp:
        for number, (revision, path) in enumerate(((parent, before), (fix, after))):
            folder = Path(tmp) / str(number)
            folder.mkdir()
            data = subprocess.run(["git", "-C", f"{repos}/{TARGETS[key][0]}", "archive", revision, "--",
                                   path.split("/")[0]], check=True, stdout=subprocess.PIPE).stdout
            subprocess.run(["tar", "-x", "-C", folder], input=data, check=True)
            tasks = [(COMPARE, f"tolerant(make, {group})") for group in ("operations", "self_operations")]
            outcome = run(pythons[label], mode, folder, key, path, tasks)
            sides.append({row[0]: row[1:] for part in outcome if isinstance(part, list) for row in part}
                         | {f"limit {n}": [None, part] for n, part in enumerate(outcome) if isinstance(part, str)
                            and part != "pass"})
    gone = {name: case for name, case in sides[0].items() if name not in sides[1]}
    new = {name: case for name, case in sides[1].items() if name not in sides[0]}
    return dict(target=key, fix=fix, differences=[len(side) for side in sides], resolved=gone, introduced=new)


def main(repos, new, mixed, old):
    repos = str(Path(repos).resolve())
    pythons = {label: str(Path(path).absolute())
               for label, path in (("3.11-new", new), ("3.11-old", mixed), ("3.9-old", old))}
    rows = map(json.loads, (HERE / "results.jsonl").open())
    loaded = {(row["target"], row["fix"]): row["loaded"] for row in rows}
    lines = (HERE / "changes.pairs").read_text().splitlines()
    with ThreadPoolExecutor(16) as pool:
        for row in pool.map(lambda line: explore(repos, pythons, loaded, line), lines):
            if row and (row["resolved"] or row["introduced"]):
                print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
