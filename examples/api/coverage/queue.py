"""Disposable probe driver. Only enqueue is used by the submit action."""


class Queue:
    def enqueue(self, item):
        self.items.append(item)

    def count(self, item):
        return self.items.count(item)

    def __ior__(self, items):
        self.items.extend(items)
        return self


def reset():
    global queue
    queue = Queue()
    queue.items = []


def step(action):
    if action == "submit" and not queue.items:
        queue.enqueue(7)
        return "applied", None
    return "rejected", None


def snapshot():
    return {"saved": bool(queue.items)}
