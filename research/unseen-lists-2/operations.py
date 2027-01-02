"""Operations compared with list to find candidate fixes. Independent of the generated checks."""
import copy
from operator import delitem, setitem


def operations():
    ends = (None, -3, -1, 0, 1, 3)
    slices = [slice(a, b, c) for a in ends for b in ends for c in (None, -2, -1, 1, 2)]
    for i in range(-5, 6):
        yield "get index", lambda s, i=i: s[i]
        yield "set index", lambda s, i=i: setitem(s, i, 9)
        yield "delete index", lambda s, i=i: delitem(s, i)
        yield "pop index", lambda s, i=i: s.pop(i)
        yield "insert", lambda s, i=i: s.insert(i, 9)
        yield "index", lambda s, i=i: s.index(i)
        yield "index start", lambda s, i=i: s.index(1, i)
        yield "count", lambda s, i=i: s.count(i)
        yield "remove", lambda s, i=i: s.remove(i)
        yield "contains", lambda s, i=i: i in s
    for key in slices:
        yield "get slice", lambda s, key=key: list(s[key])
        yield "delete slice", lambda s, key=key: delitem(s, key)
        for values in ([], [7], [7, 8], [7, 8, 9]):
            yield "set slice", lambda s, key=key, v=values: setitem(s, key, list(v))
    yield "set slice scalar", lambda s: setitem(s, slice(0, 1), 5)
    yield "set slice none", lambda s: setitem(s, slice(0, 1), None)
    yield "set slice iterator", lambda s: setitem(s, slice(0, 1), iter([7, 8]))
    yield "set string key", lambda s: setitem(s, "a", 9)
    yield "delete string key", lambda s: delitem(s, "a")
    for name, make in (("list", lambda: [7, 8]), ("empty", list), ("iterator", lambda: iter([7, 8])),
                       ("tuple", lambda: (7,)), ("scalar", lambda: 5)):
        yield "extend " + name, lambda s, make=make: s.extend(make())
        yield "iadd " + name, lambda s, make=make: s.__iadd__(make()) is s
    yield "add", lambda s: list(s + [7, 8])
    yield "radd", lambda s: list([7, 8] + s)
    for n in (-1, 0, 1, 2):
        yield "imul", lambda s, n=n: s.__imul__(n) is s
        yield "mul", lambda s, n=n: list(s * n)
        yield "rmul", lambda s, n=n: list(n * s)
    yield "append", lambda s: s.append(9)
    yield "pop", lambda s: s.pop()
    yield "clear", lambda s: s.clear()
    yield "reverse", lambda s: s.reverse()
    yield "reversed", lambda s: list(reversed(s))
    yield "sort", lambda s: s.sort()
    yield "sort reverse", lambda s: s.sort(reverse=True)
    yield "sort key", lambda s: s.sort(key=lambda v: -v)
    yield "copy method", lambda s: list(s.copy())
    yield "copy method append", lambda s: grown(s.copy())
    yield "copy.copy", lambda s: list(copy.copy(s))
    yield "copy.copy append", lambda s: grown(copy.copy(s))
    yield "deepcopy", lambda s: list(copy.deepcopy(s))
    yield "deepcopy append", lambda s: grown(copy.deepcopy(s))
    yield "equal", lambda s: (s == list(s), s != list(s), s == [0], s != [0])
    yield "less", lambda s: (s < [9], s <= [9], s > [9], s >= [9])
    yield "length", len
    yield "truth", bool
    yield "init", lambda s: s.__init__()
    yield "init values", lambda s: s.__init__([5, 6])


def self_operations():
    """Aliased operations run in their own process because they may never stop."""
    yield "set slice self", lambda s: setitem(s, slice(0, 1), s)
    yield "extend self", lambda s: s.extend(s)
    yield "iadd self", lambda s: s.__iadd__(s) is s


def grown(sequence):
    sequence.append(9)
    return list(sequence)


def outcome(operation, sequence):
    try:
        result = operation(sequence)
    except MemoryError:
        raise
    except Exception as error:
        result = type(error).__name__
    if result is not None and type(result) not in (str, int, bool, list, tuple):
        result = type(result).__name__
    return repr(result), repr(list(sequence))


def differences(make, operations):
    """Map each differing operation to [count, first initial, list, actual]."""
    found = {}
    for initial in ([], [1], [3, 1, 2], [1, 2, 1, 3]):
        for name, operation in operations():
            wanted = outcome(operation, list(initial))
            actual = outcome(operation, make(list(initial)))
            if actual != wanted:
                found.setdefault(name, [0, repr(initial), wanted, actual])[0] += 1
    return found
