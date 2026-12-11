"""Minimal stdlib LCOV line/function tracer (test helper for `xiryu trace attest`, issue #29 Phase 2).

Real projects use their own coverage tool (`coverage lcov`, `c8`, `cargo llvm-cov`, `go` + gcov2lcov,
JaCoCo -> LCOV, ...). This helper exists so the tests and `examples/source_attest/` can produce LCOV
from an actual Python run without third-party packages:

    python3 tests/lcov_tracer.py --root DIR --include app --out run.lcov -- DIR/harness.py [args...]

Every `*.py` under `DIR/app` is reported (unimported files with zero hits). Executable lines come from
the compiled code objects (`co_lines`), hits from `sys.settrace` line events, functions from code
objects (`FN`/`FNDA`, qualified names). `FNDA` counts how often that function's own code object was
entered (a `call` trace event of exactly that code object, matched by start line *and* qualified name,
so a lambda in a default argument on the `def` line does not count for the enclosing function; each
generator/coroutine resume is an entry too). `SF:` paths are POSIX paths relative to `--root`.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import os
from pathlib import Path
import runpy
import sys


def _code_objects(code):
    stack = [code]
    while stack:
        c = stack.pop()
        yield c
        stack.extend(k for k in c.co_consts if hasattr(k, "co_lines"))


def _static_info(path: Path) -> tuple[set[int], list[tuple[int, str]]]:
    code = compile(path.read_text(encoding="utf-8"), str(path), "exec")
    lines: set[int] = set()
    funcs: list[tuple[int, str]] = []
    for c in _code_objects(code):
        lines.update(ln for _, _, ln in c.co_lines() if ln is not None and ln > 0)
        if c.co_name != "<module>":
            funcs.append((c.co_firstlineno, getattr(c, "co_qualname", c.co_name)))
    return lines, sorted(set(funcs))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, type=Path)
    ap.add_argument("--include", action="append", required=True)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("script", type=Path)
    ap.add_argument("args", nargs=argparse.REMAINDER)
    ns = ap.parse_args()
    root = ns.root.resolve()
    files = sorted({p.resolve() for inc in ns.include for p in (root / inc).rglob("*.py")})
    targets = {str(p) for p in files}
    canon: dict[str, str | None] = {}
    hits: dict[tuple[str, int], int] = defaultdict(int)
    calls: dict[tuple[str, int, str], int] = defaultdict(int)

    def local(frame, event, arg):
        if event == "line":
            hits[(canon[frame.f_code.co_filename], frame.f_lineno)] += 1
        return local

    def tracer(frame, event, arg):
        fn = frame.f_code.co_filename
        if fn not in canon:
            rp = os.path.realpath(fn)
            canon[fn] = rp if rp in targets else None
        path = canon[fn]
        if path is None:
            return None
        if event == "call" and frame.f_code.co_name != "<module>":
            code = frame.f_code
            calls[(path, code.co_firstlineno, getattr(code, "co_qualname", code.co_name))] += 1
        return local

    sys.dont_write_bytecode = True
    sys.argv = [str(ns.script), *ns.args]
    sys.settrace(tracer)
    try:
        runpy.run_path(str(ns.script), run_name="__main__")
    finally:
        sys.settrace(None)

    out: list[str] = []
    for p in files:
        lines, funcs = _static_info(p)
        sp = str(p)
        out.append("TN:")
        out.append(f"SF:{p.relative_to(root).as_posix()}")
        for first, name in funcs:
            out.append(f"FN:{first},{name}")
        for first, name in funcs:
            out.append(f"FNDA:{calls.get((sp, first, name), 0)},{name}")
        out.append(f"FNF:{len(funcs)}")
        out.append(f"FNH:{sum(1 for first, name in funcs if calls.get((sp, first, name), 0) > 0)}")
        for ln in sorted(lines):
            out.append(f"DA:{ln},{hits.get((sp, ln), 0)}")
        out.append(f"LF:{len(lines)}")
        out.append(f"LH:{sum(1 for ln in lines if hits.get((sp, ln), 0) > 0)}")
        out.append("end_of_record")
    ns.out.write_text("\n".join(out) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
