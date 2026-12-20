"""Disposable driver and raw history probe. The target is imported only from its own copy."""
import hashlib
import importlib
import json
from pathlib import Path
import sys

import app

assert Path(app.__file__).resolve() == Path(__file__).resolve().with_name("app.py")
assert hashlib.sha256(Path(app.__file__).read_bytes()).hexdigest() == sys.argv[1]


def reset():
    global receipt
    receipt = None
    if hasattr(app, "db"):
        app.db.close()
    importlib.reload(app)


def step(action):
    global receipt
    if action != "submit":
        raise ValueError(action)
    if hasattr(app, "db"):
        ok, value = app.submit(7)
    elif app.orders:
        ok, value = False, None
    else:
        ok, value = True, app.submit(7)
    if ok:
        receipt = value
    return "applied" if ok else "rejected", None


def rows():
    if hasattr(app, "db"):
        return ([r[0] for r in app.db.execute("SELECT id FROM orders")],
                app.db.execute("SELECT event, order_id FROM outbox ORDER BY rowid").fetchall())
    return app.orders, app.outbox


def snapshot():
    orders, events = rows()
    return dict(saved=orders == [7], receipt=receipt == 7, queued=events == [("submitted", 7)])


if sys.argv[2] == "probe":
    reset()
    for _ in range(2):
        print(json.dumps([step("submit")[0], receipt, *rows()]))
else:
    sys.path.insert(0, sys.argv[2])
    from xiryu_testing import serve
    serve(reset, step, snapshot)
