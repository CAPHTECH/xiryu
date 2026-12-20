"""Two preselected finite probes per module, executed in an isolated checkout."""
import sys
from pathlib import Path
from stdio_driver import serve

module, arm = sys.argv[1:]
impl = __import__("boltons."+module, fromlist=["*"])
assert Path(impl.__file__).resolve().parent == Path(__file__).resolve().parent/"boltons"


def check(n):
    xs = list(range(n))
    extra = arm == "guided"
    if module == "iterutils":
        src = iter(xs)
        count = 1 if extra else None
        size = 3
        chunks = impl.chunked(src, size, count=count)
        expected = [xs[i:i+size] for i in range(0, n, size)][:count]
        return chunks != expected, list(src) != (xs[size:] if extra else [])
    if module == "listutils":
        obj = impl.BarrelList(xs)
        index = -2 if extra else 1
        obj.insert(index, 42)
        xs.insert(index, 42)
    else:
        obj = impl.IndexedSet(xs)
        if extra:
            for i in xs[::2]:
                obj.discard(i)
            xs = xs[1::2]
        else:
            obj.add(42)
            xs.append(42)
    part = slice(0, 3)
    if extra:
        part = slice(1, None, 2) if module == "listutils" else slice(3, None, -1)
    return list(obj[part]) != xs[part], list(obj) != xs


def reset():
    global wrong, changed
    wrong = changed = False


def step(action):
    global wrong, changed
    assert action == "examine"
    for n in (0, 1, 2, 4, 7, 32):
        a, b = check(n)
        wrong |= a
        changed |= b
    return "applied", None


serve(reset, step, lambda: dict(wrong=wrong, changed=changed))
