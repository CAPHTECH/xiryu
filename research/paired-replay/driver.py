"""Run with CPython 3.9 against an archived SortedList package."""
from pathlib import Path
import sys

root = Path(sys.argv[1]).resolve()
kind = sys.argv[2]
sys.path.insert(0, str(root))
import sortedcontainers

assert Path(sortedcontainers.__file__).resolve() == root / "sortedcontainers/__init__.py"
error = {"slice": ValueError, "extend": IndexError}[kind]
expected = [1, 2] if kind == "slice" else [1]


def apply(data):
    if kind == "slice":
        data[1:0] = [2]
    else:
        data.extend([])


def reset():
    global data, done
    data = sortedcontainers.SortedList()
    done = False


def step(action):
    global done
    if action == "seed_fill":
        data.add(1)
        assert len(data) == 1 and list(data) == [1]
    elif action == "edit_apply":
        assert len(data) == 1 and list(data) == [1]
        try:
            apply(data)
        except error:
            assert len(data) == 1 and list(data) == [1]
            return "rejected", None
        assert len(data) == len(expected) and list(data) == expected
        done = True
    else:
        raise ValueError(action)
    return "applied", None


def snapshot():
    return {"seed_state": "loaded" if data else "empty",
            "edit_state": "done" if done else "pending"}


if sys.argv[3] == "direct":
    values = sortedcontainers.SortedList()
    values.add(1)
    try:
        apply(values)
    except error:
        assert len(values) == 1 and list(values) == [1]
        print(error.__name__)
        sys.exit(1)
    assert len(values) == len(expected) and list(values) == expected
    print("PASS")
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss-blind/sorted"))
    from stdio_driver import serve
    serve(reset, step, snapshot)
