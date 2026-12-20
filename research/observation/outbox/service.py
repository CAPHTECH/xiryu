"""A disposable order store with a receipt and a local notification outbox."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]/"sdk/python"))
from xiryu_testing import serve

mode = sys.argv[1] if len(sys.argv) > 1 else "normal"
if mode not in ("normal", "missing_message", "missing_receipt", "both", "lost_on_retry", "unsaved"):
    raise ValueError(mode)

orders = []
outbox = []


def submit(order):
    orders.append(order)
    if mode not in ("missing_message", "both"):
        outbox.append(("submitted", order))
    if mode not in ("missing_receipt", "both"):
        return order


def reset():
    global receipt
    orders.clear()
    outbox.clear()
    receipt = None


def step(action):
    global receipt
    if action != "submit" or orders:
        if mode == "lost_on_retry":
            outbox.clear()
        return "rejected", None
    receipt = submit(7)
    if mode == "unsaved":
        orders.clear()
    return "applied", None


def snapshot():
    return dict(saved=orders == [7], receipt=receipt == 7, queued=outbox == [("submitted", 7)])


serve(reset, step, snapshot)
