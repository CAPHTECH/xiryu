"""Post-opening checks only. These results are excluded from the frozen trial."""
from pathlib import Path
import sys
import tempfile

from evaluate import HERE, extract, generate, trial

DIRECT = {
    "1c6a43a5": """def check(make):
    s = make([1, 3])
    s[0] = 2
    assert list(s) == [2, 3] and 2 in s and 1 not in s
""",
    "8100a8f5": """def check(make):
    s = make([1, 2])
    try:
        s[:1] = [3]
    except ValueError:
        assert list(s) == [1, 2] and 1 in s and 3 not in s
    else:
        raise RuntimeError("expected rejected slice")
""",
}


def main(repo, python):
    for line in (HERE / "pairs").read_text().splitlines():
        fix, parent = line.split()
        if fix[:8] not in DIRECT:
            continue
        for revision in (parent, fix):
            with tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                extract(repo, revision, directory)
                if revision == parent:
                    candidate = generate(directory, "SortedSet")["SortedSet.__setitem__"]
                direct = trial(python, directory, "SortedSet", DIRECT[fix[:8]])
                extra = trial(python, directory, "SortedSet", candidate)
                print(revision[:8], direct, extra)
                expected = "AssertionError()" if revision == parent else "pass"
                detected = revision == fix and fix.startswith("1c6a43a5")
                supplemental = "pass" if detected else "AssertionError('membership or iteration disagrees with replacement')"
                if (direct, extra) != (expected, supplemental):
                    raise SystemExit("unexpected control or supplemental result")


if __name__ == "__main__":
    main(sys.argv[1], str(Path(sys.argv[2]).absolute()))
