"""Replay plan.json against the bidict on PYTHONPATH, without reading target internals."""
from inspect import signature
import json
from pathlib import Path

import bidict as lib

# Manually derived forward rows after each call. The middle error must preserve step 1.
EXPECTED = {
    "dup": ("a1 b4 c3", "KeyAndValueDuplicationError", "a1 b4 c3", "a1 c4"),
    "unhashable": ("a1 d2 c3", "TypeError", "a1 d2 c3", "a1 d2 f3"),
    "unpack": ("a1 d2 c3", "ValueError", "a1 d2 c3", "a3 d2"),
    "stream": ("a4 b2 c3", "Interrupted", "a4 b2 c3", "b4 c3"),
    "collapse": ("a1 b2 c3 d4", "KeyDuplicationError", "a1 b2 c3 d4", "a1 c2 d4"),
    "large": ("b1 c3", None, "d1 c3 e4 f5", "d1 e3 f5"),
}


class Interrupted(Exception):
    pass


def interrupted(pairs):
    yield from pairs
    raise Interrupted


def perform(mapping, op, args):
    if op == "forceput":
        return mapping.forceput(*args)
    if op == "mixed":
        return mapping.putall(args, on_dup=lib.OnDup(key=lib.RAISE, val=lib.DROP_OLD))
    if op == "interrupted":
        return mapping.update(interrupted(args))
    assert op == "update"
    return mapping.update(args)


def run(plan):
    cls = getattr(lib, plan["cls"])
    ordered = plan["cls"] == "OrderedBidict"
    f = cls({"a": 1, "b": 2, "c": 3})
    i = f.inverse
    keys, vals, items = f.keys(), f.values(), f.items()
    # Missing API or incompatible signature invalidates this replay.
    for obj in (f, i):
        signature(obj.forceput).bind("x", 1)
        signature(obj.update).bind([])
        signature(obj.putall).bind([], on_dup=lib.OnDup(key=lib.RAISE, val=lib.DROP_OLD))
    first, error, middle, end = EXPECTED[plan["case"]]
    result = dict(base=[], extra=[], trace=[])
    for n, ((side, op, args), state) in enumerate(zip(plan["steps"], (first, middle, end), strict=True), 1):
        expected = [(k, int(v)) for k, v in state.split()]
        step = {"expected": expected, "error": error if n == 2 else None}
        result["trace"].append(step)
        try:
            ret = perform(f if side == "f" else i, op, args)
            actual = None if ret is None else "unexpected return"
        except (lib.DuplicationError, TypeError, ValueError, KeyError, Interrupted) as exc:
            actual = type(exc).__name__
        step["actual"] = actual
        if actual != step["error"]:
            result["base"].append(f"{n}.outcome")

        def check(group, label, read, want, sequence=True):
            try:
                got = read()
                step[label] = got
                equal = sorted(got) == sorted(want) if sequence and not ordered else got == want
            except (KeyError, ValueError, TypeError) as exc:
                step[label] = {"exception": type(exc).__name__}
                equal = False
            if not equal:
                result[group].append(f"{n}.{label}")

        check("base", "forward", lambda: list(f.items()), expected)
        check("base", "size", lambda: len(f), len(expected), False)
        check("base", "lookup", lambda: [f.get(k) for k in "abcdef"],
              [dict(expected).get(k) for k in "abcdef"], False)
        check("extra", "inverse", lambda: list(i.items()), [(v, k) for k, v in expected])
        check("extra", "back", lambda: [i.get(v) for v in range(1, 6)],
              [{v: k for k, v in expected}.get(v) for v in range(1, 6)], False)
        check("extra", "held_keys", lambda: list(keys), [k for k, _ in expected])
        check("extra", "held_values", lambda: list(vals), [v for _, v in expected])
        check("extra", "held_items", lambda: list(items), expected)
        check("extra", "views", lambda: [
            keys == i.values(), vals == i.keys(), items == f.items(),
            keys <= i.values(), vals >= i.keys(), items <= f.items(),
        ], [True] * 6, False)
    return result


if __name__ == "__main__":
    plans = json.loads(Path(__file__).with_name("plan.json").read_text())
    print(json.dumps([run(p) for p in plans]))
