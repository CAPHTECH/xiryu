"""Frozen contract probes, executed from an isolated snapshot of pyee or blinker."""
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent


class Abort(BaseException):
    pass


def blinker(scope, exit_kind):
    from blinker import Signal

    calls = []
    signal = Signal()

    def listener(sender):
        calls.append(sender)

    if scope == "temporary":
        context = signal.connected_to(listener)
        expected = ["inside"]
    else:
        signal.connect(listener)
        context = signal.muted()
        expected = ["outside"]
    error = {"normal": None, "exception": ValueError(), "abort": Abort()}[exit_kind]
    caught = None
    try:
        with context:
            signal.send("inside")
            if error:
                raise error
    except (ValueError, Abort) as exc:
        caught = exc
    signal.send("outside")
    return dict(expected=expected, calls=calls, propagated=caught is error)


def pyee(event_id, kind, removal, callback):
    from pyee.base import EventEmitter

    emitter = EventEmitter()
    name = {"ordinary":"data", "empty":"", "error_event":"error"}[event_id]
    calls = []
    payload = ValueError("payload")
    failure = RuntimeError("callback")
    mismatches = {}

    def listener(arg):
        calls.append(("target", arg is payload))
        if callback == "throwing":
            raise failure

    def other(arg):
        calls.append(("other", arg is payload))

    def check(label, actual, expected):
        if type(actual) != type(expected) or actual != expected:
            mismatches[label] = [expected, actual]

    def registry(stage):
        check(stage+".listeners", len(emitter.listeners(name)), int(active))
        check(stage+".other", len(emitter.listeners("other")), int(retained))
        check(stage+".names", sorted(emitter.event_names()),
              sorted(([name] if active else []) + (["other"] if retained else [])))

    def send(key, present, stage):
        calls.clear()
        expected = present
        if key == "error" and not present:
            expected = "payload"
        if key == name and present and callback == "throwing":
            expected = "callback"
        try:
            actual = emitter.emit(key, payload)
        except (RuntimeError, ValueError) as exc:
            if exc is not payload and exc is not failure:
                raise
            actual = "payload" if exc is payload else "callback"
        check(stage+".outcome", actual, expected)
        check(stage+".calls", calls, [("target" if key == name else "other", True)] if present else [])

    emitter.on("other", other)
    (emitter.once if kind == "once" else emitter.on)(name, listener)
    if removal == "remove_one":
        emitter.remove_listener(name, listener)
    elif removal == "remove_event":
        emitter.remove_all_listeners(name)
    elif removal == "remove_all":
        emitter.remove_all_listeners()
    active = removal == "keep"
    retained = removal != "remove_all"
    registry("before")
    send(name, active, "first")
    active = active and kind != "once"
    registry("after")
    send(name, active, "second")
    send("other", retained, "sibling")
    return mismatches


if __name__ == "__main__":
    name = sys.argv[1]
    sys.path.insert(0, str(Path.cwd()/("src" if name == "blinker" else ".")))
    run = {"blinker":blinker, "pyee":pyee}[name]
    paths = json.loads((HERE/"plan.json").read_text())[name]["feasible"]
    results = []
    for path in paths:
        try:
            results.append(run(*path))
        except Exception as error:
            results.append({"execution_error":type(error).__name__})
    if not Path(sys.modules[name].__file__).resolve().is_relative_to(Path.cwd()):
        raise ValueError("wrong library")
    print(json.dumps(results))
