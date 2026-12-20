import base
from service import take


def reset():
    global rejected, consumed, empty
    base.reset()
    rejected = consumed = empty = False


def step(action):
    global rejected, consumed, empty
    rejected = consumed = empty = False
    if action == "one":
        return base.step(action)
    stream = base.CountingIterator([1, 2])
    limit = {"negative": -1, "zero": 0}[action]
    try:
        empty = take(stream, limit) == []
    except ValueError:
        if action != "negative":
            raise
        rejected = True
    consumed = stream.count != 0
    return "applied", None


def snapshot():
    return dict(**base.snapshot(), rejected=rejected, consumed=consumed, empty=empty)
