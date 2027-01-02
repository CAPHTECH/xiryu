"""Post-opening direct checks for the confirmed fixes, then the frozen scores. No generated code."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from measure import HERE, TARGETS, run

SAME = """
import copy
from operator import delitem, setitem

class Index:
    def __index__(self):
        return 2
    def __int__(self):
        return 1

def same(operation):
    def outcome(subject):
        try:
            result = operation(subject)
        except Exception as error:
            names = [kind.__name__ for kind in type(error).__mro__ if kind.__module__ == "builtins"]
            result = names[0]
        try:
            return result, list(subject)
        except Exception as error:
            return result, type(error).__name__
    wanted, actual = outcome([1, 2, 3]), outcome(make([1, 2, 3]))
    assert actual == wanted, f"expected {wanted}, got {actual}"
"""
# fix -> (class, operation, parent mismatch)
CASES = {
    "f8e55cea": ("omegaconf.ListConfig", "s == [1, 2, 3]",
                 "expected (True, [1, 2, 3]), got ('AssertionError', [1, 2, 3])"),
    "eadcce96": ("omegaconf.ListConfig", "list(s[-2:])",
                 "expected ([2, 3], [1, 2, 3]), got ('ValueError', [1, 2, 3])"),
    "b3d68af3": ("omegaconf.ListConfig", "(lambda c: (setitem(s, 0, 42), list(c))[1])(s.copy())",
                 "expected ([1, 2, 3], [42, 2, 3]), got ([42, 2, 3], [42, 2, 3])"),
    "f5f5d559": ("omegaconf.ListConfig", "list(s[2:0:-1])",
                 "expected ([3, 2], [1, 2, 3]), got ([3, 2, 1], [1, 2, 3])"),
    "151561ba": ("omegaconf.ListConfig", "s.insert(-1, 9)",
                 "expected (None, [1, 2, 9, 3]), got (None, 'AttributeError')"),
    "fb19cb71": ("omegaconf.ListConfig", "s.index(3, -2)",
                 "expected (2, [1, 2, 3]), got ('AssertionError', [1, 2, 3])"),
    "a7e0a5a2": ("omegaconf.ListConfig", "s.pop(Index())",
                 "expected (3, [1, 2]), got ('TypeError', [1, 2, 3])"),
    "2985ed71": ("urwid.MonitoredFocusList", "delitem(s, -1)",
                 "expected (None, [1, 2]), got ('IndexError', [1, 2])"),
    "50680a57": ("urwid.MonitoredFocusList", "setitem(s, slice(0, 1), iter([7, 8]))",
                 "expected (None, [7, 8, 2, 3]), got ('TypeError', [1, 2, 3])"),
    "1971c631": ("urwid.MonitoredFocusList", "delitem(s, slice(None, None, -2))",
                 "expected (None, [2]), got ('IndexError', [2])"),
    "283327e2": ("urwid.MonitoredFocusList", "s.__imul__(Index()) and None",
                 "expected (None, [1, 2, 3, 1, 2, 3]), got (None, [1, 2, 3])"),
    "b7aaf58e": ("omegaconf.ListConfig", "s.extend(5)",
                 "expected ('TypeError', [1, 2, 3]), got ('AssertionError', [1, 2, 3])"),
    "a7658c75": ("mongoengine.BaseList", "[s.pop(i) for i, v in enumerate(s) if v % 2]",
                 "expected ([1, 3], [2]), got ('IndexError', [2])"),
    "5c100223": ("napari.EventedList", "setitem(s, slice(0, 1), iter([7, 8]))",
                 "expected (None, [7, 8, 2, 3]), got (None, [2, 3])"),
}


def check(repos, pythons, pairs, loaded, prefix):
    key, operation, mismatch = CASES[prefix]
    _, fix, parent, before, after = next(
        pair for pair in pairs if pair[0] == key and pair[1].startswith(prefix))
    label, mode = loaded[key, fix].split()
    lines = []
    for revision, path, expected in ((parent, before, repr(AssertionError(mismatch))), (fix, after, "pass")):
        with TemporaryDirectory() as tmp:
            data = subprocess.run(["git", "-C", f"{repos}/{TARGETS[key][0]}", "archive", revision, "--",
                                   path.split("/")[0]], check=True, stdout=subprocess.PIPE).stdout
            subprocess.run(["tar", "-x", "-C", tmp], input=data, check=True)
            outcome, = run(pythons[label], mode, Path(tmp), key, path,
                           [(SAME, f"same(lambda s: {operation})")])
        if outcome != expected:
            raise SystemExit(f"{prefix} {revision[:8]}: expected {expected}, got {outcome}")
        lines.append(f"{key} {revision[:8]} {outcome}")
    return lines


def scores(rows):
    """Print the fixes each method identifies. A resource limit is not an identification."""
    found = {"earlier": [], "now": [], "any": []}
    limits = []
    for prefix, (key, _, _) in CASES.items():
        row = next(row for row in rows if row["target"] == key and row["fix"].startswith(prefix))
        gone = [item for item in row["checks"] if item["parent"] != "pass" and item["after"] == "pass"]
        limits += [f"{prefix} {item['check']}" for item in gone if item["parent"] == "resource_limit"]
        gone = [item for item in gone if item["parent"] != "resource_limit"]
        for method in found:
            names = [item["check"] for item in gone if method == "any" or item[method]]
            if names:
                found[method].append(f"{prefix} {','.join(names)}")
    for method, names in found.items():
        print(f"{method}: {len(names)}/{len(CASES)}", *names, sep="\n  ")
    print("resource_limit:", *limits)


def main(repos, new, mixed, old):
    repos = Path(repos).resolve()
    pythons = {label: str(Path(path).absolute())
               for label, path in (("3.11-new", new), ("3.11-old", mixed), ("3.9-old", old))}
    pairs = [line.split() for line in (HERE / "changes.pairs").read_text().splitlines()]
    rows = list(map(json.loads, (HERE / "results.jsonl").open()))
    loaded = {(row["target"], row["fix"]): row["loaded"] for row in rows}
    with ThreadPoolExecutor(8) as pool:
        for lines in pool.map(lambda prefix: check(repos, pythons, pairs, loaded, prefix), CASES):
            print(*lines, sep="\n")
    scores(rows)


if __name__ == "__main__":
    main(*sys.argv[1:])
