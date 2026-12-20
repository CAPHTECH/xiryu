import base
from base import items, reset, snapshot


def step(action):
    if action == "empty":
        base.extend([])
    elif action == "oversized":
        base.extend([1, 2])
    else:
        return base.step(action)
    return "applied", None
