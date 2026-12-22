"""Run each call on the library and on a hand-written model, comparing the whole state after every step.

A project supplies cases.py (CASES) and model.py (one plain Python function per library function used).
    from lockstep import C, S, V
    CASES = [C("c01", {"xs": [1, 2, 1]}, [S("pull", V("xs"), 1, into="ys"), S(V("f"), 3)])]
S(name, ...) calls the library function and the model function of that name. S(V("f"), ...) calls a stored
callable. V("xs") passes a variable. into= stores the result. Both sides own separate copies of all variables.
"""
import copy
import importlib
import math
import signal
import types

KINDS = ("error", "result", "state")


class V:
    def __init__(self, name):
        self.name = name


class S:
    def __init__(self, fn, *args, into=None, **kwargs):
        self.fn, self.args, self.kwargs, self.into = fn, args, kwargs, into


class C:
    def __init__(self, id, env, steps):
        self.id, self.env, self.steps = id, env, steps


class Malformed(Exception):
    pass


class Hang(BaseException):
    pass


def settle(value):
    """Turn iterators into lists so that they can be stored and compared more than once."""
    return list(value) if isinstance(value, (types.GeneratorType, map, filter, zip, range)) else value


def same(a, b):
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    if isinstance(a, dict) and isinstance(b, dict):
        return len(a) == len(b) and all(k in b and same(v, b[k]) for k, v in a.items())
    for kind in (list, tuple):
        if isinstance(a, kind) or isinstance(b, kind):
            return isinstance(a, kind) and isinstance(b, kind) and len(a) == len(b) and all(map(same, a, b))
    if callable(a) and callable(b):
        return True
    return bool(a == b)


class Side:
    def __init__(self, module, env):
        self.module, self.env = module, {k: copy.deepcopy(v) for k, v in env.items()}

    def call(self, step):
        def value(x):
            if isinstance(x, V):
                if x.name not in self.env:
                    raise Malformed(f"unknown variable {x.name}")
                return self.env[x.name]
            return copy.deepcopy(x)
        fn = value(step.fn) if isinstance(step.fn, V) else getattr(self.module, step.fn, None)
        if fn is None:
            raise Malformed(f"{self.module.__name__} has no {step.fn}")
        args, kwargs = [value(a) for a in step.args], {k: value(v) for k, v in step.kwargs.items()}
        try:
            return settle(fn(*args, **kwargs)), None
        except Exception as exc:
            return None, exc


def alarm(*_):
    raise Hang


class Session:
    def __init__(self, case, library, model):
        self.case, self.at = case, 0
        self.real, self.plain = Side(importlib.import_module(library), case.env), Side(model, case.env)

    def step(self):
        """Return the disagreements of the next call as {kind: message}."""
        step = self.case.steps[self.at]
        self.at += 1
        expected, model_error = self.plain.call(step)
        signal.signal(signal.SIGALRM, alarm)
        signal.setitimer(signal.ITIMER_REAL, 2)
        try:
            got, error = self.real.call(step)
        except Hang:
            return {"error": "no result within 2 s"}
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
        found = {}
        if (error is None) != (model_error is None) or error is not None and not (
                isinstance(error, type(model_error)) or isinstance(model_error, type(error))):
            found["error"] = f"library {error!r}, model {model_error!r}"
        elif error is None and not same(got, expected):
            found["result"] = f"library {got!r}, model {expected!r}"
        if step.into and error is None and model_error is None:
            self.real.env[step.into], self.plain.env[step.into] = got, expected
        for name in self.plain.env:
            if name != step.into and not same(self.real.env.get(name), self.plain.env[name]):
                found["state"] = f"{name}: library {self.real.env.get(name)!r}, model {self.plain.env[name]!r}"
        return found


def run_case(case, library, model):
    session = Session(case, library, model)
    for number in range(1, len(case.steps) + 1):
        found = session.step()
        if found:
            return dict(at=number, kinds=sorted(found), detail=found)
    return dict(at=None)
