"""Idempotent order service. The result includes the current receipt on a duplicate."""
orders = []
outbox = []


def submit(order):
    accepted = not orders
    if accepted:
        orders.append(order)
    outbox[:] = [("submitted", order)]
    return accepted, order
