"""Trace a trusted passing reporter. Emit argument classes only, never input values."""
import collections
import contextlib
import io
import json
from pathlib import Path
import runpy
import sys

from probe import describe


def run(request):
    target = request["source"]
    symbols = {int(k): v for k, v in request["symbols"].items()}
    entry = Path(request["entry"])
    sys.path[0] = str(entry.parent)
    sys.argv = [str(entry)]
    calls = collections.Counter()
    pairs = set()
    previous = caller = None

    def record(frame, event, arg):
        nonlocal caller, previous
        if event == "return" and frame is caller:
            caller = previous = None
        if event != "call":
            return
        item = describe(frame, symbols, target, request["sites"], extended=True)
        if item:
            calls[json.dumps(item, sort_keys=True)] += 1
            if caller is frame.f_back and previous:
                pairs.add((previous, item["api"]))
            previous, caller = item["api"], frame.f_back

    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        sys.setprofile(record)
        try:
            runpy.run_path(str(entry), run_name="__main__")
        except SystemExit as exc:
            if exc.code not in (0, None):
                raise
        finally:
            sys.setprofile(None)
    if json.loads(output.getvalue()) != {"status": "pass"}:
        raise ValueError("instrumented reporter did not pass")
    return dict(calls=[dict(json.loads(k), count=n) for k, n in sorted(calls.items())],
                pairs=sorted(pairs))


if __name__ == "__main__":
    print(json.dumps(run(json.load(sys.stdin))))
