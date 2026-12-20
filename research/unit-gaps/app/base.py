from service import take


class CountingIterator:
    def __init__(self, items):
        self.items = iter(items)
        self.count = 0

    def __iter__(self):
        return self

    def __next__(self):
        value = next(self.items)
        self.count += 1
        return value


def reset():
    global failed
    failed = False


def step(action):
    global failed
    if action != "one":
        raise ValueError(action)
    failed = take(CountingIterator([1, 2]), 1) != [1]
    return "applied", None


def snapshot():
    return dict(failed=failed)
