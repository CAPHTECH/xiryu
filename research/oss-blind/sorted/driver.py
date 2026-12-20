"""Compare a sorted sequence with a Python list at public API boundaries."""
import bisect
import os
from pathlib import Path
import sys

if sys.version_info[:2] != (3, 9):
    os.execv(os.environ["BLIND_PYTHON"], [os.environ["BLIND_PYTHON"], "-B", __file__])

from stdio_driver import serve
import sortedcontainers

root = Path(__file__).resolve().parent
assert Path(sortedcontainers.__file__).resolve() == root / "sortedcontainers/__init__.py"
from sortedcontainers import SortedList


def reset():
    global data, ref, bad
    data, ref, bad = SortedList(), [], False


def step(action):
    global bad
    if action != "fill" and action != "clear" and not ref:
        return "rejected", "empty"
    if action == "fill":
        reset()
        values = [i // 3 for i in range(4011)]
        data.update(reversed(values))
        ref.extend(values)
    elif action == "clear":
        reset()
    elif action == "extend":
        data.update([0, -1, 1000, 1000, 9000])
        ref.extend([0, -1, 1000, 1000, 9000])
        ref.sort()
    elif action == "trim":
        del data[995:1070]
        del ref[995:1070]
    else:
        index = -len(ref) if action == "drop_first" else len(ref) // 2
        expected = ref.pop(index)
        try:
            bad |= data.pop(index) != expected
        except IndexError:
            bad = True
    return "applied", None


def agrees():
    if list(data) != ref or len(data) != len(ref) or list(reversed(data)) != ref[::-1]:
        return False
    n = len(ref)
    for i in (-n, -1, 0, 999, 1000, 2001, n - 1):
        if -n <= i < n and data[i] != ref[i]:
            return False
    for start, stop in ((0, n), (999, 2011), (-7, -1), (-n-2, n+3), (1, 0), (0, 0), (n, n)):
        if data[start:stop] != ref[start:stop] or data[stop:start:-1] != ref[stop:start:-1]:
            return False
        if list(data.islice(start, stop, reverse=True)) != ref[start:stop][::-1]:
            return False
    for v in (-2, 0, 333, 666, 1000, 1336, 9000):
        if (data.count(v) != ref.count(v) or (v in data) != (v in ref)
                or data.bisect_left(v) != bisect.bisect_left(ref, v)
                or data.bisect_right(v) != bisect.bisect_right(ref, v)):
            return False
        if v in ref and data.index(v) != ref.index(v):
            return False
        if list(data.irange(v, v)) != [x for x in ref if x == v]:
            return False
    return True


def snapshot():
    return dict(populated=bool(data), inconsistent=bad or not agrees())


serve(reset, step, snapshot)
