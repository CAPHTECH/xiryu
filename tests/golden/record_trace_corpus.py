#!/usr/bin/env python3
"""Build the `trace` golden corpus (`tests/golden/trace.cases.json`) before `trace check` leaves xiryu.py
(Issue #137 P4).

`xiryu trace check` was delegated to `xiryu.py` (Python's `trace_check.py` and `annotation_reader.py`) until
Phase 4; the native port must print exactly what it printed. This one-time step turns today's inputs into
cases, which `regen.py --update` then runs through the native binary while it still delegates, so the goldens
are the Python implementation's output:

- every `trace check` command line run by the source tests (`subprocess.run` of `xiryu.py` or of the native
  binary, with a copy of the temporary directory it reads);
- every in-process `trace_check.check_trace(...)` call of the source tests, as the equivalent command line
  (spec and trace written to files, `--jsonl` / `--from-cex` / `--expect-violation` / `--no-check-init`), in
  text form and as the JSON report (`--json-out -`);
- every in-process `annotation_reader.read_xry_annotations(...)` call, as `trace check` of that spec with an
  empty trace (so the spec error, the annotation error, or the empty-trace error is what is pinned);
- for every recorded spec and every `.xry` under `examples/` that `check` finds VIOLATED: its counterexample
  (diff form and `--full-trace`) through `trace check --from-cex`, and the same states as a JSON and a JSON-lines
  trace (no actions, so the actions are inferred), each in text form and as the JSON report;
- the hand-written command lines of `CLI_CASES` (argument parsing, help, stdin, `--json-out PATH`, I/O errors).

It needs the Python implementation (`xiryu-forge/trace_check.py`), so it is meant to be run while that is still
what `xiryu trace check` runs. Cases already marked `excluded` keep that mark. Since Issue #137 P4b `xiryu trace
check` is native and xiryu.py no longer runs it, so this script cannot record again; it is kept as the record of how
the corpus was harvested (at ff30bfe).

Usage: python3 tests/golden/record_trace_corpus.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

GOLDEN_DIR = Path(__file__).resolve().parent
TESTS = GOLDEN_DIR.parent
REPO = TESTS.parent
for p in (str(TESTS), str(REPO), str(REPO / "xiryu-forge")):
    if p not in sys.path:
        sys.path.insert(0, p)

import regen  # noqa: E402

SOURCES = [
    "test_trace_check",
    "test_annotations",
    "test_agent_output",
    "test_agent_loop_e2e",
    "test_error_contract",
    "test_expr_depth",
    "test_skill_contract",
    "test_xry_maps",
    "test_xry_quantifiers",
    "test_native_cli",
]
MAX_SNAPSHOT = 1 << 20
EMPTY_TRACE = '{"steps": []}\n'


class Recorder:
    def __init__(self) -> None:
        self.native = regen.find_native_xiryu().resolve()
        self.cases: list[dict] = []
        self.seen: set[str] = set()
        self.skipped: dict[str, int] = {}
        self.test_id = "?"
        self.counter: dict[str, int] = {}
        self.tmp_base = Path(tempfile.gettempdir()).resolve()
        # (files, spec name) of every recorded spec, for the counterexample-derived cases.
        self.specs: dict[str, tuple[dict, str]] = {}

    def skip(self, why: str) -> None:
        self.skipped[why] = self.skipped.get(why, 0) + 1

    def add(self, case: dict, test_id: str | None = None) -> None:
        key = json.dumps(case, sort_keys=True)
        if key in self.seen:
            return
        self.seen.add(key)
        tid = test_id or self.test_id
        n = self.counter.get(tid, 0)
        self.counter[tid] = n + 1
        self.cases.append({"id": f"{tid}#{n}", **case})

    # -- subprocess runs
    def trace_check_args(self, cmd) -> list[str] | None:
        if isinstance(cmd, (str, bytes)) or not cmd:
            return None
        try:
            cmd = [os.fspath(c) for c in cmd]
        except TypeError:
            return None
        try:
            if Path(cmd[0]).resolve() == self.native:
                args = cmd[1:]
            elif len(cmd) >= 2 and Path(cmd[1]).resolve() == regen.XIRYU_PY.resolve():
                args = cmd[2:]
            else:
                return None
        except (OSError, ValueError):
            return None
        return args if args[:2] == ["trace", "check"] else None

    def temp_root(self, value: str) -> Path | None:
        try:
            p = Path(value).resolve()
        except (OSError, ValueError):
            return None
        try:
            rel = p.relative_to(self.tmp_base)
        except ValueError:
            return None
        return self.tmp_base / rel.parts[0] if rel.parts else None

    def snapshot(self, root: Path) -> tuple[dict, list[str]] | None:
        files: dict[str, dict] = {}
        dirs: list[str] = []
        total = 0
        for p in sorted(root.rglob("*")):
            rel = p.relative_to(root).as_posix()
            if "__pycache__" in p.parts:
                continue
            if p.is_dir():
                dirs.append(rel)
            elif p.is_file():
                data = p.read_bytes()
                total += len(data)
                files[rel] = regen.encode_file(data)
        if total > MAX_SNAPSHOT:
            return None
        return files, dirs

    def record_run(self, args: list[str], kwargs: dict) -> None:
        env = kwargs.get("env")
        if env is not None:
            ignored = {"XIRYU_CADICAL", "XIRYU_KERNEL", "XIRYU_TT", "XIRYU_FORGE", "PYTHONHASHSEED", "XIRYU_CACHE_DIR", "PYTHONIOENCODING", "PYTHONUTF8"}
            diff = {k for k in set(env) | set(os.environ) if env.get(k) != os.environ.get(k)} - ignored
            if diff:
                return self.skip("custom environment (" + ",".join(sorted(diff)) + ")")
        if kwargs.get("stdin") not in (None, subprocess.DEVNULL, subprocess.PIPE):
            return self.skip("stdin from a file")
        stdin = kwargs.get("input")
        if isinstance(stdin, bytes):
            try:
                stdin = stdin.decode("utf-8")
            except UnicodeDecodeError:
                return self.skip("binary stdin")
        cwd = os.fspath(kwargs.get("cwd") or os.getcwd())
        roots = {r for r in (self.temp_root(a) for a in [cwd, *args]) if r is not None}
        for a in args:
            if str(self.tmp_base) in a and self.temp_root(a) is None:
                roots.add(None)
        if len(roots) > 1 or None in roots:
            return self.skip("several temporary directories")
        root = next(iter(roots), None)
        files: dict[str, dict] = {}
        dirs: list[str] = []
        if root is not None:
            snap = self.snapshot(root)
            if snap is None:
                return self.skip("temporary directory too large")
            files, dirs = snap

        def sub(s: str) -> str:
            if root is not None:
                for sp in regen._spellings(root):
                    s = s.replace(sp, "{TMP}")
            return s.replace(str(REPO), "{REPO}")

        case = {"args": [sub(a) for a in args], "cwd": sub(cwd), "stdin": stdin}
        if any(a.startswith("/dev/") for a in args):
            case["posix_only"] = True
        if files:
            case["files"] = files
        if dirs:
            case["dirs"] = dirs
        if case["cwd"] != "{REPO}" and not case["cwd"].startswith("{TMP}"):
            return self.skip("working directory outside the checkout and the temporary directory")
        self.add(case)

    # -- in-process calls
    def spec_files(self, text: str, base_dir, source_name) -> tuple[dict, str] | None:
        """The files of a spec given in process: the text under its source name, plus its `include` closure."""
        name = source_name or "spec.xry"
        if "/" in name or "\\" in name:
            self.skip("source name with a directory")
            return None
        files = {name: regen.encode_file(text.encode("utf-8"))}
        if base_dir is None:
            return files, name
        base = Path(base_dir).resolve()
        root = self.temp_root(str(base))
        if root is not None and root == base:
            snap = self.snapshot(root)
            if snap is None:
                self.skip("temporary directory too large")
                return None
            for rel, data in snap[0].items():
                files.setdefault(rel, data)
            files[name] = regen.encode_file(text.encode("utf-8"))
            return files, name
        import bmc_compiler as bc

        try:
            lines = bc.resolve_includes(text, base_dir=base, source_name=name)
        except Exception:  # noqa: BLE001
            self.skip("include closure outside a temporary directory not resolvable")
            return None
        for f in sorted({sl.file for sl in lines if sl.file and sl.file != name}):
            if f.startswith("../") or os.path.isabs(f):
                self.skip("include outside the spec's directory")
                return None
            files[f] = regen.encode_file((base / f).read_bytes())
        return files, name

    def record_check_trace(self, spec_text, trace_text, *, base_dir=None, source_name=None, fmt="json",
                           expect_violation=False, check_init=True) -> None:
        if not isinstance(spec_text, str) or not isinstance(trace_text, str):
            return self.skip("non-str check_trace input")
        got = self.spec_files(spec_text, base_dir, source_name)
        if got is None:
            return
        files, name = got
        tname = "trace.jsonl" if fmt == "jsonl" else ("cex.txt" if fmt == "cex" else "trace.json")
        if tname in files:
            tname = "_" + tname
        files = {**files, tname: regen.encode_file(trace_text.encode("utf-8"))}
        flags = {"json": [], "jsonl": ["--jsonl"], "cex": ["--from-cex"]}.get(fmt)
        if flags is None:
            return self.skip("unknown fmt")
        if expect_violation:
            flags = flags + ["--expect-violation"]
        if not check_init:
            flags = flags + ["--no-check-init"]
        self.remember_spec(files, name)
        for extra in ([], ["--json-out", "-"]):
            self.add({"args": ["trace", "check", *flags, *extra, "{TMP}/" + name, "{TMP}/" + tname],
                      "cwd": "{TMP}", "stdin": None, "files": files})

    def record_annotations(self, text, *, base_dir=None, source_name=None) -> None:
        if not isinstance(text, str):
            return self.skip("non-str annotation input")
        got = self.spec_files(text, base_dir, source_name)
        if got is None:
            return
        files, name = got
        self.remember_spec(files, name)
        files = {**files, "_empty.json": {"text": EMPTY_TRACE}}
        self.add({"args": ["trace", "check", "{TMP}/" + name, "{TMP}/_empty.json"], "cwd": "{TMP}",
                  "stdin": None, "files": files})

    def remember_spec(self, files: dict, name: str) -> None:
        key = json.dumps([files, name], sort_keys=True)
        self.specs.setdefault(key, (files, name))


def record_tests(rec: Recorder) -> unittest.TestResult:
    import annotation_reader
    import trace_check

    real_run = subprocess.run
    real_check = trace_check.check_trace
    real_ann = annotation_reader.read_xry_annotations

    def run(cmd, *a, **kw):
        args = rec.trace_check_args(cmd)
        if args is not None:
            rec.record_run(args, kw)
        return real_run(cmd, *a, **kw)

    def check(spec_text, trace_text, **kw):
        rec.record_check_trace(spec_text, trace_text, **kw)
        return real_check(spec_text, trace_text, **kw)

    def ann(text, **kw):
        rec.record_annotations(text, **kw)
        return real_ann(text, **kw)

    class Result(unittest.TextTestResult):
        def startTest(self, test):
            rec.test_id = test.id()
            super().startTest(test)

    suite = unittest.defaultTestLoader.loadTestsFromNames(SOURCES)
    with mock.patch.object(subprocess, "run", run), mock.patch.object(trace_check, "check_trace", check), \
            mock.patch.object(annotation_reader, "read_xry_annotations", ann):
        return unittest.TextTestRunner(resultclass=Result, verbosity=0, stream=sys.stderr).run(suite)


def _counterexample(rec: Recorder, files: dict, name: str, full: bool, spec_path: Path | None = None) -> str | None:
    """The native `check` output of the spec if it is a VIOLATION with a counterexample trace."""
    with tempfile.TemporaryDirectory(prefix="xiryu-trace-rec-") as td:
        tmp = Path(td)
        regen._write_inputs({"files": files}, tmp)
        target = str(spec_path) if spec_path is not None else str(tmp / name)
        p = subprocess.run([str(rec.native), "check", *(["--full-trace"] if full else []), target], cwd=td,
                           capture_output=True, text=True, encoding="utf-8", timeout=300)
    if p.returncode != 1 or "Counterexample Trace:" not in p.stdout:
        return None
    return p.stdout


def _states_of_cex(cex: str, spec_text: str, files: dict, name: str, spec_path: Path | None = None):
    """The (public-name) states of a counterexample, read with the Python `--from-cex` parser."""
    import bmc_compiler as bc
    import trace_check

    with tempfile.TemporaryDirectory(prefix="xiryu-trace-rec-") as td:
        tmp = Path(td)
        regen._write_inputs({"files": files}, tmp)
        base = spec_path.parent if spec_path is not None else tmp
        try:
            spec = bc.parse_spec(spec_text, base_dir=base, source_name=name)
            view = trace_check._public_view(spec) if spec.public_names else spec
            parsed = trace_check._parse_cex_trace(cex, view)
        except Exception:  # noqa: BLE001
            return None
    return [st for st, _ in parsed.steps], parsed.loop_start


def add_cex_cases(rec: Recorder, files: dict, name: str, tid: str, spec_path: Path | None = None) -> None:
    """`spec_path`: a spec in the checkout (named by its `{REPO}` path, includes read from there)."""
    spec_text = regen.decode_file(files[name]).decode("utf-8")
    spec_arg = "{REPO}/" + spec_path.relative_to(REPO).as_posix() if spec_path is not None else None
    cwd = "{REPO}" if spec_path is not None else "{TMP}"
    arg = spec_arg or "{TMP}/" + name
    states = None
    for full in (False, True):
        cex = _counterexample(rec, files if spec_path is None else {}, name, full, spec_path)
        if cex is None:
            continue
        f = {"cex.txt": {"text": cex}} if spec_arg else {**files, "_cex.txt": {"text": cex}}
        tname = "{TMP}/" + ("cex.txt" if spec_arg else "_cex.txt")
        for extra in ([], ["--json-out", "-"], ["--json"]):
            rec.add({"args": ["trace", "check", "--from-cex", *extra, arg, tname], "cwd": cwd, "stdin": None,
                     "files": f}, tid)
        if states is None:
            states = _states_of_cex(cex, spec_text, files, name, spec_path)
    if states is None:
        return
    steps, loop = states
    doc = {"steps": [{"state": s} for s in steps]}
    if loop is not None:
        doc["loop_start"] = loop
    jsonl = ([json.dumps({"meta": {"loop_start": loop}})] if loop is not None else []) + \
        [json.dumps({"state": s}) for s in steps]
    for tname, text, flags in (("_t.json", json.dumps(doc, indent=1) + "\n", []),
                               ("_t.jsonl", "\n".join(jsonl) + "\n", ["--jsonl"])):
        f = {tname: {"text": text}} if spec_arg else {**files, tname: {"text": text}}
        for extra in ([], ["--json-out", "-"]):
            rec.add({"args": ["trace", "check", *flags, *extra, arg, "{TMP}/" + tname], "cwd": cwd,
                     "stdin": None, "files": f}, tid)


def add_examples(rec: Recorder) -> None:
    for p in sorted((REPO / "examples").rglob("*.xry")):
        rel = p.relative_to(REPO).as_posix()
        add_cex_cases(rec, {p.name: regen.encode_file(p.read_bytes())}, p.name, f"examples.{rel}", spec_path=p)
        rec.add({"args": ["trace", "check", "{REPO}/" + rel, "{TMP}/_empty.json"], "cwd": "{REPO}", "stdin": None,
                 "files": {"_empty.json": {"text": EMPTY_TRACE}}}, f"examples.{rel}")


# The paths of `_cli` that name a directory: `d` (holds `d/keep`) and `""` (the working directory, as
# `Path("")` is `.`). Opening one is EISDIR on POSIX but EACCES on Windows, in CPython as in Rust
# (tests/test_golden.py `test_directory_open_error_per_platform`).
_DIRECTORY_PATHS = ("{TMP}/d", "")
# What such a case prints on Windows instead (`regen.platform_golden`).
NT_DIRECTORY_OS_ERROR = {"EISDIR": "EACCES"}


def opens_a_directory(argv: list[str]) -> bool:
    """Whether a `trace check` command line reads (SPEC, TRACE) or writes (`--json-out`) a directory path."""
    paths, i, positional = [], 2, False
    while i < len(argv):
        a = argv[i]
        if positional or a == "-" or not a.startswith("-"):
            paths.append(a)
        elif a == "--":
            positional = True
        elif a == "--json-out" and i + 1 < len(argv):
            i += 1
            paths.append(argv[i])
        elif a.startswith("--json-out="):
            paths.append(a.split("=", 1)[1])
        i += 1
    return any(p in _DIRECTORY_PATHS for p in paths)


def _cli(rec: Recorder) -> None:
    """Hand-written command lines: argument parsing, help, stdin, outputs and I/O errors."""
    spec = "mode bmc\nsteps 2\nvar x\ninit not x\naction go: not x => next.x\nforbid x\n"
    ok = json.dumps({"steps": [{"state": {"x": False}}]})
    bad = json.dumps({"steps": [{"state": {"x": False}}, {"action": "go", "state": {"x": True}}]})
    inv = json.dumps({"steps": [{"state": {"x": True}}]})
    files = {"s.xry": {"text": spec}, "ok.json": {"text": ok}, "bad.json": {"text": bad}, "inv.json": {"text": inv},
             "ok.jsonl": {"text": '{"state": {"x": false}}\n'}, "nonutf8.json": {"b64": "/w=="},
             "d/keep": {"text": ""}}
    S, OK, BAD, INV = "{TMP}/s.xry", "{TMP}/ok.json", "{TMP}/bad.json", "{TMP}/inv.json"
    lines = [
        ["trace", "check", "-h"], ["trace", "check", "--help"], ["trace", "check", "--he"],
        ["trace", "check", "--h"], ["trace", "check", S, OK, "--help"], ["trace", "check", "--bogus", "--help"],
        ["trace", "check", "-hx"], ["trace", "check", "--help=x"], ["trace", "check", "--json-out", "--help"],
        ["trace", "check", "--jsonl", "--from-cex", "--help"], ["trace", "check", "--", "--help"],
        ["trace", "check"], ["trace", "check", S], ["trace", "check", S, OK, "extra"],
        ["trace", "check", S, OK, "--bogus"], ["trace", "check", "--bogus", S, OK], ["trace", "check", S, OK, "-x"],
        ["trace", "check", S, "--bogus"], ["trace", "check", "--jsonl", "--from-cex", S, OK],
        ["trace", "check", "--from-cex", "--jsonl", S, OK], ["trace", "check", "--jsonl", "--jsonl", S, "{TMP}/ok.jsonl"],
        ["trace", "check", "--json-out"], ["trace", "check", S, OK, "--json-out"],
        ["trace", "check", "--json-out", "-x", S, OK], ["trace", "check", "--js", S, OK],
        ["trace", "check", "--jso", S, OK], ["trace", "check", "--json-", "-", S, OK],
        ["trace", "check", "--json-o=-", S, OK], ["trace", "check", "--json=x", S, OK],
        ["trace", "check", "--jsonl=x", S, OK], ["trace", "check", "--json=", S, OK],
        ["trace", "check", "--expect", S, BAD], ["trace", "check", "--no", S, INV], ["trace", "check", "--f", S, OK],
        ["trace", "check", "--e", "--n", S, OK], ["trace", "check", S, "--json", OK],
        ["trace", "check", "--", S, OK], ["trace", "check", S, "--", OK], ["trace", "check", "--json", "--", S, OK],
        ["trace", "check", "-", OK], ["trace", "check", S, "-"], ["trace", "check", "-", "-"],
        ["trace", "check", "--json", S, OK], ["trace", "check", "--json", S, BAD], ["trace", "check", "--json", S, INV],
        ["trace", "check", "--json-out", "-", S, BAD], ["trace", "check", "--json-out", "{TMP}/out/r.json", S, BAD],
        ["trace", "check", "--json", "--json-out", "{TMP}/r.json", S, BAD],
        ["trace", "check", "--json", "--json-out", "-", S, BAD],
        ["trace", "check", "--json-out", "{TMP}/d", S, OK], ["trace", "check", "--json-out", "{TMP}/s.xry/x", S, OK],
        ["trace", "check", "--json-out=", S, OK],
        ["trace", "check", "--expect-violation", S, OK], ["trace", "check", "--expect-violation", S, BAD],
        ["trace", "check", "--expect-violation", S, INV], ["trace", "check", "--no-check-init", S, INV],
        ["trace", "check", "{TMP}/missing.xry", OK], ["trace", "check", S, "{TMP}/missing.json"],
        ["trace", "check", "{TMP}/d", OK], ["trace", "check", S, "{TMP}/d"], ["trace", "check", S, "{TMP}/nonutf8.json"],
        ["trace", "check", "{TMP}/nonutf8.json", OK], ["trace", "check", "", OK], ["trace", "check", S, ""],
        ["trace", "check", "-1", OK], ["trace", "check", "--jsonl", S, "{TMP}/ok.jsonl"],
        ["trace", "check", "--jsonl", S, OK], ["trace", "check", "--from-cex", S, OK],
    ]
    for argv in lines:
        stdin = None
        if argv[-2:] == ["-", OK]:
            stdin = spec
        elif argv[-1] == "-" and argv[-2] != "--json-out":
            stdin = ok
        case = {"args": argv, "cwd": "{TMP}", "stdin": stdin, "files": files}
        if opens_a_directory(argv):
            case["nt_os_error"] = NT_DIRECTORY_OS_ERROR
        rec.add(case, "cli")
    # stdin variants
    for text in ("", "﻿" + ok, ok + "\n", '{"steps": [{"state": {"x": false}}]', "\x00"):
        rec.add({"args": ["trace", "check", S, "-"], "cwd": "{TMP}", "stdin": text, "files": files}, "cli.stdin")
    rec.add({"args": ["trace", "check", "/dev/stdin", OK], "cwd": "{TMP}", "stdin": spec, "files": files,
             "posix_only": True}, "cli.stdin")
    rec.add({"args": ["trace", "check", "/dev/stdin", "-"], "cwd": "{TMP}", "stdin": spec, "files": files,
             "posix_only": True}, "cli.stdin")
    rec.add({"args": ["trace", "check", S, "/dev/stdin"], "cwd": "{TMP}", "stdin": ok, "files": files,
             "posix_only": True}, "cli.stdin")


def main() -> int:
    os.chdir(REPO)
    rec = Recorder()
    res = record_tests(rec)
    rc = 0 if res.wasSuccessful() else 1
    if rc:
        print("[record] source tests did not all pass", file=sys.stderr)
    n_rec = len(rec.cases)
    for i, (files, name) in enumerate(sorted(rec.specs.values(), key=lambda fn: json.dumps(fn, sort_keys=True))):
        add_cex_cases(rec, files, name, f"cex.{i}")
    n_cex = len(rec.cases) - n_rec
    add_examples(rec)
    n_ex = len(rec.cases) - n_rec - n_cex
    _cli(rec)
    path = GOLDEN_DIR / "trace.cases.json"
    excluded = {}
    if path.exists():
        excluded = json.loads(path.read_text(encoding="utf-8")).get("excluded", {})
    ids = {c["id"] for c in rec.cases}
    doc = {
        "corpus": "trace",
        "source": "tests/golden/record_trace_corpus.py (Issue #137 P4) from " + ", ".join(SOURCES) +
                  " + counterexamples of the recorded specs + examples/ + hand-written command lines",
        "cases": rec.cases,
        "excluded": {k: v for k, v in excluded.items() if k in ids},
    }
    regen.dump_json(path, doc)
    print(f"[record] trace: {len(rec.cases)} cases (tests {n_rec}, counterexamples {n_cex}, examples {n_ex}); "
          f"not recorded: {rec.skipped}", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
