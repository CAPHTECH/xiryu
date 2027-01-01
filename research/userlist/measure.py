"""Run the frozen checks on trusted UserList revisions in pair order."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from select_pairs import userlist

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "list-comparison"))
from evaluate import METHODS, comparison_report


WORKER = """
import _collections_abc
from collections.abc import MutableSequence
import json
import resource
import sys

limit = 256 * 1024 * 1024
resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
try:
    source, code = json.load(sys.stdin)
    exec(source)
    make = UserList
    exec(code)
    test = check
    try:
        test(make)
    except MemoryError:
        raise
    except Exception as error:
        print(repr(error))
    else:
        print("pass")
except MemoryError:
    print("resource_limit")
"""


def run(python, source, code):
    """Execute one check(make) in a fresh process with a bounded address space."""
    if code is None:
        return "missing"
    try:
        result = subprocess.run(
            [python, "-I", "-S", "-B", "-c", WORKER],
            input=json.dumps([source, code]), text=True, stdout=subprocess.PIPE, timeout=5)
    except subprocess.TimeoutExpired:
        return "resource_limit"
    return "setup_error" if result.returncode else result.stdout.strip()


def checks(source):
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "userlist.py"
        path.write_text(source)
        cases = comparison_report(path)["test_candidates"]
    comparisons = {c["symbol"]: c["python"] for c in cases["list_comparisons"]}
    resets = {c["owner"]: c["python"] for c in cases["list_reinitializations"]}
    results = {c["symbol"]: c["python"] for c in cases["list_result_types"]}
    for method in METHODS:
        yield method, comparisons.get(f"UserList.{method}")
    for name, code, call in (
        ("self_extend", comparisons.get("UserList.extend"), "check_self_extend(make)"),
        ("reinitialize", resets.get("UserList"), "check_reinitialize(make)"),
        ("add", results.get("UserList.__add__"), "check_result_type(make, make, exact=True)"),
        ("slice", results.get("UserList.__getitem__"), "check_result_type(make, make, exact=True)"),
    ):
        yield name, None if code is None else code + f"\ndef check(make): {call}\n"


def main(repo, python):
    subprocess.run([python, "-I", "-S", "-B", "-c",
                    "import sys; sys.exit(sys.platform != 'linux' or "
                    "sys.implementation.name != 'cpython' or "
                    "sys.version_info[:3] != (3, 11, 17))"], check=True)
    pairs = [line.split() for line in (HERE / "userlist.pairs").read_text().splitlines()]
    if len(pairs) != 5 or len({fix for fix, parent in pairs}) != 5:
        raise ValueError("invalid UserList pairs")
    for fix, parent in pairs:
        before = userlist(repo, parent)
        after = userlist(repo, fix)
        for method, code in checks(before):
            row = dict(fix=fix, method=method, parent=run(python, before, code),
                       after=run(python, after, code))
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
