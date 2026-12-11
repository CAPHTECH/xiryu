#!/usr/bin/env python3
"""Reference implementation driven by `xiryu.py conformance` over the xiryu-stdio/v1 protocol.

    python3 xiryu.py conformance examples/conformance/booking.xry examples/conformance/obs.toml \
        --cmd "python3 examples/conformance/booking_impl.py correct"

One JSON object per line on stdin (requests) and stdout (answers); logs go to stderr only; the
process exits 0 when stdin closes. The mode argument selects the behaviour:

  correct    conforms (books under a lock, declares the `close` env action and `parallel`)
  guard_bug  also books after sales closed (spec guard `open` is false: GUARD_FALSE)
  deadlock   rejects every request (existential enabledness: NEVER_APPLIED)
  racy       read-modify-write without a lock: two parallel bookings lose an update (NON_LINEARIZABLE)
"""
import json
import sys
import threading
import uuid

CAPACITY = 3
MODE = sys.argv[1] if len(sys.argv) > 1 else "correct"
if MODE not in ("correct", "guard_bug", "deadlock", "racy"):
    sys.exit(f"unknown mode {MODE!r}")

lock = threading.Lock()
db = {}


def reset():
    db.clear()
    db.update({"phase": "OPEN", "capacity": CAPACITY, "bookings": [], "log": []})


def snapshot():
    return {"phase": db["phase"], "capacity": db["capacity"], "bookings": list(db["bookings"]), "log": list(db["log"])}


def book(barrier=None):
    if MODE == "deadlock":
        return "rejected", "service unavailable"
    if MODE == "racy":
        # Read, wait for the other request, then write back what was read: a lost update.
        seen = list(db["bookings"])
        is_open = db["phase"] == "OPEN"
        if barrier is not None:
            barrier.wait()
        if not is_open or len(seen) >= db["capacity"]:
            return "rejected", "sold out or closed"
        db["bookings"] = seen + [str(uuid.uuid4())]
        return "applied", None
    with lock:
        if db["phase"] != "OPEN" and MODE != "guard_bug":
            return "rejected", "sales closed"
        if len(db["bookings"]) >= db["capacity"]:
            return "rejected", "sold out"
        db["bookings"].append(str(uuid.uuid4()))
        db["log"].append("book")
        return "applied", None


def cancel(barrier=None):
    if MODE == "deadlock":
        return "rejected", "service unavailable"
    if barrier is not None and MODE == "racy":
        barrier.wait()
    with lock:
        if db["phase"] != "OPEN" or not db["bookings"]:
            return "rejected", "nothing to cancel"
        db["bookings"].pop()
        db["log"].append("cancel")
        return "applied", None


def close(barrier=None):
    if MODE == "deadlock":
        return "rejected", "service unavailable"
    if barrier is not None and MODE == "racy":
        barrier.wait()
    with lock:
        if db["phase"] != "OPEN":
            return "rejected", "already closed"
        db["phase"] = "CLOSED"
        return "applied", None


HANDLERS = {"book": book, "cancel": cancel, "close": close}


def run_parallel(actions):
    barrier = threading.Barrier(len(actions))
    results = [None] * len(actions)

    def worker(i, name):
        if MODE != "racy":
            barrier.wait()  # fire together, then serialize on the lock
            outcome, detail = HANDLERS[name]()
        else:
            outcome, detail = HANDLERS[name](barrier)
        results[i] = {"outcome": outcome} if detail is None else {"outcome": outcome, "detail": detail}

    threads = [threading.Thread(target=worker, args=(i, a)) for i, a in enumerate(actions)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def answer(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


reset()
for line in sys.stdin:
    req = json.loads(line)
    op = req["op"]
    if op == "handshake":
        answer({"protocol": "xiryu-stdio/v1", "env": ["close"], "parallel": True})
    elif op == "reset":
        reset()
        answer({"state": snapshot()})
    elif op == "step":
        outcome, detail = HANDLERS[req["action"]]()
        out = {"outcome": outcome, "state": snapshot()}
        if detail is not None:
            out["detail"] = detail
        answer(out)
    elif op == "parallel":
        answer({"results": run_parallel(req["actions"]), "state": snapshot()})
    else:
        print(f"unknown op {op!r}", file=sys.stderr)
        sys.exit(1)
