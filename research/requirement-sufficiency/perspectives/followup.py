"""After opening the history. Observe causes and new combinations separately."""
import asyncio
import json
from blinker import Signal


class Abort(BaseException):
    pass


def observe():
    log = []

    def receive(origin, **kw):
        log.append(origin)
        return 1

    sig = Signal()
    sig.receiver_disconnected.connect(receive)
    sig.connect(receive)
    sig.disconnect(receive)
    yield "disconnect", log == [sig]
    log.clear()
    sig = Signal()
    try:
        with sig.connected_to(receive):
            raise Abort
    except Abort:
        pass
    sig.send("later")
    yield "after_abort", list(log)
    log.clear()

    sig = Signal()
    try:
        sig.connect(receive, sender=0)
        sig.send(0)
        sig.send(1)
        yield "zero", list(log)
    except AssertionError:
        yield "zero", "AssertionError"
    log.clear()

    sig = Signal()
    a, b = int("1234567"), int("1234567")
    assert a is not b
    sig.connect(receive, sender=a)
    sig.send(b)
    yield "equal_integer", len(log)
    log.clear()

    sig = Signal()
    sig.connect(receive)
    with sig.muted():
        with sig.muted():
            pass
        sig.send("inside")
    yield "nested", list(log)
    log.clear()

    def wrap(fn):
        async def wrapped(*args, **kwargs):
            return fn(*args, **kwargs)
        return wrapped

    pairs = asyncio.run(sig.send_async("test", _sync_wrapper=wrap))
    yield "wrapped", [log, [(fn is receive, value) for fn,value in pairs]]


print(json.dumps(dict(observe())))
