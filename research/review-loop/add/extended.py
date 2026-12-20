"""Reuse the original hooks and compare each insertion with Python list order."""
import bisect
import driver as original

snapshot = original.snapshot
VALUES = {"add_low": -100, "add_equal": 333, "add_high": 10000}


def reset():
    global data
    original.reset()
    data = original.data


def step(action):
    global data
    if action not in VALUES:
        reply = original.step(action)
        data = original.data
        return reply
    if not original.ref:
        return "rejected", "empty"
    value = VALUES[action]
    data.add(value)
    bisect.insort(original.ref, value)
    return "applied", None
