"""Replay trusted Python hooks on an instrumented copy. Target Python 3.9+."""
import ast
import builtins
import contextlib
import io
import json
from pathlib import Path
import runpy
import sys

from probe import digest


def instrument(path, offset, size):
    """Wrap the expression once, preserving its value and evaluation order."""
    data = path.read_bytes()
    starts = [0] + [i+1 for i, b in enumerate(data) if b == 10]
    spans = []
    for node in ast.walk(ast.parse(data.decode())):
        if not isinstance(node, (ast.Compare, ast.Constant)):
            continue
        start = starts[node.lineno-1]+node.col_offset
        end = starts[node.end_lineno-1]+node.end_col_offset
        if start <= offset and offset+size <= end:
            spans.append((end-start, start, end, isinstance(node, ast.Compare)))
    comparisons = [s for s in spans if s[-1]]
    _, start, end, comparison = min(comparisons or spans)
    # A unit reporter may launch a separate interpreter. Leave its expression
    # untouched in meaning and never attribute its hits to this process.
    hook = b"getattr(__import__('builtins'), '_xiryu_site_value', lambda v: v)"
    path.write_bytes(data[:start]+hook+b"("+data[start:end]+b")"+data[end:])
    return "comparison" if comparison else "operand"


def unit(path):
    """Trace reporter and conventional test modules in this process only."""
    lines = {}
    name = str(path)
    root = Path.cwd()

    def trace(frame, event, arg):
        filename = frame.f_code.co_filename
        if event == "call":
            file = Path(filename)
            if filename != name and not file.name.startswith("test_") and not file.name.endswith("_test.py"):
                return None
            if not file.is_absolute() or root not in file.parents:
                return None
        if event == "line":
            key = str(Path(filename).relative_to(root))
            lines.setdefault(key, set()).add(frame.f_lineno)
        return trace

    stream = io.StringIO()
    with contextlib.redirect_stdout(stream):
        sys.settrace(trace)
        try:
            runpy.run_path(name, run_name="__main__")
        except SystemExit as exc:
            if exc.code not in (None, 0):
                raise
        finally:
            sys.settrace(None)
    if json.loads(stream.getvalue()) != {"status": "pass"}:
        raise ValueError("instrumented unit run did not pass")
    return {k: sorted(v) for k, v in lines.items()}


def run(request):
    path = Path(request["entry"])
    source = Path(request["source"])
    kind = instrument(source, request["offset"], request["size"]) if request["wrap"] else None
    sys.path.insert(0, str(path.parent))
    sys.argv = [str(path)]
    sys.stdin = io.StringIO("")
    results, hits = [], []

    def capture(value):
        hits.append(value if type(value) in (bool, int) else None)
        return value

    builtins._xiryu_site_value = capture
    if request["unit"]:
        lines = unit(path)
        return dict(kind=kind, lines=lines, events=[dict(hits=hits)])
    hooks = runpy.run_path(str(path), run_name="__main__")
    if hits:
        raise ValueError("site executed during driver import")
    for case in request["cases"]:
        for action in [None]+[s["action"] for s in case["steps"]]:
            hits = []
            if action is None:
                hooks["reset"]()
                outcome = "reset"
            else:
                outcome, _ = hooks["step"](action)
            count = len(hits)
            state = hooks["snapshot"]()
            event = dict(hits=hits, calls=count, outcome=outcome,
                         fields={k: digest(v) for k, v in state.items()})
            if request["watch"]:
                event["sequence"] = digest(list(hooks["step"].__globals__[request["watch"]]))
            results.append(event)
    return dict(kind=kind, events=results)


if __name__ == "__main__":
    print(json.dumps(run(json.load(sys.stdin))))
