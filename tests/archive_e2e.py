#!/usr/bin/env python3
"""End-to-end test of one xiryu release archive on its own (Issue #43).

Usage (run from a checkout; it supplies the README, data files and, with --home, the delegated half):

    python3 tests/archive_e2e.py dist/xiryu-<platform>.tar.gz [--home .] [--phases ABC]

The archive is verified (exact member set, `packaging/package_release.py verify`) and extracted into an
empty temporary directory outside any checkout. Then only the extracted binaries are run:

A. Archive only: no checkout, no Python on PATH, no XIRYU_* variable, no cadical on PATH.
   * The README 60-second demo (`<!-- readme-demo -->`) prints the README's stdout (elapsed times
     normalized) and exit codes (declarative DSFL templates `cluster` / `config_policy` and `domain
     extract terraform`); `-o` targets are deleted from the demo copy first, so they must be written.
   * Every **native** row of the README cli-coverage table runs natively with a pinned exit code and
     output (rows without a case in native_cases(): `<words> --help` must print native usage).
   * The **delegated** rows fail closed: exit 2, empty stdout, stderr naming the missing checkout
     (`domain list` with Python DSFLs falls back to the native listing, as the table says, and
     `domain new` (Python DSFL) is not run: see FAIL_CLOSED). Rows without an entry, e.g. ones a
     later change adds, are checked generically from their command words and listed as notes.
B. --home: a stub checkout whose xiryu.py records its argv, plus Python. tests/test_cli_coverage.py's
   probes run against the archive binary: every row is native or delegated exactly as documented, and
   a delegated run's argv, stdout, stderr and exit code pass through unchanged.
C. --home: a clean copy of the checkout's Python sources (xiryu.py, xiryu-forge/, domains/; no built
   binaries, as after `git clone`), plus Python. The delegated rows run for real on the archive's
   kernels and solver; exit codes 0 / 1 / 3 / 5 pass through, and deterministic runs print the
   same stdout (elapsed times normalized) and exit code as `python3 xiryu.py`. A delegated row without
   a real case: `<words> --help` must be delegated and print what `python3 xiryu.py <words> --help` does.

`--phases` is a non-empty subset of ABC (default ABC). `--emulated` (release.yml's darwin-x86_64 run under
Rosetta 2) runs the cheaper stand-ins of `EMULATED_SUBSTITUTES` in place of the full approval_flow gate of
phase C and prints that reduced coverage as a note.

Exit 0 when every check holds, otherwise 1 with one line per problem. Standard library only.
See docs/e2e-tests.en.md.
"""
from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO = TESTS_DIR.parent
for _p in (str(TESTS_DIR), str(REPO / "packaging")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import package_release as pkg  # noqa: E402
import test_cli_coverage as cov  # noqa: E402

NOT_NATIVE = "is not implemented in the native binary"
NO_CHECKOUT = "needs a xiryu repository checkout containing xiryu.py"
NO_CHECKOUT_DOMAIN = "no xiryu checkout found"
CADICAL_NAMES = ("cadical", "cadical.exe")
PYTHON_NAMES = ("python", "python3", "python.exe", "python3.exe", "py.exe")
SPEC_OK = "mode bmc\nsteps 1\nvar x\ninit not x\ntrans not next.x\nforbid x\n"
SPEC_BAD = "steps 0\nvar a\nforbid a\n"
TRACE_OK = '{"steps": [{"state": {"x": false}}, {"state": {"x": false}}]}\n'
TRACE_BAD = '{"steps": [{"state": {"x": true}}]}\n'
LLM_XRY = "```\n" + SPEC_OK + "```\n"
COMPOSE = "services:\n  web:\n    image: nginx\n"
SQL = "CREATE TABLE t (id INT PRIMARY KEY);\n"


@dataclass
class Case:
    argv: list[str]
    code: int
    out: tuple[str, ...] = ()  # substrings stdout must contain
    err: tuple[str, ...] = ()  # substrings stderr must contain
    stdin: str | None = None
    creates: str | None = None  # file (relative to the work dir) the run must write
    empty_stdout: bool = False
    compare: bool = False  # phase C: stdout and exit code must equal `python3 xiryu.py <argv>`
    # phase C: runs a Python DSFL gate; left out by --quick. Cold gate cache: about 10 s to over a minute natively
    # (host and gate dependent), 116-118 s per sql_migration gate under Rosetta 2 (docs/e2e-tests.en.md).
    heavy: bool = False
    # phase C with --emulated: run these cases in its place (EMULATED_SUBSTITUTES; listed in the notes)
    emulated: tuple["Case", ...] | None = None


def native_cases(llm) -> dict[str, list[Case]]:
    """Phase A cases per README cli-coverage row documented **native**. `llm(file)` is an LLM command
    line printing that file of the work dir (no Python)."""
    gate = "[domain] Declarative gate PASSED"
    return {
        "`check`": [
            Case(["check", "s.xry"], 0, ("[xiryu] Result: VERIFIED", "[xiryu] Scope: bounded: runs of <= 1 steps")),
            Case(["check", "v.xry"], 1, ("[xiryu] Result: VIOLATION",)),
            Case(["check", "--domain", "workflow", "w.dsl"], 1,
                 ("[xiryu] Result: VIOLATION", "Counterexample (confirmed in domain terms)")),
        ],
        "`meta`": [Case(["meta", "s.xry"], 0, ("[meta] Base spec: VERIFIED", "[meta] PASS (caught)"))],
        "`forge`": [
            Case(["forge", "req.md", "-o", "forged.xry", "--llm-cmd", llm("llm_xry.txt")], 0,
                 ("[forge] Wrote: forged.xry", "[xiryu] Result: VERIFIED"), creates="forged.xry"),
        ],
        "`prove`": [
            Case(["prove", "--equiv", "a and b", "b and a"], 0, ("VERIFIED (ALL THEOREMS QED)",)),
            Case(["prove", "--equiv", "a or b", "b and a"], 1, ("[xiryu-tt] Result: REJECTED", "Counterexample:")),
        ],
        "`refine`": [Case(["refine", "s.xry", "s.xry", "map.txt"], 0, ("REFINES",))],
        "`structure`": [Case(["structure", "s.xry"], 0, ("[structure] Result: PASS",))],
        "`domain list`": [Case(["domain", "list"], 0, ("workflow: READY (built-in declarative template",))],
        "`domain check`": [Case(["domain", "check", "workflow"], 0, (f"{gate}: workflow",))],
        "`domain verify`": [Case(["domain", "verify", "workflow", "w.dsl"], 1, ("[xiryu] Result: VIOLATION",))],
        "`domain new --declarative`": [
            Case(["domain", "new", "tdom", "req.md", "--declarative", "-o", "tdom.toml", "--llm-cmd",
                  llm("llm_toml.txt")], 0, ("[domain-forge] Wrote tdom.toml", gate), creates="tdom.toml"),
        ],
        "`domain init`": [
            Case(["domain", "init", "init.toml"], 0, ("[domain-init] Wrote starter declarative DSFL",),
                 creates="init.toml"),
            Case(["domain", "check", "init.toml"], 0, (gate,)),
        ],
        "`domain extract`": [
            Case(["domain", "extract", "auto", "-"], 0, ("var svc_web_present",), stdin=COMPOSE),
        ],
        "`domain sql-extract`": [Case(["domain", "sql-extract", "-"], 0, ("table t {",), stdin=SQL)],
    }


def _no_checkout(*argv: str) -> Case:
    return Case(list(argv), 2, err=(NOT_NATIVE, NO_CHECKOUT), empty_stdout=True)


def _unknown_domain(*argv: str) -> Case:
    return Case(list(argv), 2, err=(NO_CHECKOUT_DOMAIN, "XIRYU_HOME"), empty_stdout=True)


# Phase A: delegated rows without a checkout. A str value: not runnable archive-only, and why.
FAIL_CLOSED: dict[str, Case | str] = {
    "`check --domain <Python DSFL>`": _unknown_domain("check", "--domain", "sql_migration", "x.sqlm"),
    "`check --json` / `check --json-out`": _no_checkout("check", "--json", "s.xry"),
    "`structure --domain <Python DSFL>`": _unknown_domain("structure", "--domain", "approval_flow", "x.aflow"),
    "`trace check`": _no_checkout("trace", "check", "s.xry", "t_ok.json"),
    "`trace refine`": _no_checkout("trace", "refine", "s.xry", "obs.toml", "t_ok.json"),
    "`domain list` (checkout has Python DSFLs)": Case(["domain", "list"], 0, ("workflow: READY",)),
    "`domain check <Python DSFL>`": _unknown_domain("domain", "check", "sql_migration"),
    "`domain verify <Python DSFL>`": _unknown_domain("domain", "verify", "sql_migration", "x.sqlm"),
    "`domain new` (Python DSFL)": "needs two different LLM answers (translator bundle, then reference.py), "
    "which a non-Python canned LLM cannot give; its delegation is checked in phase B",
}

# Phase C: delegated rows for real (data files are copied from the checkout's examples/).
REAL_DELEGATED: dict[str, list[Case] | str] = {
    "`check --domain <Python DSFL>`": [
        Case(["check", "--domain", "sql_migration", "soft_delete_fk_unsafe.sqlm"], 1, ("[xiryu] Result: VIOLATION",),
             heavy=True),
    ],
    "`check --json` / `check --json-out`": [
        Case(["check", "--json", "v.xry"], 1, ('"schema":"xiryu-check/v1"', '"status":"VIOLATION"'), compare=True),
        Case(["check", "--json-out", "o.json", "s.xry"], 0, ("[xiryu] Result: VERIFIED",), creates="o.json",
             compare=True),
    ],
    "`structure --domain <Python DSFL>`": [
        Case(["structure", "--domain", "sql_migration", "--checks", "none", "soft_delete_fk_unsafe.sqlm"],
             0, ("(domain: sql_migration, 1-step DRAT TV: PASS)", "[structure] Result: PASS"), compare=True, heavy=True),
    ],
    "`trace check`": [
        Case(["trace", "check", "s.xry", "t_ok.json"], 0, ("CONFORMS",), compare=True),
        Case(["trace", "check", "--json", "s.xry", "t_bad.json"], 5, ('"status":"INVALID_TRACE"',), compare=True),
    ],
    "`trace refine`": [
        Case(["trace", "refine", "tr_approval.xry", "obs.toml", "self_approval.json"], 1, ("REFINEMENT_VIOLATED",),
             compare=True),
        Case(["trace", "refine", "--require-action-coverage", "tr_approval.xry", "obs.toml", "good.json"], 3,
             ("COVERAGE_INSUFFICIENT",), compare=True),
    ],
    "`domain list` (checkout has Python DSFLs)": [
        Case(["domain", "list"], 0, ("sql_migration", "approval_flow"), compare=True),
    ],
    "`domain check <Python DSFL>`": [
        Case(["domain", "check", "--count", "60", "--fresh-count", "30", "approval_flow"], 0, ("PASSED",), heavy=True,
             emulated=(
                 Case(["domain", "check", "--case", "2026:0", "approval_flow"], 0,
                      ("[domain] Case MATCH: approval_flow seed=2026 index=0 oracle=VERIFIED pipeline=VERIFIED",),
                      compare=True),
                 Case(["domain", "check", "--case", "2026:1", "approval_flow"], 0,
                      ("[domain] Case MATCH: approval_flow seed=2026 index=1 oracle=VIOLATION pipeline=VIOLATION",),
                      compare=True),
             )),
    ],
    "`domain verify <Python DSFL>`": [
        Case(["domain", "verify", "sql_migration", "soft_delete_fk_unsafe.sqlm"], 1, ("VIOLATION",), compare=True,
             heavy=True),
    ],
    "`domain new` (Python DSFL)": "writes domains/<name>/ and needs two LLM answers; phase B checks that the "
    "acceptance gate is delegated with its exit code",
}
# Why --emulated replaces the approval_flow gate (docs/e2e-tests.en.md, darwin-x86_64). That gate starts
# ~27,000 xiryu-kernel / cadical processes (counted on Linux); under Rosetta 2 on the arm64 macOS runner the
# run alone exceeded `_run`'s 600 s limit, while all of phase C takes 60-360 s on the native platforms.
# The stand-ins delegate the same command and run one generated program each (VERIFIED, VIOLATION) through
# translator, archive xiryu-kernel and cadical, compared with `python3 xiryu.py`. Not covered under
# emulation: the full approval_flow gate (90 generated programs, fault injection) on the x86_64 archive.
EMULATED_SUBSTITUTES = (
    "the full approval_flow gate (`domain check --count 60 --fresh-count 30 approval_flow`, ~27,000 kernel / "
    "solver processes) ran past the 600 s limit under Rosetta 2 in release.yml; the single-case runs "
    "`domain check --case 2026:0|2026:1 approval_flow` take its place, and the live gate still runs through "
    "`check --domain sql_migration`"
)
PHASE_C_DATA = {
    "examples/db/soft_delete_fk_unsafe.sqlm": "soft_delete_fk_unsafe.sqlm",
    "examples/refine/design.xry": "design.xry",
    "examples/refine/requirements.xry": "requirements.xry",
    "examples/refine/map.txt": "map.txt",
    "examples/poc_approval/approval.xry": "approval.xry",
    "examples/trace_refine/approval.xry": "tr_approval.xry",
    "examples/trace_refine/obs.toml": "obs.toml",
    "examples/trace_refine/good.json": "good.json",
    "examples/trace_refine/self_approval.json": "self_approval.json",
}


# --- environment ------------------------------------------------------------------------------------


def _env(*, python: bool, extra: dict[str, str] | None = None) -> dict[str, str]:
    """The caller's environment without XIRYU_* and without PATH dirs holding cadical (and Python).
    With Python, XIRYU_CACHE_DIR (the Python DSFL gate cache, not a tool location) is kept."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("XIRYU_") and k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    if python and os.environ.get("XIRYU_CACHE_DIR"):
        env["XIRYU_CACHE_DIR"] = os.environ["XIRYU_CACHE_DIR"]
    drop = CADICAL_NAMES + (() if python else PYTHON_NAMES)
    keep = [d for d in env.get("PATH", "").split(os.pathsep) if d and not any((Path(d) / n).exists() for n in drop)]
    env["PATH"] = os.pathsep.join(keep)
    env.update(extra or {})
    return env


def _win_quote(word: str) -> str:
    """One word for the native `--llm-cmd` splitter on Windows (`split_windows_cmd`): `"` and `'` open
    a quoted run (inside `"..."` a `'` is literal), and a backslash is literal unless it precedes `"`,
    so a word without `"` and not ending in a backslash survives inside double quotes."""
    if '"' in word or word.endswith("\\"):
        raise ValueError(f"cannot quote {word!r} for --llm-cmd")
    return f'"{word}"' if any(c.isspace() or c == "'" for c in word) else word


def _cat_cmd(path: Path) -> str:
    """An LLM command that prints `path`, ignoring the prompt on stdin, without Python. Quoted for the
    platform's `--llm-cmd` splitter (POSIX: shlex rules; Windows: `split_windows_cmd`)."""
    if os.name == "nt":
        comspec = os.environ.get("COMSPEC") or r"C:\Windows\System32\cmd.exe"
        return f"{_win_quote(comspec)} /c type {_win_quote(str(path))}"
    return f"{shlex.quote(shutil.which('cat') or '/bin/cat')} {shlex.quote(str(path))}"


def _run(exe: Path | list[str], argv: list[str], env: dict[str, str], cwd: Path, stdin: str | None = None):
    cmd = [str(exe)] if isinstance(exe, Path) else list(exe)
    return subprocess.run(cmd + argv, cwd=str(cwd), env=env, input=stdin, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=600)


def _clear(work: Path, case: Case) -> None:
    """No leftover of the file a case must write, so `creates` proves this run wrote it."""
    if case.creates:
        (work / case.creates).unlink(missing_ok=True)


def case_problems(label: str, case: Case, proc, work: Path) -> list[str]:
    where = f"{label} `xiryu {' '.join(case.argv)}`"
    probs = []
    if proc.returncode != case.code:
        probs.append(f"{where}: exit {proc.returncode}, want {case.code}")
    probs += [f"{where}: stdout lacks {s!r}" for s in case.out if s not in proc.stdout]
    probs += [f"{where}: stderr lacks {s!r}" for s in case.err if s not in proc.stderr]
    if case.empty_stdout and proc.stdout:
        probs.append(f"{where}: stdout should be empty")
    if case.creates and not (work / case.creates).is_file():
        probs.append(f"{where}: did not write {case.creates}")
    if probs:
        probs[-1] += f"\n--- stdout\n{proc.stdout}--- stderr\n{proc.stderr}"
    return probs


def plan_rows(rows: dict[str, str], explicit: dict, mode: str, what: str, notes: list[str]) -> tuple[list[str], list[str]]:
    """README rows of `mode` with an explicit entry, and those without one (checked generically).
    Rows added by later changes need no edit here: they get the generic check, listed in `notes`.
    Explicit entries for rows the README no longer has in `mode` are listed in `notes` too."""
    want = [c for c, m in rows.items() if m == mode]
    generic = [c for c in want if c not in explicit]
    if generic:
        notes.append(f"{what}: generic check for {mode} rows without an explicit case: {generic}")
    unused = sorted(set(explicit) - set(want))
    if unused:
        notes.append(f"{what}: explicit entries for rows not {mode} in the README (unused): {unused}")
    return [c for c in want if c in explicit], generic


def row_words(cell: str) -> list[str]:
    """Command words of a coverage row (`trace attest` -> ["trace", "attest"]); [] if none."""
    words = cov.base_command(cell).split()
    return words if all(w.replace("-", "").isalnum() for w in words) else []


def generic_native(label: str, words: list[str], proc) -> list[str]:
    """A native row without a case: `<words> --help` runs natively (no Python here) and prints usage."""
    where = f"{label} `xiryu {' '.join(words)} --help` (generic)"
    usage = f"usage: xiryu {' '.join(words)}"
    if not words:
        return [f"{label}: no command words in the row"]
    if proc.returncode != 0 or not proc.stdout.startswith(usage) or NOT_NATIVE in proc.stderr:
        return [f"{where}: exit {proc.returncode}, want 0 and stdout starting {usage!r}\n"
                f"--- stdout\n{proc.stdout}--- stderr\n{proc.stderr}"]
    return []


def generic_fail_closed(words: list[str]) -> Case:
    """A delegated row without a case: the bare command fails closed naming the missing checkout."""
    return Case(words, 2, err=(NOT_NATIVE, NO_CHECKOUT), empty_stdout=True)


def _write_work(work: Path) -> None:
    work.mkdir(parents=True, exist_ok=True)
    for name, text in (("s.xry", SPEC_OK), ("map.txt", "x := x\n"), ("v.xry", SPEC_BAD), ("w.dsl", cov._DSL), ("t_ok.json", TRACE_OK),
                       ("t_bad.json", TRACE_BAD), ("req.md", "# Requirements\nA door opens and closes.\n"),
                       ("llm_xry.txt", LLM_XRY)):
        (work / name).write_text(text, encoding="utf-8")
    shutil.copyfile(REPO / "xiryu-forge" / "declarative_templates" / "workflow.toml", work / "llm_toml.txt")


# --- phases -----------------------------------------------------------------------------------------


def phase_a(dist: Path, exe: str, root: Path, readme: str, notes: list[str]) -> list[str]:
    xiryu = dist / f"xiryu{exe}"
    env = _env(python=False)
    probs = []
    for name in PYTHON_NAMES + CADICAL_NAMES:
        if shutil.which(name, path=env["PATH"]):
            probs.append(f"phase A: {name} still on PATH ({shutil.which(name, path=env['PATH'])})")
    # Demo: README stdout and exit codes, run in a copy of examples/infra.
    demo = root / "demo"
    shutil.copytree(REPO / "examples" / "infra", demo / "examples" / "infra")
    steps = cov.demo_steps(readme)
    # The copy holds the committed outputs; remove every `-o` target so a step that only claims to
    # write one is caught (by the later steps that read it and by the comparison below).
    for st in steps:
        for i, a in enumerate(st.argv[:-1]):
            if a == "-o":
                (demo / st.argv[i + 1]).unlink(missing_ok=True)
    if len(steps) < 4:
        probs.append(f"phase A: README demo has {len(steps)} steps, want >= 4")
    probs += [f"phase A demo: {p}" for p in cov.demo_problems(steps, lambda argv: _run(xiryu, argv, env, demo))]
    rel = "examples/infra/tf_split_sg_extracted.dsl"
    if not (demo / rel).is_file():
        probs.append(f"phase A demo: `domain extract` did not write {rel}")
    elif (demo / rel).read_text(encoding="utf-8") != (REPO / rel).read_text(encoding="utf-8"):
        probs.append(f"phase A demo: `domain extract` wrote a {rel} that differs from the committed one")

    work = root / "work a"  # a space in the path exercises the quoting of the `--llm-cmd` lines
    _write_work(work)
    rows = cov.coverage(readme)
    cases = native_cases(lambda f: _cat_cmd(work / f))
    bad = [c for c, m in rows.items() if m not in ("native", "delegated")]
    probs += [f"phase A: README row {c}: mode is neither native nor delegated" for c in bad]
    explicit, generic = plan_rows(rows, cases, "native", "phase A native", notes)
    for label in explicit:
        for case in cases[label]:
            _clear(work, case)
            p = _run(xiryu, case.argv, env, work, case.stdin)
            probs += case_problems(f"phase A native {label}", case, p, work)
            if NOT_NATIVE in p.stderr or cov.STUB_MARK in p.stdout:
                probs.append(f"phase A native {label}: was delegated")
    for label in generic:
        words = row_words(label)
        probs += generic_native(f"phase A native {label}", words, _run(xiryu, [*words, "--help"], env, work))
    explicit, generic = plan_rows(rows, FAIL_CLOSED, "delegated", "phase A fail-closed", notes)
    for label in explicit:
        case = FAIL_CLOSED[label]
        if isinstance(case, Case):
            probs += case_problems(f"phase A fail-closed {label}", case, _run(xiryu, case.argv, env, work), work)
    for label in generic:
        words = row_words(label)
        if not words:
            probs.append(f"phase A fail-closed {label}: no command words in the row")
            continue
        case = generic_fail_closed(words)
        probs += case_problems(f"phase A fail-closed {label} (generic)", case, _run(xiryu, case.argv, env, work), work)
    return probs


def phase_b(dist: Path, exe: str, root: Path, readme: str) -> list[str]:
    """tests/test_cli_coverage.py's probes, with the archive binary and its sibling kernels / solver."""
    work = root / "work_b"
    work.mkdir()
    (work / "s.xry").write_text(cov._SPEC, encoding="utf-8")
    (work / "map.txt").write_text("x := x\n", encoding="utf-8")
    (work / "w.dsl").write_text(cov._DSL, encoding="utf-8")
    (work / "req.md").write_text("# Requirements\nA door opens and closes.\n", encoding="utf-8")
    (work / "llm.py").write_text(cov._FAKE_LLM, encoding="utf-8")
    homes = {"plain": root / "home_plain", "py": root / "home_py"}
    for h in homes.values():
        h.mkdir()
        (h / "xiryu.py").write_text(cov._STUB, encoding="utf-8")
    (homes["py"] / "domains" / "pyfake").mkdir(parents=True)
    probe_map = cov.probes(work, [sys.executable, str(work / "llm.py")])
    probe_map["`domain new --declarative`"].argv[-1] += f" {REPO / 'xiryu-forge' / 'declarative_templates' / 'workflow.toml'}"
    observed = {}
    for cell, pr in probe_map.items():
        env = _env(python=True, extra={"XIRYU_HOME": str(homes[pr.home]), "XIRYU_PYTHON": sys.executable})
        p = _run(dist / f"xiryu{exe}", pr.argv, env, work, pr.stdin)
        observed[cell] = (p.returncode, p.stdout, p.stderr)
    return [f"phase B: {p}" for p in cov.probe_problems(cov.coverage(readme), observed, probe_map)]


def phase_c(dist: Path, exe: str, root: Path, readme: str, home: Path, notes: list[str],
            quick: bool = False, emulated: bool = False, log=None) -> list[str]:
    clean = root / "checkout"
    clean.mkdir()
    shutil.copy2(home / "xiryu.py", clean / "xiryu.py")
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "target", ".pytest_cache")
    for d in ("xiryu-forge", "domains"):
        shutil.copytree(home / d, clean / d, ignore=ignore)
    work = root / "work_c"
    _write_work(work)
    for src, dst in PHASE_C_DATA.items():
        shutil.copyfile(home / src, work / dst)
    probs: list[str] = []
    explicit, generic = plan_rows(cov.coverage(readme), REAL_DELEGATED, "delegated", "phase C", notes)
    env = _env(python=True, extra={"XIRYU_HOME": str(clean), "XIRYU_PYTHON": sys.executable})
    ref_env = dict(env, XIRYU_KERNEL=str(dist / f"xiryu-kernel{exe}"), XIRYU_TT=str(dist / f"xiryu-tt{exe}"),
                   XIRYU_CADICAL=str(dist / f"cadical{exe}"))
    # Retain the real archive-vs-Python comparison after these commands moved to phase A.
    parity = {
        "`refine`": [Case(["refine", "design.xry", "requirements.xry", "map.txt"], 0, ("REFINES",), compare=True)],
        "`structure`": [Case(["structure", "approval.xry"], 0, ("[structure] Result: PASS",), compare=True)],
    }
    for label in [*explicit, *parity]:
        lst = parity[label] if label in parity else REAL_DELEGATED[label]
        if isinstance(lst, str):
            continue
        todo: list[Case] = []
        for case in lst:
            if emulated and case.emulated:
                notes.append(f"phase C: reduced coverage (--emulated): `xiryu {' '.join(case.argv)}` not run; "
                             f"ran {['xiryu ' + ' '.join(c.argv) for c in case.emulated]} instead: "
                             f"{EMULATED_SUBSTITUTES}")
                todo += case.emulated
            else:
                todo.append(case)
        for case in todo:
            if quick and case.heavy:
                continue
            _clear(work, case)
            t0 = time.monotonic()
            p = _run(dist / f"xiryu{exe}", case.argv, env, work, case.stdin)
            if log:
                log(f"[archive-e2e] phase C run `xiryu {' '.join(case.argv)}`: exit {p.returncode} "
                    f"({time.monotonic() - t0:.1f}s)")
            probs += case_problems(f"phase C {label}", case, p, work)
            if case.compare:
                r = _run([sys.executable, str(clean / "xiryu.py")], case.argv, ref_env, work, case.stdin)
                if (p.returncode, cov._norm(p.stdout)) != (r.returncode, cov._norm(r.stdout)):
                    probs.append(f"phase C {label} `{' '.join(case.argv)}`: archive gave exit {p.returncode}, "
                                 f"xiryu.py exit {r.returncode}\n--- archive\n{p.stdout}--- xiryu.py\n{r.stdout}")
    # A delegated row without a real case: `<words> --help` is delegated and prints exactly what
    # xiryu.py prints for it (exit 0, an argparse usage line), so the command exists in xiryu.py.
    for label in generic:
        words = row_words(label)
        if not words:
            probs.append(f"phase C {label}: no command words in the row")
            continue
        argv = [*words, "--help"]
        p = _run(dist / f"xiryu{exe}", argv, env, work)
        r = _run([sys.executable, str(clean / "xiryu.py")], argv, ref_env, work)
        if (p.returncode, r.returncode) != (0, 0) or p.stdout != r.stdout or "usage:" not in p.stdout:
            probs.append(f"phase C {label} `xiryu {' '.join(argv)}` (generic): archive exit {p.returncode}, "
                         f"xiryu.py exit {r.returncode}, want both 0 with the same usage text\n--- archive\n"
                         f"{p.stdout}{p.stderr}--- xiryu.py\n{r.stdout}{r.stderr}")
    return probs


def _inside_checkout(path: Path) -> Path | None:
    for anc in (path, *path.parents):
        if (anc / "xiryu.py").is_file():
            return anc
    return None


def run_e2e(archive: Path, home: Path | None = None, phases: str = "ABC", readme: str | None = None,
            log=None, quick: bool = False, notes: list[str] | None = None, emulated: bool = False) -> list[str]:
    """All problems found (empty = the archive passed). `phases`: a non-empty subset of "ABC".
    `readme` overrides README.md (fault injection); `quick` leaves out the phase C cases that run a
    live Python DSFL gate (the --fast suite does); `emulated` runs the `Case.emulated` stand-ins in
    place of their case (release.yml's Rosetta 2 run) and lists that in `notes`."""
    if not phases or set(phases) - set("ABC"):
        raise ValueError(f"phases must be a non-empty subset of ABC, got {phases!r}")
    archive = archive.resolve()
    try:
        plat = pkg.platform_of_archive(archive.name)
        pkg.verify(archive, plat)
    except pkg.PackagingError as e:
        return [f"archive: {e}"]
    exe = ".exe" if pkg.is_windows(plat) else ""
    text = readme if readme is not None else (REPO / "README.md").read_text(encoding="utf-8")
    probs: list[str] = []
    with tempfile.TemporaryDirectory(prefix="xiryu-archive-e2e-") as td:
        root = Path(td).resolve()
        dist = root / "dist"
        dist.mkdir()
        pkg._extract(archive, dist)
        found = _inside_checkout(dist)
        if found:
            return [f"archive extracted below a checkout ({found}); set TMPDIR outside any xiryu checkout"]
        notes = [] if notes is None else notes
        todo = [("A", lambda: phase_a(dist, exe, root, text, notes))]
        if home is not None:
            todo += [("B", lambda: phase_b(dist, exe, root, text)),
                     ("C", lambda: phase_c(dist, exe, root, text, home.resolve(), notes, quick, emulated, log))]
        elif set(phases) - {"A"}:
            probs.append("phases B and C need --home (a xiryu checkout)")
        for name, fn in todo:
            if name not in phases:
                continue
            t0 = time.monotonic()
            seen = len(notes)
            got = fn()
            if log:
                for n in notes[seen:]:
                    log(f"[archive-e2e] note: {n}")
                log(f"[archive-e2e] phase {name}: {'ok' if not got else f'{len(got)} problem(s)'} "
                    f"({time.monotonic() - t0:.1f}s)")
            probs += got
    return probs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("archive", type=Path)
    ap.add_argument("--home", type=Path, help="xiryu checkout for phases B and C (delegated commands)")
    ap.add_argument("--phases", default="ABC")
    ap.add_argument("--quick", action="store_true", help="leave out the live Python DSFL gate runs of phase C")
    ap.add_argument("--emulated", action="store_true",
                    help="the archive runs under emulation (Rosetta 2): phase C runs the cheaper stand-ins of "
                    "the full approval_flow gate and prints that reduced coverage as a note")
    args = ap.parse_args(argv)
    if not args.phases or set(args.phases) - set("ABC"):
        ap.error(f"--phases must be a non-empty subset of ABC, got {args.phases!r}")
    probs = run_e2e(args.archive, args.home, args.phases, log=lambda m: print(m, flush=True), quick=args.quick,
                    emulated=args.emulated)
    for p in probs:
        print(f"[archive-e2e] PROBLEM: {p}", file=sys.stderr)
    if not probs:
        print(f"[archive-e2e] OK: {args.archive.name}")
    return 1 if probs else 0


if __name__ == "__main__":
    sys.exit(main())
