"""Post-opening controls for the four integer BoxList changes. No candidate scoring."""
from pathlib import Path
import sys
import tempfile

from evaluate import HERE, archive, run

CASES = {
    "25caeb5d": ("revisited appended item", """
    import sys
    x = make([1, 2])
    append = x.append.__func__.__code__

    def limit(frame, event, arg):
        # Stop before a third append to a two-item list in the old loop.
        if event == "call" and frame.f_code is append and len(x) >= 4:
            raise AssertionError("revisited appended item")

    sys.setprofile(limit)
    try:
        result = x.extend(x)
    finally:
        sys.setprofile(None)
    assert result is None and list(x) == [1, 2, 1, 2]
"""),
    "70794d11": ("old contents survived initialization", """
    x = make([1, 2])
    x.__init__()
    assert list(x) == [], "old contents survived initialization"
"""),
    "e6d83100": ("addition lost BoxList type", """
    x = make([1, 2])
    y = x + [3]
    assert list(y) == [1, 2, 3]
    assert type(y) is type(x), "addition lost BoxList type"
"""),
    "ec0be743": ("slice lost BoxList type", """
    x = make([1, 2])
    y = x[1:]
    assert list(y) == [2]
    assert type(y) is type(x), "slice lost BoxList type"
"""),
}


def main(repo, python):
    pairs = [line.split() for line in (HERE / "box.pairs").read_text().splitlines()]
    for key, (message, body) in CASES.items():
        (fix, parent), = [(f, p) for f, p in pairs if f.startswith(key)]
        for revision in (parent, fix):
            with tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp) / "src"
                archive(repo, revision, "box", directory)
                result = run(python, directory, "box.box_list", "BoxList",
                             "box/box_list.py", "def check(make):" + body)
                print(revision[:8], result)
                expected = repr(AssertionError(message)) if revision == parent else "pass"
                if result != expected:
                    raise SystemExit(f"expected {expected}")


if __name__ == "__main__":
    main(*sys.argv[1:])
