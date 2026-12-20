"""Post-unblinding probes. Only the two confirmed public API refusals are translated."""
from pathlib import Path
import sortedcontainers
from stdio_driver import serve

assert Path(sortedcontainers.__file__).resolve().parent == Path(__file__).resolve().parent/"sortedcontainers"


def reset():
    global data
    data = sortedcontainers.SortedList()


def step(action):
    if action == "seed":
        data.add(1)
    elif action == "insert_range":
        try:
            data[1:0] = [2]
        except ValueError as exc:
            if "not in sort order" not in str(exc):
                raise
            return "rejected", str(exc)
    elif action == "extend_empty":
        try:
            data.extend([])
        except IndexError as exc:
            if str(exc) != "list index out of range":
                raise
            return "rejected", str(exc)
    else:
        raise ValueError(action)
    return "applied", None


def snapshot():
    values = list(data)
    return dict(ready=bool(values), inserted=values == [1, 2], wrong=values not in ([], [1], [1, 2]))


serve(reset, step, snapshot)
