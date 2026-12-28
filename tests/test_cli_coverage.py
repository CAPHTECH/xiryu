"""CI check (Issue #27): the native-vs-xiryu-forge/delegate.py coverage contract, exit-code table and 60-second demo
in README.md / README.ja.md match the two CLIs.

Checked blocks (each exactly once per README):
* `<!-- cli-coverage:begin -->` table: every subcommand of the native `--help` (with the `trace` subcommands of
  `xiryu-forge/delegate.py --help`) is listed, and for every row the native binary really runs the command itself (**native**)
  or re-runs it as `python3 xiryu-forge/delegate.py <same argv>` (**delegated**), observed with a stub `xiryu-forge/delegate.py` in
  `XIRYU_HOME` that records its argv and exit code. `xiryu-forge/delegate.py` hosts exactly the commands the delegated rows hand
  to it (Issue #137 P2b removed the native-only ones). Without a checkout, delegated commands and Python DSFL
  names fail with exit 2 and a message naming the cause.
* `<!-- exit-codes:begin -->` table: every command of the coverage table has a row; the `check` row
  matches `runner.CHECK_EXIT_CODES`; live `check` / `trace check` / `trace refine` / `trace attest` runs land in the
  documented column.
* `<!-- readme-demo:begin -->` block: every `$ xiryu ...` command is run (native binary) in a copy of
  `examples/infra/`, and stdout and the exit code must equal the README (timings `in N.NNs` normalized).
README.ja.md must have the same rows, classifications, statuses and demo blocks.
Validators return problem lists, so a fault-injected README is shown to be rejected.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import dataclass, field
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import (EXAMPLES, KERNEL_BIN, REPO, TT_BIN, cadical_path, requires_cadical, requires_kernel, run_cli,
                     run_xiryu)

CONFORMANCE = EXAMPLES / "conformance"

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


def _tree(h) -> set[str]:
    tree: set[str] = set()
    for top in _choices(h()):
        sub = _choices(h(top)) if top in ("domain", "trace") else []
        tree.update(f"{top} {s}" for s in sub) if sub else tree.add(top)
    return tree


def xiryu_py_tree() -> set[str]:
    return _tree(lambda *a: run_cli(*a, "--help").stdout)


def cli_tree(native: Path) -> set[str]:
    """The subcommands of the `xiryu` CLI from the native `--help` / `domain --help` / `trace --help`."""
    def h(*a: str) -> str:
        return subprocess.run([str(native), *a, "--help"], capture_output=True, text=True, encoding="utf-8",
                              timeout=60).stdout
    return _tree(h)


def coverage_problems(text: str, tree: set[str]) -> list[str]:
    rows = coverage(text)
    problems = [f"row {c}: mode {m}" for c, m in rows.items() if m not in ("native", "delegated")]
    listed = {base_command(c) for c in rows}
    if listed != tree:
        problems.append(f"table commands {sorted(listed)} != CLI subcommands {sorted(tree)}")
    return problems


def _argv_command(argv: list[str]) -> str:
    words = [w for w in argv if not w.startswith("-")]
    return " ".join(words[:2]) if words and words[0] in ("domain", "trace") else (words[0] if words else "")


# Subcommands xiryu-forge/delegate.py keeps only as usage text: the native binary runs them, but hands xiryu-forge/delegate.py the lines of their
# group that argparse answers with help or rejects (`xiryu trace --help` lists `check`), and xiryu-forge/delegate.py refuses to run
# them (exit 2; `test_usage_only_commands_do_not_run_in_xiryu_py`). Issue #137 P4b.
PY_USAGE_ONLY = {"trace check"}
# Subcommands that run natively in `xiryu` (`guard` config + SQL packs since #375; `trace refine`
# serial + `--concurrent` and `trace attest` since #457 Steps 1–3) while `xiryu-forge/delegate.py`
# keeps the Python reference implementations for parity / unit tests (`test_guard.py`,
# `test_trace_refine*.py`, `test_trace_concurrent.py`, `test_source_attest*.py`).
PY_REF_ONLY = {"guard", "trace attest", "trace refine"}


def delegation_problems(rows: dict[str, str], probe_map: dict[str, "Probe"], py_tree: set[str]) -> list[str]:
    """`xiryu-forge/delegate.py` hosts exactly what the delegated rows hand to it (Issue #137 P2b): each delegated row's argv names
    a command of `xiryu-forge/delegate.py --help`, and every command there but the usage-only / reference-only ones is the target of a delegated
    row; a usage-only / reference-only command is documented native."""
    targets = {_argv_command(probe_map[c].delegated_argv or probe_map[c].argv)
               for c, m in rows.items() if m == "delegated" and c in probe_map}
    native = {_argv_command(probe_map[c].argv) for c, m in rows.items() if m == "native" and c in probe_map}
    problems = [f"delegated target {t!r} is not a xiryu-forge/delegate.py subcommand" for t in sorted(targets - py_tree)]
    problems += [f"xiryu-forge/delegate.py subcommand {t!r} is the target of no delegated row"
                 for t in sorted(py_tree - targets - PY_USAGE_ONLY - PY_REF_ONLY)]
    problems += [f"usage-only xiryu-forge/delegate.py subcommand {t!r} is not a native row"
                 for t in sorted((PY_USAGE_ONLY | PY_REF_ONLY) - native)]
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
# A trace of _SPEC that conforms (exit 0): the `trace check` probe's t.json (native since Issue #137 P4b).
_TRACE_OK = '{"steps": [{"state": {"x": false}}, {"state": {"x": false}}]}\n'
_DSL = "mode bmc\nhorizon 2\nstates a, b\ninitial a\nroles u\ntransition go: a -> b by u\nforbid state == b\n"


@dataclass
class Probe:
    argv: list[str]
    home: str = "plain"  # "plain": stub xiryu-forge/delegate.py only; "py": stub + domains/pyfake/ (a Python DSFL dir)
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
        "`compose`": Probe(["compose", str(EXAMPLES / "composition" / "checkout.json")]),
        "`diff`": Probe(["diff", "--domain", "workflow", dsl, dsl]),
        "`capability`": Probe(["capability", "--domain", "workflow", "--capability", "go", dsl]),
        "`ambiguity`": Probe(["ambiguity", "--domain", "workflow", "--input-actions", "go", "--observe", "state", dsl]),
        "`judgment`": Probe(["judgment", "--decide", "J1", "--create", "--outcome", "capability", "--capability", "go", "--store", str(work / "j.json")]),
        "`refine`": Probe(["refine", spec, spec, str(work / "map.txt")]),
        "`structure`": Probe(["structure", spec]),
        "`trace check`": Probe(["trace", "check", spec, str(work / "t.json")]),
        "`trace refine`": Probe(["trace", "refine", spec, str(work / "obs.toml"), str(work / "t.json")]),
        "`trace attest`": Probe(
            ["trace", "attest", "--src-root", str(EXAMPLES / "source_attest"),
             str(EXAMPLES / "source_attest" / "order.xry"),
             str(EXAMPLES / "source_attest" / "obs.toml"),
             str(EXAMPLES / "source_attest" / "trace.json"),
             "--lcov", str(EXAMPLES / "source_attest" / "real.lcov")]
        ),
        "`test <plan, triage, diagnose>`": Probe(["test", "plan", "inspect", "--domain", "workflow",
                                          str(EXAMPLES / "api/payment_v2_design.dsl"), str(EXAMPLES / "api/payment_diff_obs.toml")]),
        "`test`": Probe(["test", "source", "--source", spec, dsl, "obs.toml"]),
        "`conformance`": Probe(
            ["conformance", str(CONFORMANCE / "booking.xry"), str(CONFORMANCE / "obs.toml"),
             "--cmd", " ".join([sys.executable, str(CONFORMANCE / "booking_impl.py"), "correct"])]
        ),
        "`distinguish`": Probe(["distinguish", spec, "--list-mutants"]),
        "`guard`": Probe(["guard", "compose", "--from-stdin"], stdin="services:\n  web:\n    image: nginx\n"),
        "`contract`": Probe(["contract", "check", str(EXAMPLES / "contract_gate" / "xiryu-contract.toml")]),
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
        cls.tree = cli_tree(cls.native)

    def _run_native(self, argv, *, env=None, cwd=REPO, stdin=None, exe=None):
        run_env = dict(os.environ) if env is None else env
        run_env.setdefault("XIRYU_CADICAL", cadical_path() or "")
        return subprocess.run(
            [str(exe or self.native), *argv], cwd=str(cwd), env=run_env, input=stdin,
            capture_output=True, text=True, encoding="utf-8", timeout=300,
        )

    def test_table_lists_every_subcommand(self):
        self.assertIn("trace refine", self.tree)
        self.assertIn("domain init", self.tree)
        self.assertEqual(coverage_problems(self.en, self.tree), [])

    def test_xiryu_py_hosts_exactly_the_delegated_commands(self):
        """Issue #137 P2b: the native-only commands are gone from xiryu-forge/delegate.py; what is left is what the native binary
        delegates (the gate of `domain new` included: it hands over `domain check <name>`)."""
        for gone in ("meta", "forge", "prove", "refine", "compose", "diff", "capability", "ambiguity", "judgment", "domain init", "domain extract", "domain sql-extract",
                     "domain new"):
            self.assertNotIn(gone, self.py_tree)
        self.assertEqual(delegation_problems(coverage(self.en), probes(Path("/w"), ["llm"]), self.py_tree), [])

    def test_readme_ja_matches(self):
        self.assertEqual(ja_problems(self.en, self.ja), [])

    def test_every_row_is_native_or_delegated_as_documented(self):
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            work = t / "work"
            work.mkdir()
            (work / "s.xry").write_text(_SPEC, encoding="utf-8")
            (work / "obs.toml").write_text('schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n', encoding="utf-8")
            (work / "t.json").write_text(_TRACE_OK, encoding="utf-8")
            (work / "map.txt").write_text("x := x\n", encoding="utf-8")
            (work / "w.dsl").write_text(_DSL, encoding="utf-8")
            (work / "req.md").write_text("# Requirements\nA door opens and closes.\n", encoding="utf-8")
            (work / "llm.py").write_text(_FAKE_LLM, encoding="utf-8")
            homes = {"plain": t / "home_plain", "py": t / "home_py"}
            for h in homes.values():
                h.mkdir()
                (h / "xiryu-forge").mkdir()
                (h / "xiryu-forge/delegate.py").write_text(_STUB, encoding="utf-8")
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
            # `structure --domain <Python DSFL>` is not delegated any more (Issue #137 P2c): exit 2, no xiryu-forge/delegate.py run.
            env = {**os.environ, "XIRYU_HOME": str(homes["py"]), "XIRYU_KERNEL": str(KERNEL_BIN), "XIRYU_TT": str(TT_BIN)}
            env.pop("XIRYU_PYTHON", None)
            p = self._run_native(["structure", "--domain", "pyfake", str(work / "s.xry")], env=env, cwd=work)
            self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
            self.assertEqual(
                p.stderr,
                '[xiryu] ERROR: domain "pyfake" is a Python DSFL; `xiryu structure --domain` supports declarative '
                ".toml DSFLs only. Emit the translated .xry and audit it: `xiryu check --domain pyfake --emit-xry "
                "out.xry SPEC`, then `xiryu structure out.xry`\n",
            )

    def test_help_of_the_test_group_names_every_tool(self):
        tools = coverage(self.en)
        self.assertEqual((tools["`test <plan, triage, diagnose>`"], tools["`test`"]), ("native", "delegated"))
        delegated = _choices(run_cli("test", "--help").stdout)
        for argv, code in ((["test", "--help"], 0), (["test"], 2), (["test", "bogus"], 2)):
            p = subprocess.run([str(self.native), *argv], capture_output=True, text=True, encoding="utf-8", timeout=60)
            shown = p.stderr if code else p.stdout
            self.assertEqual((p.returncode, p.stdout if code else p.stderr), (code, ""))
            self.assertEqual(_choices(shown), ["plan", "triage", "diagnose", "rank", *delegated])
            self.assertEqual("invalid choice 'bogus'" in shown, argv[-1] == "bogus")

    def test_delegated_commands_fail_closed_without_checkout_or_python(self):
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            solo = t / "bin" / f"xiryu{_EXE}"
            solo.parent.mkdir()
            shutil.copy2(self.native, solo)
            env = {k: v for k, v in os.environ.items() if k not in ("XIRYU_HOME", "XIRYU_PYTHON")}
            for argv, what in (
                (["test", "source", "--help"], "`xiryu test`"),
                (["test", "mutate", "--help"], "`xiryu test`"),
            ):
                with self.subTest(argv=argv):
                    p = self._run_native(argv, env=env, cwd=t, exe=solo)
                    self.assertEqual(p.returncode, 2, p.stderr)
                    self.assertEqual(p.stdout, "")
                    self.assertEqual(
                        p.stderr.strip(),
                        f"[xiryu] ERROR: {what} is not implemented in the native binary and runs through xiryu-forge/delegate.py, "
                        "which needs a xiryu repository checkout containing xiryu-forge/delegate.py "
                        "(set XIRYU_HOME if running from an installed location)",
                    )
            for argv in (["domain", "check", "sql_migration"], ["check", "--domain", "approval_flow", "x.aflow"],
                         ["structure", "--domain", "approval_flow", "x.aflow"]):
                with self.subTest(argv=argv):
                    p = self._run_native(argv, env=env, cwd=t, exe=solo)
                    self.assertEqual(p.returncode, 2, p.stderr)
                    self.assertIn("unknown domain", p.stderr)
                    self.assertIn("no xiryu checkout found", p.stderr)
                    self.assertIn("XIRYU_HOME", p.stderr)
            home = t / "home"
            home.mkdir()
            (home / "xiryu-forge").mkdir()
            (home / "xiryu-forge/delegate.py").write_text(_STUB, encoding="utf-8")
            no_py = {**env, "XIRYU_HOME": str(home), "PATH": str(t / "empty")}
            p = self._run_native(["test", "source", "--help"], env=no_py, cwd=t, exe=solo)
            self.assertEqual(p.returncode, 2, p.stderr)
            self.assertIn("`xiryu test` is not implemented in the native binary", p.stderr)
            self.assertIn("needs Python 3.11+", p.stderr)
            self.assertNotIn(STUB_MARK, p.stdout)
            # `trace check` (Issue #137 P4b), serial `trace refine` (Issue #457 Step 1), concurrent
            # `trace refine --concurrent` and `trace --help` / group errors (Issue #457 Step 3) are native:
            # they run with neither a checkout nor Python, and `xiryu-forge/delegate.py` is not started.
            (t / "s.xry").write_text(_SPEC, encoding="utf-8")
            (t / "o.toml").write_text('schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n', encoding="utf-8")
            (t / "ok.json").write_text('{"steps": [{"state": {"x": false}}, {"state": {"x": false}}]}', encoding="utf-8")
            (t / "bad.json").write_text('{"steps": [{"state": {"x": true}}]}', encoding="utf-8")
            (t / "cs.xry").write_text(
                "mode bmc\nsteps 2\nint ctr 0..2\ninit ctr == 0\n"
                "action inc: ctr < 2 => next.ctr == ctr + 1\nforbid false\n",
                encoding="utf-8",
            )
            (t / "co.toml").write_text(
                'schema = "xiryu-obs/v1"\n[map]\nctr = "$.ctr"\n[op.inc]\npost = { ctr = "$.response.value" }\n',
                encoding="utf-8",
            )
            (t / "ch.json").write_text(
                '{"history": [{"seq": 0, "state": {"ctr": 0}}, '
                '{"id": "a", "action": "inc", "start_seq": 1, "end_seq": 2, "response": {"value": 1}}, '
                '{"seq": 3, "state": {"ctr": 1}}]}',
                encoding="utf-8",
            )
            for run_env in (env, no_py):
                for argv, code, status in (
                    (["trace", "--help"], 0, "{check,refine,attest}"),
                    (["trace", "attest", "--help"], 0, "usage: xiryu trace attest"),
                    (["trace", "check", "s.xry", "ok.json"], 0, "CONFORMS"),
                    (["trace", "--", "check", "--json", "s.xry", "bad.json"], 5, "INVALID_TRACE"),
                    (["trace", "refine", "s.xry", "o.toml", "ok.json"], 0, "CONFORMS"),
                    (["trace", "--", "refine", "--json", "s.xry", "o.toml", "bad.json"], 1, "REFINEMENT_VIOLATED"),
                    (["trace", "refine", "--concurrent", "--json", "cs.xry", "co.toml", "ch.json"], 0, "CONFORMS"),
                ):
                    with self.subTest(argv=argv, home="XIRYU_HOME" in run_env):
                        p = self._run_native(argv, env=run_env, cwd=t, exe=solo)
                        self.assertEqual((p.returncode, p.stderr), (code, ""), p.stdout)
                        self.assertIn(status, p.stdout)
                        self.assertNotIn(STUB_MARK, p.stdout)
                p = self._run_native(["trace", "--jsonl", "check", "a", "b"], env=run_env, cwd=t, exe=solo)
                self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
                self.assertIn("unrecognized arguments: --jsonl", p.stderr)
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
            observed: dict[str, dict[str, int]] = {
                "check": {}, "diff": {}, "trace check": {}, "trace refine": {}, "trace attest": {}, "distinguish": {}, "guard": {},
            }
            observed["check"]["VERIFIED"] = run_cli("check", str(spec)).returncode
            observed["check"]["VIOLATION"] = run_cli("check", str(EXAMPLES / "poc_ltl" / "liveness_approval.xry")).returncode
            observed["check"]["SPEC ERROR"] = run_cli("check", str(bad)).returncode
            tr = t / "t.json"
            for status, steps in (
                ("CONFORMS", [{"state": {"x": False}}, {"state": {"x": False}}]),
                ("INVALID_TRACE", [{"state": {"x": True}}]),
            ):
                tr.write_text(json.dumps({"steps": steps}), encoding="utf-8")
                proc = run_xiryu("trace", "check", "--json", str(spec), str(tr))
                self.assertEqual(json.loads(proc.stdout)["status"], status, proc.stdout)
                observed["trace check"][status] = proc.returncode
            tdir = EXAMPLES / "trace_refine"
            sp, obs = str(tdir / "approval.xry"), str(tdir / "obs.toml")
            pspec, pobs, ptr = t / "p.xry", t / "p.toml", t / "p.json"
            pspec.write_text("mode bmc\nsteps 2\nvar x\ninit not x\naction go: not x => next.x\nforbid x\n", encoding="utf-8")
            pobs.write_text('schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n', encoding="utf-8")
            ptr.write_text(json.dumps({"steps": [{"state": {"x": False}}, {"state": {"x": True}, "action": "go"}]}), encoding="utf-8")
            for status, args in (
                ("CONFORMS", [sp, obs, str(tdir / "good.json")]),
                ("REFINEMENT_VIOLATED", [sp, obs, str(tdir / "self_approval.json")]),
                ("INVALID_TRACE", ["--jsonl", sp, obs, str(tdir / "unknown_status.jsonl")]),
                ("COVERAGE_INSUFFICIENT", ["--require-action-coverage", sp, obs, str(tdir / "good.json")]),
                ("ERROR", [sp, str(t / "missing.toml"), str(tdir / "good.json")]),
                ("PROPERTY_VIOLATED", ["--check-properties", str(pspec), str(pobs), str(ptr)]),
                ("NON_LINEARIZABLE", ["--concurrent", "--jsonl", str(tdir / "counter.xry"), str(tdir / "obs_counter.toml"),
                                      str(tdir / "counter_lost_update.jsonl")]),
            ):
                proc = run_xiryu("trace", "refine", *args)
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
                proc = run_xiryu("trace", "attest", "--src-root", str(adir), *args)
                if status != "ERROR":
                    self.assertIn(f"[trace] Result: {status}", proc.stdout)
                observed["trace attest"][status] = proc.returncode
            gdir = t / "g"
            gdir.mkdir()
            for status, body in (
                ("PASS", "services:\n  web:\n    image: nginx\n    healthcheck:\n      test: [\"CMD\", \"true\"]\n"),
                ("FAIL", "services:\n  web:\n    image: nginx\n    ports:\n      - \"80:80\"\n"),
                ("ERROR", "services: [\n"),
            ):
                (gdir / "compose.yml").write_text(body, encoding="utf-8")
                proc = run_cli("guard", "compose", str(gdir / "compose.yml"))
                self.assertIn(f"[guard] Result: {status}", proc.stdout)
                observed["guard"][status] = proc.returncode
            for status, args in (
                ("MUTANTS_LISTED", ["--list-mutants", str(EXAMPLES / "conformance" / "booking.xry")]),
                ("DISTINGUISHED", ["--mutant", "M1", "--env", "close",
                                   str(EXAMPLES / "conformance" / "booking.xry"),
                                   str(EXAMPLES / "conformance" / "obs.toml")]),
                ("NO_DIFFERENCE", ["--mutant", "P1",
                                   str(EXAMPLES / "conformance" / "booking.xry"),
                                   str(EXAMPLES / "conformance" / "obs.toml")]),
                ("ERROR", ["--mutant", "M999",
                           str(EXAMPLES / "conformance" / "booking.xry"),
                           str(EXAMPLES / "conformance" / "obs.toml")]),
            ):
                proc = run_xiryu("distinguish", *args)
                if status != "ERROR":
                    self.assertIn(f"[distinguish] Result: {status}", proc.stdout)
                observed["distinguish"][status] = proc.returncode
            # Observe live diff statuses across single-domain and dual-domain modes
            ddir = t / "d"
            ddir.mkdir()
            d_old = ddir / "old.toml"
            d_new = ddir / "new.toml"
            d_stutter = ddir / "stutter.toml"
            d_spec = ddir / "s.dsl"
            d_bad = ddir / "bad.dsl"
            d_old.write_text(
                '[domain]\nname = "d_old"\nextends = "protocol"\n'
                '[exprs.step_ok]\nexpr = "n < 2"\n',
                encoding="utf-8",
            )
            d_new.write_text(
                '[domain]\nname = "d_new"\nextends = "protocol"\n'
                '[exprs.step_ok]\nexpr = "n < 1"\n',
                encoding="utf-8",
            )
            d_acc = ddir / "acc.toml"
            d_acc.write_text(
                '[domain]\nname = "d_acc"\nextends = "protocol"\n'
                '[exprs.acc_guard]\nexpr = "n < 2"\n',
                encoding="utf-8",
            )
            d_stutter.write_text(
                '[domain]\nname = "d_stutter"\nextends = "protocol"\n'
                '[features]\nstutter = true\n',
                encoding="utf-8",
            )
            d_spec.write_text(
                "mode bmc\nsteps 3\nint n 0..3\ninit n == 0\n"
                "action step: step_ok => next.n == n + 1\nforbid false\n",
                encoding="utf-8",
            )
            d_acc_spec = ddir / "acc.dsl"
            d_acc_spec.write_text(
                "mode bmc\nsteps 2\nint n 0..2\ninit n == 0\n"
                "action step: acc_guard => next.n == n + 1\nforbid false\n",
                encoding="utf-8",
            )
            d_bad.write_text("unknown_directive foo\n", encoding="utf-8")
            d_proto = ddir / "proto.dsl"
            d_proto.write_text(
                "mode bmc\nsteps 1\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n",
                encoding="utf-8",
            )
            for status, args in (
                ("MATCH", ["--old-domain", str(d_old), "--new-domain", str(d_old), str(d_spec)]),
                ("REMOVED", ["--old-domain", str(d_old), "--new-domain", str(d_new), str(d_spec)]),
                ("INCOMPLETE", ["--old-domain", str(d_old), "--new-domain", str(d_new), "--depth", "1", str(d_spec)]),
                ("OLD_ONLY_ACCEPTED", ["--old-domain", str(d_acc), "--new-domain", "protocol", str(d_acc_spec)]),
                ("NEW_ONLY_ACCEPTED", ["--old-domain", "protocol", "--new-domain", str(d_acc), str(d_acc_spec)]),
                ("BOTH_REJECTED", ["--old-domain", str(d_old), "--new-domain", str(d_new), str(d_bad)]),
                ("INCOMPARABLE", ["--old-domain", "protocol", "--new-domain", str(d_stutter), str(d_proto)]),
            ):
                proc = run_xiryu("diff", "--json", *args)
                self.assertEqual(json.loads(proc.stdout)["status"], status, proc.stdout + proc.stderr)
                observed["diff"][status] = proc.returncode
            self.assertEqual(exit_problems(self.en, observed), [])
            self.assertEqual(exit_problems(self.ja, observed), [])

    def test_readme_demo_runs_as_shown(self):
        steps = demo_steps(self.en)
        self.assertGreaterEqual(len(steps), 4)
        for label, prefix in (("native", [str(self.native)]),):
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


_IND_XRY = "mode induction\nsteps 1\nvar x\ninit not x\ntrans not next.x\nforbid x\n"
_IND_DSL = "mode induction\nhorizon 2\nstates a, b, c\ninitial a\nroles u\ntransition go: a -> b by u\nforbid state == c\n"
# Commands the native binary parses itself; `--help` must print their usage and exit 0 without a checkout.
_NATIVE_HELP = (
    ["check"], ["check", "--json"], ["meta"], ["forge"], ["prove"], ["refine"], ["compose"], ["diff"], ["capability"], ["ambiguity"], ["judgment"], ["structure"], ["domain"], ["domain", "list"],
    ["domain", "check"], ["domain", "verify"], ["domain", "new"], ["domain", "init"], ["domain", "extract"],
    ["domain", "sql-extract"],
)
# Issue #59: help requests as argparse reads them, checked against both CLIs by `test_help_detection_matches_argparse`.
# Every command the native binary parses itself gets these tails (top level and `domain` included).
_HELP_TAILS = (
    ["-h"], ["--help"], ["--help=x"], ["--he"], ["--h"], ["-hx"], ["-h=x"], ["--", "--help"], ["--", "-h"],
    ["--bogus", "--help"], ["x", "y", "z", "--help"], ["--help", "--bogus"],
)
# Command-specific lines: token spellings, clusters with the command's short flags, option values before the help
# request (a bad int / float / choice, a missing value, an ambiguous or unique prefix), mutually exclusive options.
_HELP_CASES = (
    ["--hel"], ["--help="], ["--he=x"], ["-help"], ["--HELP"], ["-xh"], ["--version", "--help"],
    ["--help", "--version"], ["--vers", "--help"], ["--version=x"], ["--help", "check"], ["--bogus", "check"],
    ["--bogus", "check", "-vh"], ["--bogus", "check", "--help=x"], ["--bogus", "check", "--", "--help"],
    ["--bogus", "meta", "--depth", "bad", "-h"], ["--bogus", "unknown", "check", "-h"],
    ["--bogus", "domain", "--bad", "verify", "--help"], ["domain", "--bogus", "init", "-h"],
    ["--bogus", "--", "domain", "list", "-h"], ["--bogus", "domain", "sql-extract", "--h"],
    ["--", "check", "-h"], ["domain", "--", "init", "-h"], ["--", "--bogus", "check", "-h"],
    ["--bogus", "--", "--", "check", "-h"], ["--bogus", "--", "domain", "--", "--help"],
    ["domain", "--bogus", "-h"], ["domain", "list", "--hel"], ["domain", "list", "-xh"], ["domain", "list", "-help"],
    ["check", "--hel"], ["check", "--help="], ["check", "--he=x"], ["check", "-help"], ["check", "--HELP"],
    ["check", "-xh"], ["check", "-vh"], ["check", "-hv"], ["check", "-hv=x"], ["check", "-vh=x"], ["check", "-vhx"],
    ["check", "--domain", "--help"], ["check", "--domain=--help"], ["check", "--auto-steps", "--help"],
    ["check", "--auto-steps", "x.xry", "--help"], ["check", "--auto-steps=x", "--help"],
    ["check", "--auto-steps", "-", "--help"], ["check", "--reference-timeout", "abc", "--help"],
    ["check", "--reference-timeout", "1e3", "--help"], ["check", "--reference-memory", "1_0", "--help"],
    ["check", "--reference-memory", "１２", "-h"], ["check", "--reference-timeout", "１.５", "-h"],
    ["meta", "--depth", "２", "-h"], ["meta", "--depth", "-２", "-h"],
    ["check", "--reference-timeout", "-１.５", "-h"], ["check", "--reference-timeout=１_2.３e４", "-h"],
    ["check", "--reference-timeout", "１．５", "-h"], ["meta", "--depth", "²", "-h"],
    ["meta", "--depth", "٢", "-h"], ["meta", "--depth", "-٢", "-h"],
    ["check", "--reference-timeout", "-١.٥", "-h"], ["check", "--reference-timeout=१_2.३e٤", "-h"],
    ["check", "--reference-memory", "𝟠", "-h"], ["meta", "--depth", "Ⅳ", "-h"],
    ["check", "--ref", "--help"], ["check", "--json-o", "x", "--help"], ["check", "--js", "--help"],
    ["check", "--json", "--he"], ["check", "--json", "-vh"], ["check", "--json", "--help=x"],
    ["check", "--json", "--", "--help"],
    ["meta", "--depth", "abc", "--help"], ["meta", "--depth", "3", "--help"], ["meta", "--d", "--help"],
    ["meta", "--dep", "x", "--help"], ["meta", "--strict=1", "--help"],
    ["forge", "-ho"], ["forge", "-ho", "x"], ["forge", "-hox"], ["forge", "-oh"], ["forge", "-o", "--help"],
    ["prove", "--equiv", "a", "b", "--implies", "c", "d", "--help"], ["prove", "--equiv", "a", "b", "--help"],
    ["prove", "--equiv", "a", "--help"], ["prove", "--equiv=a", "--help"],
    ["prove", "--equiv", "a", "b", "--equiv", "c", "d", "--help"], ["prove", "-o", "x", "-h"],
    ["domain", "check", "--count", "abc", "--help"], ["domain", "check", "--count", "5", "--help"],
    ["domain", "check", "--co", "--help"], ["domain", "check", "--c", "x", "--help"],
    ["domain", "verify", "-vh"], ["domain", "verify", "-hv"], ["domain", "verify", "--auto", "x", "--help"],
    ["domain", "new", "--count", "x", "--help"], ["domain", "new", "--force=1", "--help"],
    ["domain", "init", "--template", "bad", "--help"], ["domain", "init", "--template", "workflow", "--help"],
    ["domain", "init", "--t", "bad", "--help"],
    ["domain", "extract", "bad", "--help"], ["domain", "extract", "compose", "--help"],
    ["domain", "extract", "compose", "in", "extra", "--help"], ["domain", "extract", "--max-replicas", "x", "--help"],
    ["domain", "extract", "-ho"], ["domain", "extract", "--emit-pools", "-h"],
    ["domain", "sql-extract", "--dialect", "oracle", "--help"], ["domain", "sql-extract", "--dialect", "mysql", "--help"],
    ["domain", "sql-extract", "--ho", "x", "--help"], ["domain", "sql-extract", "--hel"],
)


# Issue #59 / #137 P2b: help requests as argparse reads them. The cases (the tails above on every natively parsed
# command, `_HELP_CASES`, and per option of the xiryu-forge/delegate.py parsers: the option with a help request as its missing
# value, with a bad value in the token, and its shortest unique prefix) and their outcomes (exit code, usage printed)
# were frozen from xiryu.py's argparse, the reference, at 1a53109, when native and xiryu.py agreed on every one
# (`HELP_GOLDEN`). The native-only commands left xiryu.py in P2b, so the native binary is now checked against the
# frozen outcomes, and xiryu.py against them for the commands it still hosts (`structure` left it in P2c).
HELP_GOLDEN = REPO / "tests" / "golden" / "help_detection.json"
_PY_GONE = ("meta", "forge", "prove", "refine", "compose", "diff", "capability", "ambiguity", "judgment", "structure", "domain init", "domain extract", "domain sql-extract",
            "domain new")


def _py_hosts(argv: list[str]) -> bool:
    """False if the line names a command xiryu-forge/delegate.py no longer has (its outcome there is an invalid-choice error)."""
    words = [w for w in argv if not w.startswith("-")]
    cmd = " ".join(words[:2]) if words[:1] == ["domain"] else (words[0] if words else "")
    return cmd not in _PY_GONE


# Blocks until stdin closes, after recording its PID (for the signal-forwarding test).
_BLOCKING_STUB = """import os, sys
with open(os.environ["XIRYU_STUB_PIDFILE"], "w") as f:
    f.write(str(os.getpid()))
sys.stdin.read()
"""


@requires_cadical
@requires_kernel
class CliArgumentAlignmentTest(unittest.TestCase):
    """Issue #39 / #40 and related: both CLIs read the same command line the same way."""

    @classmethod
    def setUpClass(cls):
        cls.native = find_native_xiryu()

    def _run(self, exe, argv, *, cwd=REPO, env=None):
        run_env = dict(os.environ) if env is None else env
        run_env.setdefault("XIRYU_CADICAL", cadical_path() or "")
        cmd = [str(exe), *argv] if exe != "py" else [sys.executable, str(REPO / "xiryu-forge/delegate.py"), *argv]
        return subprocess.run(cmd, cwd=str(cwd), env=run_env, capture_output=True, text=True, encoding="utf-8", timeout=300)

    def test_delegated_interleaved_specs(self):
        with tempfile.TemporaryDirectory() as td:
            for name in ("a.xry", "b.xry", "--last.xry"):
                (Path(td) / name).write_text(_IND_XRY, encoding="utf-8")
            for exe in (self.native, "py"):
                with self.subTest(exe=str(exe)):
                    p = self._run(exe, ["check", "a.xry", "--json", "b.xry", "--", "--last.xry"], cwd=td)
                    q = self._run(exe, ["check", "--json", "a.xry", "b.xry", "--", "--last.xry"], cwd=td)
                    self.assertEqual((p.returncode, q.returncode), (0, 0), p.stderr + q.stderr)
                    self.assertEqual(p.stdout, q.stdout)
                    for name in ("a.xry", "b.xry", "--last.xry"):
                        self.assertIn(name, p.stdout)
                    bad = self._run(exe, ["check", "a.xry", "--json", "--bogus", "b.xry"], cwd=td)
                    self.assertEqual((bad.returncode, bad.stdout), (2, ""))
                    self.assertIn("--bogus", bad.stderr)

    def test_auto_steps_without_value_before_a_positional(self):
        """`--auto-steps SPEC` means `--auto-steps 32 SPEC` in both CLIs (xiryu.py used to read SPEC as MAX, exit 2)."""
        with tempfile.TemporaryDirectory() as td:
            xry, dsl = Path(td) / "ind.xry", Path(td) / "ind.dsl"
            xry.write_text(_IND_XRY, encoding="utf-8")
            dsl.write_text(_IND_DSL, encoding="utf-8")
            cases = (
                (["check", "--auto-steps", str(xry)], ["check", "--auto-steps", "32", str(xry)], 0),
                (["check", "--auto-steps", str(dsl), "--domain", "workflow"],
                 ["check", "--auto-steps", "32", str(dsl), "--domain", "workflow"], 0),
                (["meta", "--domain", "workflow", "--auto-steps", str(dsl)],
                 ["meta", "--domain", "workflow", "--auto-steps", "32", str(dsl)], 1),
                (["domain", "verify", "--auto-steps", "workflow", str(dsl)],
                 ["domain", "verify", "--auto-steps", "32", "workflow", str(dsl)], 0),
                (["domain", "verify", "workflow", "--auto", str(dsl)],
                 ["domain", "verify", "workflow", "--auto-steps", "32", str(dsl)], 0),
            )
            for exe in (self.native, "py"):
                for argv, explicit, code in cases:
                    with self.subTest(exe=str(exe), argv=argv):
                        if exe != "py" and "--auto" in argv:
                            continue  # argparse prefix abbreviation; the native binary takes exact names only
                        if exe == "py" and not _py_hosts(argv):
                            continue  # `meta` is native only (Issue #137 P2b)
                        p = self._run(exe, argv, cwd=td)
                        q = self._run(exe, explicit, cwd=td)
                        self.assertNotIn("invalid int value", p.stderr)
                        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
                        self.assertEqual((p.returncode, _norm(p.stdout)), (q.returncode, _norm(q.stdout)))
            # An inline non-integer value is still an error in both.
            for exe in (self.native, "py"):
                p = self._run(exe, ["check", "--auto-steps=x", str(xry)], cwd=td)
                self.assertEqual(p.returncode, 2, p.stderr)
                self.assertIn("invalid int value", p.stderr)

    def test_json_numeric_options_do_not_become_spec_paths(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "ind.xry").write_text(_IND_XRY, encoding="utf-8")
            for opts in (["--auto-steps", "1_0"], ["--auto-steps=４"], ["--auto-steps", str(2**63)]):
                with self.subTest(opts=opts):
                    args = ["check", "--json", *opts, "ind.xry"]
                    py = self._run("py", args, cwd=td)
                    native = self._run(self.native, args, cwd=td)
                    self.assertEqual(py.returncode, 0, py.stderr)
                    self.assertEqual((native.returncode, native.stdout, native.stderr), (0, py.stdout, py.stderr))
            (Path(td) / "ind.dsl").write_text(_IND_DSL, encoding="utf-8")
            args = ["check", "--json", "--domain", "workflow", "--reference-timeout=1_0",
                    "--reference-memory", "１_０", "ind.dsl"]
            for exe in ("py", self.native):
                result = self._run(exe, args, cwd=td)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([r["spec"] for r in json.loads(result.stdout)["results"]], ["ind.dsl"])

    def test_normalize_auto_steps(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("xiryu_cli_for_test", REPO / "xiryu-forge/delegate.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        n = mod._normalize_auto_steps
        self.assertEqual(n(["check", "--auto-steps", "a.xry"]), ["check", "--auto-steps", "32", "a.xry"])
        self.assertEqual(n(["check", "--auto-steps", "7", "a.xry"]), ["check", "--auto-steps", "7", "a.xry"])
        self.assertEqual(n(["check", "--auto-steps", "-3", "a.xry"]), ["check", "--auto-steps", "-3", "a.xry"])
        self.assertEqual(n(["check", "--auto-steps", "-v", "a.xry"]), ["check", "--auto-steps", "-v", "a.xry"])
        self.assertEqual(n(["check", "a.xry", "--auto-steps"]), ["check", "a.xry", "--auto-steps"])
        self.assertEqual(n(["check", "--auto-steps=x", "a.xry"]), ["check", "--auto-steps=x", "a.xry"])
        self.assertEqual(n(["check", "--", "--auto-steps", "a"]), ["check", "--", "--auto-steps", "a"])
        self.assertEqual(n(["meta", "--auto-steps", "a.dsl"]), ["meta", "--auto-steps", "a.dsl"])  # native only (P2b)
        self.assertEqual(n(["domain", "verify", "--auto-steps", "wf", "a"]), ["domain", "verify", "--auto-steps", "32", "wf", "a"])
        # Integers that argparse accepted before keep working as MAX (wider than the native i64 parse).
        self.assertEqual(n(["check", "--auto-steps", "1_0", "a"]), ["check", "--auto-steps", "1_0", "a"])
        self.assertEqual(n(["check", "--auto-steps", str(2**63), "a"]), ["check", "--auto-steps", str(2**63), "a"])
        # Other subcommands are untouched.
        self.assertEqual(n(["trace", "check", "--auto-steps", "a"]), ["trace", "check", "--auto-steps", "a"])
        self.assertEqual(n(["domain", "check", "--auto-steps", "a"]), ["domain", "check", "--auto-steps", "a"])

    def test_help_prints_usage_without_a_checkout(self):
        """`--help` of every natively parsed command prints its usage and exits 0 even without a checkout
        (the native `domain list` used to ignore `--help` and list; `check --json --help` needed a checkout)."""
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            solo = t / "bin" / f"xiryu{_EXE}"
            solo.parent.mkdir()
            shutil.copy2(self.native, solo)
            env = {k: v for k, v in os.environ.items() if k not in ("XIRYU_HOME", "XIRYU_PYTHON")}
            for argv in _NATIVE_HELP:
                for exe in (solo, "py") if _py_hosts(argv) else (solo,):
                    with self.subTest(exe=str(exe), argv=argv):
                        p = self._run(exe, [*argv, "--help"], cwd=t, env=env)
                        self.assertEqual(p.returncode, 0, p.stderr)
                        want = "usage: xiryu " + " ".join(a for a in argv if not a.startswith("-")) + " [-h]"
                        self.assertTrue(p.stdout.startswith(want), p.stdout)
            for exe in (solo, "py"):
                with self.subTest(exe=str(exe), argv="domain list extra"):
                    p = self._run(exe, ["domain", "list", "extra"], cwd=t, env=env)
                    self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                    self.assertIn("unrecognized arguments: extra", p.stderr)
                    self.assertEqual(p.stdout, "")
            # `trace --help` is native (Issue #457 Step 3): it prints usage without a checkout.
            p = self._run(solo, ["trace", "--help"], cwd=t, env=env)
            self.assertEqual((p.returncode, p.stderr), (0, ""), p.stdout)
            self.assertIn("usage: xiryu trace [-h] {check,refine,attest}", p.stdout)

    def test_help_and_dashdash_follow_argparse(self):
        """A help request counts only before the first `--`, and in `domain list` it wins over
        stray arguments (argparse acts on it before reporting leftovers); `--` itself is not accepted by
        `domain list`. Independent review of PR #50: `check --json -- --help` / `--json --help=x.xry` printed the
        usage (exit 0) instead of checking / rejecting; `domain list extra --help` exited 2 and `domain list --`
        listed (exit 0) without a checkout."""
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            solo = t / "bin" / f"xiryu{_EXE}"
            solo.parent.mkdir()
            shutil.copy2(self.native, solo)
            env = {k: v for k, v in os.environ.items() if k not in ("XIRYU_HOME", "XIRYU_PYTHON")}
            # (argv, exit code in xiryu-forge/delegate.py, whether stdout is the usage)
            check_cases = (
                (["check", "--json", "--", "--help"], 2, False),
                (["check", "--json", "--help=x.xry"], 2, False),
                (["check", "--json", "x.xry", "--help"], 0, True),
                (["check", "--json-out=o.json", "-h"], 0, True),
            )
            for argv, code, usage in check_cases:
                py = self._run("py", argv, cwd=t)
                with self.subTest(exe="py", argv=argv):
                    self.assertEqual(py.returncode, code, py.stdout + py.stderr)
                    self.assertEqual(py.stdout.startswith("usage: xiryu check"), usage, py.stdout)
                # Native check keeps the JSON and error output of the Python CLI.
                nat = self._run(self.native, argv, cwd=t)
                with self.subTest(exe=str(self.native), argv=argv):
                    self.assertEqual(nat.returncode, code, nat.stdout + nat.stderr)
                    self.assertEqual(nat.stdout.startswith("usage: xiryu check"), usage, nat.stdout)
                    if not usage:
                        self.assertEqual((nat.stdout, nat.stderr), (py.stdout, py.stderr))
                # A standalone binary handles the same requests without a checkout.
                sol = self._run(solo, argv, cwd=t, env=env)
                with self.subTest(exe=str(solo), argv=argv):
                    self.assertEqual(sol.returncode, 0 if usage else 2, sol.stdout + sol.stderr)
                    self.assertEqual(sol.stdout.startswith("usage: xiryu check"), usage, sol.stdout)
            self.assertFalse((t / "o.json").exists())
            list_cases = (
                (["extra", "--help"], 0),
                (["extra", "-h"], 0),
                (["--help", "extra"], 0),
                (["--help", "--"], 0),
                (["--"], 2),
                (["--", "--help"], 2),
                (["--help=x"], 2),
                (["extra", "other"], 2),
            )
            for rest, code in list_cases:
                for exe in (solo, "py"):
                    with self.subTest(exe=str(exe), argv=["domain", "list", *rest]):
                        p = self._run(exe, ["domain", "list", *rest], cwd=t, env=env)
                        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
                        if code == 0:
                            self.assertTrue(p.stdout.startswith("usage: xiryu domain list [-h]"), p.stdout)
                        else:
                            self.assertEqual(p.stdout, "")
                            self.assertIn("error", p.stderr.lower())

    def test_version_prefix_without_help_is_not_a_native_option(self):
        p = self._run(self.native, ["--vers"])
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertEqual(p.stdout, "")

    def test_unknown_options_only_allow_subcommand_help(self):
        # `domain init` is native only (Issue #137 P2b); xiryu-forge/delegate.py is checked on the same lines with `domain check`.
        for exe, sub in ((self.native, "init"), (self.native, "check"), ("py", "check")):
            with self.subTest(exe=str(exe), sub=sub), tempfile.TemporaryDirectory() as td:
                for argv in (["--bogus", "domain", sub], ["domain", "--bogus", sub]):
                    for tail, code in ((["out.toml", "-h"], 0), (["out.toml"], 2), (["out.toml", "--help=x"], 2)):
                        p = self._run(exe, [*argv, *tail], cwd=td)
                        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
                        if code == 0:
                            self.assertTrue(p.stdout.startswith(f"usage: xiryu domain {sub} "), p.stdout)
                        self.assertEqual(list(Path(td).iterdir()), [])

    def test_help_detection_matches_argparse(self):
        """Issue #59: for every command the native binary parses itself, a line with a help request ends as argparse
        ends it: the same exit code, and the usage printed or not. `--help=x` is an error (exit 2), `--he` / `-hx` /
        `-vh` are help requests, a `--help` after `--` is a positional, and help wins over an unknown option or a
        surplus positional but not over an earlier bad value. The outcomes are the frozen argparse ones
        (`HELP_GOLDEN`); xiryu-forge/delegate.py must still give them for the commands it hosts. Each run gets an empty working
        directory (`domain init -- --help` writes `./--help`)."""
        from concurrent.futures import ThreadPoolExecutor

        rows = json.loads(HELP_GOLDEN.read_text(encoding="utf-8"))
        cases = [r["argv"] for r in rows]
        want = [(r["exit"], r["usage"]) for r in rows]
        self.assertEqual(len({json.dumps(c) for c in cases}), len(cases))
        self.assertGreater(len(cases), 400)
        env = dict(os.environ)
        env.setdefault("XIRYU_CADICAL", cadical_path() or "")
        env["PYTHONHASHSEED"] = "0"  # spares xiryu-forge/delegate.py's re-exec for domain commands; argument parsing is the same

        def outcome(exe, argv):
            with tempfile.TemporaryDirectory() as td:
                cmd = [str(exe), *argv] if exe != "py" else [sys.executable, str(REPO / "xiryu-forge/delegate.py"), *argv]
                p = subprocess.run(cmd, cwd=td, env=env, capture_output=True, text=True, encoding="utf-8",
                                   timeout=120, stdin=subprocess.DEVNULL)
                return p.returncode, p.stdout.startswith("usage:")

        with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 1)) as pool:
            got = list(pool.map(lambda c: (outcome(self.native, c), outcome("py", c) if _py_hosts(c) else None), cases))
        mismatches = [f"{' '.join(c)}: native={n} want={w}" for c, w, (n, _p) in zip(cases, want, got) if n != w]
        mismatches += [f"{' '.join(c)}: xiryu-forge/delegate.py={p} want={w}" for c, w, (_n, p) in zip(cases, want, got)
                       if p is not None and p != w]
        self.assertEqual(mismatches, [])
        # The table exercises both outcomes (guards against a harness that sees only exit 2, e.g. a missing binary),
        # and xiryu-forge/delegate.py is still compared on a good part of it.
        self.assertIn((0, True), [n for n, _ in got])
        self.assertIn((2, False), [n for n, _ in got])
        self.assertGreater(sum(p is not None for _, p in got), 150)

    def test_docs_state_the_windows_job_object_is_best_effort(self):
        """`win_job::Job::of` lets the child run untied when the Job Object cannot be set up, so the
        READMEs must not promise that the child always ends with the native process (independent review of PR #50);
        the troubleshooting page states the native `XIRYU_HOME` use and the solver next to the kernel / binary."""
        src = (REPO / "xiryu-forge-rs" / "src" / "win_job.rs").read_text(encoding="utf-8")
        self.assertIn("-> Option<Job>", src)  # the untied fallback this caveat describes
        for name, caveat in (("README.md", "best effort"), ("README.ja.md", "ベストエフォート")):
            text = (REPO / name).read_text(encoding="utf-8")
            para = next(p for p in text.split("\n\n") if "Job Object" in p)
            with self.subTest(doc=name):
                self.assertIn(caveat, para)
                self.assertIn("taskkill /F", para)
        driver = (REPO / "docs" / "conformance-driver.en.md").read_text(encoding="utf-8")
        self.assertIn("best effort", next(line for line in driver.split("\n") if "Job Object" in line))
        ts = (REPO / "skills" / "xiryu" / "references" / "troubleshooting.md").read_text(encoding="utf-8")
        self.assertNotIn("`XIRYU_HOME` is only a convention", ts)
        self.assertIn("native `xiryu` binary does: it takes `$XIRYU_HOME`", ts)
        self.assertIn("`cadical` in the same directory as the resolved `xiryu-kernel`", ts)

    def test_bare_domain_name_is_not_shadowed_by_the_current_directory(self):
        """A file or directory in the CWD named like a bundled DSFL does not replace it; an explicit path still works."""
        spec = str(EXAMPLES / "infra" / "k8s_policy_safe.dsl")
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            (t / "config_policy").mkdir()
            (t / "config_policy" / "domain.toml").write_text("this is = = not toml\n", encoding="utf-8")
            (t / "workflow").write_text("not a schema\n", encoding="utf-8")
            (t / "ind.dsl").write_text(_IND_DSL, encoding="utf-8")
            for exe in (self.native, "py"):
                with self.subTest(exe=str(exe)):
                    p = self._run(exe, ["check", "--domain", "config_policy", spec], cwd=t)
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                    self.assertIn("[xiryu] Result: VERIFIED", p.stdout)
                    p = self._run(exe, ["check", "--domain", "./config_policy", spec], cwd=t)
                    self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                    self.assertIn("invalid TOML", p.stderr)
                    p = self._run(exe, ["check", "--domain", "workflow", str(t / "ind.dsl")], cwd=t)
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                    self.assertIn("[xiryu] Result: VERIFIED", p.stdout)
            import declarative_schema as ds

            old = os.getcwd()
            try:
                os.chdir(t)
                (t / "sql_migration").mkdir()
                (t / "sql_migration" / "domain.toml").write_text("x = = 1\n", encoding="utf-8")
                (t / "mylocal").mkdir()
                (t / "mylocal" / "domain.toml").write_text("x = 1\n", encoding="utf-8")
                self.assertEqual(ds.is_declarative_domain("config_policy"), ds.TEMPLATES_DIR / "config_policy.toml")
                self.assertEqual(ds.is_declarative_domain("workflow"), ds.TEMPLATES_DIR / "workflow.toml")
                self.assertIsNone(ds.is_declarative_domain("sql_migration"))  # the Python DSFL in domains/
                self.assertEqual(ds.is_declarative_domain("./config_policy"), Path("./config_policy") / "domain.toml")
                self.assertEqual(ds.is_declarative_domain("mylocal"), Path("mylocal") / "domain.toml")  # unknown name: local
            finally:
                os.chdir(old)

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_signals_to_native_reach_the_delegated_child(self):
        """Issue #40: SIGTERM / SIGINT / SIGHUP sent to the native PID only are forwarded to the delegated
        `python3 xiryu-forge/delegate.py`; the child does not survive and the native process ends by the same signal
        (shell status 128+N)."""
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            home = t / "home"
            home.mkdir()
            (home / "xiryu-forge").mkdir()
            (home / "xiryu-forge/delegate.py").write_text(_BLOCKING_STUB, encoding="utf-8")
            pidfile = t / "child.pid"
            env = {**os.environ, "XIRYU_HOME": str(home), "XIRYU_PYTHON": sys.executable,
                   "XIRYU_STUB_PIDFILE": str(pidfile)}

            def default_dispositions():
                # Do not inherit the test runner's ignored signals (background job, nohup, CI wrappers).
                for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                    signal.signal(s, signal.SIG_DFL)

            def start(preexec=default_dispositions):
                pidfile.unlink(missing_ok=True)
                proc = subprocess.Popen([str(self.native), "test", "source", "-"], cwd=t, env=env,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        preexec_fn=preexec)
                deadline = time.monotonic() + 30
                while not (pidfile.is_file() and pidfile.read_text()):
                    self.assertIsNone(proc.poll(), "native exited before the stub started")
                    self.assertLess(time.monotonic(), deadline, "stub did not start")
                    time.sleep(0.02)
                return proc, int(pidfile.read_text())

            def alive(pid):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return False
                return True

            def gone_within(pid, seconds=5.0):
                deadline = time.monotonic() + seconds
                while alive(pid):
                    if time.monotonic() > deadline:
                        return False
                    time.sleep(0.02)
                return True

            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                with self.subTest(sig=sig.name):
                    proc, child = start()
                    try:
                        os.kill(proc.pid, sig)
                        code = proc.wait(timeout=30)
                        self.assertTrue(gone_within(child), f"delegated child {child} survived {sig.name}")
                        # The native process dies by the same signal (a shell shows 128+N), as it did
                        # before forwarding existed, so e.g. a shell loop still stops on Ctrl-C.
                        self.assertEqual(code, -sig, proc.stderr.read())
                    finally:
                        if alive(child):
                            os.kill(child, signal.SIGKILL)
                        proc.kill()
                        proc.wait()
                        for f in (proc.stdin, proc.stdout, proc.stderr):
                            f.close()

            # A child killed by a signal the native process did not receive: exit 128+N (README contract).
            proc, child = start()
            try:
                os.kill(child, signal.SIGTERM)
                self.assertEqual(proc.wait(timeout=30), 128 + signal.SIGTERM)
            finally:
                if alive(child):
                    os.kill(child, signal.SIGKILL)
                proc.kill()
                proc.wait()
                for f in (proc.stdin, proc.stdout, proc.stderr):
                    f.close()

            # Through a shell, `kill -TERM <native PID>` shows as 143.
            pidfile.unlink(missing_ok=True)
            sh = subprocess.Popen(
                # `<&3`: an async command's stdin would otherwise be /dev/null and the stub would not block.
                ["sh", "-c", f'exec 3<&0; "{self.native}" test source - <&3 >/dev/null 2>&1 & n=$!; '
                 f'while [ ! -s "{pidfile}" ]; do sleep 0.05; done; kill -TERM $n; wait $n; echo "status=$?"'],
                cwd=t, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                preexec_fn=default_dispositions,
            )
            try:
                sh.wait(timeout=60)  # not communicate(): it would close stdin and end the stub early
                out = sh.stdout.read()
                child_gone = gone_within(int(pidfile.read_text()))
            finally:
                if pidfile.is_file() and pidfile.read_text() and alive(int(pidfile.read_text())):
                    os.kill(int(pidfile.read_text()), signal.SIGKILL)
                sh.kill()
                sh.wait()
                for f in (sh.stdin, sh.stdout, sh.stderr):
                    f.close()
            self.assertIn("status=143", out)
            self.assertTrue(child_gone)

            # A signal the caller ignores (SIGHUP under `nohup`) stays ignored for both processes.
            def ignore_hup():
                default_dispositions()
                signal.signal(signal.SIGHUP, signal.SIG_IGN)

            proc, child = start(preexec=ignore_hup)
            try:
                os.kill(proc.pid, signal.SIGHUP)
                time.sleep(0.3)
                self.assertIsNone(proc.poll())
                self.assertTrue(alive(child))
                proc.stdin.close()  # EOF: the stub exits 0 and the native binary passes that through
                self.assertEqual(proc.wait(timeout=30), 0)
            finally:
                if alive(child):
                    os.kill(child, signal.SIGKILL)
                proc.kill()
                proc.wait()
                proc.stdout.close()
                proc.stderr.close()

    def test_old_python_gets_a_clear_error(self):
        """xiryu-forge/delegate.py needs Python 3.11+ (`tomllib`); an older interpreter gets exit 2 and one message, not a traceback."""
        code = (
            "import runpy, sys; sys.version_info = (3, 10, 14, 'final', 0); sys.argv = ['xiryu-forge/delegate.py', '--version'];"
            f" runpy.run_path({str(REPO / 'xiryu-forge/delegate.py')!r}, run_name='__main__')"
        )
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("xiryu-forge/delegate.py needs Python 3.11+", p.stderr)
        self.assertNotIn("Traceback", p.stderr)


class CliCoverageValidatorTest(unittest.TestCase):
    """The validators reject drifted READMEs (fault injection without running the CLIs)."""

    @classmethod
    def setUpClass(cls):
        cls.en = README.read_text(encoding="utf-8")
        cls.ja = README_JA.read_text(encoding="utf-8")

    def test_flipped_mode_is_caught_by_probe_check(self):
        rows = coverage(self.en)
        self.assertEqual(rows["`trace refine`"], "native")
        self.assertEqual(rows["`test`"], "delegated")
        probe_map = probes(Path("/w"), ["llm"])
        native_obs = (0, "ok\n", "")
        observed = {c: native_obs for c, m in rows.items() if m == "native"}
        observed.update(
            {c: (STUB_EXIT, STUB_MARK + json.dumps(probe_map[c].delegated_argv or probe_map[c].argv) + "\n", STUB_ERR)
             for c, m in rows.items() if m == "delegated"}
        )
        self.assertEqual(probe_problems(rows, observed, probe_map), [])
        # Extra or dropped output on a delegated command is caught.
        code, out, err = observed["`test`"]
        self.assertEqual(len(probe_problems(rows, dict(observed, **{"`test`": (code, out + "noise\n", err)}), probe_map)), 1)
        self.assertEqual(len(probe_problems(rows, dict(observed, **{"`test`": (code, out, "")}), probe_map)), 1)
        flipped = dict(rows, **{"`test`": "native", "`domain init`": "delegated"})
        self.assertEqual(len(probe_problems(flipped, observed, probe_map)), 2)

    def test_usage_only_commands_do_not_run_in_xiryu_py(self):
        """`trace check` left xiryu.py in Issue #137 P4b: xiryu.py keeps its usage (for the delegated `xiryu trace`
        help and usage errors) but refuses to run it, and its row must stay native."""
        rows = coverage(self.en)
        probe_map = probes(Path("/w"), ["llm"])
        py_tree = xiryu_py_tree()
        self.assertTrue(PY_USAGE_ONLY <= py_tree, py_tree)
        self.assertEqual(delegation_problems(rows, probe_map, py_tree), [])
        flipped = dict(rows, **{"`trace check`": "delegated"})
        self.assertEqual(delegation_problems(flipped, probe_map, py_tree),
                         ["usage-only xiryu-forge/delegate.py subcommand 'trace check' is not a native row"])
        self.assertEqual(delegation_problems(rows, probe_map, py_tree | {"trace frob"}),
                         ["xiryu-forge/delegate.py subcommand 'trace frob' is the target of no delegated row"])
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "s.xry").write_text(_SPEC, encoding="utf-8")
            (Path(td) / "t.json").write_text('{"steps": [{"state": {"x": false}}]}', encoding="utf-8")
            p = run_cli("trace", "check", str(Path(td) / "s.xry"), str(Path(td) / "t.json"))
        self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
        self.assertEqual(p.stderr, "[xiryu] ERROR: `trace check` runs in the native xiryu binary (xiryu-forge-rs); "
                                   "xiryu-forge/delegate.py no longer runs it\n")
        self.assertIn("{check,refine,attest}", run_cli("trace", "--help").stdout)

    def test_missing_row_and_ja_drift_are_caught(self):
        tree = {base_command(c) for c in coverage(self.en)}
        dropped = self.en.replace("| `trace refine` | native |", "| `trace refinex` | native |", 1)
        self.assertNotEqual(dropped, self.en)
        self.assertTrue(coverage_problems(dropped, tree))
        self.assertTrue(ja_problems(dropped, self.ja))

    def test_wrong_exit_cell_is_caught(self):
        observed = {"trace refine": {"COVERAGE_INSUFFICIENT": 3}}
        self.assertEqual(exit_problems(self.en, observed), [])
        moved = self.en.replace("| `COVERAGE_INSUFFICIENT` | `REJECTED` | `INVALID_TRACE` |", "| | `COVERAGE_INSUFFICIENT` | `INVALID_TRACE` |", 1)
        self.assertNotEqual(moved, self.en)
        self.assertTrue(exit_problems(moved, observed))

    def test_demo_parser_reads_commands_and_codes(self):
        steps = demo_steps(self.en)
        self.assertEqual(
            [(s.argv[:3], s.exit_code) for s in steps],
            [
                (["check", "--domain", "cluster"], 1),
                (["check", "--domain", "cluster"], 0),
                (["check", "--domain", "cluster"], 0),
                (["domain", "extract", "terraform"], 0),
                (["check", "--domain", "config_policy"], 1),
            ],
        )


if __name__ == "__main__":
    unittest.main()
