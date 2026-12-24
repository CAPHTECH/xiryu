"""Stands in for service.py: the implementation in impl.py, plus a log of everything its public API shows."""
import json
import os
import sys

import impl
from impl import *  # noqa: F401,F403

live = None


class Port:
    def __init__(self, real, name):
        self._real, self._name = real, name

    def __getattr__(self, method):
        def call(*args):
            live.calls.append([self._name, method, repr(args)])
            return getattr(self._real, method)(*args)
        return call


class Recorded:
    def __init__(self, *ports):
        global live
        live, self.calls, self.ids = self, [], []
        super().__init__(*(p if n in ("clock", "directory") else Port(p, n) for p, n in zip(ports, self.PORTS)))

    def seen(self, item):
        if item not in self.ids:
            self.ids.append(item)
        return item


if hasattr(impl, "PaymentService"):
    class PaymentService(Recorded, impl.PaymentService):
        PORTS, FIELDS = ("gateway", "notifier", "clock"), ("status authorized captured refunded capturable fee net "
                                                         "expires_at order_id").split()

        def authorize(self, *args, **kwargs):
            receipt = super().authorize(*args, **kwargs)
            self.seen(receipt.payment_id)
            return receipt

        def raw(self):
            views = [self.get(i) for i in self.ids]
            ledgers = [self.ledger(i) for i in self.ids]
            out = {f"view.{f}": [getattr(v, f) for v in views] for f in self.FIELDS}
            out |= {f"ledger.{f}": [[getattr(r, f) for r in rows] for rows in ledgers]
                    for f in ("operation", "amount", "fee", "at")}
            return out | {"undelivered": self.undelivered(),
                          "orders": [[v.id for v in self.payments_for_order(o)] for o in sorted({v.order_id for v in views})]}
else:
    class ExpenseService(Recorded, impl.ExpenseService):
        PORTS = ("clock", "directory", "audit", "notifier")

        def create_draft(self, *args, **kwargs):
            return self.seen(super().create_draft(*args, **kwargs))

        def raw(self):
            views = [self.get(i) for i in self.ids]
            out = {f"view.{f}": [getattr(v, f) for v in views] for f in impl.ClaimView._fields}
            users = sorted({v.owner for v in views} | {a.actor for v in views for a in v.approvals})
            return out | {"history": [list(self.history(i)) for i in self.ids], "inbox": [list(self.inbox(u)) for u in users]}


def log(op, reply, action=None):
    try:
        raw = {k: repr(v) for k, v in live.raw().items()}
    except Exception as error:  # a fault may break a read
        raw = {"error": repr(error)}
    raw |= {f"calls.{p}": repr([c[1:] for c in live.calls if c[0] == p]) for p in live.PORTS if p not in ("clock", "directory")}
    with open(f"{os.environ['RAW_LOG']}/{os.getpid()}", "a") as f:
        f.write(json.dumps(dict(argv=sys.argv[1:], op=op, action=action, outcome=reply.get("outcome"), state=reply["state"], raw=raw)) + "\n")
