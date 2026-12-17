"""Issue #26: agent-oriented `check` / `trace check` output contract.

* counterexample diff compression (default) vs `--full-trace`, lossless in both directions;
* the one-line `[xiryu] Scope: ...; unmodeled: ...` contract on every verdict;
* compact single-line versioned `--json` (`xiryu-check/v1`, `xiryu-trace-check/v1`);
* Python / native Rust byte parity of the human output.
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

from helpers import CLI, REPO, requires_cadical, requires_kernel, run_cli, run_xiryu

FORGE_DIR = REPO / "xiryu-forge"
if str(FORGE_DIR) not in sys.path:
    sys.path.insert(0, str(FORGE_DIR))

import agent_output as ao
import bmc_compiler as bc
import runner
import trace_check

_EXE = ".exe" if sys.platform == "win32" else ""

# 3-step safety violation touching bool (set and cleared), enum and int variables, with `#:` annotations.
MULTI_SPEC = """mode bmc
steps 4
enum st = idle | busy | done
var lock
var dirty
int n 0..3
init st == idle and not lock and not dirty and n == 0
#: id: R_1
#: label: "never done while dirty"
#: ref: REQ-7
forbid st == done and dirty
action take: st == idle => next.st == busy and next.lock and next.dirty == dirty and next.n == n + 1
action work: st == busy => next.st == busy and next.lock == lock and next.dirty and next.n == n
action finish: st == busy => next.st == done and not next.lock and next.dirty == dirty and next.n == n
"""
MULTI_FULL = [
    {"st": "idle", "lock": False, "dirty": False, "n": 0},
    {"st": "busy", "lock": True, "dirty": False, "n": 1},
    {"st": "busy", "lock": True, "dirty": True, "n": 1},
    {"st": "done", "lock": False, "dirty": True, "n": 1},
]
VERIFIED_BMC = "mode bmc\nsteps 2\nvar a\ninit not a\ntrans not next.a\nforbid a\n"
VERIFIED_IND = "mode induction\nsteps 1\nint c 0..3\ninit c == 0\naction step: c < 2 => next.c == c + 1\ninvariant c <= 2\n"
INCONCLUSIVE_IND = (  # only c == 0 is reachable; 1 -> 2 -> 3 is an unreachable CTI chain
    "mode induction\nsteps 1\nint c 0..3\ninit c == 0\naction stay: c == 0 => next.c == 0\n"
    "action up: c == 1 or c == 2 => next.c == c + 1\nforbid c == 3\n"
)
VACUOUS_BMC = "mode bmc\nsteps 1\nvar a\ninit a\nrule not a\nforbid a\n"
VERIFIED_LTL = "mode ltl\nsteps 2\nvar done\ninit not done\naction finish: not done => next.done\naction stay: done => next.done\nweak_fair finish\neventually done\n"
VERIFIED_LTLC = VERIFIED_LTL.replace("mode ltl\n", "mode ltl_complete\n")
VACUOUS_FAIR = "mode ltl\nsteps 2\nvar a\ninit not a\naction go: not a => next.a\neventually a\n"
INCOMPLETE_LTLC = (  # from the former test_encoder_differential: strong_fair grant at steps 3 is INCONCLUSIVE
    "mode ltl_complete\nsteps 3\nvar r\nvar g\ninit not r and not g\n"
    "action req_on:  not r and not g => next.r\naction req_off: r and not g => not next.r\n"
    "action grant:   r and not g => next.g\naction done:    g => true\nstrong_fair grant\neventually g\n"
)

SCOPE_RE = re.compile(r"^\[xiryu\] Scope: (.+); unmodeled: (.+)$")


def _native_xiryu() -> Path:
    for sub in ("release", "debug"):
        p = REPO / "xiryu-forge-rs" / "target" / sub / f"xiryu{_EXE}"
        if p.is_file() and os.access(p, os.X_OK):
            return p
    raise AssertionError("native xiryu binary not built (cd xiryu-forge-rs && cargo build --release)")


def _write(tmp: str, name: str, text: str) -> str:
    p = Path(tmp) / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def _scope_lines(stdout: str) -> list[tuple[str, str]]:
    return [m.groups() for m in (SCOPE_RE.match(ln) for ln in stdout.splitlines()) if m]


def assert_scope_honest(tc: unittest.TestCase, status: str, mode: str, phase: str, scope: str, unmodeled: str) -> None:
    """The scope contract must never overstate: bounded modes say so, non-verdicts say `not a proof`."""
    tc.assertTrue(scope and unmodeled, (scope, unmodeled))
    tc.assertNotIn("; unmodeled:", scope)
    if status in ("INCONCLUSIVE", "VACUOUS", "REJECTED", "ERROR", "SPEC ERROR"):
        tc.assertTrue(scope.startswith("not a proof"), scope)
    if status == "VERIFIED":
        if mode in ("bmc", "ltl"):
            tc.assertTrue(scope.startswith("bounded:"), scope)
            tc.assertIn("not a proof", scope)
            tc.assertIn("longer than", unmodeled)
        else:
            tc.assertTrue(scope.startswith("unbounded:"), scope)
        tc.assertIn("kernel-certified", scope)
        if mode in ("ltl", "ltl_complete"):
            tc.assertIn("deadlocking", unmodeled)  # finite runs are never liveness counterexamples
    else:
        tc.assertNotIn("unbounded", scope)
    if status == "VIOLATION":
        tc.assertIn("not kernel-checked", scope)
        tc.assertIn("implementation", unmodeled)
    tc.assertIn("not declared in the spec" if status in ("VERIFIED", "VIOLATION") else "", unmodeled)


def _random_trace(rng: random.Random, n_states: int) -> list[dict]:
    decls = [("b0", "bool"), ("e", "enum"), ("b1", "bool"), ("k", "int"), ("b2", "bool")]
    trace = []
    cur = {"b0": False, "e": "x", "b1": True, "k": 0, "b2": False}
    for _ in range(n_states):
        cur = dict(cur)
        for name, kind in decls:
            if rng.random() < 0.4:
                if kind == "bool":
                    cur[name] = not cur[name]
                elif kind == "enum":
                    cur[name] = rng.choice(["x", "y", "z"])
                else:
                    cur[name] = rng.choice([-2, -1, 0, 1, 2])
        trace.append(cur)
    return trace


class DiffCompressionUnitTest(unittest.TestCase):
    def _bodies(self, rendered: str) -> list[str]:
        step_re = re.compile(r"^\s*(?:\[LOOP START\]\s+)?Step \d+: (.*)$")
        return [m.group(1) for m in map(step_re.match, rendered.splitlines()[1:]) if m]

    def test_roundtrip_is_lossless_text_and_json(self):
        rng = random.Random(26)
        for case in range(300):
            trace = _random_trace(rng, rng.randint(1, 8))
            loop = rng.choice([None, 0]) if len(trace) > 1 else None
            with self.subTest(case=case):
                rendered = ao.format_trace(trace, loop, "Counterexample Trace:")
                bodies = self._bodies(rendered)
                self.assertEqual(len(bodies), len(trace))
                rebuilt = [dict(trace[0])]
                for body in bodies[1:]:
                    rebuilt.append(ao.apply_diff_body(rebuilt[-1], body))
                self.assertEqual(rebuilt, trace)
                self.assertEqual(bodies[0], ao.format_full_state(trace[0]))
                tj = ao.trace_json(trace, loop, "counterexample", full=False)
                self.assertEqual(ao.reconstruct_from_changes(tj["initial"], tj["changes"]), trace)
                self.assertEqual(ao.trace_json(trace, loop, "counterexample", full=True)["states"], trace)
                # --full-trace keeps the pre-#26 rendering byte for byte.
                full = ao.format_trace(trace, loop, "Counterexample Trace:", full=True)
                legacy = runner.format_trace(trace, loop, "Counterexample Trace:")
                self.assertEqual(full, legacy)

    def test_diff_lists_only_changes(self):
        rendered = ao.format_trace(MULTI_FULL, None, "Counterexample Trace:")
        self.assertEqual(
            rendered.splitlines(),
            [
                f"Counterexample Trace: {ao.DIFF_LEGEND}",
                "               Step 0: st==idle, n==0",
                "               Step 1: st==busy, lock, n==1",
                "               Step 2: dirty",
                "               Step 3: st==done, !lock",
            ],
        )
        stutter = [{"a": True}, {"a": True}]
        self.assertIn("Step 1: (no change)", ao.format_trace(stutter, None, "T:"))
        # a single-state trace is printed in full, without the legend
        self.assertEqual(ao.format_trace([{"a": False}], None, "T:"), "T:\n               Step 0: (none)")

    def test_fault_injection_lossy_renderer_is_caught(self):
        # A renderer that silently drops a change must not get past the self-check.
        def dropping(prev, cur):
            ch = ao.state_changes(prev, cur)
            ch.pop(next(iter(ch)), None) if len(ch) > 1 else None
            return ", ".join(ao._fmt_value(n, v) for n, v in ch.items()) or ao.NO_CHANGE

        with mock.patch.object(ao, "format_state_diff", dropping):
            with self.assertRaises(ao.DiffError):
                ao.format_trace(MULTI_FULL, None, "Counterexample Trace:")

        # ... and the CLI turns it into a one-line ERROR (exit 2), never a silently wrong trace.
        res = runner.VerifyResult(status="VIOLATION", mode="bmc", phase="bmc", trace=MULTI_FULL, steps=4)
        with mock.patch.object(ao, "format_state_diff", dropping):
            with self.assertRaises(runner.XiryuError):
                runner.print_check_result(res)

    def test_malformed_diff_bodies_are_rejected(self):
        prev = {"a": True, "e": "x", "k": 1}
        for body in ("a", "!e", "e==x", "k==1", "a, !a", "!zz", "zz==1", "", "!a,  e==y", "(none)"):
            with self.subTest(body=body), self.assertRaises((ao.DiffError, ValueError)):
                ao.apply_diff_body(prev, body)
        self.assertEqual(ao.apply_diff_body(prev, "!a, e==y, k==-1"), {"a": False, "e": "y", "k": -1})
        with self.assertRaises(ao.DiffError):
            ao.reconstruct_from_changes({"a": True}, [{"a": True}])
        with self.assertRaises(ao.DiffError):
            ao.reconstruct_from_changes({"a": True}, [{"b": True}])


class TraceCheckFromDiffCexTest(unittest.TestCase):
    """`trace check --from-cex` accepts the diff form with strict, spec-typed re-expansion."""

    def setUp(self):
        self.spec = bc.parse_spec(MULTI_SPEC)

    def _cex(self, trace, *, full: bool) -> str:
        return (
            "[xiryu] Result: VIOLATION\n"
            + ao.format_trace(trace, None, "Counterexample Trace:", full=full)
            + "\n[xiryu] Scope: x; unmodeled: y\n"
        )

    def test_diff_and_full_parse_to_identical_states(self):
        d = trace_check._parse_cex_trace(self._cex(MULTI_FULL, full=False), self.spec)
        f = trace_check._parse_cex_trace(self._cex(MULTI_FULL, full=True), self.spec)
        self.assertEqual(d, f)
        self.assertEqual([s for s, _ in d.steps], MULTI_FULL)

    def test_broken_diffs_are_rejected_or_invalid(self):
        good = self._cex(MULTI_FULL, full=False)
        rejected = {
            "no-op token": good.replace("Step 2: dirty", "Step 2: dirty, lock"),
            "duplicate": good.replace("Step 2: dirty", "Step 2: dirty, dirty"),
            "! on enum": good.replace("Step 2: dirty", "Step 2: !st"),
            "undeclared": good.replace("Step 2: dirty", "Step 2: ghost"),
            "bad enum": good.replace("Step 2: dirty", "Step 2: st==gone"),
            "(none) in diff step": good.replace("Step 2: dirty", "Step 2: (none)"),
            "two scope lines": good + "[xiryu] Scope: x; unmodeled: y\n",
        }
        for label, text in rejected.items():
            with self.subTest(label=label), self.assertRaises(runner.XiryuError):
                trace_check._parse_cex_trace(text, self.spec)
        # A dropped change still parses, but replaying it against the spec exposes it.
        dropped = good.replace("Step 3: st==done, !lock", "Step 3: st==done")
        rep = trace_check.check_trace(MULTI_SPEC, dropped, fmt="cex")
        self.assertEqual(rep["status"], "INVALID_TRACE", rep)
        rep_ok = trace_check.check_trace(MULTI_SPEC, good, fmt="cex")
        self.assertEqual(rep_ok["status"], "PROPERTY_VIOLATED", rep_ok)


class ScopeContractUnitTest(unittest.TestCase):
    def test_all_statuses_modes_and_phases_are_honest(self):
        cases = [
            ("VERIFIED", m, "", None) for m in ("bmc", "induction", "ltl", "ltl_complete")
        ] + [
            ("VIOLATION", m, "bmc", 4) for m in ("bmc", "induction", "ltl", "ltl_complete")
        ] + [
            ("INCONCLUSIVE", "induction", "inductive_step", 3),
            ("INCONCLUSIVE", "ltl_complete", "ltl_completeness", 3),
            ("VACUOUS", "bmc", "sanity", None),
            ("VACUOUS", "ltl", "fair_run", None),
            ("REJECTED", "bmc", "bmc", None),
            ("ERROR", None, "", None),
            ("SPEC ERROR", None, "", None),
        ]
        for status, mode, phase, tl in cases:
            with self.subTest(status=status, mode=mode, phase=phase):
                scope, unmodeled = ao.scope_contract(status, mode, 5, phase, tl)
                assert_scope_honest(self, status, mode or "", phase, scope, unmodeled)
                if status in ("VERIFIED", "INCONCLUSIVE") and mode in ("bmc", "ltl", "induction", "ltl_complete"):
                    self.assertTrue("5" in scope or "k=6" in scope, scope)

    def test_trace_scope_does_not_claim_a_run_without_init_check(self):
        # `init not a` makes every reachable state have a=false, so [a=true, a=true] is not a run
        # of the spec. With --no-check-init the scope must not say it is one.
        spec = "mode bmc\nsteps 1\nvar a\ninit not a\naction step: true => next.a == a\nforbid a\n"
        trace = json.dumps({"steps": [{"state": {"a": True}}, {"state": {"a": True}, "action": "step"}]})
        with tempfile.TemporaryDirectory() as tmp:
            sp, tp = _write(tmp, "s.xry", spec), _write(tmp, "t.json", trace)
            proc = run_xiryu("trace", "check", "--no-check-init", "--json", sp, tp)
            self.assertEqual(proc.returncode, 1, proc.stderr)
            doc = json.loads(proc.stdout)
            self.assertEqual((doc["status"], doc["check_init"]), ("PROPERTY_VIOLATED", False))
            self.assertNotIn("is a run of the spec", doc["scope"])
            self.assertIn("init and reachability not established", doc["scope"])
            self.assertIn("not a proof", doc["scope"])
            self.assertTrue(doc["unmodeled"].startswith("whether the first state satisfies init"), doc["unmodeled"])
            # Same trace with init checked is rejected outright (not a run of the spec).
            self.assertEqual(run_xiryu("trace", "check", "--json", sp, tp).returncode, 5)
        for status in ("CONFORMS", "PROPERTY_VIOLATED"):
            with self.subTest(status=status):
                checked, _ = ao.trace_scope_contract({"status": status, "steps": [1], "check_init": True})
                unchecked, unm = ao.trace_scope_contract({"status": status, "steps": [1], "check_init": False})
                self.assertNotIn("not established", checked)
                self.assertIn("init and reachability not established", unchecked)
                self.assertIn("whether the first state satisfies init", unm)

    def test_fault_injection_overclaiming_contract_is_caught(self):
        def overclaim(status, mode, steps, phase="", trace_len=None):
            return ("unbounded: every reachable state", "nothing")

        with mock.patch.object(ao, "scope_contract", overclaim):
            scope, unmodeled = ao.scope_contract("VERIFIED", "bmc", 3)
        with self.assertRaises(AssertionError):
            assert_scope_honest(self, "VERIFIED", "bmc", "", scope, unmodeled)
        with self.assertRaises(AssertionError):
            assert_scope_honest(self, "INCONCLUSIVE", "induction", "inductive_step", "no violation within 3 steps", "x")


@requires_cadical
@requires_kernel
class CheckCliContractTest(unittest.TestCase):
    """End-to-end: every verdict prints exactly one Scope line; diff default vs --full-trace."""

    SPECS = {
        "verified_bmc": (VERIFIED_BMC, "VERIFIED", "bmc", 0, ["<= 2 steps", "not a proof beyond 2 steps"]),
        "verified_ind": (VERIFIED_IND, "VERIFIED", "induction", 0, ["unbounded", "k=2"]),
        "verified_ltl": (VERIFIED_LTL, "VERIFIED", "ltl", 0, ["exactly 2 steps", "not a proof for longer lassos"]),
        "verified_ltlc": (VERIFIED_LTLC, "VERIFIED", "ltl_complete", 0, ["unbounded", "completeness bound 2"]),
        "violation": (MULTI_SPEC, "VIOLATION", "bmc", 1, ["one 3-step run from init"]),
        "inconclusive": (INCONCLUSIVE_IND, "INCONCLUSIVE", "induction", 3, ["within 1 steps", "induction step failed"]),
        "incomplete_ltlc": (INCOMPLETE_LTLC, "INCONCLUSIVE", "ltl_complete", 3, ["no fair lasso of 3 steps", "completeness bound not reached"]),
        "vacuous": (VACUOUS_BMC, "VACUOUS", "bmc", 3, ["no initial state"]),
        "vacuous_fair": (VACUOUS_FAIR, "VACUOUS", "ltl", 3, ["no fair infinite run of 2 steps"]),
    }

    def test_scope_line_on_every_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, (text, status, mode, code, needles) in self.SPECS.items():
                with self.subTest(spec=name):
                    proc = run_cli("check", _write(tmp, f"{name}.xry", text))
                    self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
                    self.assertIn(f"[xiryu] Result: {status}", proc.stdout)
                    scopes = _scope_lines(proc.stdout)
                    self.assertEqual(len(scopes), 1, proc.stdout)
                    self.assertTrue(proc.stdout.rstrip("\n").splitlines()[-1].startswith("[xiryu] Scope: "))
                    phase = "fair_run" if name == "vacuous_fair" else ("ltl_completeness" if name == "incomplete_ltlc" else "")
                    assert_scope_honest(self, status, mode, phase, *scopes[0])
                    for needle in needles:
                        self.assertIn(needle, scopes[0][0])

    def test_auto_steps_scope_uses_effective_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write(tmp, "inc.xry", INCONCLUSIVE_IND)
            proc = run_cli("check", "--auto-steps", "3", p)
            (scope, _), = _scope_lines(proc.stdout)
            m = re.search(r"at steps=(\d+)", proc.stdout)
            if proc.returncode == 0:
                self.assertIsNotNone(m, proc.stdout)
                self.assertIn(f"k={int(m.group(1)) + 1}", scope)
            else:
                self.assertIn("within 3 steps", scope)

    def test_multi_spec_one_scope_per_spec(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = _write(tmp, "a.xry", VERIFIED_BMC)
            b = _write(tmp, "b.xry", MULTI_SPEC)
            bad = _write(tmp, "bad.xry", "mode bogus\n")
            proc = run_cli("check", a, b, bad)
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(len(_scope_lines(proc.stdout)), 2, proc.stdout)

    def test_default_diff_and_full_trace_and_from_cex_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = _write(tmp, "multi.xry", MULTI_SPEC)
            diff = run_cli("check", spec)
            full = run_cli("check", "--full-trace", spec)
            self.assertEqual((diff.returncode, full.returncode), (1, 1))
            self.assertIn(f"Counterexample Trace: {ao.DIFF_LEGEND}", diff.stdout)
            self.assertIn("Step 2: dirty\n", diff.stdout)
            self.assertIn("Step 3: st==done, !lock\n", diff.stdout)
            self.assertIn("Counterexample Trace:\n", full.stdout)
            self.assertIn("Step 2: st==busy, lock, dirty, n==1\n", full.stdout)
            self.assertIn("Step 3: st==done, dirty, n==1\n", full.stdout)
            reps = []
            for label, out in (("diff", diff.stdout), ("full", full.stdout)):
                cex = _write(tmp, f"{label}.txt", out)
                proc = run_xiryu("trace", "check", "--from-cex", "--json", spec, cex)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                reps.append(json.loads(proc.stdout))
            self.assertEqual(reps[0], reps[1])
            self.assertEqual(reps[0]["violated_properties"][0]["id"], "R_1")

    def test_ltl_lasso_and_cti_diff_roundtrip(self):
        for rel in ("examples/poc_ltl/liveness_approval.xry",):
            with self.subTest(spec=rel), tempfile.TemporaryDirectory() as tmp:
                out = run_cli("check", rel).stdout
                self.assertIn("Step 2: (no change)", out)
                self.assertIn("---> Step 4 equals Step 1", out)
                proc = run_xiryu("trace", "check", "--from-cex", rel, _write(tmp, "c.txt", out))
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("liveness=violated", proc.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            out = run_cli("check", _write(tmp, "inc.xry", INCONCLUSIVE_IND)).stdout
            self.assertIn("Counterexample-to-Induction (CTI) Trace (Step 0 may be unreachable): [diff:", out)

    # `--full-trace` / `--json` / `--json-out` with `--domain` (exit 2 before Issue #36) are covered by
    # tests/test_domain_agent_output.py.


CHECK_RESULT_KEYS = [
    "spec", "status", "exit_code", "mode", "steps", "phase", "detail", "scope", "unmodeled",
    "trace", "violated", "hint", "error",
]


def _assert_compact(tc: unittest.TestCase, out: str) -> dict:
    tc.assertTrue(out.endswith("\n"))
    tc.assertEqual(out.count("\n"), 1, out)
    doc = json.loads(out)
    tc.assertEqual(out[:-1], json.dumps(doc, ensure_ascii=False, separators=(",", ":")))
    return doc


@requires_cadical
@requires_kernel
class CompactJsonTest(unittest.TestCase):
    def test_check_json_schema_and_attribution(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = _write(tmp, "multi.xry", MULTI_SPEC)
            proc = run_cli("check", "--json", spec)
            self.assertEqual(proc.returncode, 1, proc.stderr)
            doc = _assert_compact(self, proc.stdout)
            self.assertEqual(list(doc), ["schema", "exit_code", "results"])
            self.assertEqual(doc["schema"], ao.CHECK_SCHEMA)
            (r,) = doc["results"]
            self.assertEqual(list(r), CHECK_RESULT_KEYS)
            self.assertEqual((r["status"], r["exit_code"], r["mode"], r["steps"]), ("VIOLATION", 1, "bmc", 4))
            assert_scope_honest(self, "VIOLATION", "bmc", "", r["scope"], r["unmodeled"])
            t = r["trace"]
            self.assertEqual((t["kind"], t["format"], t["loop_start"]), ("counterexample", "diff", None))
            self.assertEqual(ao.reconstruct_from_changes(t["initial"], t["changes"]), MULTI_FULL)
            (v,) = r["violated"]
            self.assertEqual((v["id"], v["doc_label"], v["ref"], v["kind"]), ("R_1", "never done while dirty", ["REQ-7"], "forbid"))
            self.assertTrue(r["hint"])
            full = _assert_compact(self, run_cli("check", "--json", "--full-trace", spec).stdout)
            self.assertEqual(full["results"][0]["trace"]["states"], MULTI_FULL)

    def test_check_json_every_status_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [_write(tmp, f"{n}.xry", t) for n, (t, *_rest) in CheckCliContractTest.SPECS.items()]
            bad = _write(tmp, "bad.xry", "mode bogus\n")
            missing = str(Path(tmp) / "missing.xry")
            proc = run_cli("check", "--json", *paths, bad, missing)
            doc = _assert_compact(self, proc.stdout)
            self.assertEqual(doc["exit_code"], proc.returncode)
            statuses = [r["status"] for r in doc["results"]]
            self.assertEqual(statuses[-2:], ["SPEC ERROR", "ERROR"])
            for r, (name, (_t, status, mode, code, _n)) in zip(doc["results"], CheckCliContractTest.SPECS.items()):
                with self.subTest(spec=name):
                    self.assertEqual(list(r), CHECK_RESULT_KEYS)
                    self.assertEqual((r["status"], r["exit_code"]), (status, code))
                    assert_scope_honest(self, status, mode, r["phase"] or "", r["scope"], r["unmodeled"])
            for r in doc["results"][-2:]:
                self.assertEqual(list(r), CHECK_RESULT_KEYS)
                self.assertEqual(r["exit_code"], 2)
                self.assertTrue(r["error"])
                assert_scope_honest(self, r["status"], "", "", r["scope"], r["unmodeled"])
            # max over specs: SPEC ERROR (2) does not hide behind INCONCLUSIVE (3) in the JSON either
            self.assertEqual(doc["exit_code"], max(r["exit_code"] for r in doc["results"]))

    def test_single_spec_error_keeps_stderr_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = _write(tmp, "bad.xry", "mode bogus\n")
            proc = run_cli("check", "--json", bad)
            self.assertEqual(proc.returncode, 2)
            self.assertTrue(proc.stderr.startswith("[xiryu] SPEC ERROR: "), proc.stderr)
            self.assertEqual(proc.stderr.count("\n"), 1)
            doc = _assert_compact(self, proc.stdout)
            self.assertEqual(doc["results"][0]["status"], "SPEC ERROR")

    def test_json_out_keeps_human_output_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = _write(tmp, "multi.xry", MULTI_SPEC)
            ok = _write(tmp, "ok.xry", VERIFIED_BMC)
            for specs in ([spec], [spec, ok]):
                with self.subTest(n=len(specs)):
                    plain = run_cli("check", *specs)
                    out_path = Path(tmp) / "sub" / "r.json"
                    withj = run_cli("check", "--json-out", str(out_path), *specs)
                    self.assertEqual((withj.stdout, withj.returncode), (plain.stdout, plain.returncode))
                    doc = _assert_compact(self, out_path.read_text(encoding="utf-8"))
                    self.assertEqual(len(doc["results"]), len(specs))
            stdout_doc = run_cli("check", "--json-out", "-", spec).stdout
            self.assertEqual(_assert_compact(self, stdout_doc)["schema"], ao.CHECK_SCHEMA)

    def test_native_check_json_has_identical_output(self):
        rs = _native_xiryu()
        with tempfile.TemporaryDirectory() as tmp:
            spec = _write(tmp, "multi.xry", MULTI_SPEC)
            py = run_cli("check", "--json", spec)
            nat = subprocess.run([str(rs), "check", "--json", spec], cwd=REPO, capture_output=True, text=True, encoding="utf-8", timeout=120)
            self.assertEqual((nat.returncode, nat.stdout), (py.returncode, py.stdout), nat.stderr)

    def test_trace_check_json_compact_and_json_out_pretty(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = _write(tmp, "multi.xry", MULTI_SPEC)
            cex = _write(tmp, "cex.txt", run_cli("check", spec).stdout)
            proc = run_xiryu("trace", "check", "--from-cex", "--json", spec, cex)
            self.assertEqual(proc.returncode, 1, proc.stderr)
            doc = _assert_compact(self, proc.stdout)
            self.assertEqual(doc["schema"], trace_check.SCHEMA_VERSION)
            self.assertEqual(list(doc)[-2:], ["scope", "unmodeled"])
            self.assertIn("not a proof", doc["scope"])
            pretty = Path(tmp) / "p.json"
            proc2 = run_xiryu("trace", "check", "--from-cex", "--json-out", str(pretty), spec, cex)
            self.assertTrue(proc2.stdout.startswith("[trace] Result: PROPERTY_VIOLATED"))
            text = pretty.read_text(encoding="utf-8")
            self.assertEqual(text, json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
            # INVALID_TRACE (exit 5) also carries the contract
            broken = _write(tmp, "broken.txt", Path(cex).read_text(encoding="utf-8").replace("Step 3: st==done, !lock", "Step 3: st==done"))
            proc3 = run_xiryu("trace", "check", "--from-cex", "--json", spec, broken)
            self.assertEqual(proc3.returncode, 5)
            doc3 = _assert_compact(self, proc3.stdout)
            self.assertTrue(doc3["scope"].startswith("not a proof"), doc3["scope"])


@requires_cadical
@requires_kernel
class Issue75CheckJsonTest(unittest.TestCase):
    """Issue #75: `check --json` says why `violated` is null when the `#:` annotations do not parse (and does not
    send the agent straight to a `trace check --from-cex` that stops with ANNOTATION ERROR); `check --json-out`
    to a PATH that cannot be written fails before any `[xiryu] Result:` line, as `guard` does."""

    BAD_ANNOTATION = MULTI_SPEC.replace("#: id: R_1\n", "#: id: REQ-1\n")

    def test_annotation_error_is_reported_not_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = _write(tmp, "bad_ann.xry", self.BAD_ANNOTATION)
            cex = _write(tmp, "cex.txt", run_cli("check", spec).stdout)
            replay = run_xiryu("trace", "check", "--from-cex", spec, cex)
            self.assertEqual(replay.returncode, 2, replay.stderr)
            self.assertIn("ANNOTATION ERROR", replay.stderr)  # the premise: the fix loop stops here
            proc = run_cli("check", "--json", spec)
            self.assertEqual(proc.returncode, 1, proc.stderr)
            (r,) = _assert_compact(self, proc.stdout)["results"]
            self.assertEqual(list(r), CHECK_RESULT_KEYS)
            self.assertEqual((r["status"], r["violated"]), ("VIOLATION", None))  # the verdict is unchanged
            self.assertTrue(r["hint"].startswith("fix the `#:` annotation first (bad_ann.xry:"), r["hint"])
            self.assertIn("ANNOTATION ERROR", r["hint"])
            self.assertIn("REQ-1", r["hint"])
            self.assertIn("[xiryu] WARNING: ", proc.stderr)
            self.assertIn("`violated` is null", proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
            # --json-out keeps the human output (byte-identical to plain `check`) and warns on stderr too.
            out = Path(tmp) / "r.json"
            withj = run_cli("check", "--json-out", str(out), spec)
            self.assertEqual((withj.returncode, withj.stdout), (1, run_cli("check", spec).stdout))
            self.assertIn("`violated` is null", withj.stderr)
            self.assertIsNone(json.loads(out.read_text(encoding="utf-8"))["results"][0]["violated"])
            # Control: valid annotations attribute the violation, with the plain hint and no warning.
            good = run_cli("check", "--json", _write(tmp, "good.xry", MULTI_SPEC))
            (g,) = _assert_compact(self, good.stdout)["results"]
            self.assertEqual(g["violated"][0]["id"], "R_1")
            self.assertEqual(g["hint"], ao.check_hint("VIOLATION", "bmc", None))
            self.assertNotIn("WARNING", good.stderr)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "POSIX permissions; root can write a read-only directory")
    def test_unwritable_json_out_fails_before_any_result_line(self):
        rs = _native_xiryu()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = _write(tmp, "ok.xry", VERIFIED_BMC)
            ro = root / "ro"
            ro.mkdir()
            (ro / "old.json").write_text("previous report\n", encoding="utf-8")
            ro.chmod(0o555)
            missing_parent = root / "ro" / "sub" / "o.json"
            try:
                for exe in ([sys.executable, str(CLI)], [str(rs)]):
                    for extra, path, why in (
                        ([], ro / "o.json", "Permission denied"),
                        ([], missing_parent, f"cannot create directory {missing_parent.parent}"),
                        (["--domain", "cluster"], ro / "o.json", "Permission denied"),
                    ):
                        target = spec if not extra else str(REPO / "examples/infra/rolling_deploy_safe.dsl")
                        with self.subTest(exe=exe[-1], extra=extra, path=path.name):
                            p = subprocess.run([*exe, "check", *extra, "--json-out", str(path), target], cwd=REPO,
                                               capture_output=True, text=True, encoding="utf-8", timeout=300)
                            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                            self.assertNotIn("[xiryu] Result:", p.stdout)
                            self.assertNotIn("[xiryu] Scope:", p.stdout)
                            self.assertEqual(p.stderr.count("\n"), 1, p.stderr)
                            self.assertIn(f"[xiryu] ERROR: cannot write {path}: ", p.stderr)
                            self.assertIn(why, p.stderr)
                self.assertEqual((ro / "old.json").read_text(encoding="utf-8"), "previous report\n")
            finally:
                ro.chmod(0o755)
            # A run that stops before its report (unknown domain) leaves neither a file nor the directories the
            # probe made; a writable PATH gets this run's report.
            gone = root / "gone" / "deeper" / "r.json"
            p = run_cli("check", "--domain", "no_such_domain_75", "--json-out", str(gone), spec)
            self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
            self.assertFalse((root / "gone").exists())
            fresh = root / "new" / "r.json"
            bad = _write(tmp, "bad.xry", "mode bogus\n")
            p = run_cli("check", "--json-out", str(fresh), bad)
            self.assertEqual(p.returncode, 2)
            self.assertEqual(_assert_compact(self, fresh.read_text(encoding="utf-8"))["results"][0]["status"], "SPEC ERROR")
            p = run_cli("check", "--json-out", str(fresh), spec)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(_assert_compact(self, fresh.read_text(encoding="utf-8"))["results"][0]["status"], "VERIFIED")


class CheckJsonOutArgparseErrorTest(unittest.TestCase):
    """`check --json-out PATH` refused by argparse removes PATH, so a report of an earlier run is not left there
    (docs/agent-output.en.md). No solver or kernel runs: every command line here is refused before dispatch."""

    REFUSED = (
        ["--json-out", "st.json", "--bogus", "a.xry"],             # top-level parser: unrecognized argument
        ["a.xry", "--json-out", "st.json", "--auto-steps=x"],      # check subparser: invalid value
        ["--json-o=st.json"],                                      # abbreviation; missing spec
        ["--domain", "workflow", "--json-out", "st.json"],         # --domain; missing spec
        ["--json-out", "old.json", "a.xry", "--json-out", "st.json", "--reference-memory"],  # last one wins
    )

    def _stale(self, root: Path, schema: str = ao.CHECK_SCHEMA) -> Path:
        p = root / "st.json"
        p.write_text(f'{{"schema":"{schema}","exit_code":0,"results":[]}}\n', encoding="utf-8")
        return p

    def _run(self, exe: list[str], argv: list[str], root: Path) -> subprocess.CompletedProcess:
        return subprocess.run([*exe, "check", *argv], cwd=root, capture_output=True, text=True, encoding="utf-8",
                              timeout=120)

    def test_refused_command_line_removes_a_stale_json_out(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for argv in self.REFUSED:
                with self.subTest(argv=argv):
                    stale = self._stale(root, ao.DOMAIN_CHECK_SCHEMA if "--domain" in argv else ao.CHECK_SCHEMA)
                    p = self._run([sys.executable, str(CLI)], argv, root)
                    self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
                    self.assertIn("error:", p.stderr)
                    self.assertFalse(stale.exists())
            # `--json-out -` (stdout) and a refusal of another command do not touch the file.
            stale = self._stale(root)
            p = self._run([sys.executable, str(CLI)], ["--json-out", "-", "--bogus", "a.xry"], root)
            self.assertEqual(p.returncode, 2, p.stderr)
            self.assertTrue(stale.exists())
            # A file that is not a `check` report (here the spec, given as PATH by mistake) is never removed.
            spec = root / "a.xry"
            spec.write_text(VERIFIED_BMC, encoding="utf-8")
            p = self._run([sys.executable, str(CLI)], ["--json-out", "a.xry"], root)
            self.assertEqual(p.returncode, 2, p.stderr)
            self.assertEqual(spec.read_text(encoding="utf-8"), VERIFIED_BMC)
            stale = self._stale(root)
            p = subprocess.run([str(_native_xiryu()), "trace", "check", "--json-out", "st.json", "--bogus"],
                               cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=120)
            self.assertEqual(p.returncode, 2, p.stderr)
            self.assertTrue(stale.exists())
            # A directory is never removed.
            stale.unlink()
            (root / "st.json").mkdir()
            self.assertEqual(self._run([sys.executable, str(CLI)], self.REFUSED[0], root).returncode, 2)
            self.assertTrue((root / "st.json").is_dir())

    def test_refused_command_line_through_the_native_binary(self):
        rs = _native_xiryu()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for argv in (self.REFUSED[0], self.REFUSED[1], self.REFUSED[3], self.REFUSED[4]):
                with self.subTest(argv=argv):
                    stale = self._stale(root)
                    p = self._run([str(rs)], argv, root)
                    self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
                    self.assertFalse(stale.exists())

            stale = self._stale(root)
            for argv in (self.REFUSED[2], ["--bogus", "--", "--json-out", "st.json"]):
                self.assertEqual(self._run([str(rs)], argv, root).returncode, 2)
                self.assertTrue(stale.exists())
            stale.write_text(VERIFIED_BMC, encoding="utf-8")
            self.assertEqual(self._run([str(rs)], self.REFUSED[0], root).returncode, 2)
            self.assertEqual(stale.read_text(encoding="utf-8"), VERIFIED_BMC)

    def test_json_out_from_argv(self):
        import guard

        self.assertEqual(guard.json_out_from_argv(["check", "--json-out", "x.json", "a"], command="check"), "x.json")
        self.assertEqual(guard.json_out_from_argv(["check", "--json-o=x.json"], command="check"), "x.json")
        self.assertIsNone(guard.json_out_from_argv(["guard", "--json-out", "x.json"], command="check"))
        self.assertIsNone(guard.json_out_from_argv(["check", "--", "--json-out", "x.json"], command="check"))


@requires_cadical
@requires_kernel
class NativeHumanParityTest(unittest.TestCase):
    """Python `xiryu-forge/delegate.py check` and the native `xiryu check` print byte-identical diff/scope output."""

    def test_parity(self):
        rs = _native_xiryu()
        with tempfile.TemporaryDirectory() as tmp:
            specs = {n: _write(tmp, f"{n}.xry", t) for n, (t, *_r) in CheckCliContractTest.SPECS.items()}
            arg_sets = [[p] for p in specs.values()]
            arg_sets += [["--full-trace", specs["violation"]], ["--full-trace", specs["inconclusive"]]]
            arg_sets += [["examples/poc_ltl/liveness_approval.xry"], ["--full-trace", "examples/poc_ltl/liveness_approval.xry"]]
            arg_sets += [[specs["violation"], specs["verified_bmc"]], ["--auto-steps", "3", specs["inconclusive"]]]
            # `--domain` parity (incl. `--full-trace`, Issue #36) is in tests/test_domain_agent_output.py, with
            # timings normalized: domain results print solver timings in their Detail line.
            for args in arg_sets:
                with self.subTest(args=args):
                    py = run_cli("check", *args)
                    nat = subprocess.run(
                        [str(rs), "check", *args], cwd=REPO, capture_output=True, text=True, encoding="utf-8", timeout=120
                    )
                    self.assertEqual((nat.returncode, nat.stdout, nat.stderr), (py.returncode, py.stdout, py.stderr))


if __name__ == "__main__":
    unittest.main()
