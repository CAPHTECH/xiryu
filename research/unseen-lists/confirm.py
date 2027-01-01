"""Post-opening direct checks for the five confirmed fixes. No generated code is used."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from measure import HERE, checkout, run

SAME = """
def same(operation, values):
    def outcome(subject):
        try:
            result = operation(subject)
        except Exception as error:
            return type(error).__name__, list(subject)
        return result, list(subject)
    wanted, actual = outcome(list(values)), outcome(make(values))
    assert actual == wanted, f"expected {wanted}, got {actual}"
"""
COPY = """
import copy
def contents(subject):
    clone = copy.copy(subject)
    before = list(clone)
    clone.append(9)
    return before, list(clone)
same(contents, [1, 2])
"""
CASES = {
    # test_copy_no_sync
    "cfd3e5bc": (COPY, "expected (([1, 2], [1, 2, 9]), [1, 2]), got (([1, 2], [1, 2, 9]), [1, 2, 9])"),
    # test_delitem_out_of_range
    "219fd592": ("same(lambda s: s.__delitem__(-3), [1, 2])",
                 "expected ('IndexError', [1, 2]), got (None, [1])"),
    # changelog 4603 and test_copy
    "21099479": (COPY, "expected (([1, 2], [1, 2, 9]), [1, 2]), got (([1, 2, 1, 2], [1, 2, 1, 2, 9]), [1, 2])"),
    # changelog 12802: reverts the functional changes made while typing the class
    "a93d1835": ("same(lambda s: s.__setitem__(slice(0, 1), 5), [1, 2])",
                 "expected ('TypeError', [1, 2]), got (None, [1, 2])"),
    # TestTraitList assigns a generator to a slice
    "b0c013d0": ("same(lambda s: s.__setitem__(slice(0, 1), iter([7, 8])), [1, 2])",
                 "expected (None, [7, 8, 2]), got ('TypeError', [1, 2])"),
}


def main(repos, *pythons):
    repos = Path(repos).resolve()
    pairs = [line.split() for line in (HERE / "changes.pairs").read_text().splitlines()]
    used = {row["fix"]: row["python"] for row in map(json.loads, (HERE / "results.jsonl").open())}
    versions = {subprocess.check_output([p, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                                        text=True).strip(): os.path.abspath(p) for p in pythons}
    for key, (code, mismatch) in CASES.items():
        (project, fix, parent), = [pair for pair in pairs if pair[1].startswith(key)]
        python = versions[used[fix]]
        for revision, expected in ((parent, repr(AssertionError(mismatch))), (fix, "pass")):
            with TemporaryDirectory() as tmp:
                folder = Path(tmp) / "package"
                checkout(str(repos / project), project, revision, python, folder)
                outcome = run(python, folder, project, SAME + code, "None")
            print(project, revision[:8], outcome)
            if outcome != expected:
                raise SystemExit(f"expected {expected}")


if __name__ == "__main__":
    main(*sys.argv[1:])
