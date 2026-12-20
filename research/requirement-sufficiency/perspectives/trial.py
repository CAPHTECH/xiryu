"""Independent API expectations. Ignore receiver ordering, retain duplicate calls."""
import asyncio
import gc
import json
from pathlib import Path
import sys
import weakref

from blinker import Signal
import blinker.base

if not Path(blinker.base.__file__).resolve().is_relative_to(Path.cwd()/"src"):
    raise ValueError("wrong snapshot")


def trial(case):
    sig = Signal()
    calls = []
    a, b = object(), object()

    def first(sender, **kw):
        calls.append(("first", sender, kw))
        return 1

    def second(sender, **kw):
        calls.append(("second", sender, kw))
        return 2

    if case in "ABCDJO":
        if case != "A":
            sig.connect(first)
        if case in "CO":
            sig.connect(second)
        if case == "D":
            sig.disconnect(first)
        pairs = sig.send(data=42)
        if case in "ABCD":
            return len(calls) == dict(A=0,B=1,C=2,D=0)[case]
        if case == "J":
            return calls == [("first", None, {"data":42})] and pairs == [(first,1)]
        return len(pairs) == 2 and set(pairs) == {(first,1),(second,2)}
    if case in "EFM":
        if case == "M":
            a, b = 0, 1
        sig.connect(first, sender=a)
        if case == "F":
            sig.connect(first, sender=b)
            sig.disconnect(first, sender=a)
        sig.send(a)
        sig.send(b)
        return calls == [("first", b if case == "F" else a, {})]
    if case == "G":
        with sig.connected_to(first):
            sig.send(a)
        sig.send(b)
        return calls == [("first", a, {})]
    if case == "H":
        sig.connect(first)
        class Expected(Exception):
            pass
        try:
            with sig.muted():
                sig.send(a)
                raise Expected()
        except Expected:
            pass
        sig.send(b)
        return calls == [("first", b, {})]
    if case == "I":
        ref = weakref.ref(first)
        sig.connect(first)
        del first
        gc.collect()
        sig.send(a)
        return ref() is None and not calls
    if case == "K":
        def disconnected(sender, **kw):
            calls.append((sender, kw["receiver"]))
        sig.receiver_disconnected.connect(disconnected)
        sig.connect(first)
        sig.disconnect(first)
        return calls == [(sig,first)]
    if case == "N":
        sig.connect(first)
        with sig.muted():
            with sig.muted():
                pass
            sig.send(a)
        return not calls
    if case in "LP":
        async def async_receiver(sender):
            return first(sender)

        def wrap(fn):
            async def wrapped(*args, **kwargs):
                return fn(*args, **kwargs)
            return wrapped

        receiver = first if case == "P" else async_receiver
        sig.connect(receiver)
        options = {"_sync_wrapper": wrap} if case == "P" else {}
        pairs = asyncio.run(sig.send_async(a, **options))
        return calls == [("first", a, {})] and pairs == [(receiver,1)]
    raise ValueError(case)


results = {}
for name in json.loads(Path(__file__).with_name("cases.json").read_text()):
    try:
        results[name] = "pass" if trial(name) else "mismatch"
    except Exception as exc:
        results[name] = "error:" + type(exc).__name__
print(json.dumps(results))
