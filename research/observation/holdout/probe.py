from pathlib import Path
import hashlib
import sys
import json
import app

assert Path(app.__file__).resolve() == Path(__file__).resolve().with_name("app.py")
assert hashlib.sha256(Path(app.__file__).read_bytes()).hexdigest() == sys.argv[1]


def reset():
    global receipt
    receipt = None
    app.orders.clear()
    app.outbox.clear()


def step(action):
    global receipt
    assert action == "submit"
    ok, receipt = app.submit(7)
    return "applied" if ok else "rejected", None


def snapshot():
    return dict(saved=app.orders == [7], receipt=receipt == 7, queued=app.outbox == [("submitted", 7)])


if sys.argv[2] == "probe":
    reset()
    for _ in range(2):
        print(json.dumps([step("submit")[0], receipt, app.orders, app.outbox]))
else:
    sys.path.insert(0, sys.argv[2])
    from xiryu_testing import serve
    serve(reset, step, snapshot)
