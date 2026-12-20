from pathlib import Path
import sortedcontainers
from stdio_driver import serve

assert (
    Path(sortedcontainers.__file__).resolve().parent
    == Path(__file__).resolve().parent / "sortedcontainers"
)


def reset():
    global values
    values = sortedcontainers.SortedSet()


def step(action):
    if action == "reverse":
        result = {0, 1} - values
        if set(result) != {0, 1} - set(values):
            return "rejected", "reverse difference"
    elif action == "clear":
        values.clear()
    else:
        method, key = action.split("_")
        item = int(key)
        if method == "union":
            alias = values
            alias |= {item}
        else:
            getattr(values, method)(item)
    return "applied", None


def snapshot():
    return dict(a=0 in values, b=1 in values)


serve(reset, step, snapshot)
