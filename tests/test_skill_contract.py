"""CI check (Issue #26): the "Agent quick contract" in skills/xiryu/SKILL.md matches the implementation.

Checked between `<!-- skill-contract:begin -->` and `<!-- skill-contract:end -->`:
* the exit-code table against `runner.CHECK_EXIT_CODES` and live `check` / `trace check` runs
  (the `check --domain` column: the same plus `DOMAIN MISMATCH` at exit 2, Issue #36; the `guard` column
  against `guard.RESULT_LABELS`);
* the documented JSON schema names and key lists against real `--json` output (core, `--domain`, `guard`);
* every flag in the command table against the CLI parsers (`--help`);
* every ```bash block with `# expect-exit:` / `# expect-stdout:` / `# expect-json:` markers is executed.
Validators return problem lists, so a fault-injected SKILL.md is shown to be rejected.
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
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, requires_cadical, requires_kernel, run_cli

FORGE_DIR = REPO / "xiryu-forge"
if str(FORGE_DIR) not in sys.path:
    sys.path.insert(0, str(FORGE_DIR))

import agent_output
import guard
import runner
import trace_check

SKILL = REPO / "skills" / "xiryu" / "SKILL.md"
BEGIN, END = "<!-- skill-contract:begin -->", "<!-- skill-contract:end -->"


def contract_block(text: str) -> str:
    if text.count(BEGIN) != 1 or text.count(END) != 1:
        raise AssertionError("SKILL.md must contain exactly one skill-contract block")
    return text.split(BEGIN, 1)[1].split(END, 1)[0]


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def parse_exit_table(block: str) -> dict[str, dict[int, set[str]]]:
    """{"check": {exit: {statuses}}, "trace check": {...}} from the `| Exit | ... |` table."""
    lines = block.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("| Exit |"))
    cols = [c.strip("`") for c in _cells(lines[start])[1:]]
    out: dict[str, dict[int, set[str]]] = {c: {} for c in cols}
    for ln in lines[start + 2 :]:
        if not ln.startswith("|"):
            break
        cells = _cells(ln)
        code = int(cells[0])
        for col, cell in zip(cols, cells[1:]):
            out[col][code] = set(re.findall(r"`([^`]+)`", cell))
    return out


def exit_table_problems(block: str, trace_observed: dict[str, int]) -> list[str]:
    problems = []
    table = parse_exit_table(block)
    want_check: dict[int, set[str]] = {}
    for status, code in runner.CHECK_EXIT_CODES.items():
        want_check.setdefault(code, set()).add(status)
    want_check.setdefault(2, set()).update({"SPEC ERROR", "ERROR"})
    got_check = {k: v for k, v in table.get("check", {}).items() if v}
    if got_check != want_check:
        problems.append(f"check exit table {got_check} != implementation {want_check}")
    want_domain = {k: set(v) for k, v in want_check.items()}
    want_domain[2].add("DOMAIN MISMATCH")
    got_domain = {k: v for k, v in table.get("check --domain", {}).items() if v}
    if got_domain != want_domain:
        problems.append(f"check --domain exit table {got_domain} != implementation {want_domain}")
    got_trace = {k: v for k, v in table.get("trace check", {}).items() if v}
    for status, code in trace_observed.items():
        if status not in got_trace.get(code, set()):
            problems.append(f"trace check: {status} exits {code} but the table says otherwise")
    documented = {s for v in got_trace.values() for s in v}
    for status in documented - set(trace_observed) - {"SPEC ERROR", "ANNOTATION ERROR", "ERROR"}:
        problems.append(f"trace check: documented status {status} never observed")
    if got_trace.get(2) != {"SPEC ERROR", "ANNOTATION ERROR", "ERROR"}:
        problems.append(f"trace check exit 2 row {got_trace.get(2)}")
    want_guard = {code: {label} for code, label in guard.RESULT_LABELS.items()}
    got_guard = {k: v for k, v in table.get("guard", {}).items() if v}
    if got_guard != want_guard:
        problems.append(f"guard exit table {got_guard} != implementation {want_guard}")
    return problems


def documented_check_keys(block: str, schema: str = agent_output.CHECK_SCHEMA) -> tuple[list[str], list[str]]:
    """Key lists of the first `top-level keys` / `every result has exactly the keys` after `(schema `NAME`)`."""
    anchor = block.find(f"(schema `{schema}`)")
    if anchor < 0:
        raise AssertionError(f"{schema} key lists not documented")
    tail = block[anchor:]
    top = re.search(r"top-level keys `([^`]+)`", tail)
    res = re.search(r"every result has exactly the keys `([^`]+)`", tail)
    if not top or not res:
        raise AssertionError(f"{schema} key lists not documented")
    split = lambda s: [k.strip() for k in s.split(",")]  # noqa: E731
    return split(top.group(1)), split(res.group(1))


def schema_problems(block: str, check_doc: dict, trace_doc: dict, domain_doc: dict, guard_doc: dict) -> list[str]:
    problems = []
    for name in (agent_output.CHECK_SCHEMA, agent_output.DOMAIN_CHECK_SCHEMA, trace_check.SCHEMA_VERSION,
                 guard.REPORT_SCHEMA):
        if f"`{name}`" not in block:
            problems.append(f"schema {name} not documented")
    if (
        check_doc.get("schema") != agent_output.CHECK_SCHEMA
        or trace_doc.get("schema") != trace_check.SCHEMA_VERSION
        or domain_doc.get("schema") != agent_output.DOMAIN_CHECK_SCHEMA
        or guard_doc.get("schema") != guard.REPORT_SCHEMA
    ):
        problems.append("runtime schema names differ from the module constants")
    for schema, doc in (
        (agent_output.CHECK_SCHEMA, check_doc),
        (agent_output.DOMAIN_CHECK_SCHEMA, domain_doc),
        (guard.REPORT_SCHEMA, guard_doc),
    ):
        try:
            top, res = documented_check_keys(block, schema)
        except AssertionError as e:
            problems.append(str(e))
            continue
        if list(doc) != top:
            problems.append(f"{schema} top-level keys {list(doc)} != documented {top}")
        for r in doc.get("results", []):
            if list(r) != res:
                problems.append(f"{schema} result keys {list(r)} != documented {res}")
    unit_keys = re.search(r"every unit has exactly the keys `([^`]+)`", block[block.find(f"(schema `{guard.REPORT_SCHEMA}`)"):])
    if not unit_keys:
        problems.append(f"{guard.REPORT_SCHEMA} unit keys not documented")
    else:
        documented = [k.strip() for k in unit_keys.group(1).split(",")]
        if not guard_doc.get("units"):
            problems.append(f"{guard.REPORT_SCHEMA}: the reference run reported no unit")
        for u in guard_doc.get("units", []):
            if list(u) != documented:
                problems.append(f"{guard.REPORT_SCHEMA} unit keys {list(u)} != documented {documented}")
    tail = re.search(r"both end with the keys `([^`]+)`", block)
    if not tail or list(trace_doc)[-2:] != [k.strip() for k in tail.group(1).split(",")]:
        problems.append(f"trace check JSON tail {list(trace_doc)[-2:]} != documented")
    return problems


def flag_problems(block: str, help_texts: dict[str, str]) -> list[str]:
    problems = []
    for ln in block.splitlines():
        m = re.match(r"^\| .*? \| `python3 \"\$XIRYU/xiryu.py\" (trace check|check|guard)([^`]*)`", ln)
        if not m:
            continue
        cmd, rest = m.groups()
        for flag in re.findall(r"--[a-z][a-z-]*", rest):
            if not re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", help_texts[cmd]):
                problems.append(f"`{cmd}` has no flag {flag}")
    return problems


def example_blocks(block: str) -> list[tuple[dict[str, str], str]]:
    out = []
    for body in re.findall(r"```bash\n(.*?)```", block, flags=re.S):
        marks = dict(re.findall(r"^# expect-([a-z]+): (.*)$", body, flags=re.M))
        out.append((marks, body))
    return out


def run_example(body: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "XIRYU": str(REPO)}
    return subprocess.run(
        ["bash", "-c", body.replace("python3 ", f'"{sys.executable}" ')],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
    )


def example_problems(marks: dict[str, str], proc: subprocess.CompletedProcess[str]) -> list[str]:
    problems = []
    if "exit" not in marks:
        return ["example block without `# expect-exit:`"]
    if proc.returncode != int(marks["exit"]):
        problems.append(f"exit {proc.returncode} != expected {marks['exit']}: {proc.stderr.strip()[:300]}")
    if "stdout" in marks and marks["stdout"] not in proc.stdout:
        problems.append(f"stdout lacks {marks['stdout']!r}: {proc.stdout[:400]!r}")
    if "json" in marks:
        try:
            doc = json.loads(proc.stdout)
        except ValueError:
            return problems + [f"stdout is not one JSON document: {proc.stdout[:200]!r}"]
        if doc.get("schema") != marks["json"] or proc.stdout.count("\n") != 1:
            problems.append(f"expected one compact {marks['json']} line, got {proc.stdout[:200]!r}")
    return problems


_MINI = "mode bmc\nsteps 2\nvar a\ninit not a\naction set: not a => next.a\naction idle: true => true\nforbid a\n"
_MINI_DSL = "mode bmc\nhorizon 2\nstates a, b\ninitial a\nroles u\ntransition go: a -> b by u\nforbid state == b\n"


def _observe_trace_check_codes(tmp: Path) -> dict[str, int]:
    spec = tmp / "mini.xry"
    spec.write_text(_MINI, encoding="utf-8")
    traces = {
        "CONFORMS": {"steps": [{"state": {"a": False}}, {"state": {"a": False}, "action": "idle"}]},
        "PROPERTY_VIOLATED": {"steps": [{"state": {"a": False}}, {"state": {"a": True}, "action": "set"}]},
        "INVALID_TRACE": {"steps": [{"state": {"a": True}}]},
    }
    seen = {}
    for status, tr in traces.items():
        p = tmp / f"{status}.json"
        p.write_text(json.dumps(tr), encoding="utf-8")
        proc = run_cli("trace", "check", "--json", str(spec), str(p))
        rep = json.loads(proc.stdout)
        assert rep["status"] == status, (status, rep)
        seen[status] = proc.returncode
    return seen


@requires_cadical
@requires_kernel
@unittest.skipUnless(shutil.which("bash"), "bash is needed to run the SKILL.md examples")
class SkillContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = SKILL.read_text(encoding="utf-8")
        cls.block = contract_block(cls.text)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.tmp_path = Path(cls.tmp.name)
        cls.trace_codes = _observe_trace_check_codes(cls.tmp_path)
        spec = cls.tmp_path / "mini.xry"
        cls.check_doc = json.loads(run_cli("check", "--json", str(spec)).stdout)
        dsl = cls.tmp_path / "mini.dsl"
        dsl.write_text(_MINI_DSL, encoding="utf-8")
        cls.domain_doc = json.loads(run_cli("check", "--json", "--domain", "workflow", str(dsl)).stdout)
        cls.guard_doc = json.loads(
            run_cli("guard", "--json", "compose", "examples/guard/compose_unsafe", "examples/guard/compose_safe").stdout
        )
        cls.trace_doc = json.loads(
            run_cli("trace", "check", "--json", str(spec), str(cls.tmp_path / "PROPERTY_VIOLATED.json")).stdout
        )
        cls.help = {
            "check": run_cli("check", "--help").stdout,
            "trace check": run_cli("trace", "check", "--help").stdout,
            "guard": run_cli("guard", "--help").stdout,
        }

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_exit_codes_match(self):
        self.assertEqual(self.trace_codes, {"CONFORMS": 0, "PROPERTY_VIOLATED": 1, "INVALID_TRACE": 5})
        self.assertEqual(exit_table_problems(self.block, self.trace_codes), [])

    def test_json_schemas_match(self):
        self.assertEqual(self.domain_doc["results"][0]["status"], "VIOLATION")
        self.assertEqual(schema_problems(self.block, self.check_doc, self.trace_doc, self.domain_doc, self.guard_doc), [])

    def test_command_flags_exist(self):
        self.assertEqual(flag_problems(self.block, self.help), [])

    def test_examples_run_as_documented(self):
        blocks = example_blocks(self.block)
        self.assertGreaterEqual(len(blocks), 3)
        for i, (marks, body) in enumerate(blocks):
            with self.subTest(example=i, body=body.strip().splitlines()[-1]):
                with tempfile.TemporaryDirectory() as td:
                    self.assertEqual(example_problems(marks, run_example(body, Path(td))), [])

    def test_fault_injected_skill_is_rejected(self):
        """Each validator must flag a SKILL.md that drifted from the implementation."""
        mutations = {
            "exit 5 moved to check": (
                self.block.replace("| 5 | - | - | `INVALID_TRACE` |", "| 5 | `INVALID_TRACE` | - | - |"),
                lambda b: exit_table_problems(b, self.trace_codes),
            ),
            "REJECTED documented as exit 3": (
                self.block.replace("| 4 | `REJECTED` | `REJECTED` | - |", "| 4 | - | `REJECTED` | - |").replace(
                    "| 3 | `INCONCLUSIVE` / `VACUOUS` | `INCONCLUSIVE` / `VACUOUS` | - |",
                    "| 3 | `INCONCLUSIVE` / `VACUOUS` / `REJECTED` | `INCONCLUSIVE` / `VACUOUS` | - |",
                ),
                lambda b: exit_table_problems(b, self.trace_codes),
            ),
            "renamed JSON key": (
                self.block.replace("unmodeled, trace, violated", "unmodelled, trace, violated"),
                lambda b: schema_problems(b, self.check_doc, self.trace_doc, self.domain_doc, self.guard_doc),
            ),
            "wrong schema version": (
                self.block.replace("`xiryu-check/v1`", "`xiryu-check/v2`"),
                lambda b: schema_problems(b, self.check_doc, self.trace_doc, self.domain_doc, self.guard_doc),
            ),
            "dropped domain JSON key": (
                self.block.replace("assurance, scope, unmodeled, witness", "scope, unmodeled, witness"),
                lambda b: schema_problems(b, self.check_doc, self.trace_doc, self.domain_doc, self.guard_doc),
            ),
            "DOMAIN MISMATCH documented as exit 3": (
                self.block.replace(
                    "`SPEC ERROR` / `ERROR` / `DOMAIN MISMATCH` |", "`SPEC ERROR` / `ERROR` |"
                ).replace(
                    "| 3 | `INCONCLUSIVE` / `VACUOUS` | `INCONCLUSIVE` / `VACUOUS` |",
                    "| 3 | `INCONCLUSIVE` / `VACUOUS` | `INCONCLUSIVE` / `VACUOUS` / `DOMAIN MISMATCH` |",
                ),
                lambda b: exit_table_problems(b, self.trace_codes),
            ),
            "guard REJECTED documented as exit 3": (
                self.block.replace("| - | `INCONCLUSIVE` |", "| - | `INCONCLUSIVE` / `REJECTED` |").replace(
                    "| - | `REJECTED` |", "| - | - |"
                ),
                lambda b: exit_table_problems(b, self.trace_codes),
            ),
            "dropped guard JSON result key": (
                self.block.replace("hint, location, waiver, expired_waiver", "hint, location, waiver"),
                lambda b: schema_problems(b, self.check_doc, self.trace_doc, self.domain_doc, self.guard_doc),
            ),
            "dropped guard JSON unit key": (
                self.block.replace("`unit, files, files_not_applicable, files_skipped, outcome, exit_code`", "`unit, files, outcome, exit_code`"),
                lambda b: schema_problems(b, self.check_doc, self.trace_doc, self.domain_doc, self.guard_doc),
            ),
            "nonexistent guard flag": (
                self.block.replace("guard [--json] [--json-out PATH]", "guard [--json] [--full-trace]"),
                lambda b: flag_problems(b, self.help),
            ),
            "nonexistent flag": (
                self.block.replace("check [--json] [--json-out PATH] [--full-trace]", "check [--json] [--compact] [--full-trace]"),
                lambda b: flag_problems(b, self.help),
            ),
        }
        for label, (mutated, validate) in mutations.items():
            with self.subTest(mutation=label):
                self.assertNotEqual(mutated, self.block, "mutation did not apply")
                self.assertNotEqual(validate(mutated), [], label)
        # A drifted example expectation is caught when the example runs.
        marks, body = example_blocks(self.block)[1]
        with tempfile.TemporaryDirectory() as td:
            proc = run_example(body, Path(td))
        self.assertNotEqual(example_problems({**marks, "exit": "3"}, proc), [])
        self.assertNotEqual(example_problems({**marks, "stdout": "unbounded: every reachable state"}, proc), [])


if __name__ == "__main__":
    unittest.main()
