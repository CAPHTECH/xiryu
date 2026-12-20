"""Trusted finite oracle. No implementation exception is converted into an assertion."""

from itertools import product
from pathlib import Path
import sys
import more_itertools as lib
from stdio_driver import serve

assert (
    Path(lib.__file__).resolve().parent
    == Path(__file__).resolve().parent / "more_itertools"
)
api = sys.argv[1]


def agrees(xs, extra):
    f = getattr(lib, api)
    if api in ("islice_extended", "peekable"):
        limits = [None, -9, -3, -1, 0, 1, 3, 9]
        choices = product(limits, limits, [-3, -1, 1, 2]) if extra else [(0, 3, 1)]
        for i, j, k in choices:
            actual = (
                list(f(iter(xs), i, j, k))
                if api == "islice_extended"
                else list(f(iter(xs))[slice(i, j, k)])
            )
            if actual != xs[i:j:k]:
                return False
    elif api == "windowed":
        for n, step in product([1, 2, 4], [1, 2, 3, 5]) if extra else [(2, 1)]:
            expected = []
            for i in range(0, len(xs), step):
                row = xs[i : i + n]
                expected.append(tuple(row + [None] * (n - len(row))))
                if i + n >= len(xs):
                    break
            if list(f(iter(xs), n, step=step)) != expected:
                return False
    elif api in ("ichunked", "chunked", "sliced"):
        for n in [1, 2, 4, 10] if extra else [2]:
            blocks = list(f(xs, n))
            if [list(r) for r in blocks] != [
                xs[i : i + n] for i in range(0, len(xs), n)
            ]:
                return False
    elif api == "seekable":
        obj = f(iter(xs))
        for i in [0, 1, 9, 2, 0] if extra else [0]:
            obj.seek(i)
            if list(obj) != xs[i:]:
                return False
    else:
        expected = [i for i, x in enumerate(xs) if x % 2]
        if list(f(iter(xs), lambda x: x % 2)) != (
            expected if api == "locate" else expected[::-1]
        ):
            return False
    return True


def reset():
    global wrong
    wrong = False


def step(action):
    global wrong
    extra = action == "boundaries"
    wrong = not all(
        agrees(list(range(n)), extra) for n in (range(1, 9) if extra else [6])
    )
    return "applied", None


serve(reset, step, lambda: dict(wrong=wrong))
