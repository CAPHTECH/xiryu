"""Opt-in subprocess for trusted Python drivers. Keep compatible with Python 3.9."""
import hashlib
import json
from pathlib import Path
import runpy
import sys


def digest(value):
    body = json.dumps(value, sort_keys=True, allow_nan=False).encode()
    return hashlib.sha256(body).hexdigest()


def shapes(value):
    """Only describe built-in inputs. Do not consume iterators."""
    if type(value) in (list, tuple, str, bytes, dict, set):
        return ["nonempty" if value else "empty"]
    if type(value) is int:
        return ["negative" if value < 0 else "zero" if value == 0 else "positive"]
    if type(value) is slice:
        result = ["slice"]
        if type(value.start) is int and type(value.stop) is int:
            if value.start > value.stop:
                result.append("start > stop")
            elif value.start == value.stop:
                result.append("start == stop")
        if type(value.step) is int and value.step != 1:
            result.append("non-unit stride")
        return result
    return []


def arguments(frame):
    code = frame.f_code
    return {k: frame.f_locals.get(k) for k in code.co_varnames[:code.co_argcount + code.co_kwonlyargcount]
            if k not in ("self", "cls")}


def fingerprint(value):
    # Compare only simple built-ins. Never call a user object's repr or consume an iterable.
    if type(value) is slice:
        value = (value.start, value.stop, value.step)
    simple = (str, int, bool, float, type(None))
    if type(value) in simple or (type(value) in (list, tuple) and all(type(x) in simple for x in value)):
        return digest([type(value).__name__, value])
    return None


def bucket(value, site):
    if site["measure"] == "length":
        if type(value) not in (list, tuple, str, bytes, dict, set):
            return "unknown"
        value = len(value)
    if type(value) is not int:
        return "unknown"
    n = site["threshold"]
    return "below" if value < n else "above" if value > n else "equal"


def describe(frame, symbols, source, sites, paired=False, extended=False):
    code = frame.f_code
    symbol = symbols.get(code.co_firstlineno)
    if not symbol or code.co_name != symbol.split(".")[-1].partition("[")[0] or str(Path(code.co_filename).resolve()) != source:
        return None
    values = arguments(frame)
    inputs = {k: shapes(v) for k, v in values.items()}
    for k, v in values.items():
        if type(v) in (list, tuple, str, bytes, dict, set):
            inputs[k].append(f"length={len(v)}")
        if extended:
            if v is None:
                inputs[k].append("none")
            elif type(v) is bool:
                inputs[k].append("true" if v else "false")
            elif type(v) is slice:
                if v.stop is None:
                    inputs[k].append("open_stop")
                if type(v.step) is int and v.step < 0:
                    inputs[k].append("negative_step")
    item = dict(api=symbol, inputs=inputs)
    if symbol in sites:
        item["boundaries"] = {s["id"]: bucket(values.get(s["parameter"]), s) for s in sites[symbol]}
    if paired:
        item["values"] = {k: fingerprint(v) for k, v in values.items()}
    return item


def probe(request):
    driver = Path(request["driver"])
    source = request["source"]
    sys.path.insert(0, str(driver.parent))
    sys.argv = [str(driver)]
    hooks = runpy.run_path(str(driver), run_name="__main__")
    step = hooks["step"]
    watch = request["watch"]
    symbols = {int(k): v for k, v in request["symbols"].items()}

    paired = request.get("paired", False)

    def observe():
        snapshot = hooks["snapshot"]()
        state = {"snapshot": digest(snapshot)}
        if paired:
            if not isinstance(snapshot, dict):
                raise ValueError("driver comparison requires an object snapshot")
            state["keys"] = {k: digest(v) for k, v in snapshot.items()}
        if watch:
            items = list(step.__globals__[watch])
            state.update(length=len(items), sequence=digest(items))
        return state

    def exceptions(frame, event, arg):
        # Observe the exception at the driver boundary, including a caught exception.
        if frame.f_code is not step.__code__:
            return None
        if event == "exception":
            cls, _, tb = arg
            while tb:
                code = tb.tb_frame.f_code
                name = symbols.get(code.co_firstlineno)
                if name and str(Path(code.co_filename).resolve()) == source:
                    raised.append([name, cls.__name__])
                    break
                tb = tb.tb_next
        return exceptions

    def record(frame, event, arg):
        if event == "call" and frame.f_code is not step.__code__:
            item = describe(frame, symbols, source, request.get("sites", {}), paired, request.get("extended"))
            if item:
                calls.setdefault(item["api"], set()).update(
                    x for shapes in item["inputs"].values() for x in shapes if not x.startswith("length="))
                ordered.append(item)

    results = []
    for actions in request["paths"]:
        hooks["reset"]()
        trace = [observe()]
        for action in actions:
            calls, ordered, raised = {}, [], []
            if request.get("exceptions"):
                sys.settrace(exceptions)
            sys.setprofile(record)
            try:
                outcome, _ = step(action)
            finally:
                sys.setprofile(None)
                if request.get("exceptions"):
                    sys.settrace(None)
            if outcome not in ("applied", "rejected"):
                raise ValueError("expected applied or rejected")
            trace.append(dict(action=action, calls={s: sorted(v) for s, v in calls.items()},
                              ordered=ordered, outcome=outcome, state=observe()))
            if request.get("exceptions"):
                trace[-1]["raised"] = raised
            if outcome != "applied" and not paired:
                break
        results.append(trace)
    return results


if __name__ == "__main__":
    print(json.dumps(probe(json.load(sys.stdin))))
