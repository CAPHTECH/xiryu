"""Normal path of outbox/service.py, with fault switches removed."""
orders = []
outbox = []


def submit(order):
    orders.append(order)
    outbox.append(("submitted", order))
    return order
