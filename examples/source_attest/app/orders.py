"""Production order service: the code an E2E harness must really execute.

`order.xry` links each spec action to this file with `#: src:` annotations; `xiryu trace attest`
checks those locations against LCOV coverage of the harness run.
"""

STATUSES = ("DRAFT", "PENDING", "APPROVED", "PAID")


class OrderService:
    def __init__(self):
        self._orders = {}

    def create(self, order_id, requester):
        self._orders[order_id] = {"id": order_id, "status": "DRAFT", "requester": requester, "approver": None}
        return self.snapshot(order_id)

    def submit(self, order_id):
        order = self._orders[order_id]
        if order["status"] != "DRAFT":
            raise ValueError("only a draft can be submitted")
        order["status"] = "PENDING"  # xiryu-anchor: submit
        return self.snapshot(order_id)

    def approve(self, order_id, approver):
        order = self._orders[order_id]
        if order["status"] != "PENDING" or approver == order["requester"]:
            raise PermissionError("approval refused")
        order["approver"] = approver
        order["status"] = "APPROVED"  # xiryu-anchor: approve
        return self.snapshot(order_id)

    def pay(self, order_id):
        order = self._orders[order_id]
        if order["status"] != "APPROVED":
            raise ValueError("only an approved order can be paid")
        order["status"] = "PAID"
        return self.snapshot(order_id)

    def snapshot(self, order_id):
        return dict(self._orders[order_id])
