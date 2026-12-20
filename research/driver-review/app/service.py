"""A batch may contain at most one item. Ignore oversized batches atomically."""
items = []


def extend(values):
    if len(values) < 2:
        items.extend(values)


def clear():
    items.clear()
