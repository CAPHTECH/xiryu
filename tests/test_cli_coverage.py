"""CI check (Issue #27): the native-vs-xiryu.py coverage contract, exit-code table and 60-second demo
in README.md / README.ja.md match the two CLIs.

Checked blocks (each exactly once per README):
* `<!-- cli-coverage:begin -->` table: every `xiryu.py` subcommand (from its `--help`) is listed, the
  native `--help` lists the same subcommands, and for every row the native binary really runs the
  command itself (**native**) or re-runs it as `python3 xiryu.py <same argv>` (**delegated**), observed
  with a stub `xiryu.py` in `XIRYU_HOME` that records its argv and exit code. Without a checkout,
  delegated commands and Python DSFL names fail with exit 2 and a message naming the cause.
* `<!-- exit-codes:begin -->` table: every command of the coverage table has a row; the `check` row
  matches `runner.CHECK_EXIT_CODES`; live `check` / `trace check` / `trace refine` / `trace attest` runs land in the
  documented column.
* `<!-- readme-demo:begin -->` block: every `$ xiryu ...` command is run (native binary and
  `python3 xiryu.py`) in a copy of `examples/infra/`, and stdout and the exit code must equal the
  README (timings `in N.NNs` normalized).
README.ja.md must have the same rows, classifications, statuses and demo blocks.
Validators return problem lists, so a fault-injected README is shown to be rejected.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, KERNEL_BIN, REPO, TT_BIN, cadical_path, requires_cadical, requires_kernel, run_cli

FORGE_DIR = REPO / "xiryu-forge"
if str(FORGE_DIR) not in sys.path:
    sys.path.insert(0, str(FORGE_DIR))

import runner

README = REPO / "README.md"
README_JA = REPO / "README.ja.md"
_EXE = ".exe" if sys.platform == "win32" else ""
STUB_MARK = "XIRYU_STUB_DELEGATED "
STUB_EXIT = 7
MODES = {"native": "native", "delegated": "delegated", "ネイティブ": "native", "委譲": "delegated"}


def find_native_xiryu() -> Path:
    for prof in ("release", "debug"):
        p = REPO / "xiryu-forge-rs" / "target" / prof / f"xiryu{_EXE}"
        if p.is_file() and os.access(p, os.X_OK):
            return p
    raise AssertionError("native xiryu binary not built (run `cd xiryu-forge-rs && cargo build --release`)")


def block(text: str, name: str) -> str:
    begin, end = f"<!-- {name}:begin -->", f"<!-- {name}:end -->"
    if text.count(begin) != 1 or text.count(end) != 1:
        raise AssertionError(f"README must contain exactly one {name} block")
    return text.split(begin, 1)[1].split(end, 1)[0]


def table_rows(blk: str) -> list[list[str]]:
    lines = [ln for ln in blk.splitlines() if ln.startswith("|")]
    return [[c.strip() for c in re.split(r"(?<!\\)\|", ln.strip().strip("|"))] for ln in lines[2:]]


def coverage(text: str) -> dict[str, str]:
    """{command cell: "native" | "delegated"} from the cli-coverage table."""
    out: dict[str, str] = {}
    for cells in table_rows(block(text, "cli-coverage")):
        if cells[0] in out:
            raise AssertionError(f"duplicate coverage row {cells[0]}")
        out[cells[0]] = MODES.get(cells[1], f"<unknown {cells[1]!r}>")
    return out


def base_command(cell: str) -> str:
    """`check --domain <Python DSFL>` -> check; `domain list` (...) -> domain list."""
    first = re.match(r"`([^`]*)`", cell)
    words = []
    for w in (first.group(1) if first else cell).split():
        if w.startswith(("-", "<", "(")):
            break
        words.append(w)
    return " ".join(words)


def _choices(help_text: str) -> list[str]:
    m = re.search(r"\{([a-z,\-]+)\}", help_text)
    return m.group(1).split(",") if m else []


def xiryu_py_tree() -> set[str]:
    def h(*a: str) -> str:
        return run_cli(*a, "--help").stdout
    tree: set[str] = set()
    for top in _choices(h()):
        sub = _choices(h(top)) if top in ("domain", "trace") else []
        tree.update(f"{top} {s}" for s in sub) if sub else tree.add(top)
    return tree


def coverage_problems(text: str, py_tree: set[str]) -> list[str]:
    rows = coverage(text)
    problems = [f"row {c}: mode {m}" for c, m in rows.items() if m not in ("native", "delegated")]
    listed = {base_command(c) for c in rows}
    if listed != py_tree:
        problems.append(f"table commands {sorted(listed)} != xiryu.py subcommands {sorted(py_tree)}")
    return problems


def exit_table(text: str) -> dict[str, dict[int, set[str]]]:
    out: dict[str, dict[int, set[str]]] = {}
    for cells in table_rows(block(text, "exit-codes")):
        codes = {i: set(re.findall(r"`([A-Z_ ]+)`", c)) for i, c in enumerate(cells[1:7]) if c}
        for cmd in re.findall(r"`([^`]+)`", cells[0]):
            out[cmd] = codes
    return out


def exit_problems(text: str, observed: dict[str, dict[str, int]]) -> list[str]:
    table = exit_table(text)
    problems = []
    for cmd in {base_command(c) for c in coverage(text)}:
        if cmd not in table:
            problems.append(f"exit table has no row for {cmd}")
    want_check = {}
    for status, code in runner.CHECK_EXIT_CODES.items():
        want_check.setdefault(code, set()).add(status)
    got_check = {k: v - {"SPEC ERROR", "ERROR", "DOMAIN MISMATCH"} for k, v in table.get("check", {}).items()}
    if {k: v for k, v in got_check.items() if v} != want_check:
        problems.append(f"check row {table.get('check')} != runner.CHECK_EXIT_CODES {want_check}")
    for cmd, seen in observed.items():
        for status, code in seen.items():
            if status not in table.get(cmd, {}).get(code, set()):
                problems.append(f"{cmd}: {status} exits {code} but the table says otherwise")
    return problems


def ja_problems(en: str, ja: str) -> list[str]:
    problems = []
    if coverage(en) != coverage(ja):
        problems.append("README.ja.md cli-coverage rows/modes differ from README.md")
    if exit_table(en) != exit_table(ja):
        problems.append("README.ja.md exit-codes statuses differ from README.md")
    if re.findall(r"```console\n.*?```", block(en, "readme-demo"), re.S) != re.findall(
        r"```console\n.*?```", block(ja, "readme-demo"), re.S
    ):
        problems.append("README.ja.md demo console blocks differ from README.md")
    return problems


@dataclass
class DemoStep:
    argv: list[str]
    stdout: str
    exit_code: int


def demo_steps(text: str) -> list[DemoStep]:
    steps: list[DemoStep] = []
    for body in re.findall(r"```console\n(.*?)```", block(text, "readme-demo"), re.S):
        cur: list[str] | None = None
        out: list[str] = []
        lines = body.splitlines()
        i = 0
        while i < len(lines):
            ln = lines[i]
            if ln == "$ echo $?":
                if cur is None:
                    raise AssertionError("`echo $?` without a preceding command")
                steps.append(DemoStep(cur, "".join(x + "\n" for x in out), int(lines[i + 1])))
                cur, out = None, []
                i += 2
                continue
            if ln.startswith("$ xiryu "):
                if cur is not None:
                    raise AssertionError(f"command without `echo $?`: {cur}")
                cur = ln[len("$ xiryu "):].split()
            elif cur is not None:
                out.append(ln)
            i += 1
        if cur is not None:
            raise AssertionError(f"command without `echo $?`: {cur}")
    return steps


_TIME = re.compile(r"in \d+\.\d+s\)")


def _norm(s: str) -> str:
    return _TIME.sub("in <t>s)", s)


def demo_problems(steps: list[DemoStep], run) -> list[str]:
    problems = []
    for st in steps:
        proc = run(st.argv)
        if proc.returncode != st.exit_code:
            problems.append(f"{st.argv}: exit {proc.returncode} != README {st.exit_code}\n{proc.stdout}{proc.stderr}")
        if _norm(proc.stdout) != _norm(st.stdout):
            problems.append(f"{st.argv}: stdout differs\n--- README\n{st.stdout}--- actual\n{proc.stdout}")
        if proc.stderr:
            problems.append(f"{st.argv}: unexpected stderr {proc.stderr!r}")
    return problems


# --- native delegation probes -------------------------------------------------------------------

STUB_ERR = "XIRYU_STUB_STDERR\n"
_STUB = f"""import json, sys
print({STUB_MARK!r} + json.dumps(sys.argv[1:]))
sys.stderr.write({STUB_ERR!r})
sys.exit({STUB_EXIT})
"""
_SPEC = "mode bmc\nsteps 1\nvar x\ninit not x\ntrans not next.x\nforbid x\n"
_DSL = "mode bmc\nhorizon 2\nstates a, b\ninitial a\nroles u\ntransition go: a -> b by u\nforbid state == b\n"


@dataclass
class Probe:
    argv: list[str]
    home: str = "plain"  # "plain": stub xiryu.py only; "py": stub + domains/pyfake/ (a Python DSFL dir)
    stdin: str | None = None
    delegated_argv: list[str] | None = None  # argv the stub must receive if not the probe's own
    needs: tuple[str, ...] = field(default_factory=tuple)


def probes(work: Path, llm: list[str]) -> dict[str, Probe]:
    spec, dsl = str(work / "s.xry"), str(work / "w.dsl")
    req = str(work / "req.md")
    return {
        "`check`": Probe(["check", spec]),
        "`check --domain <Python DSFL>`": Probe(["check", "--domain", "pyfake", spec], home="py"),
        "`check --json` / `check --json-out`": Probe(["check", "--json-out", str(work / "o.json"), spec]),
        "`meta`": Probe(["meta", spec]),
        "`forge`": Probe(["forge", req, "-o", str(work / "forged.xry"), "--llm-cmd", " ".join(llm + ["xry"])]),
        "`prove`": Probe(["prove", "--equiv", "a and b", "b and a"]),
        "`refine`": Probe(["refine", spec, spec, str(work / "map.txt")]),
        "`structure`": Probe(["structure", spec]),
        "`trace check`": Probe(["trace", "check", spec, str(work / "t.json")]),
        "`trace refine`": Probe(["trace", "refine", spec, str(work / "obs.toml"), str(work / "t.json")]),
        "`trace attest`": Probe(
            ["trace", "attest", spec, str(work / "obs.toml"), str(work / "t.json"), "--lcov", str(work / "c.lcov")]
        ),
        "`domain list`": Probe(["domain", "list"]),
        "`domain list` (checkout has Python DSFLs)": Probe(["domain", "list"], home="py"),
        "`domain check`": Probe(["domain", "check", "workflow"]),
        "`domain check <Python DSFL>`": Probe(["domain", "check", "pyfake"], home="py"),
        "`domain verify`": Probe(["domain", "verify", "workflow", dsl]),
        "`domain verify <Python DSFL>`": Probe(["domain", "verify", "pyfake", spec], home="py"),
        "`domain new --declarative`": Probe(
            ["domain", "new", "tdom", req, "--declarative", "-o", str(work / "tdom.toml"),
             "--llm-cmd", " ".join(llm + ["toml"])]
        ),
        "`domain new` (Python DSFL)": Probe(
            ["domain", "new", "pynew", req, "--count", "60", "--seed", "5", "--fresh-count", "30",
             "--llm-cmd", " ".join(llm + ["bundle"])],
            home="py",
            delegated_argv=["domain", "check", "pynew", "--count", "60", "--seed", "5", "--fresh-count", "30"],
        ),
        "`domain init`": Probe(["domain", "init", str(work / "init.toml")]),
        "`domain extract`": Probe(["domain", "extract", "auto", "-"], stdin="services:\n  web:\n    image: nginx\n"),
        "`domain sql-extract`": Probe(["domain", "sql-extract", "-"], stdin="CREATE TABLE t (id INT PRIMARY KEY);\n"),
    }


# Fake LLM: `<python> fake_llm.py xry|toml|bundle` prints a canned answer for the prompt on stdin.
_FAKE_LLM = r'''import sys
kind = sys.argv[1]
prompt = sys.stdin.read()
if kind == "xry":
    print("```\nmode bmc\nsteps 1\nvar x\ninit not x\ntrans not next.x\nforbid x\n```")
elif kind == "toml":
    print(open(sys.argv[2], encoding="utf-8").read())
elif "# spec.md (the language definition" in prompt:
    print("=== FILE: reference.py ===\nX = 1\n=== END ===")
else:
    for name in ("spec.md", "domain.json", "translator.py", "generator.py", "faults.py", "examples/ex1.dsl"):
        print(f"=== FILE: {name} ===\nx\n=== END ===")
'''


def probe_problems(rows: dict[str, str], observed: dict[str, tuple[int, str, str]], probe_map: dict[str, Probe]) -> list[str]:
    problems = []
    if set(rows) != set(probe_map):
        problems.append(f"coverage rows {sorted(set(rows) ^ set(probe_map))} have no probe / no row")
    for cell, mode in rows.items():
        if cell not in observed:
            continue
        code, out, err = observed[cell]
        marks = [ln for ln in out.splitlines() if ln.startswith(STUB_MARK)]
        if mode == "native":
            if marks or code == STUB_EXIT:
                problems.append(f"{cell}: documented native but was delegated ({marks})")
            elif code not in (0, 1):
                problems.append(f"{cell}: native probe failed (exit {code}): {out}{err}")
        else:
            want = probe_map[cell].delegated_argv or probe_map[cell].argv
            # The delegated process's stdout/stderr must reach the caller unchanged (nothing added or dropped).
            # A probe with `delegated_argv` runs a native step first (e.g. `domain new` writes the files and
            # prints progress) and only then delegates, so only its stdout tail is the delegated output.
            stub_out = STUB_MARK + json.dumps(want) + "\n"
            out_ok = (out.endswith(stub_out) and len(marks) == 1) if probe_map[cell].delegated_argv else out == stub_out
            if code != STUB_EXIT or not out_ok or err != STUB_ERR:
                problems.append(f"{cell}: documented delegated, got exit {code}, stdout {out!r}, stderr {err!r}, want argv {want}")
    return problems


@requires_cadical
@requires_kernel
class CliCoverageContractTest(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.en = README.read_text(encoding="utf-8")
        cls.ja = README_JA.read_text(encoding="utf-8")
        cls.native = find_native_xiryu()
        cls.py_tree = xiryu_py_tree()

    def _run_native(self, argv, *, env=None, cwd=REPO, stdin=None, exe=None):
        run_env = dict(os.environ) if env is None else env
        run_env.setdefault("XIRYU_CADICAL", cadical_path() or "")
        return subprocess.run(
            [str(exe or self.native), *argv], cwd=str(cwd), env=run_env, input=stdin,
            capture_output=True, text=True, encoding="utf-8", timeout=300,
        )

    def test_table_lists_every_xiryu_py_subcommand(self):
        self.assertIn("trace refine", self.py_tree)
        self.assertEqual(coverage_problems(self.en, self.py_tree), [])

    def test_native_help_lists_the_same_subcommands(self):
        top = _choices(self._run_native(["--help"]).stdout)
        dom = _choices(self._run_native(["domain", "--help"]).stdout)
        self.assertEqual(top, _choices(run_cli("--help").stdout))
        self.assertEqual(dom, _choices(run_cli("domain", "--help").stdout))

    def test_readme_ja_matches(self):
        self.assertEqual(ja_problems(self.en, self.ja), [])

    def test_every_row_is_native_or_delegated_as_documented(self):
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            work = t / "work"
            work.mkdir()
            (work / "s.xry").write_text(_SPEC, encoding="utf-8")
            (work / "w.dsl").write_text(_DSL, encoding="utf-8")
            (work / "req.md").write_text("# Requirements\nA door opens and closes.\n", encoding="utf-8")
            (work / "llm.py").write_text(_FAKE_LLM, encoding="utf-8")
            homes = {"plain": t / "home_plain", "py": t / "home_py"}
            for h in homes.values():
                h.mkdir()
                (h / "xiryu.py").write_text(_STUB, encoding="utf-8")
            (homes["py"] / "domains" / "pyfake").mkdir(parents=True)
            toml_src = REPO / "xiryu-forge" / "declarative_templates" / "workflow.toml"
            llm = [sys.executable, str(work / "llm.py")]
            probe_map = probes(work, llm)
            probe_map["`domain new --declarative`"].argv[-1] += f" {toml_src}"
            observed = {}
            for cell, pr in probe_map.items():
                # The kernels are found through XIRYU_HOME otherwise, which is the stub checkout here.
                env = {**os.environ, "XIRYU_HOME": str(homes[pr.home]), "XIRYU_KERNEL": str(KERNEL_BIN),
                       "XIRYU_TT": str(TT_BIN)}
                env.pop("XIRYU_PYTHON", None)
                p = self._run_native(pr.argv, env=env, cwd=work, stdin=pr.stdin)
                observed[cell] = (p.returncode, p.stdout, p.stderr)
            self.assertEqual(probe_problems(coverage(self.en), observed, probe_map), [])

    def test_delegated_commands_fail_closed_without_checkout_or_python(self):
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            solo = t / "bin" / f"xiryu{_EXE}"
            solo.parent.mkdir()
            shutil.copy2(self.native, solo)
            env = {k: v for k, v in os.environ.items() if k not in ("XIRYU_HOME", "XIRYU_PYTHON")}
            for argv, what in (
                (["refine", "a", "b", "c"], "`xiryu refine`"),
                (["structure", "a"], "`xiryu structure`"),
                (["trace", "check", "a", "b"], "`xiryu trace`"),
                (["trace", "refine", "a", "b", "c"], "`xiryu trace`"),
                (["trace", "attest", "a", "b", "c", "--lcov", "d"], "`xiryu trace`"),
                (["check", "--json", "a.xry"], "`xiryu check --json` / `--json-out`"),
            ):
                with self.subTest(argv=argv):
                    p = self._run_native(argv, env=env, cwd=t, exe=solo)
                    self.assertEqual(p.returncode, 2, p.stderr)
                    self.assertEqual(p.stdout, "")
                    self.assertEqual(
                        p.stderr.strip(),
                        f"[xiryu] ERROR: {what} is not implemented in the native binary and runs through xiryu.py, "
                        "which needs a xiryu repository checkout containing xiryu.py "
                        "(set XIRYU_HOME if running from an installed location)",
                    )
            for argv in (["domain", "check", "sql_migration"], ["check", "--domain", "approval_flow", "x.aflow"]):
                with self.subTest(argv=argv):
                    p = self._run_native(argv, env=env, cwd=t, exe=solo)
                    self.assertEqual(p.returncode, 2, p.stderr)
                    self.assertIn("unknown domain", p.stderr)
                    self.assertIn("no xiryu checkout found", p.stderr)
                    self.assertIn("XIRYU_HOME", p.stderr)
            home = t / "home"
            home.mkdir()
            (home / "xiryu.py").write_text(_STUB, encoding="utf-8")
            no_py = {**env, "XIRYU_HOME": str(home), "PATH": str(t / "empty")}
            p = self._run_native(["trace", "check", "a", "b"], env=no_py, cwd=t, exe=solo)
            self.assertEqual(p.returncode, 2, p.stderr)
            self.assertIn("`xiryu trace` is not implemented in the native binary", p.stderr)
            self.assertIn("needs Python 3.10+", p.stderr)
            self.assertNotIn(STUB_MARK, p.stdout)

    @unittest.skipIf(os.name == "nt", "non-UTF-8 argv bytes are a POSIX case")
    def test_non_utf8_argument_is_a_usage_error_not_a_panic(self):
        for argv in ([b"check", b"\xff.xry"], [b"trace", b"check", b"m.xry", b"\xff.json"]):
            p = subprocess.run([bytes(self.native), *argv], capture_output=True, cwd=REPO, timeout=60)
            err = p.stderr.decode("utf-8", "replace")
            self.assertEqual(p.returncode, 2, (argv, err))
            self.assertIn("not valid UTF-8", err)
            self.assertNotIn("panicked", err)

    def test_exit_code_table_matches_observed_codes(self):
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            spec = t / "s.xry"
            spec.write_text(_SPEC, encoding="utf-8")
            bad = t / "bad.xry"
            bad.write_text("mode bmc\nsteps 1\nvar x\ninit nope(\n", encoding="utf-8")
            observed: dict[str, dict[str, int]] = {"check": {}, "trace check": {}, "trace refine": {}, "trace attest": {}}
            observed["check"]["VERIFIED"] = run_cli("check", str(spec)).returncode
            observed["check"]["VIOLATION"] = run_cli("check", str(EXAMPLES / "poc_ltl" / "liveness_approval.xry")).returncode
            observed["check"]["SPEC ERROR"] = run_cli("check", str(bad)).returncode
            tr = t / "t.json"
            for status, steps in (
                ("CONFORMS", [{"state": {"x": False}}, {"state": {"x": False}}]),
                ("INVALID_TRACE", [{"state": {"x": True}}]),
            ):
                tr.write_text(json.dumps({"steps": steps}), encoding="utf-8")
                proc = run_cli("trace", "check", "--json", str(spec), str(tr))
                self.assertEqual(json.loads(proc.stdout)["status"], status, proc.stdout)
                observed["trace check"][status] = proc.returncode
            tdir = EXAMPLES / "trace_refine"
            sp, obs = str(tdir / "approval.xry"), str(tdir / "obs.toml")
            for status, args in (
                ("CONFORMS", [sp, obs, str(tdir / "good.json")]),
                ("REFINEMENT_VIOLATED", [sp, obs, str(tdir / "self_approval.json")]),
                ("INVALID_TRACE", ["--jsonl", sp, obs, str(tdir / "unknown_status.jsonl")]),
                ("COVERAGE_INSUFFICIENT", ["--require-action-coverage", sp, obs, str(tdir / "good.json")]),
                ("ERROR", [sp, str(t / "missing.toml"), str(tdir / "good.json")]),
            ):
                proc = run_cli("trace", "refine", *args)
                if status != "ERROR":
                    self.assertIn(status, proc.stdout)
                observed["trace refine"][status] = proc.returncode
            adir = EXAMPLES / "source_attest"
            asp, aobs, atr = str(adir / "order.xry"), str(adir / "obs.toml"), str(adir / "trace.json")
            for status, args in (
                ("ATTESTED", [asp, aobs, atr, "--lcov", str(adir / "real.lcov")]),
                ("UNATTESTED_SOURCE_EXECUTION", [asp, aobs, atr, "--lcov", str(adir / "mock.lcov")]),
                ("REFINEMENT_VIOLATED", [sp, obs, str(tdir / "self_approval.json"), "--lcov", str(adir / "real.lcov")]),
                ("INVALID_TRACE", ["--jsonl", sp, obs, str(tdir / "unknown_status.jsonl"), "--lcov", str(adir / "real.lcov")]),
                ("ERROR", [asp, aobs, atr, "--lcov", str(t / "missing.lcov")]),
            ):
                proc = run_cli("trace", "attest", "--src-root", str(adir), *args)
                if status != "ERROR":
                    self.assertIn(f"[trace] Result: {status}", proc.stdout)
                observed["trace attest"][status] = proc.returncode
            self.assertEqual(exit_problems(self.en, observed), [])
            self.assertEqual(exit_problems(self.ja, observed), [])

    def test_readme_demo_runs_as_shown(self):
        steps = demo_steps(self.en)
        self.assertGreaterEqual(len(steps), 4)
        for label, prefix in (("native", [str(self.native)]), ("xiryu.py", [sys.executable, str(REPO / "xiryu.py")])):
            with self.subTest(cli=label), tempfile.TemporaryDirectory() as td:
                cwd = Path(td)
                shutil.copytree(EXAMPLES / "infra", cwd / "examples" / "infra")
                env = {**os.environ, "XIRYU_CADICAL": cadical_path() or ""}
                env.pop("XIRYU_HOME", None)

                def run(argv, cwd=cwd, env=env, prefix=prefix):
                    return subprocess.run(
                        [*prefix, *argv], cwd=str(cwd), env=env, capture_output=True,
                        text=True, encoding="utf-8", timeout=300,
                    )

                self.assertEqual(demo_problems(steps, run), [])
                # The extract step rewrote the include with the committed content.
                rel = "examples/infra/tf_split_sg_extracted.dsl"
                self.assertEqual((cwd / rel).read_text(encoding="utf-8"), (REPO / rel).read_text(encoding="utf-8"))


class CliCoverageValidatorTest(unittest.TestCase):
    """The validators reject drifted READMEs (fault injection without running the CLIs)."""

    @classmethod
    def setUpClass(cls):
        cls.en = README.read_text(encoding="utf-8")
        cls.ja = README_JA.read_text(encoding="utf-8")

    def test_flipped_mode_is_caught_by_probe_check(self):
        rows = coverage(self.en)
        self.assertEqual(rows["`trace check`"], "delegated")
        probe_map = probes(Path("/w"), ["llm"])
        native_obs = (0, "ok\n", "")
        observed = {c: native_obs for c, m in rows.items() if m == "native"}
        observed.update(
            {c: (STUB_EXIT, STUB_MARK + json.dumps(probe_map[c].delegated_argv or probe_map[c].argv) + "\n", STUB_ERR)
             for c, m in rows.items() if m == "delegated"}
        )
        self.assertEqual(probe_problems(rows, observed, probe_map), [])
        # Extra or dropped output on a delegated command is caught.
        code, out, err = observed["`trace check`"]
        self.assertEqual(len(probe_problems(rows, dict(observed, **{"`trace check`": (code, out + "noise\n", err)}), probe_map)), 1)
        self.assertEqual(len(probe_problems(rows, dict(observed, **{"`trace check`": (code, out, "")}), probe_map)), 1)
        flipped = dict(rows, **{"`trace check`": "native", "`domain init`": "delegated"})
        self.assertEqual(len(probe_problems(flipped, observed, probe_map)), 2)

    def test_missing_row_and_ja_drift_are_caught(self):
        tree = {base_command(c) for c in coverage(self.en)}
        dropped = self.en.replace("| `trace refine` | delegated |", "| `trace refinex` | delegated |", 1)
        self.assertNotEqual(dropped, self.en)
        self.assertTrue(coverage_problems(dropped, tree))
        self.assertTrue(ja_problems(dropped, self.ja))

    def test_wrong_exit_cell_is_caught(self):
        observed = {"trace refine": {"COVERAGE_INSUFFICIENT": 3}}
        self.assertEqual(exit_problems(self.en, observed), [])
        moved = self.en.replace("| `COVERAGE_INSUFFICIENT` | | `INVALID_TRACE` |", "| | `COVERAGE_INSUFFICIENT` | `INVALID_TRACE` |", 1)
        self.assertNotEqual(moved, self.en)
        self.assertTrue(exit_problems(moved, observed))

    def test_demo_parser_reads_commands_and_codes(self):
        steps = demo_steps(self.en)
        self.assertEqual(
            [(s.argv[:3], s.exit_code) for s in steps],
            [
                (["check", "--domain", "cluster"], 1),
                (["check", "--domain", "cluster"], 0),
                (["domain", "extract", "terraform"], 0),
                (["check", "--domain", "config_policy"], 1),
            ],
        )


if __name__ == "__main__":
    unittest.main()
