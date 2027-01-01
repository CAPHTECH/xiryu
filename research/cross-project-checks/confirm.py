"""Post-opening controls and renamed deque replay. Excluded from M31 candidate scores."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from textwrap import indent

from evaluate import HERE, candidates, extract, trial

CASES = {
    '7a02ba08': """s = make([1, 2])
s.reverse()
assert list(s) == [2, 1] and s.index(1) == 1""",
    '976fcb21': """s = make([1])
s.extend([2])
assert list(s) == [1, 2] and s.index(2) == 1""",
    '0af99360': """s = make([1, 2])
assert s.pop() == 2
assert 2 not in s and list(s) == [1]""",
    '3e81909f': """s = make([1, 2])
try:
    s.insert(sys.maxsize + 1, 3)
except OverflowError:
    assert 3 not in s and list(s) == [1, 2]
else:
    raise RuntimeError("expected index overflow")""",
}
EXPECTED = {
    "7a02ba08": "ValueError()",
    "976fcb21": "AssertionError()",
    "0af99360": "AssertionError()",
    "3e81909f": "AssertionError()",
}


def verify(project, repo, python, package, owner):
    seen = set()
    renamed = 0
    for line in (HERE / f"{project}.pairs").read_text().splitlines():
        fix, parent = line.split()
        key = fix[:8]
        direct = key in CASES
        extra = project == "utils" and key != "6fd37040"
        if not (direct or extra):
            continue
        for revision in (parent, fix):
            with TemporaryDirectory() as tmp:
                extract(repo, revision, package, tmp)
                if direct:
                    code = "def check(make):\n    import sys\n" + indent(CASES[key], "    ")
                    value = trial(python, tmp, owner, code)
                    print(key, revision[:8], owner, value)
                    expected = EXPECTED[key] if revision == parent else "pass"
                    if value != expected:
                        raise SystemExit(f"expected {expected}")
                    seen.add(key)
                if extra:
                    symbol = "SliceableDeque.__getitem__"
                    if revision == parent:
                        group, snippet = candidates(Path(tmp) / package / "containers.py")[symbol]
                    if group != "selected" or trial(python, tmp, symbol, snippet) != "pass":
                        raise SystemExit(f"unexpected deque outcome {revision}")
                    renamed += 1
    if project == "utils":
        if renamed != 22:
            raise SystemExit("expected 11 renamed pairs")
        print("SliceableDeque: 11 selected, both sides pass")
    return seen


if __name__ == "__main__":
    extended, utils, py39, py311 = sys.argv[1:]
    seen = verify("extended", extended, py39, "collections_extended", "setlist")
    seen.update(verify("utils", utils, py311, "python_utils", "UniqueList"))
    if seen != set(EXPECTED):
        raise SystemExit("missing direct checks")
