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
    cache = cachetools.TLRUCache(2, lambda k, v, t: t + v, timer=lambda: now)


def step(action):
    global now
    if action == "advance":
        now += 1
    elif action == "clear":
        cache.clear()
    elif action == "expire":
        cache.expire()
    else:
        op, key = action.split("_")
        cache[key] = int(op == "put")
    return "applied", None


def snapshot():
    return {key: key in cache for key in "ab"}


serve(reset, step, snapshot)
