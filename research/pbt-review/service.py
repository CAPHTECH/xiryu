"""Two independent, finite application fixtures, driven by the existing payment stdio adapter."""
from stdio_driver import serve
import sys

STATES = "created paid packed routed loaded dispatched delivered archived".split()
ACTIONS = "charge pack route load dispatch deliver archive".split()


class Shipping:
    def reset(self):
        self.stage = 0

    def step(self, action):
        allowed = self.stage == ACTIONS.index(action)
        if not allowed:
            return "rejected", None
        self.stage = ACTIONS.index(action) + 1
        return "applied", None

    def snapshot(self):
        return dict(state=STATES[self.stage])


class Queue:
    def reset(self):
        self.items = []
        self.last = None

    def step(self, action):
        allowed = action in ("pop", "clear") or len(self.items) < 2
        if not allowed:
            return "rejected", None
        self.last = None
        if action == "clear":
            self.items.clear()
        elif action == "pop":
            self.last = self.items.pop(0) if self.items else None
        else:
            self.items.append(action[-1])
        return "applied", None

    def snapshot(self):
        q = self.items
        return dict(occupied=bool(q), pair=len(q) == 2, front_b=q[:1] == ["b"], back_b=q[-1:] == ["b"],
                    returned=self.last is not None, value_b=self.last == "b", bad=len(q) > 2)


app = {"shipping": Shipping, "queue": Queue}[sys.argv[1]]()
serve(app.reset, app.step, app.snapshot)
