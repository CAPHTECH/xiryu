"""Opt-in subprocess for trusted Python drivers. Keep compatible with Python 3.9."""
import hashlib
import json
from pathlib import Path
import runpy
import sys


def digest(value):
    body = json.dumps(value, sort_keys=True, allow_nan=False).encode()
    return hashlib.sha256(body).hexdigest()


def boundaries(frame):
    """Only describe built-in inputs. Do not drain generators or print values."""
    code = frame.f_code
    for key in code.co_varnames[:code.co_argcount + code.co_kwonlyargcount]:
        value = frame.f_locals.get(key)
        if type(value) in (list, tuple, str, bytes, dict, set):
            yield "nonempty" if value else "empty"
        elif type(value) is int and value < 0:
            yield "negative"
        elif type(value) is slice:
            yield "slice"
            if type(value.start) is int and type(value.stop) is int:
                if value.start > value.stop:
                    yield "start > stop"
                elif value.start == value.stop:
                    yield "start == stop"


def probe(request):
    driver = Path(request["driver"])
    source = request["source"]
    sys.path.insert(0, str(driver.parent))
    sys.argv = [str(driver)]
    hooks = runpy.run_path(str(driver), run_name="__main__")
    step = hooks["step"]
    watch = request["watch"]
    symbols = {int(k): v for k, v in request["symbols"].items()}

    def observe():
        state = {"snapshot": digest(hooks["snapshot"]())}
        if watch:
            items = list(step.__globals__[watch])
            state.update(length=len(items), sequence=digest(items))
        return state

    def record(frame, event, arg):
        if event == "call" and frame.f_code is not step.__code__ and frame.f_code.co_firstlineno in symbols:
            symbol = symbols[frame.f_code.co_firstlineno]
            if (frame.f_code.co_name == symbol.split(".")[-1]
                    and str(Path(frame.f_code.co_filename).resolve()) == source):
                calls.setdefault(symbol, set()).update(boundaries(frame))

    results = []
    for actions in request["paths"]:
        hooks["reset"]()
        trace = [observe()]
        for action in actions:
            calls = {}
            sys.setprofile(record)
            try:
                outcome, _ = step(action)
            finally:
                sys.setprofile(None)
            if outcome not in ("applied", "rejected"):
                raise ValueError("expected applied or rejected")
            trace.append(dict(action=action, calls={s: sorted(v) for s, v in calls.items()},
                              outcome=outcome, state=observe()))
            if outcome != "applied":
                break
        results.append(trace)
    return results


if __name__ == "__main__":
    print(json.dumps(probe(json.load(sys.stdin))))
