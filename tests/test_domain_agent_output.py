"""Issue #36: the agent output contract of `check --domain` and the native `check --json` decision.

* domain Scope line: one `[xiryu] Scope: ...; unmodeled: ...` line per result, never more than the
  verdict and its assurance establish (bounded vs unbounded, translation-validated vs cross-check
  only, the shared mistake the evidence cannot catch, `not a proof` for every non-verdict);
* diff-compressed domain-terms witnesses (lossless), `--full-trace` = the pre-#36 rendering;
* compact `xiryu-domain-check/v1` JSON (`--json` / `--json-out`), deterministic up to timings;
* native `xiryu check --domain` human output byte-identical to `xiryu-forge/delegate.py` (timings normalized), and
  native `--json` parity and execution without Python.
"""
from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, requires_cadical, requires_kernel, result_line, run_cli

FORGE_DIR = REPO / "xiryu-forge"
if str(FORGE_DIR) not in sys.path:
    sys.path.insert(0, str(FORGE_DIR))

import agent_output as ao
import domain_engine

_EXE = ".exe" if sys.platform == "win32" else ""
ORDER_TOML = "examples/declarative/order_flow.toml"
DECL = {
    # name: (domain, spec, exit, status, scope fragments)
    "violation": (ORDER_TOML, "examples/declarative/order_unsafe.dsl", 1, "VIOLATION", ["one 1-step run from init"]),
    "lasso": (ORDER_TOML, "examples/declarative/order_starvation.dsl", 1, "VIOLATION", ["one fair 3-step lasso"]),
    "verified_bmc": (ORDER_TOML, "examples/declarative/order_safe.dsl", 0, "VERIFIED", ["<= 5 steps", "not a proof beyond 5 steps"]),
    "verified_ltlc": ("cluster", "examples/infra/rolling_deploy_safe.dsl", 0, "VERIFIED", ["unbounded", "completeness bound 8"]),
    "violation_3node": ("cluster", "examples/infra/rolling_deploy_unsafe.dsl", 1, "VIOLATION", ["one 2-step run from init"]),
}
TIMING = re.compile(r"in \d+\.\d+s")
EVIDENCE_WORDS = {
    "tv+reference": ["1-step translation validation", "evaluate() agrees"],
    "reference": ["cross-check only", "translation not validated"],
    "tv": ["only", "evaluate() did not run to completion"],
    "declarative_tv_explore": ["1-step translation validation", "explore() agrees"],
    "declarative_tv": ["only", "explore() skipped or over budget"],
}


def _norm(text: str) -> str:
    return TIMING.sub("in Xs", text)


def _native_xiryu() -> Path:
    for p in (
        REPO / "xiryu-forge-rs" / "target" / "release" / f"xiryu{_EXE}",
        REPO / "xiryu-forge-rs" / "target" / "debug" / f"xiryu{_EXE}",
    ):
        if p.is_file():
            return p
    raise AssertionError("native xiryu binary not built (Issue #137: the Rust implementation is required)")


def _run_native(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(_native_xiryu()), *args], cwd=REPO, capture_output=True, text=True, encoding="utf-8",
        timeout=300, env=env,
    )


def domain_scope_problems(status: str, mode: str, phase: str, assurance: str | None, scope: str, unmodeled: str) -> list[str]:
    """What a domain Scope line must say; returns the violations (empty = honest)."""
    problems = []
    verdict = status in ("VERIFIED", "VIOLATION") and assurance in EVIDENCE_WORDS and phase not in (
        "reference_budget", "explicit_budget", "bounded_ltl_beyond_bound")
    if not verdict:
        if not scope.startswith("not a proof"):
            problems.append(f"non-verdict {status}/{phase}/{assurance} without `not a proof`: {scope}")
        return problems
    if "evidence: " not in scope:
        problems.append(f"verdict without evidence: {scope}")
    for w in EVIDENCE_WORDS[assurance]:
        if w not in scope:
            problems.append(f"{assurance}: scope lacks {w!r}: {scope}")
    if "not modeled by the DSFL" not in unmodeled:
        problems.append(f"unmodeled lacks the DSFL boundary: {unmodeled}")
    if "mistake" not in unmodeled:
        problems.append(f"unmodeled lacks the shared mistake: {unmodeled}")
    if status == "VERIFIED" and mode in ("bmc", "ltl"):
        if not scope.startswith("bounded:") or "not a proof" not in scope:
            problems.append(f"bounded mode {mode} claims more: {scope}")
    if status == "VERIFIED" and mode in ("induction", "ltl_complete") and not scope.startswith("unbounded:"):
        problems.append(f"{mode} scope: {scope}")
    if status == "VIOLATION" and not scope.startswith("one "):
        problems.append(f"violation scope: {scope}")
    return problems


class DomainScopeContractTest(unittest.TestCase):
    CASES = [
        (status, mode, phase, assurance)
        for status in ("VERIFIED", "VIOLATION", "INCONCLUSIVE", "VACUOUS", "REJECTED")
        for mode in ("bmc", "induction", "ltl", "ltl_complete")
        for phase in ("", "inductive_step", "ltl_completeness", "fair_run", "reference_budget", "explicit_budget",
                      "bounded_ltl_beyond_bound")
        for assurance in (*EVIDENCE_WORDS, "none", None)
    ]

    def test_never_overclaims(self):
        for status, mode, phase, assurance in self.CASES:
            scope, unmodeled = ao.domain_scope_contract(status, mode, 4, phase, assurance, 3)
            with self.subTest(status=status, mode=mode, phase=phase, assurance=assurance):
                self.assertEqual(domain_scope_problems(status, mode, phase, assurance, scope, unmodeled), [])
                self.assertNotIn(";", unmodeled.replace("rule/assume", ""), "unmodeled must not split the line")

    def test_fault_injection_overclaim_is_caught(self):
        """An implementation that drops the qualifiers is rejected by the validator."""
        def overclaim(status, mode, steps, phase, assurance, trace_len=None):
            return ("unbounded: every reachable state", "nothing")

        def drop_evidence(status, mode, steps, phase, assurance, trace_len=None):
            scope, unmodeled = ao.scope_contract(status, mode, steps, phase, trace_len)
            return scope, unmodeled

        for fake in (overclaim, drop_evidence):
            with self.subTest(fake=fake.__name__), mock.patch.object(ao, "domain_scope_contract", fake):
                found = [
                    c for c in self.CASES
                    if domain_scope_problems(*c, *ao.domain_scope_contract(c[0], c[1], 4, c[2], c[3], 3))
                ]
                self.assertTrue(found, f"{fake.__name__} was not caught")
        with mock.patch.object(ao, "domain_scope_contract", overclaim):
            scope, unmodeled = ao.domain_scope_contract("INCONCLUSIVE", "bmc", 3, "reference_budget", "none")
        self.assertNotEqual(domain_scope_problems("INCONCLUSIVE", "bmc", "reference_budget", "none", scope, unmodeled), [])


def _random_witness(rng: random.Random) -> list[dict]:
    n = rng.randint(1, 6)
    fields = rng.sample(["state", "flags", "counters", "mig_pc", "errors", "true", "x"], rng.randint(1, 4))

    def value():
        return rng.choice([
            rng.randint(0, 3), rng.choice(["a", "b", "v1"]), rng.choice([True, False, None]),
            rng.sample(["p", "q", "r"], rng.randint(0, 2)), {"k": rng.choice(["none", "bob"])},
        ])

    loop = rng.choice([None, *range(n)]) if n > 1 else None
    out = []
    for i in range(n):
        step: dict = {"step": i}
        if i > 0:
            step["transition"] = rng.choice(["go", "back"])
            if rng.random() < 0.5:
                step["user"] = "bob"
            if rng.random() < 0.5:
                step["role"] = "mgr"
            if rng.random() < 0.3:
                step["action"] = f"mig[{i}]: op x -> y"
        if loop == i:
            step["loop_start"] = True
        for f in fields:
            step[f] = value() if (i == 0 or rng.random() < 0.4) else out[-1][f]
        if rng.random() < 0.05:  # a step with an extra field: not diffable, printed in full
            step["extra"] = 1
        out.append(step)
    return out


class WitnessDiffTest(unittest.TestCase):
    def test_full_trace_equals_pre_36_renderer(self):
        rng = random.Random(36)
        for i in range(300):
            w = _random_witness(rng)
            with self.subTest(i=i):
                self.assertEqual(
                    ao.format_domain_witness(w, "T:", full=True), domain_engine.format_reference_witness(w, "T:")
                )

    def test_diff_is_lossless_in_text_and_json(self):
        rng = random.Random(3636)
        diffed = 0
        for i in range(300):
            w = _random_witness(rng)
            with self.subTest(i=i):
                text = ao.format_domain_witness(w, "T:")
                if ao.witness_diffable(w):
                    diffed += 1
                    self.assertTrue(text.startswith("T: " + ao.DOMAIN_DIFF_LEGEND), text)
                else:
                    self.assertEqual(text, domain_engine.format_reference_witness(w, "T:"))
                for full in (False, True):
                    doc = ao.witness_json(w, "T:", full=full)
                    self.assertEqual(json.loads(ao.dumps_compact(doc)), doc)
                    self.assertEqual(ao.reconstruct_witness(doc), w)
        self.assertGreater(diffed, 100)

    def test_diff_shape(self):
        w = [
            {"step": 0, "state": "draft", "records": {"a": "none"}},
            {"step": 1, "transition": "submit", "user": "bob", "role": "r", "state": "submitted", "records": {"a": "none"}},
            {"step": 2, "transition": "noop", "state": "submitted", "records": {"a": "none"}},
        ]
        self.assertEqual(
            ao.format_domain_witness(w, "T:").splitlines()[1:],
            [
                "  Step 0: state=draft records={a=none}",
                "  Step 1: --submit by bob (r)--> state=submitted",
                "  Step 2: --noop--> (no change)",
            ],
        )
        sqlm = [{"step": 0, "pc": 0, "e": []}, {"step": 1, "action": "mig[0]: x", "pc": 1, "e": []}]
        self.assertEqual(ao.format_domain_witness(sqlm, "T:").splitlines()[2], "  Step 1: action=mig[0]: x pc=1")

    def test_fault_injection_dropped_change_is_caught(self):
        def drop_last(prev, cur):
            before = dict(prev)
            return [(k, s) for k, s in cur if before[k] != s][:-1]

        w = [{"step": 0, "a": 1, "b": 2}, {"step": 1, "transition": "t", "a": 2, "b": 3}]
        with mock.patch.object(ao, "_witness_shown", drop_last):
            with self.assertRaises(ao.DiffError):
                ao.format_domain_witness(w, "T:")
        bad = ao.witness_json(w, "T:", full=False)
        bad["changes"][0]["set"]["a"] = 1  # a "change" that changes nothing
        with self.assertRaises(ao.DiffError):
            ao.reconstruct_witness(bad)

    def test_change_with_equal_printed_value_is_printed_in_full(self):
        # review of #51: ["a", "b"] and ["a, b"] both print `{a, b}`; the diff form would say
        # `(no change)`. Such a witness must fall back to the full (pre-#36) rendering.
        w = [{"step": 0, "xs": ["a", "b"]}, {"step": 1, "transition": "t", "xs": ["a, b"]}]
        self.assertFalse(ao.witness_diffable(w))
        text = ao.format_domain_witness(w, "T:")
        self.assertEqual(text, domain_engine.format_reference_witness(w, "T:"))
        self.assertNotIn(ao.NO_CHANGE, text)

    def test_nested_type_change_is_kept_in_json(self):
        # review of #51: [True] == [1] in Python, so the change used to vanish from `changes[].set`.
        for before, after in (([True], [1]), ({"k": True}, {"k": 1}), ([1], [1.0])):
            w = [{"step": 0, "v": before}, {"step": 1, "transition": "t", "v": after}]
            with self.subTest(before=before, after=after):
                doc = ao.witness_json(w, "T:", full=False)
                self.assertEqual(doc["format"], "diff")
                self.assertIn("v", doc["changes"][0]["set"])
                rebuilt = ao.reconstruct_witness(json.loads(ao.dumps_compact(doc)))
                self.assertEqual(json.dumps(rebuilt), json.dumps(w))


DOMAIN_RESULT_KEYS = [
    "spec", "status", "exit_code", "mode", "steps", "phase", "detail", "assurance", "scope", "unmodeled",
    "witness", "translator_trace", "hint", "error",
]


def _compact(tc: unittest.TestCase, out: str) -> dict:
    tc.assertTrue(out.endswith("\n"))
    tc.assertEqual(out.count("\n"), 1, out)
    doc = json.loads(out)
    tc.assertEqual(out[:-1], ao.dumps_compact(doc))
    return doc


def _scope_lines(out: str) -> list[str]:
    return [ln for ln in out.splitlines() if ln.startswith("[xiryu] Scope: ")]


@requires_cadical
@requires_kernel
class DomainCliContractTest(unittest.TestCase):
    def test_scope_line_diff_and_full_trace_declarative(self):
        for name, (dom, spec, code, status, frags) in DECL.items():
            with self.subTest(spec=name):
                proc = run_cli("check", "--domain", dom, spec)
                self.assertEqual(proc.returncode, code, proc.stderr)
                lines = proc.stdout.splitlines()
                self.assertEqual(lines[0].split(":")[1].split()[0], status)
                self.assertTrue(lines[1].startswith("[xiryu] Assurance: declarative+tv+explore ("), lines[1])
                self.assertEqual(len(_scope_lines(proc.stdout)), 1)
                self.assertTrue(lines[-1].startswith("[xiryu] Scope: "), lines[-1])
                for f in frags:
                    self.assertIn(f, lines[-1])
                full = run_cli("check", "--domain", dom, "--full-trace", spec)
                self.assertEqual(full.returncode, code)
                doc = _compact(self, run_cli("check", "--json", "--full-trace", "--domain", dom, spec).stdout)
                (r,) = doc["results"]
                scope, unmodeled = lines[-1][len("[xiryu] Scope: "):].split("; unmodeled: ")
                self.assertEqual((r["scope"], r["unmodeled"]), (scope, unmodeled))
                self.assertEqual(
                    domain_scope_problems(status, r["mode"], r["phase"] or "", "declarative_tv_explore", scope, unmodeled), []
                )
                if r["witness"]:
                    old = domain_engine.format_reference_witness(r["witness"]["steps"], r["witness"]["title"])
                    self.assertIn(old + "\n", full.stdout)  # --full-trace = pre-#36 rendering
                    if len(r["witness"]["steps"]) > 1:
                        self.assertIn(ao.DOMAIN_DIFF_LEGEND, proc.stdout)
                        self.assertNotIn(old, proc.stdout)
                # Result / Assurance / Detail lines are the same with and without --full-trace.
                keep = lambda out: [ln for ln in _norm(out).splitlines() if ln.startswith(("[xiryu] Result", "[xiryu] Assurance", "[xiryu] Detail", "[xiryu] Scope"))]  # noqa: E731
                self.assertEqual(keep(proc.stdout), keep(full.stdout))

    def test_verbose_translator_trace_is_diffed(self):
        dom, spec, *_ = DECL["lasso"]
        out = run_cli("check", "--domain", dom, "-v", spec).stdout
        self.assertIn("Translator-level .xry trace (NOT independently confirmed): [diff:", out)
        out_full = run_cli("check", "--domain", dom, "-v", "--full-trace", spec).stdout
        self.assertIn("Translator-level .xry trace (NOT independently confirmed):\n", out_full)
        doc = _compact(self, run_cli("check", "--json", "-v", "--domain", dom, spec).stdout)
        tt = doc["results"][0]["translator_trace"]
        self.assertEqual((tt["format"], tt["loop_start"]), ("diff", 2))
        self.assertIsNone(_compact(self, run_cli("check", "--json", "--domain", dom, spec).stdout)["results"][0]["translator_trace"])

    def test_domain_json_schema_multi_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.dsl"
            bad.write_text("mode bogus\n", encoding="utf-8")
            specs = [DECL["violation"][1], DECL["verified_bmc"][1], str(bad), str(Path(tmp) / "missing.dsl")]
            proc = run_cli("check", "--json", "--domain", ORDER_TOML, *specs)
            doc = _compact(self, proc.stdout)
            self.assertEqual(list(doc), ["schema", "exit_code", "domain", "results"])
            self.assertEqual((doc["schema"], doc["domain"]), (ao.DOMAIN_CHECK_SCHEMA, ORDER_TOML))
            self.assertEqual(doc["exit_code"], proc.returncode)
            self.assertEqual(proc.returncode, 2)
            self.assertEqual([r["status"] for r in doc["results"]], ["VIOLATION", "VERIFIED", "SPEC ERROR", "ERROR"])
            for r in doc["results"]:
                self.assertEqual(list(r), DOMAIN_RESULT_KEYS)
            v, ok, se, err = doc["results"]
            self.assertEqual((v["assurance"], v["steps"], v["witness"]["format"]), ("declarative+tv+explore", 4, "diff"))
            self.assertEqual(ao.reconstruct_witness(v["witness"])[-1]["state"], "paid")
            self.assertTrue(v["hint"] and ok["hint"])
            for r in (se, err):
                self.assertEqual((r["exit_code"], r["assurance"]), (2, None))
                self.assertTrue(r["error"] and r["scope"].startswith("not a proof"))
            # Multi-spec --json: the error lines are only in the JSON (stdout stays one line).
            self.assertNotIn("[xiryu] SPEC ERROR", proc.stderr)
            # single spec: the plain CLI's stderr line is kept, stdout still carries the JSON
            one = run_cli("check", "--json", "--domain", ORDER_TOML, str(bad))
            self.assertEqual(one.returncode, 2)
            self.assertTrue(one.stderr.startswith("[xiryu] SPEC ERROR: "), one.stderr)
            self.assertEqual(_compact(self, one.stdout)["results"][0]["status"], "SPEC ERROR")

    def test_json_out_keeps_human_output_and_is_deterministic(self):
        dom, spec, *_ = DECL["violation_3node"]
        with tempfile.TemporaryDirectory() as tmp:
            plain = run_cli("check", "--domain", dom, spec)
            out = Path(tmp) / "sub" / "r.json"
            withj = run_cli("check", "--domain", dom, "--json-out", str(out), spec)
            self.assertEqual((_norm(withj.stdout), withj.returncode), (_norm(plain.stdout), plain.returncode))
            a = _compact(self, out.read_text(encoding="utf-8"))
            # Run to run: identical up to the solver timings in `detail`. (xiryu-forge/delegate.py re-executes itself
            # with PYTHONHASHSEED=0 in domain mode, so the hash seed is covered by the next test.)
            docs = [_norm(run_cli("check", "--json", "--domain", dom, spec).stdout) for _ in range(2)]
            self.assertEqual(len(set(docs)), 1, "domain --json differs between runs")
            self.assertEqual(_norm(ao.dumps_compact(a) + "\n"), docs[0])

    def test_record_is_independent_of_hash_seed(self):
        script = (
            "import sys; sys.path.insert(0, sys.argv[1]); import agent_output as ao, domain_engine as de\n"
            "w = [{'step': 0, 'b': 1, 'a': [1], 'z': {'k': 'x'}, 'm': True},"
            " {'step': 1, 'transition': 't', 'user': 'u', 'b': 2, 'a': [2], 'z': {'k': 'y'}, 'm': False}]\n"
            "tt = [{'p': True, 'q': 1, 'r': 'e1'}, {'p': False, 'q': 2, 'r': 'e2'}]\n"
            "res = de.DomainVerifyResult(status='VIOLATION', mode='bmc', phase='bmc', steps=3, detail='d',"
            " translator_trace=tt, reference_witness=w, witness_title='T:', assurance='tv+reference')\n"
            "print(ao.dumps_compact(ao.domain_check_document('dom', [ao.domain_result_record('s', res, full=False, verbose=True)])))\n"
        )
        outs = set()
        for seed in ("0", "1", "2", "7"):
            p = subprocess.run(
                [sys.executable, "-c", script, str(FORGE_DIR)], capture_output=True, text=True, encoding="utf-8",
                env={**os.environ, "PYTHONHASHSEED": seed}, timeout=60,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            outs.add(p.stdout)
        self.assertEqual(len(outs), 1, outs)
        doc = json.loads(outs.pop())
        self.assertEqual(list(doc["results"][0]["witness"]["changes"][0]["set"]), ["b", "a", "z", "m"])


@requires_cadical
@requires_kernel
class PythonDsflContractTest(unittest.TestCase):
    """Python DSFL (`approval_flow`): Scope line with its own evidence; `--json` keeps stdout pure."""

    def test_approval_flow_violation_and_safe(self):
        v = "domains/approval_flow/examples/sod_self_approval_violation.aflow"
        s = "domains/approval_flow/examples/purchase_safe.aflow"
        proc = run_cli("check", "--domain", "approval_flow", v)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("[xiryu] Assurance: translator+semantics+evaluate (", proc.stdout)
        (scope_line,) = _scope_lines(proc.stdout)
        self.assertTrue(proc.stdout.splitlines()[-1] == scope_line)
        self.assertIn(ao.DOMAIN_DIFF_LEGEND, proc.stdout)
        jp = run_cli("check", "--json", "--domain", "approval_flow", v, s)
        doc = _compact(self, jp.stdout)  # gate lines went to stderr, stdout is one JSON line
        self.assertEqual(jp.returncode, 1)
        r, ok = doc["results"]
        self.assertEqual((r["status"], r["assurance"], ok["status"]), ("VIOLATION", "translator+semantics+evaluate", "VERIFIED"))
        self.assertEqual(("; unmodeled: ".join((r["scope"], r["unmodeled"]))), scope_line[len("[xiryu] Scope: "):])
        for rec in (r, ok):
            self.assertEqual(
                domain_scope_problems(rec["status"], rec["mode"], rec["phase"] or "", "tv+reference", rec["scope"], rec["unmodeled"]), []
            )
            self.assertIsInstance(rec["steps"], int)
        self.assertTrue(ok["scope"].startswith(f"bounded: runs of <= {ok['steps']} steps"), ok["scope"])
        full = run_cli("check", "--domain", "approval_flow", "--full-trace", v).stdout
        old = domain_engine.format_reference_witness(
            ao.reconstruct_witness(r["witness"]), r["witness"]["title"]
        )
        self.assertIn(old + "\n", full)


@requires_cadical
@requires_kernel
class NativeDomainParityTest(unittest.TestCase):
    """Native `xiryu check --domain` (declarative, native code) vs `xiryu-forge/delegate.py` (timings normalized);
    native JSON also works without Python for declarative domains."""

    def test_human_output_parity(self):
        arg_sets = []
        for dom, spec, *_ in DECL.values():
            arg_sets += [["--domain", dom, spec], ["--domain", dom, "--full-trace", spec]]
        lasso_dom, lasso_spec, *_ = DECL["lasso"]
        arg_sets += [["--domain", lasso_dom, "-v", lasso_spec], ["--domain", lasso_dom, "-v", "--full-trace", lasso_spec]]
        arg_sets += [["--domain", ORDER_TOML, DECL["violation"][1], DECL["verified_bmc"][1]]]
        for args in arg_sets:
            with self.subTest(args=args):
                py = run_cli("check", *args)
                nat = _run_native(["check", *args])
                self.assertEqual(
                    (nat.returncode, _norm(nat.stdout), nat.stderr), (py.returncode, _norm(py.stdout), py.stderr)
                )
        dom, spec, *_ = DECL["violation"]
        py = run_cli("domain", "verify", dom, "--full-trace", spec)
        nat = _run_native(["domain", "verify", dom, "--full-trace", spec])
        self.assertEqual((nat.returncode, _norm(nat.stdout)), (py.returncode, _norm(py.stdout)))

    def test_native_json_is_identical(self):
        for args in (
            ["--json", "--domain", DECL["lasso"][0], DECL["lasso"][1]],
            ["--json", "-v", "--domain", ORDER_TOML, DECL["violation"][1], "missing.dsl"],
            ["--json", "--domain", ORDER_TOML, "missing.dsl"],
            ["--json", "--full-trace", "--domain", "cluster", DECL["violation_3node"][1]],
        ):
            with self.subTest(args=args):
                py = run_cli("check", *args)
                nat = _run_native(["check", *args])
                self.assertEqual((nat.returncode, _norm(nat.stdout)), (py.returncode, _norm(py.stdout)), nat.stderr)
                self.assertEqual(_compact(self, nat.stdout)["schema"], ao.DOMAIN_CHECK_SCHEMA)

    @unittest.skipIf(os.name == "nt", "the certificate-refusing kernel stub is a POSIX script")
    def test_rejected_passthrough_has_no_assurance_line(self):
        """Issue #75: a certificate the kernel refuses is passed through as REJECTED (exit 4) without an
        `[xiryu] Assurance:` line (docs/agent-output.en.md, SKILL.md) by both the native binary and xiryu-forge/delegate.py."""
        from helpers import KERNEL_BIN

        dom, spec = "cluster", DECL["verified_ltlc"][1]
        with tempfile.TemporaryDirectory() as td:
            kern = Path(td) / "refusing-kernel"
            # Refuses only large CNFs: the 1-step TV obligations of this spec are small (<= 50 variables), the
            # main ltl_complete check is large (> 200), so TV passes and the verdict's certificate is refused.
            kern.write_text(
                f"#!{sys.executable}\n"
                "import subprocess, sys\n"
                "if sys.argv[1:2] != ['-']:\n"
                f"    sys.exit(subprocess.run([{str(KERNEL_BIN)!r}, *sys.argv[1:]]).returncode)\n"
                "data = sys.stdin.buffer.read()\n"
                "header = next(l for l in data.splitlines() if l.startswith(b'p cnf')).split()\n"
                "if int(header[2]) > 150:\n"
                "    sys.stderr.write('c refused by the test kernel\\n')\n"
                "    sys.exit(1)\n"
                f"sys.exit(subprocess.run([{str(KERNEL_BIN)!r}, *sys.argv[1:]], input=data).returncode)\n",
                encoding="utf-8",
            )
            kern.chmod(0o755)
            env = {**os.environ, "XIRYU_KERNEL": str(kern)}
            py = run_cli("check", "--domain", dom, spec, env=env)
            nat = _run_native(["check", "--domain", dom, spec], env=env)
            self.assertEqual((py.returncode, result_line(py.stdout)), (4, "REJECTED"), py.stdout + py.stderr)
            self.assertNotIn("[xiryu] Assurance:", py.stdout)
            self.assertEqual((nat.returncode, nat.stdout, nat.stderr), (py.returncode, py.stdout, py.stderr))
            (r,) = _compact(self, run_cli("check", "--json", "--domain", dom, spec, env=env).stdout)["results"]
            self.assertEqual((r["status"], r["assurance"]), ("REJECTED", None))

            native = _run_native(["check", "--json", "--domain", dom, spec], env=env)
            self.assertEqual(native.returncode, 4, native.stderr)
            self.assertEqual(_compact(self, native.stdout)["results"], [r])

    def test_native_emit_error_is_a_json_result(self):
        with tempfile.TemporaryDirectory() as td:
            args = ["check", "--json", "--domain", ORDER_TOML, "--emit-xry", td, DECL["violation"][1]]
            py = run_cli(*args)
            native = _run_native(args)
            self.assertEqual((native.returncode, native.stdout, native.stderr), (2, py.stdout, py.stderr))
            self.assertIn("cannot write --emit-xry", _compact(self, native.stdout)["results"][0]["error"])

    def test_native_json_without_python(self):
        with tempfile.TemporaryDirectory() as empty:
            env = {k: v for k, v in os.environ.items() if k not in ("XIRYU_PYTHON",)}
            env["PATH"] = empty
            for args, schema in ((["check", "--json", "x.xry"], ao.CHECK_SCHEMA),
                                 (["check", "--json", "--domain", "workflow", "x.dsl"], ao.DOMAIN_CHECK_SCHEMA)):
                with self.subTest(args=args):
                    nat = _run_native(args, env=env)
                    self.assertEqual(nat.returncode, 2)
                    report = _compact(self, nat.stdout)
                    self.assertEqual(report["schema"], schema)
                    self.assertEqual(report["results"][0]["status"], "ERROR")
                    self.assertIn("cannot read", nat.stderr)
            nat = _run_native(["check", "--json", "--domain", "approval_flow", "x.aflow"], env=env)
            self.assertEqual(nat.returncode, 2)
            self.assertEqual(nat.stdout, "")
            self.assertIn("is not implemented in the native binary and runs through xiryu-forge/delegate.py", nat.stderr)
            self.assertIn("needs Python 3.11+", nat.stderr)


if __name__ == "__main__":
    unittest.main()
