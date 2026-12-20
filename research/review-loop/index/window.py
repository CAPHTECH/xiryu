"""Exercise sorted lookup on subranges against Python list.index."""
import extended
import driver as original

snapshot = original.snapshot


def reset():
    global data
    extended.reset()
    data = extended.data


def lookup(sequence, value, start, stop):
    try:
        return sequence.index(value, start, stop)
    except ValueError:
        return None


def step(action):
    global data
    if action != "index_window":
        result = extended.step(action)
        data = extended.data
        return result
    ref = original.ref
    if not ref:
        return "rejected", "empty"
    n = len(ref)
    for value in (ref[0], ref[1], ref[999], ref[n//2], ref[-1], -9000):
        for start, stop in ((0, 0), (0, 1), (1, 0), (1, n), (999, 1001), (-3, -1),
                            (-n-1, -n+2), (-n, n), (n-1, n), (n, n+1), (0, n+1)):
            original.bad |= lookup(data, value, start, stop) != lookup(ref, value, start, stop)
    return "applied", None
