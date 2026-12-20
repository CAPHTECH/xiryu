"""Post-opening adapter. The nested calls really occur inside the receiver."""
from pathlib import Path
import sys

source = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(source), str(source/"src"),
               str(Path(__file__).resolve().parents[3]/"examples/conformance/payment")]
import pymitter
from stdio_driver import serve

if not Path(pymitter.__file__).resolve().is_relative_to(source):
    raise ValueError("wrong library")


def reset():
    global emitter, calls
    emitter = pymitter.EventEmitter()
    calls = []

    def receive(left):
        calls.append(left)
        if left:
            emitter.emit("job", left-1)

    emitter.on("job", receive, ttl=2)


def step(action):
    emitter.emit("job", {"single":0, "nested":1, "deeper":2}[action])
    return "applied", None


def snapshot():
    return dict(state="ready", calls=len(calls))


serve(reset, step, snapshot)
