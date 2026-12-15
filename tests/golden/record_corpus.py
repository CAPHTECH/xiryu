#!/usr/bin/env python3
"""Build the golden corpora (`tests/golden/<corpus>.cases.json`) from today's tests (Issue #137 P1a).

This is the one-time step that turned the parity tests' cases into data. It runs the listed test
classes in process with `subprocess.run` wrapped: every run of the native `xiryu` binary, and every
run of `xiryu.py` with a command the native binary implements, is recorded as a case (argv, stdin,
working directory and a copy of the temporary directory it reads). In-process extractor calls of the
SQL / config parity tests are recorded as the equivalent `xiryu domain sql-extract` / `domain extract`
command lines. The `examples` and `declarative` corpora are built from the files under `examples/`
and the `[[examples]]` of the declarative templates.

It needs the parity tests (`tests/test_rust_*_parity.py`), so it stops working once they are deleted
(Phase 1b); the corpora it wrote stay. Cases already marked `excluded` in an existing cases file
keep that mark.

Usage: python3 tests/golden/record_corpus.py [--corpus NAME ...]
"""
from __future__ import annotations

import argparse
import json
import re
import os
import subprocess
import sys
import tempfile
import tomllib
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

# corpus -> test names (module, module.Class or module.Class.method) whose runs become cases.
SOURCES = {
    "messages": [
        "test_rust_message_parity.XryMessageParityTest",
        "test_rust_message_parity.RefineMessageParityTest",
        "test_rust_message_parity.StructureMessageParityTest",
        "test_rust_message_parity.CliWhitespaceParityTest",
        "test_rust_xiryu_cli_parity.RustXiryuCliParityTest",
        "test_rust_refine_parity",
        "test_rust_meta_parity",
        "test_rust_tt_bridge_parity",
        "test_agent_output.NativeHumanParityTest",
        "test_domain_agent_output.NativeDomainParityTest",
        "test_expr_depth.DepthCliParityTest",
        "test_expr_depth.DsflDepthCliParityTest",
    ],
    "maps": [
        "test_rust_xiryu_cli_parity.XryMapsCliParityTest",
        "test_rust_xiryu_cli_parity.StructureMapsCliParityTest",
    ],
    "quantifiers": ["test_rust_xiryu_cli_parity.XryQuantifierCliParityTest"],
    "extract": ["test_rust_sql_extract_parity", "test_rust_config_extract_parity"],
    "examples": ["test_examples", "test_showcase_examples"],
}
NATIVE_COMMANDS = {"check", "meta", "prove", "refine", "structure"}
NATIVE_DOMAIN_COMMANDS = {"check", "verify", "extract", "sql-extract"}
PYTHON_DSFL_MARKERS = ("sql_migration", "approval_flow", ".sqlm", ".aflow")
IGNORED_ENV = set(regen._FORGE_ENV) | {"PYTHONHASHSEED", "XIRYU_CACHE_DIR", "PYTHONIOENCODING", "PYTHONUTF8"}
MAX_SNAPSHOT = 2 << 20


class Recorder:
    def __init__(self) -> None:
        self.native = regen.find_native_xiryu().resolve()
        self.cases: list[dict] = []
        self.seen: set[str] = set()
        self.skipped: dict[str, int] = {}
        self.test_id = "?"
        self.counter: dict[str, int] = {}
        self.tmp_base = Path(tempfile.gettempdir()).resolve()

    def skip(self, why: str) -> None:
        self.skipped[why] = self.skipped.get(why, 0) + 1

    # -- argv classification
    def native_args(self, cmd) -> list[str] | None:
        if isinstance(cmd, (str, bytes)) or not cmd:
            return None
        cmd = [os.fspath(c) for c in cmd]
        try:
            if Path(cmd[0]).resolve() == self.native:
                return cmd[1:]
            if len(cmd) >= 2 and Path(cmd[1]).resolve() == regen.XIRYU_PY.resolve():
                return self.native_subset(cmd[2:])
        except (OSError, ValueError):
            return None
        return None

    def native_subset(self, args: list[str]) -> list[str] | None:
        """xiryu.py argv that the native binary implements (README cli-coverage table)."""
        if not args:
            return None
        if any(m in a for a in args for m in PYTHON_DSFL_MARKERS):
            self.skip("Python DSFL (delegated)")
            return None
        if args[0] in NATIVE_COMMANDS or (args[0] == "domain" and len(args) > 1 and args[1] in NATIVE_DOMAIN_COMMANDS):
            return args
        self.skip(f"xiryu.py command not native: {args[0]}")
        return None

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

    def record(self, args: list[str], kwargs: dict) -> None:
        env = kwargs.get("env")
        if env is not None:
            diff = {k for k in set(env) | set(os.environ) if env.get(k) != os.environ.get(k)} - IGNORED_ENV
            if diff:
                self.skip("custom environment (" + ",".join(sorted(diff)) + ")")
                return
        if kwargs.get("stdin") not in (None, subprocess.DEVNULL, subprocess.PIPE):
            self.skip("stdin from a file")
            return
        if any(sys.executable in a or str(Path(sys.executable).resolve()) in a for a in args):
            self.skip("argv names this Python")
            return
        stdin = kwargs.get("input")
        if isinstance(stdin, bytes):
            try:
                stdin = stdin.decode("utf-8")
            except UnicodeDecodeError:
                self.skip("binary stdin")
                return
        cwd = os.fspath(kwargs.get("cwd") or os.getcwd())
        roots = {r for r in (self.temp_root(a) for a in [cwd, *args]) if r is not None}
        for a in args:  # `--opt=/tmp/...` and paths inside other words are not rewritten: refuse them.
            if str(self.tmp_base) in a and self.temp_root(a) is None:
                roots.add(None)
        if len(roots) > 1 or None in roots:
            self.skip("several temporary directories")
            return
        root = next(iter(roots), None)
        files: dict[str, dict] = {}
        dirs: list[str] = []
        if root is not None:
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
                self.skip("temporary directory too large")
                return

        def sub(s: str) -> str:
            if root is not None:
                for sp in regen._spellings(root):
                    s = s.replace(sp, "{TMP}")
            return s.replace(str(REPO), "{REPO}")

        case = {"args": [sub(a) for a in args], "cwd": sub(cwd), "stdin": stdin}
        # POSIX-only inputs: `/dev/stdin`, and a trailing `/` after a file name (an error only POSIX reports).
        if any(a.startswith("/dev/") or (a.endswith("/") and not a.endswith("//") and "." in a.rsplit("/", 2)[-2])
               for a in args):
            case["posix_only"] = True
        if files:
            case["files"] = files
        if dirs:
            case["dirs"] = dirs
        if case["cwd"] not in ("{REPO}",) and not case["cwd"].startswith("{TMP}"):
            self.skip("working directory outside the checkout and the temporary directory")
            return
        key = json.dumps(case, sort_keys=True)
        if key in self.seen:
            return
        self.seen.add(key)
        n = self.counter.get(self.test_id, 0)
        self.counter[self.test_id] = n + 1
        self.cases.append({"id": f"{self.test_id}#{n}", **case})

    # -- extractor calls (in-process parity) as command lines
    def sql_extract(self, inputs, *, dialect=None, releases_path=None, allow_rollback=False, horizon=None,
                    checks=None) -> None:
        args = ["domain", "sql-extract"]
        if dialect is not None:
            if not isinstance(dialect, str):
                return self.skip("sql-extract keyword not expressible on the CLI")
            args += ["--dialect", dialect]
        if releases_path is not None:
            args += ["--releases", os.fspath(releases_path)]
        if allow_rollback is not False:
            if allow_rollback is not True:
                return self.skip("sql-extract keyword not expressible on the CLI")
            args.append("--allow-rollback")
        if horizon is not None:
            if type(horizon) is not int:
                return self.skip("sql-extract keyword not expressible on the CLI")
            args += ["--horizon", str(horizon)]
        if checks is not None:
            if isinstance(checks, str):
                args += ["--checks", checks]
            elif isinstance(checks, (list, tuple)) and all(isinstance(c, str) for c in checks):
                args += ["--checks", ",".join(checks)]
            else:
                return self.skip("sql-extract keyword not expressible on the CLI")
        args += [os.fspath(i) for i in inputs]
        self.record(args, {"cwd": os.getcwd()})

    def config_extract(self, text, *, fmt="auto", filename="", max_replicas=4, emit_pools=False,
                       ignore_kinds=()) -> None:
        if type(max_replicas) is not int:
            return self.skip("extract keyword not expressible on the CLI")
        args = ["domain", "extract", fmt, "-"]
        if max_replicas != 4:
            args += ["--max-replicas", str(max_replicas)]
        if emit_pools:
            args.append("--emit-pools")
        for k in ignore_kinds:
            args += ["--ignore-kind", k]
        self.record(args, {"cwd": os.getcwd(), "input": text})


def record(names: list[str], rec: Recorder) -> unittest.TestResult:
    real_run = subprocess.run

    def run(cmd, *a, **kw):
        args = rec.native_args(cmd)
        if args is not None:
            rec.record(args, kw)
        return real_run(cmd, *a, **kw)

    import config_extract
    import sql_extract

    real_sql, real_cfg = sql_extract.extract_sql_migration, config_extract.extract_config

    def sql(inputs, **kw):
        rec.sql_extract(inputs, **kw)
        return real_sql(inputs, **kw)

    def cfg(text, **kw):
        rec.config_extract(text, **kw)
        return real_cfg(text, **kw)

    class Result(unittest.TextTestResult):
        def startTest(self, test):
            rec.test_id = test.id()
            super().startTest(test)

    suite = unittest.defaultTestLoader.loadTestsFromNames(names)
    with mock.patch.object(subprocess, "run", run), mock.patch.object(sql_extract, "extract_sql_migration", sql), \
            mock.patch.object(config_extract, "extract_config", cfg):
        return unittest.TextTestRunner(resultclass=Result, verbosity=1, stream=sys.stderr).run(suite)


def build_examples(rec: Recorder) -> None:
    """Every `.xry` under examples/ through `check`, every `.xrytt` through `prove`."""
    rec.test_id = "examples"
    for p in sorted((REPO / "examples").rglob("*.xry")):
        rec.record(["check", p.relative_to(REPO).as_posix()], {"cwd": str(REPO)})
    for p in sorted((REPO / "examples").rglob("*.xrytt")):
        rec.record(["prove", p.relative_to(REPO).as_posix()], {"cwd": str(REPO)})


_INCLUDE = re.compile(r"^\s*include\s+(\S+)\s*$", re.M)


def included_files(text: str, base: Path, seen: set[str] | None = None) -> dict[str, dict]:
    """The files an example spec includes (`include NAME`, recursively), relative to the schema's
    directory, so that the case resolves them as `domain check` does there. Without them the golden
    would pin `cannot include ...` instead of the verification."""
    seen = set() if seen is None else seen
    out: dict[str, dict] = {}
    for name in _INCLUDE.findall(text):
        if name in seen or not (base / name).is_file():
            continue
        seen.add(name)
        data = (base / name).read_text(encoding="utf-8")
        out[name] = {"text": data}
        out.update(included_files(data, (base / name).parent, seen))
    return out


def native_separator(cases: list[dict]) -> None:
    """test_relative_input_path_normalization_parity writes `after_file` with `os.path.join`, so with
    the OS's separator; recorded on POSIX it reads `mig/002_expand.sql`, which the native binary on
    Windows does not match against `mig\\002_expand.sql` (its inputs). Write it as `{TOML_SEP}`
    (regen.py substitutes the separator of the OS the case runs on), as the test did."""
    for c in cases:
        if "test_relative_input_path_normalization_parity" not in c["id"]:
            continue
        spec = c.get("files", {}).get("r.toml")
        if spec and 'after_file = "mig/002_expand.sql"' in spec.get("text", ""):
            spec["text"] = spec["text"].replace('after_file = "mig/002_expand.sql"',
                                                'after_file = "mig{TOML_SEP}002_expand.sql"')


def build_declarative(rec: Recorder) -> None:
    """Each declarative schema's gate (`domain check`) and each `[[examples]]` spec through
    `check --domain --emit-xry` (the emitted .xry text is kept as a digest)."""
    schemas = [(p.stem, p.stem) for p in sorted((REPO / "xiryu-forge" / "declarative_templates").glob("*.toml"))]
    schemas += [(p.stem, p.relative_to(REPO).as_posix()) for p in sorted((REPO / "examples" / "declarative").glob("*.toml"))]
    for name, domain in schemas:
        toml_path = REPO / (f"xiryu-forge/declarative_templates/{domain}.toml" if domain == name else domain)
        doc = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        rec.test_id = f"declarative.{name}"
        dom = domain if domain == name else "{REPO}/" + domain
        rec.cases.append({"id": f"declarative.{name}#gate", "args": ["domain", "check", dom], "cwd": "{REPO}",
                          "stdin": None})
        for i, ex in enumerate(doc.get("examples", [])):
            rec.cases.append({
                "id": f"declarative.{name}#{i}:{ex['name']}",
                # `auto_steps` is part of the example (the gate checks it with `--auto-steps`): without it a
                # liveness example stops at its first bound and the golden would pin INCONCLUSIVE.
                "args": ["check", "--domain", dom, "--emit-xry", "{TMP}/out.xry",
                         *([f"--auto-steps={ex['auto_steps']}"] if "auto_steps" in ex else []), "{TMP}/spec.dsl"],
                "cwd": "{TMP}", "stdin": None,
                "files": {"spec.dsl": {"text": ex["spec"]}, **included_files(ex["spec"], toml_path.parent)},
            })


def variants(cases: list[dict], excluded: dict[str, str]) -> list[dict]:
    """Reduced forms of excluded cases that still compare the rest of their output:
    - a case excluded because only the file it writes differs is run again without writing it;
    - one excluded because a relative --domain path is printed differently is run with an absolute one."""
    out = []
    have = {c["id"] for c in cases}
    for c in cases:
        why = excluded.get(c["id"], "")
        if "--emit-xry" in c["args"] and "--emit-xry file" in why:
            i = c["args"].index("--emit-xry")
            out.append({**c, "id": c["id"] + "#no-emit", "args": c["args"][:i] + c["args"][i + 2:]})
        if "as given (relative)" in why and "--domain" in c["args"]:
            i = c["args"].index("--domain") + 1
            if not c["args"][i].startswith("{"):
                out.append({**c, "id": c["id"] + "#abs-domain",
                            "args": [*c["args"][:i], "{REPO}/" + c["args"][i], *c["args"][i + 1:]]})
    return [c for c in out if c["id"] not in have]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", action="append", choices=sorted(regen.CORPORA))
    ap.add_argument("--variants-only", action="store_true",
                    help="only add the reduced variants of newly excluded cases to the existing cases files")
    args = ap.parse_args(argv)
    if args.variants_only:
        for corpus in args.corpus or list(regen.CORPORA):
            path = GOLDEN_DIR / f"{corpus}.cases.json"
            doc = json.loads(path.read_text(encoding="utf-8"))
            new = variants(doc["cases"], doc.get("excluded", {}))
            doc["cases"] += new
            regen.dump_json(path, doc)
            print(f"[record] {corpus}: {len(new)} variants added", file=sys.stderr)
        return 0
    os.chdir(REPO)
    rc = 0
    for corpus in args.corpus or list(regen.CORPORA):
        rec = Recorder()
        if corpus in SOURCES:
            res = record(SOURCES[corpus], rec)
            if not res.wasSuccessful():
                print(f"[record] {corpus}: source tests did not all pass", file=sys.stderr)
                rc = 1
        if corpus == "examples":
            build_examples(rec)
        if corpus == "declarative":
            build_declarative(rec)
        path = GOLDEN_DIR / f"{corpus}.cases.json"
        excluded = {}
        if path.exists():
            excluded = json.loads(path.read_text(encoding="utf-8")).get("excluded", {})
        rec.cases += variants(rec.cases, excluded)
        native_separator(rec.cases)
        ids = {c["id"] for c in rec.cases}
        doc = {
            "corpus": corpus,
            "source": "tests/golden/record_corpus.py from " + ", ".join(SOURCES.get(corpus, [])) +
                      (" + examples/" if corpus == "examples" else "") +
                      (" + declarative templates' [[examples]]" if corpus == "declarative" else ""),
            "cases": rec.cases,
            "excluded": {k: v for k, v in excluded.items() if k in ids},
        }
        regen.dump_json(path, doc)
        print(f"[record] {corpus}: {len(rec.cases)} cases; not recorded: {rec.skipped}", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
