"""Read at most limit items. Negative limits raise ValueError before reading."""
from itertools import islice


def take(stream, limit):
    if limit < 0:
        raise ValueError("negative limit")
    return list(islice(stream, limit))
