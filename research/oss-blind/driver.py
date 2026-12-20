"""Single-threaded virtual time, two keys, no capacity pressure."""
from pathlib import Path
import sys

from stdio_driver import serve

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root / "src"))
import cachetools

assert Path(cachetools.__file__).resolve() == root / "src/cachetools/__init__.py"


def reset():
    global cache, now
    now = 0
    if sys.argv[1:] == ["TLRUCache"]:
        cache = cachetools.TLRUCache(2, lambda k, v, t: t + 1, timer=lambda: now)
    else:
        cache = cachetools.TTLCache(2, 1, timer=lambda: now)


def step(action):
    global now
    if action == "advance":
        now += 2
    elif action == "clear":
        cache.clear()
    elif action == "expire":
        cache.expire()
    else:
        op, key = action.split("_")
        try:
            if op == "put":
                cache[key] = key
            elif op == "get":
                if cache[key] != key:
                    return "rejected", "unexpected value"
            elif op == "remove":
                del cache[key]
            else:
                raise ValueError(op)
        except KeyError:
            return "rejected", "missing"
    return "applied", None


def snapshot():
    members = {k for k in "ab" if k in cache}
    present = set()
    for key in "ab":
        try:
            if cache[key] == key:
                present.add(key)
        except KeyError:
            pass
    keys = list(cache)
    return dict(a="a" in present, b="b" in present,
                inconsistent=not (members == present == set(keys) and
                len(keys) == len(present) == len(cache) == cache.currsize))


serve(reset, step, snapshot)
