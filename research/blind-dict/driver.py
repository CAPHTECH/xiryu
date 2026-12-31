"""Fixed probes. Rejection means a contract mismatch, including wrong state."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss-blind/sorted"))
from stdio_driver import serve

root = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root))
import sortedcontainers

assert Path(sortedcontainers.__file__).resolve() == root / "sortedcontainers/__init__.py"

BASE = {3: 30, 1: 10, 2: 20}


def check(data, expected):
    keys = sorted(expected)
    assert len(data) == len(keys)
    assert list(data) == list(data.keys()) == keys
    assert list(reversed(data)) == keys[::-1]
    assert list(data.items()) == [(k, expected[k]) for k in keys]
    assert list(data.values()) == [expected[k] for k in keys]
    assert all(k in data and data[k] == expected[k] for k in keys)


def probe(data, op):
    ref = BASE.copy()
    if op == "put":
        data[0] = ref[0] = 0
    elif op == "delete":
        del data[2], ref[2]
        assert 2 not in data
    elif op == "missing":
        assert data.pop(9, None) is None and 9 not in data
    elif op == "default":
        assert data.setdefault(2, 0) == 20
        assert data.setdefault(4, 40) == 40
        ref[4] = 40
    elif op == "duplicate":
        data.update([(2, 22), (4, 40), (4, 44)])
        ref.update({2: 22, 4: 44})
    elif op == "empty":
        data.update([])
    elif op == "generator":
        data.update((k, -k) for k in range(4))
        ref = {0: 0, 1: -1, 2: -2, 3: -3}
    elif op == "pop":
        assert data.pop(1) == ref.pop(1)
    elif op == "last":
        assert data.popitem() == (3, 30)
        del ref[3]
    elif op == "clone":
        clone = data.copy()
        clone[0] = 0
        check(clone, {**ref, 0: 0})
    elif op == "clear":
        data.clear()
        ref.clear()
    elif op == "overwrite":
        data[2] = ref[2] = -1
    else:
        raise ValueError(op)
    check(data, ref)


def reset():
    global data, stage
    data = sortedcontainers.SortedDict()
    stage = 0


def step(action):
    global stage
    try:
        if action == "seed_fill":
            data.update(BASE.copy())
            check(data, BASE)
        else:
            probe(data, action.removeprefix("edit_"))
    except Exception as exc:
        print(action, repr(exc), file=sys.stderr)
        return "rejected", None
    stage += 1
    return "applied", None


def snapshot():
    return {"seed_state": "loaded" if stage else "empty",
            "edit_state": "done" if stage == 2 else "pending"}


if __name__ == "__main__":
    serve(reset, step, snapshot)
