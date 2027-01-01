"""Post-opening controls and renamed deque replay. Excluded from M31 candidate scores."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from textwrap import indent

from evaluate import HERE, candidates, extract, trial

CASES = {
    '7a02ba08': """s = make([1, 2])
try:
    s.reverse()
except ValueError:
    raise AssertionError('reverse raised ValueError')
assert list(s) == [2, 1] and s.index(1) == 1""",
    '976fcb21': """s = make([1])
s.extend([2])
assert list(s) == [1, 2]
assert s.index(2) == 1, 'wrong extended index'""",
    '0af99360': """s = make([1, 2])
assert s.pop() == 2
assert list(s) == [1]
assert 2 not in s, 'popped item still present'""",
    '3e81909f': """s = make([1, 2])
try:
    s.insert(sys.maxsize + 1, 3)
except OverflowError:
    assert list(s) == [1, 2]
    assert 3 not in s, 'failed insert reserved item'
else:
    raise RuntimeError("expected index overflow")""",
}
EXPECTED = {
    "7a02ba08": "AssertionError('reverse raised ValueError')",
    "976fcb21": "AssertionError('wrong extended index')",
    "0af99360": "AssertionError('popped item still present')",
    "3e81909f": "AssertionError('failed insert reserved item')",
}


def verify(project, repo, python, package, owner):
    seen = set()
    renamed = 0
    for line in (HERE / f"{project}.pairs").read_text().splitlines():
        fix, parent = line.split()
        key = fix[:8]
        direct = key in CASES
        if not direct and project != "utils":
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
                if project == "utils":
                    symbol = ("SlicableDeque" if key == "6fd37040" and revision == parent
                              else "SliceableDeque") + ".__getitem__"
                    if revision == parent:
                        group, snippet = candidates(Path(tmp) / package / "containers.py")[symbol]
                    if group != "selected" or trial(python, tmp, symbol, snippet) != "pass":
                        raise SystemExit(f"unexpected deque outcome {revision}")
                    renamed += 1
    if project == "utils":
        if renamed != 24:
            raise SystemExit("expected rename and 11 subsequent pairs")
        print("Deque: rename and 11 subsequent pairs selected, both sides pass")
    return seen


def outside_sample(repo, python):
    """Check the setter transition found after opening the sample."""
    symbol = "UniqueList.__setitem__"
    parent = "334a829dec794018564eb611002e8ce9e46ffef3"
    fix = "4d90688095f6c23a8efe13a0ac98049e857d4e89"
    for revision in (parent, fix):
        with TemporaryDirectory() as tmp:
            extract(repo, revision, "python_utils", tmp)
            if revision == parent:
                group, snippet = candidates(Path(tmp) / "python_utils/containers.py")[symbol]
            result = trial(python, tmp, symbol, snippet)
            print("outside sample", revision[:8], group, result)
            failed = "AssertionError('membership or iteration disagrees with replacement')"
            if group != "selected" or result != (failed if revision == parent else "pass"):
                raise SystemExit("unexpected indexed replacement result")


if __name__ == "__main__":
    extended, utils, py39, py311 = sys.argv[1:]
    seen = verify("extended", extended, py39, "collections_extended", "setlist")
    seen.update(verify("utils", utils, py311, "python_utils", "UniqueList"))
    if seen != set(EXPECTED):
        raise SystemExit("missing direct checks")
    outside_sample(utils, py311)
