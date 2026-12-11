"""The "mock trap": a harness that prints the very same trace from an in-memory fake.

It imports the production module (so the file shows up in coverage) but never calls it; every
step is produced by `FakeOrders`. `trace refine` accepts this trace; `trace attest` rejects it.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.orders import STATUSES  # noqa: E402


class FakeOrders:
    def __init__(self):
        self.order = {}

    def step(self, **changes):
        self.order.update(changes)
        return dict(self.order)


fake = FakeOrders()
steps = [{"state": fake.step(id="ORD-1", status=STATUSES[0], requester="alice", approver=None)}]
steps.append({"action": "submit", "state": fake.step(status=STATUSES[1])})
steps.append({"action": "approve", "state": fake.step(status=STATUSES[2], approver="bob")})
steps.append({"action": "pay", "state": fake.step(status=STATUSES[3])})
print(json.dumps({"steps": steps}, indent=1))
