"""Independent checkout service with an optional missing release guard."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "conformance/payment"))
from stdio_driver import serve


class Checkout:
    def __init__(self, allow_paid_release=False):
        self.allow_paid_release = allow_paid_release
        self.reset()

    def reset(self):
        self.reserved = False
        self.paid = False

    def step(self, action):
        if action == "stock_reserve" and not self.reserved:
            self.reserved = True
        elif action == "payment_charge" and self.reserved and not self.paid:
            self.paid = True
        elif action == "payment_refund" and self.paid:
            self.paid = False
        elif action == "stock_release" and self.reserved and (not self.paid or self.allow_paid_release):
            self.reserved = False
        else:
            return "rejected", None
        return "applied", None

    def snapshot(self):
        return {"stock_units": int(self.reserved), "payment_state": "paid" if self.paid else "unpaid"}


if __name__ == "__main__":
    service = Checkout("--bug" in sys.argv)
    serve(service.reset, service.step, service.snapshot)
