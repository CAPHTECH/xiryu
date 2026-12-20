"""Independent ordered-list oracle for the public OrderedSet operations."""
from ordered_set import OrderedSet


def reset():
    global subject, items, failed
    subject = OrderedSet([3, 1, 2])
    items = [3, 1, 2]
    failed = False


def step(action):
    global failed, items
    values = [2, 4, 1, 4]
    distinct = list(dict.fromkeys(values))
    if action == "insert":
        subject.add(0)
        if 0 not in items:
            items.append(0)
    elif action == "extend_items":
        subject.update(iter(values))
        items = list(dict.fromkeys(items + values))
    elif action == "drop":
        subject.discard(1)
        items = [x for x in items if x != 1]
    elif action == "last":
        if items:
            failed = subject.pop() != items.pop()
        else:
            try:
                subject.pop()
                failed = True
            except KeyError:
                pass
    elif action == "slices":
        failed = list(subject[::-1]) != items[::-1] or list(subject[2:1]) != []
        if items:
            failed |= list(subject[[0, -1, 0]]) != [items[0], items[-1], items[0]]
    elif action == "combine":
        failed = list(subject.union(iter(values))) != list(dict.fromkeys(items + values))
        failed |= list(subject.intersection(iter(values))) != [x for x in items if x in values]
        failed |= list(subject.difference(iter(values))) != [x for x in items if x not in values]
    elif action == "keep":
        subject.intersection_update(iter(values))
        items = [x for x in items if x in values]
    elif action == "subtract":
        subject.difference_update(iter(values), [0])
        items = [x for x in items if x not in values + [0]]
    elif action == "toggle":
        subject.symmetric_difference_update(distinct)
        items = [x for x in items if x not in values] + [x for x in distinct if x not in items]
    elif action == "relations":
        failed = subject.issubset(distinct) != (set(items) <= set(values))
        failed |= subject.issuperset(distinct) != (set(items) >= set(values))
        failed |= (subject == items[::-1]) != (items == items[::-1])
    elif action == "clone":
        copy = subject.copy()
        failed = list(copy) != items
        copy.clear()
    else:
        raise ValueError(action)
    failed |= list(subject) != items or len(subject) != len(items)
    failed |= any(subject.index(x) != i for i, x in enumerate(items))
    return "applied", None


def snapshot():
    return dict(failed=failed)
