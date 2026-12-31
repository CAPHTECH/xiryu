"""Post-unblinding reproductions only. Not inputs to replay.py."""
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent


def inspect(operation):
    import sortedcontainers
    assert Path(sortedcontainers.__file__).resolve() == Path.cwd() / "sortedcontainers/__init__.py"
    d = sortedcontainers.SortedDict({2: 7, 1: 7})
    if operation == "count":
        try:
            n = d.values().count(7)
        except NameError as exc:
            assert "_dict" in str(exc)
            print("NameError")
            return
        assert n == 2
        print(n)
    else:
        d |= {0: 9}
        print(len(d), d[0], list(d))


def main(repo):
    for pair in (HERE / "pairs").read_text().splitlines():
        fix, parent = pair.split()
        operation = {"1fa41688": "count", "2678a78b": "merge"}.get(fix[:8])
        if not operation:
            continue
        for rev in (parent, fix):
            with tempfile.TemporaryDirectory() as tmp:
                archive = subprocess.check_output(["git", "-C", repo, "archive", rev, "sortedcontainers"])
                subprocess.run(["tar", "-xf", "-", "-C", tmp], input=archive, check=True)
                result = subprocess.check_output([sys.executable, "-B", __file__, "--inspect",
                                                  operation], cwd=tmp, text=True)
                expected = {"count": ("NameError", "2"),
                            "merge": ("3 9 [1, 2]", "3 9 [0, 1, 2]")}
                print(rev[:8], operation, result.strip())
                assert result.strip() == expected[operation][int(rev == fix)]


if __name__ == "__main__":
    if not __debug__ or sys.version_info[:2] != (3, 9):
        sys.exit("Use Python 3.9 with assertions enabled")
    if sys.argv[1] == "--inspect":
        sys.path.insert(0, str(Path.cwd()))
        inspect(sys.argv[2])
    else:
        main(sys.argv[1])
