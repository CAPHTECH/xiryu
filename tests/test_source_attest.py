"""Tests for source-execution attestation (`xiryu-forge/delegate.py trace attest`, issue #29 Phase 2).

`#: src:` annotations of the actions that explain trace steps are matched against LCOV coverage; a
fired action whose production location was not executed is `UNATTESTED_SOURCE_EXECUTION` (exit 4).
The example in `examples/source_attest/` is re-run under `tests/lcov_tracer.py`, so the committed
LCOV / trace files are checked against a real execution of the real and the mock harness.
"""
from __future__ import annotations

import contextlib
import copy
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import CLI, EXAMPLES, REPO

FORGE_DIR = REPO / "xiryu-forge"
if str(FORGE_DIR) not in sys.path:
    sys.path.insert(0, str(FORGE_DIR))

import runner
import source_attest as sa

EX = EXAMPLES / "source_attest"
TRACER = REPO / "tests" / "lcov_tracer.py"


def _cli(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(CLI), "trace", "attest", *args],
        cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", timeout=120,
    )


def _trace_lcov(root: Path, harness: str, out: str) -> str:
    """Run `harness` under the stdlib LCOV tracer; returns its stdout (the trace JSON)."""
    p = subprocess.run(
        [sys.executable, "-B", str(TRACER), "--root", str(root), "--include", "app", "--out", str(root / out),
         "--", str(root / harness)],
        cwd=str(root), capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    if p.returncode != 0:
        raise AssertionError(p.stderr)
    return p.stdout


class _ExampleCopy(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name) / "source_attest"
        shutil.copytree(EX, self.root)

    def tearDown(self):
        self._td.cleanup()

    def attest(self, *extra: str, lcov=("real.lcov",), trace="trace.json", spec="order.xry"):
        args = [spec, "obs.toml", trace]
        for lc in lcov:
            args += ["--lcov", lc]
        return _cli(*args, "--src-root", ".", *extra, cwd=self.root)


class ExampleEndToEndTest(_ExampleCopy):
    def test_committed_lcov_and_trace_match_a_real_run(self):
        real_trace = _trace_lcov(self.root, "harness_real.py", "real.regen.lcov")
        mock_trace = _trace_lcov(self.root, "harness_mock.py", "mock.regen.lcov")
        self.assertEqual(real_trace, (EX / "trace.json").read_text(encoding="utf-8"))
        # The mock harness prints exactly the same trace: `trace refine` cannot tell them apart.
        self.assertEqual(mock_trace, real_trace)
        self.assertEqual((self.root / "real.regen.lcov").read_text(encoding="utf-8"), (EX / "real.lcov").read_text(encoding="utf-8"))
        self.assertEqual((self.root / "mock.regen.lcov").read_text(encoding="utf-8"), (EX / "mock.lcov").read_text(encoding="utf-8"))

    def test_real_harness_is_attested(self):
        p = self.attest()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        lines = p.stdout.splitlines()
        self.assertEqual(lines[0], "[trace] Result: ATTESTED")
        self.assertIn("not a proof", lines[1])
        self.assertTrue(lines[-1].startswith("[xiryu] Scope: "), lines[-1])
        self.assertIn("not a proof; unmodeled: ", lines[-1])
        self.assertIn("app/orders.py#@submit -> app/orders.py:22 hits=1 HIT", p.stdout)
        self.assertIn("app/orders.py#@approve -> app/orders.py:30 hits=1 HIT", p.stdout)
        self.assertIn("app/orders.py#fn:OrderService.pay -> app/orders.py:33 hits=1 HIT", p.stdout)

    def test_mock_harness_is_rejected_although_trace_refine_conforms(self):
        ref = subprocess.run(
            [sys.executable, "-B", str(CLI), "trace", "refine", "order.xry", "obs.toml", "trace.json"],
            cwd=str(self.root), capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(ref.returncode, 0, ref.stdout + ref.stderr)
        p = self.attest("--json", lcov=("mock.lcov",))
        self.assertEqual(p.returncode, 4, p.stdout + p.stderr)
        self.assertEqual(len(p.stdout.splitlines()), 1)
        rep = json.loads(p.stdout)
        self.assertEqual(rep["schema"], "xiryu-trace-attest/v1")
        self.assertEqual(rep["status"], "UNATTESTED_SOURCE_EXECUTION")
        self.assertEqual(rep["exit_code"], 4)
        self.assertEqual(rep["refinement"]["status"], "CONFORMS")
        self.assertEqual(rep["unattested_actions"], ["submit", "approve", "pay"])
        self.assertEqual(
            {a["action"]: [(l["result"], l["hits"]) for l in a["locations"]] for a in rep["actions"]},
            {"submit": [("NOT_EXECUTED", 0)], "approve": [("NOT_EXECUTED", 0)], "pay": [("NOT_EXECUTED", 0)]},
        )
        self.assertEqual(list(rep)[-2:], ["scope", "unmodeled"])
        self.assertTrue(rep["scope"].startswith("not a proof"))

    def test_file_never_loaded_is_unattested(self):
        (self.root / "other.lcov").write_text("SF:app/other.py\nDA:1,1\nLF:1\nLH:1\nend_of_record\n", encoding="utf-8")
        p = self.attest("--json", lcov=("other.lcov",))
        self.assertEqual(p.returncode, 4, p.stdout + p.stderr)
        rep = json.loads(p.stdout)
        self.assertEqual({l["result"] for a in rep["actions"] for l in a["locations"]}, {"FILE_NOT_IN_LCOV"})

    def test_multiple_lcov_inputs_are_summed(self):
        # e.g. the test-runner process (mock.lcov) and the API server process (real.lcov).
        p = self.attest(lcov=("mock.lcov", "real.lcov"))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("2 LCOV inputs", p.stdout)

    def test_container_paths_need_path_map(self):
        text = (EX / "real.lcov").read_text(encoding="utf-8").replace("SF:app/orders.py", "SF:/srv/app/orders.py")
        (self.root / "container.lcov").write_text(text, encoding="utf-8")
        p = self.attest(lcov=("container.lcov",))
        self.assertEqual(p.returncode, 4, p.stdout + p.stderr)  # /srv/... is not the checked-out file
        self.assertIn("FILE_NOT_IN_LCOV", p.stdout)
        p = self.attest("--path-map", "/srv=.", lcov=("container.lcov",))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_relative_lcov_paths_require_src_root(self):
        p = _cli("order.xry", "obs.toml", "trace.json", "--lcov", "real.lcov", cwd=self.root)
        self.assertEqual(p.returncode, 2)
        self.assertEqual(p.stdout, "")
        self.assertIn("pass --src-root", p.stderr)

    def test_json_out_and_text(self):
        p = self.attest("--json-out", "out/report.json")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("[trace] Result: ATTESTED", p.stdout)
        rep = json.loads((self.root / "out" / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep["status"], "ATTESTED")
        p = self.attest("--json-out", "-")
        self.assertEqual(json.loads(p.stdout)["status"], "ATTESTED")

    def test_malformed_lcov_is_exit_2_and_writes_nothing(self):
        text = (EX / "real.lcov").read_text(encoding="utf-8")
        (self.root / "trunc.lcov").write_text(text.rsplit("end_of_record", 1)[0], encoding="utf-8")
        p = self.attest("--json-out", "r.json", lcov=("trunc.lcov",))
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertEqual(p.stdout, "")
        self.assertIn("truncated LCOV", p.stderr)
        self.assertFalse((self.root / "r.json").exists())
        # Malformed coverage is an error even when the trace itself does not refine the spec.
        bad = json.loads((EX / "trace.json").read_text(encoding="utf-8"))
        bad["steps"][2]["state"]["approver"] = "alice"
        (self.root / "bad.json").write_text(json.dumps(bad), encoding="utf-8")
        p = self.attest(lcov=("trunc.lcov",), trace="bad.json")
        self.assertEqual(p.returncode, 2, p.stdout)

    def test_refinement_failures_keep_trace_refine_codes(self):
        bad = json.loads((EX / "trace.json").read_text(encoding="utf-8"))
        bad["steps"][2]["state"]["approver"] = "alice"  # self-approval: sod_ok stays false
        (self.root / "self.json").write_text(json.dumps(bad), encoding="utf-8")
        p = self.attest(trace="self.json")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("[trace] Result: REFINEMENT_VIOLATED", p.stdout)
        self.assertIn("source execution not judged", p.stdout)
        bad["steps"][2]["state"]["status"] = "LOST"
        (self.root / "inv.json").write_text(json.dumps(bad), encoding="utf-8")
        p = self.attest("--json", trace="inv.json")
        self.assertEqual(p.returncode, 5, p.stdout + p.stderr)
        rep = json.loads(p.stdout)
        self.assertEqual(rep["status"], "INVALID_TRACE")
        self.assertIsNone(rep["actions"])

    def test_line_drift_anchor_follows_the_edit_line_pin_fails_closed(self):
        src = self.root / "app" / "orders.py"
        spec = (self.root / "order.xry").read_text(encoding="utf-8")
        pinned = spec.replace("app/orders.py#@submit", "app/orders.py:22")
        self.assertNotEqual(pinned, spec)
        (self.root / "pinned.xry").write_text(pinned, encoding="utf-8")
        p = self.attest(spec="pinned.xry")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)  # before the edit both forms agree
        src.write_text("# a new header line moves every line below it\n" + src.read_text(encoding="utf-8"), encoding="utf-8")
        _trace_lcov(self.root, "harness_real.py", "real.lcov")
        p = self.attest()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("app/orders.py#@submit -> app/orders.py:23 hits=1 HIT", p.stdout)
        p = self.attest(spec="pinned.xry")  # line 22 is now the `raise` that never runs
        self.assertEqual(p.returncode, 4, p.stdout + p.stderr)
        self.assertIn("app/orders.py:22 -> app/orders.py:22 hits=0 NOT_EXECUTED", p.stdout)


class TracerTest(unittest.TestCase):
    def test_lambda_in_default_argument_does_not_count_as_a_call(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app").mkdir()
            (root / "app" / "lib.py").write_text(
                "def never(v=(lambda: 0)()):\n    return v  # xiryu-anchor: never\n", encoding="utf-8"
            )
            (root / "run.py").write_text(
                "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\nimport app.lib\n",
                encoding="utf-8",
            )
            _trace_lcov(root, "run.py", "c.lcov")
            cov = sa.parse_lcov((root / "c.lcov").read_text(encoding="utf-8"), "c.lcov")["app/lib.py"]
            self.assertEqual(cov.function_hits, {"never": 0, "<lambda>": 1})
            spec = (
                "mode bmc\nsteps 2\nvar x\ninit not x\n#: src: app/lib.py#fn:never\n"
                "action go: not x => next.x\nforbid false\n"
            )
            obs = 'schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n'
            trace = json.dumps({"steps": [{"state": {"x": False}}, {"action": "go", "state": {"x": True}}]})
            rep = sa.attest(spec, obs, [("t", trace)], [("c.lcov", (root / "c.lcov").read_text(encoding="utf-8"))],
                            base_dir=root, source_name="s.xry", src_root=root)
            self.assertEqual(rep["status"], "UNATTESTED_SOURCE_EXECUTION", rep)


# ------------------------------------------------------------------ small in-process cases
SPEC = """\
mode bmc
steps 3
enum st = draft | submitted | done
init st == draft
{ann_submit}action submit: st == draft => next.st == submitted
{ann_fast}action fast_submit: st == draft => next.st == submitted
{ann_finish}action finish: st == submitted => next.st == done
forbid false
"""
OBS = 'schema = "xiryu-obs/v1"\n[map]\nst = \'case { $.s == "D" -> draft; $.s == "S" -> submitted; $.s == "F" -> done }\'\n'
SRC = """\
def submit(o):
    o["s"] = "S"  # xiryu-anchor: submit


def fast_submit(o):
    o["s"] = "S"  # xiryu-anchor: fast


def finish(o):
    o["s"] = "F"
"""
# submit and finish ran, fast_submit did not.
LCOV = """\
TN:
SF:svc.py
FN:1,submit
FN:5,fast_submit
FN:9,finish
FNDA:1,submit
FNDA:0,fast_submit
FNDA:1,finish
FNF:3
FNH:2
DA:1,1
DA:2,1
DA:5,1
DA:6,0
DA:9,1
DA:10,1
LF:6
LH:5
end_of_record
"""


class AttestSemanticsTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.dir = Path(self._td.name)
        (self.dir / "svc.py").write_text(SRC, encoding="utf-8")

    def tearDown(self):
        self._td.cleanup()

    def run_attest(self, steps, *, submit="svc.py#@submit", fast="svc.py#@fast", finish="svc.py#fn:finish", lcov=LCOV, src=None):
        def ann(v):
            return "" if v is None else f"#: src: {v}\n"
        # Always (re)write the source: a case of an error table must not inherit an earlier case's file.
        (self.dir / "svc.py").write_text(SRC if src is None else src, encoding="utf-8", newline="")
        spec = SPEC.format(ann_submit=ann(submit), ann_fast=ann(fast), ann_finish=ann(finish))
        trace = json.dumps({"steps": [dict({"state": {"s": s}}, **({"action": a} if a else {})) for s, a in steps]})
        return sa.attest(
            spec, OBS, [("t.json", trace)], [("c.lcov", lcov)],
            base_dir=self.dir, source_name="s.xry", src_root=self.dir,
        )

    def test_explicit_action_is_attested(self):
        rep = self.run_attest([("D", None), ("S", "submit"), ("F", "finish")])
        self.assertEqual(rep["status"], "ATTESTED", rep)
        self.assertEqual(rep["exit_code"], 0)
        self.assertEqual(rep["unfired_actions"], ["fast_submit"])
        self.assertTrue(rep["assurance"].startswith("dynamic evidence"), rep["assurance"])

    def test_possible_explanation_must_be_attested_too(self):
        # Without a label the step is explained by submit OR fast_submit; fast_submit never ran.
        rep = self.run_attest([("D", None), ("S", None), ("F", "finish")])
        self.assertEqual(rep["status"], "UNATTESTED_SOURCE_EXECUTION", rep)
        acts = {a["action"]: a for a in rep["actions"]}
        self.assertEqual(acts["fast_submit"]["fired"], "possible")
        self.assertEqual(acts["fast_submit"]["reason_code"], "SRC_NOT_EXECUTED")
        self.assertEqual(acts["submit"]["status"], "ATTESTED")
        self.assertEqual(rep["unattested_actions"], ["fast_submit"])
        # Never overclaim on failure: the assurance text must not read as evidence of execution.
        self.assertTrue(rep["assurance"].startswith("no attestation"), rep["assurance"])

    def test_wrong_label_is_caught_by_coverage(self):
        rep = self.run_attest([("D", None), ("S", "fast_submit"), ("F", "finish")])
        self.assertEqual(rep["unattested_actions"], ["fast_submit"])

    def test_missing_or_uncheckable_src(self):
        rep = self.run_attest([("D", None), ("S", "submit"), ("F", "finish")], finish=None)
        self.assertEqual({a["action"]: a["reason_code"] for a in rep["actions"]}, {"submit": None, "finish": "SRC_MISSING"})
        self.assertEqual(rep["exit_code"], 4)
        rep = self.run_attest([("D", None), ("S", "submit"), ("F", "finish")], finish="https://example.com/finish svc.py")
        fin = [a for a in rep["actions"] if a["action"] == "finish"][0]
        self.assertEqual(fin["reason_code"], "SRC_NOT_CHECKABLE")
        self.assertEqual([l["kind"] for l in fin["locations"]], ["url", "path_only"])

    def test_every_checked_location_must_be_hit(self):
        rep = self.run_attest([("D", None), ("S", "submit"), ("F", "finish")], submit="svc.py#@submit svc.py:6")
        sub = [a for a in rep["actions"] if a["action"] == "submit"][0]
        self.assertEqual([l["result"] for l in sub["locations"]], ["HIT", "NOT_EXECUTED"])
        self.assertEqual(rep["status"], "UNATTESTED_SOURCE_EXECUTION")

    def test_line_without_da_record_is_not_instrumented(self):
        rep = self.run_attest([("D", None), ("S", "submit"), ("F", "finish")], submit="svc.py:3")
        sub = [a for a in rep["actions"] if a["action"] == "submit"][0]
        self.assertEqual(sub["locations"][0]["result"], "NOT_INSTRUMENTED")
        self.assertEqual(rep["exit_code"], 4)

    def test_only_stutter_steps_attest_nothing(self):
        rep = self.run_attest([("D", None), ("D", None)])
        self.assertEqual((rep["status"], rep["reason_code"], rep["exit_code"]), ("UNATTESTED_SOURCE_EXECUTION", "NO_FIRED_ACTION", 4))
        self.assertTrue(sa.scope_contract(rep)[0].startswith("not a proof"))

    def test_fail_closed_src_errors(self):
        steps = [("D", None), ("S", "submit"), ("F", "finish")]
        dup_src = SRC + "# xiryu-anchor: submit\n"
        cases = {
            "unsupported anchor": dict(submit="svc.py#L2"),
            "line and anchor": dict(submit="svc.py:2#@submit"),
            "anchor not found": dict(submit="svc.py#@nope"),
            "anchor twice": dict(src=dup_src),
            "bad anchor name": dict(submit="svc.py#@1x"),
            "function not found": dict(finish="svc.py#fn:renamed"),
            "line past EOF (drift)": dict(submit="svc.py:99"),
            "missing source file": dict(submit="gone.py#@submit"),
            "stale LCOV": dict(lcov=LCOV.replace("DA:10,1\n", "DA:10,1\nDA:40,1\n").replace("LF:6\nLH:5", "LF:7\nLH:6")),
            "no function records": dict(lcov="SF:svc.py\nDA:2,1\nDA:10,1\nend_of_record\n"),
            # Malformed locations are errors, never silently unchecked bare paths (next to a hit entry).
            "trailing colon after line": dict(submit="svc.py#@submit svc.py:6:"),
            "empty line before anchor": dict(submit="svc.py#@submit svc.py:#@fast"),
            "non-numeric line": dict(submit="svc.py#@submit svc.py:six"),
            # A function end line past the end of the file is stale coverage.
            "FN end past EOF": dict(lcov=LCOV.replace("FN:9,finish", "FN:9,999,finish")),
            "FNL end past EOF": dict(lcov=LCOV.replace("FN:9,finish\n", "FN:9,finish\n").replace(
                "end_of_record", "end_of_record\nSF:svc.py\nFNL:0,9,999\nFNA:0,1,finish\nend_of_record", 1)),
            "BRDA past EOF": dict(lcov=LCOV.replace("DA:1,1\n", "BRDA:50,0,0,1\nDA:1,1\n")),
        }
        for label, kw in cases.items():
            with self.subTest(label), self.assertRaises(sa.AttestError):
                self.run_attest(steps, **kw)

    def test_review_regressions_fail_closed(self):
        steps = [("D", None), ("S", "submit"), ("F", "finish")]
        cases = {
            # A lone CR is a line break for Python's coverage but not for a "\n" split: line numbers shift.
            "lone CR": dict(src="X = 1  # a\r# b\n" + SRC),
            "U+2028": dict(src="# a\u2028b\n" + SRC),
            # Prefix/suffix matches are not the anchor.
            "suffixed marker": dict(src=SRC.replace("xiryu-anchor: submit", "xiryu-anchor: submit-legacy")),
            "prefixed marker": dict(src=SRC.replace("xiryu-anchor: submit", "notxiryu-anchor: submit")),
            "dotted marker": dict(src=SRC.replace("xiryu-anchor: submit", "xiryu-anchor: submit.old")),
            "full-width line digits": dict(submit="svc.py:\uff12"),
            "huge line number": dict(submit="svc.py:" + "2" * 5000),
        }
        for label, kw in cases.items():
            with self.subTest(label), self.assertRaises(sa.AttestError):
                self.run_attest(steps, **kw)
        rep = self.run_attest(steps, src=SRC.replace("\n", "\r\n"))  # CRLF keeps line numbers
        self.assertEqual(rep["status"], "ATTESTED", rep)

    def test_ambiguous_function_name(self):
        lcov = LCOV.replace("FN:9,finish\n", "FN:9,finish\nFN:1,finish\n").replace("FNF:3", "FNF:4")
        with self.assertRaises(sa.AttestError) as cm:
            self.run_attest([("D", None), ("S", "submit"), ("F", "finish")], lcov=lcov)
        self.assertIn("ambiguous", str(cm.exception))


class LcovParserTest(unittest.TestCase):
    def test_parses_lcov1_and_lcov2_records(self):
        text = (
            "\ufeffTN:t\r\nSF:a.py\r\nFN:1,3,f\r\nFNDA:2,f\r\nFNF:1\r\nFNH:1\r\nBRDA:2,0,0,-\r\nBRDA:2,e1,1,3\r\n"
            "BRF:2\r\nBRH:1\r\nDA:1,2,abcdEF==\r\nDA:2,0\r\nLF:2\r\nLH:1\r\nend_of_record\r\n"
            "VER:2\nSF:b.py\nFNL:0,4,6\nFNA:0,0,g\nFNF:1\nFNH:0\nDA:5,0\nMCDC:5,2,t,1,0,a\nend_of_record\n"
            + "SF:a.py\nDA:2,5\nend_of_record\n"
        )
        cov = sa.parse_lcov(text, "x")
        self.assertEqual(cov["a.py"].lines, {1: 2, 2: 5})  # the second a.py record is summed in
        self.assertEqual(cov["a.py"].functions, {"f": {1}})
        self.assertEqual(cov["a.py"].function_hits, {"f": 2})
        self.assertEqual(cov["b.py"].functions, {"g": {4}})
        self.assertEqual(cov["b.py"].function_hits, {"g": 0})

    def test_ver_inside_section_and_comment_records(self):
        # geninfo(1): section := TN? SF (coverpoint | VER | comment | blank)* end_of_record; `#comment` anywhere.
        text = "#written by a tool\nTN:t\nSF:a.py\nVER:abc123\n#inside\nDA:1,1\nLF:1\nLH:1\nend_of_record\n#tail\n"
        self.assertEqual(sa.parse_lcov(text, "x")["a.py"].lines, {1: 1})

    def test_brda_branch_expression_with_commas(self):
        sa.parse_lcov("SF:a.py\nBRDA:3,0,(a, b) true,1\nBRF:1\nBRH:1\nend_of_record\n", "x")

    def test_function_names_with_commas(self):
        cov = sa.parse_lcov("SF:c.cpp\nFN:3,ns::f(int, int)\nFNDA:1,ns::f(int, int)\nend_of_record\n", "x")
        self.assertEqual(cov["c.cpp"].function_hits, {"ns::f(int, int)": 1})

    def test_malformed_inputs_fail_closed(self):
        ok = "SF:a.py\nDA:1,1\nLF:1\nLH:1\nend_of_record\n"
        sa.parse_lcov(ok, "ok")
        bad = {
            "empty": "",
            "only TN": "TN:\n",
            "DA outside record": "DA:1,1\n",
            "truncated": "SF:a.py\nDA:1,1\n",
            "nested SF": "SF:a.py\nSF:b.py\nend_of_record\n",
            "unknown record": "SF:a.py\nXX:1\nend_of_record\n",
            "garbage line": "SF:a.py\nhello\nend_of_record\n",
            "stray end_of_record": "end_of_record\n",
            "line 0": "SF:a.py\nDA:0,1\nend_of_record\n",
            "negative hits": "SF:a.py\nDA:1,-1\nend_of_record\n",
            "float hits": "SF:a.py\nDA:1,1.0\nend_of_record\n",
            "missing hits": "SF:a.py\nDA:1\nend_of_record\n",
            "too many fields": "SF:a.py\nDA:1,1,x,y\nend_of_record\n",
            "LF mismatch": ok.replace("LF:1", "LF:2"),
            "LH mismatch": "SF:a.py\nDA:1,0\nLF:1\nLH:1\nend_of_record\n",
            "duplicate LF": "SF:a.py\nDA:1,1\nLF:1\nLF:1\nend_of_record\n",
            "FNDA undeclared": "SF:a.py\nFNDA:1,f\nend_of_record\n",
            "FNF mismatch": "SF:a.py\nFN:1,f\nFNF:2\nend_of_record\n",
            "FNH mismatch": "SF:a.py\nFN:1,f\nFNDA:0,f\nFNH:1\nend_of_record\n",
            "FNA undeclared index": "SF:a.py\nFNA:0,1,f\nend_of_record\n",
            "BRDA malformed": "SF:a.py\nBRDA:1,0,0\nend_of_record\n",
            "BRH > BRF": "SF:a.py\nBRF:1\nBRH:2\nend_of_record\n",
            "empty SF": "SF:\nend_of_record\n",
            "TN inside record": "SF:a.py\nTN:x\nend_of_record\n",
            "FN end before start": "SF:a.py\nFN:33,1,f\nend_of_record\n",
            "FNL end before start": "SF:a.py\nFNL:0,33,1\nend_of_record\n",
            "huge count": "SF:a.py\nDA:1," + "1" * 5000 + "\nend_of_record\n",
            "huge line": "SF:a.py\nDA:" + "1" * 5000 + ",1\nend_of_record\n",
        }
        for label, text in bad.items():
            with self.subTest(label), self.assertRaises(sa.AttestError):
                sa.parse_lcov(text, label)

    def test_src_entry_forms(self):
        self.assertEqual(sa.parse_src_entry("a/b.py:12:3", "x").line, 12)
        self.assertEqual(sa.parse_src_entry("a/b.py#@x.y", "x").kind, "anchor")
        self.assertEqual(sa.parse_src_entry("a/b.py#fn:C.m", "x").name, "C.m")
        self.assertEqual(sa.parse_src_entry("C:/w/b.py:7", "x").path, "C:/w/b.py")
        self.assertFalse(sa.parse_src_entry("https://h/x#L1", "x").checked)
        self.assertFalse(sa.parse_src_entry("a/b.py", "x").checked)
        self.assertEqual(sa.parse_src_entry("C:/w/b.py", "x").kind, "path_only")
        for bad in ("a/b.py:21:", "a/b.py:", "a/b.py:1:2:3", "a/b:c.py", "C:/w/b.py:x"):
            with self.subTest(bad), self.assertRaises(sa.AttestError):
                sa.parse_src_entry(bad, "x")

    def test_path_map(self):
        self.assertEqual(sa._apply_path_map("/app/x/y.py", [("/app", "/w")]), "/w/x/y.py")
        self.assertEqual(sa._apply_path_map("/apple/y.py", [("/app", "/w")]), "/apple/y.py")
        self.assertEqual(sa._apply_path_map("/app/y.py", [("/", "/w/")]), "/w/app/y.py")
        self.assertEqual(sa._apply_path_map("rel/y.py", [("/", "/w")]), "rel/y.py")
        with self.assertRaises(sa.AttestError):
            sa.parse_path_map("noequals")



# ------------------------------------------------------------------ Issue #119: labels, maps, fail-closed report
# Plain action `open_door` and indexed action `lock(k in locked)`.  Hand enumeration of the unexpanded
# spec: actions 0 (`open_door`), 1 (`lock`); keys alice=0, bob=1, so lock(alice) is `@a1.0`.
MAP_SPEC = """\
mode bmc
steps 4
map locked : alice | bob -> bool = false
var opened
init not opened
#: src: svc.py#fn:open_door
action open_door: not opened => next.opened
{ann_lock}action lock(k in locked): opened and not locked[k] => next.locked[k]
forbid false
"""
MAP_OBS = (
    'schema = "xiryu-obs/v1"\n[map]\nopened = \'$.open\'\n'
    '"locked[alice]" = \'contains($.held, "alice")\'\n"locked[bob]" = \'contains($.held, "bob")\'\n'
)
MAP_SRC = """\
def open_door(o):
    o["open"] = True


def lock(o, k):
    o["held"].append(k)
"""


def _map_lcov(lock_hits: int) -> str:
    return (f"SF:svc.py\nFN:1,open_door\nFN:5,lock\nFNDA:1,open_door\nFNDA:{lock_hits},lock\nFNF:2\n"
            f"FNH:{1 + (lock_hits > 0)}\nDA:1,1\nDA:2,1\nDA:5,1\nDA:6,{lock_hits}\nLF:4\nLH:{3 + (lock_hits > 0)}\n"
            "end_of_record\n")


# open_door; lock(alice); lock(alice) again is rejected (already locked).
MAP_TRACE = {"steps": [
    {"state": {"open": False, "held": []}},
    {"action": "open_door", "state": {"open": True, "held": []}},
    {"action": "lock(alice)", "state": {"open": True, "held": ["alice"]}},
    {"action": "lock(alice)", "outcome": "rejected", "state": {"open": True, "held": ["alice"]}},
]}


class AttestLabelTest(unittest.TestCase):
    """`trace attest` reads only the internal-name field of the `trace refine` report, drops the special
    labels (`<rejected>` included), and refuses unknown labels and missing explanations (exit 2)."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.dir = Path(self._td.name)
        (self.dir / "svc.py").write_text(SRC, encoding="utf-8")
        (self.dir / "map_svc.py").write_text(MAP_SRC, encoding="utf-8")

    def tearDown(self):
        self._td.cleanup()

    def attest(self, spec, obs, trace, lcov, mutate=None):
        orig = sa.trace_refine.check_traces

        calls = []

        def patched(*a, **k):
            # Only the report attest judges is tampered; attest's own recomputation (2nd call) is not.
            rep = orig(*a, **k)
            calls.append(1)
            if mutate is not None and len(calls) == 1:
                mutate(rep)
            return rep

        with mock.patch.object(sa.trace_refine, "check_traces", patched):
            return sa.attest(spec, obs, [("t.json", json.dumps(trace))], [("c.lcov", lcov)],
                             base_dir=self.dir, source_name="s.xry", src_root=self.dir)

    def plain(self, steps, mutate=None):
        spec = SPEC.format(ann_submit="#: src: svc.py#@submit\n", ann_fast="#: src: svc.py#@fast\n",
                           ann_finish="#: src: svc.py#fn:finish\n")
        trace = {"steps": [dict({"state": {"s": s}}, **({"action": a} if a else {}), **({"outcome": o} if o else {}))
                           for s, a, o in steps]}
        return self.attest(spec, OBS, trace, LCOV, mutate)

    def map_attest(self, lock_hits=1, ann_lock="", mutate=None):
        spec = MAP_SPEC.format(ann_lock=ann_lock).replace("svc.py", "map_svc.py")
        lcov = _map_lcov(lock_hits).replace("SF:svc.py", "SF:map_svc.py")
        return self.attest(spec, MAP_OBS, MAP_TRACE, lcov, mutate)

    def test_rejected_steps_fire_nothing(self):
        # finish is rejected at step 1 (guard false in draft) and applied at step 3.
        rep = self.plain([("D", None, None), ("D", "finish", "rejected"), ("S", "submit", None), ("F", "finish", None)])
        self.assertEqual((rep["status"], rep["exit_code"]), ("ATTESTED", 0), rep)
        self.assertEqual({a["action"]: (a["fired"], a["steps"], a["at"]) for a in rep["actions"]}, {
            "submit": ("certain", 1, [{"trace": "t.json", "step": 2}]),
            "finish": ("certain", 1, [{"trace": "t.json", "step": 3}]),
        })
        self.assertEqual(rep["unfired_actions"], ["fast_submit"])

    def test_missing_explanations_are_an_error(self):
        steps = [("D", None, None), ("S", "submit", None), ("F", "finish", None)]

        def drop(key):
            def mutate(rep):
                info = rep["traces"][0]["steps"][2]
                if key is None:
                    del info["internal"]
                else:
                    del info["internal"][key]
            return mutate

        for key in (None, "explanations"):
            with self.subTest(key), self.assertRaises(sa.AttestError) as cm:
                self.plain(steps, drop(key))
            self.assertIn("t.json step 2: the trace refine report", str(cm.exception))

    def test_unknown_label_is_an_error(self):
        def rename(rep):
            rep["traces"][0]["steps"][2]["internal"]["explanations"] = ["Finish"]
        with self.assertRaises(sa.AttestError) as cm:
            self.plain([("D", None, None), ("S", "submit", None), ("F", "finish", None)], rename)
        self.assertIn("t.json step 2: the trace refine report", str(cm.exception))

    def test_map_spec_public_names_in_report(self):
        rep = self.map_attest()
        # lock(alice) has no `#: src:` here; the rejected second lock(alice) is not a firing.
        self.assertEqual((rep["status"], rep["reason_code"], rep["exit_code"]),
                         ("UNATTESTED_SOURCE_EXECUTION", "UNATTESTED_ACTION", 4), rep)
        self.assertEqual({a["action"]: (a["status"], a["reason_code"], a["steps"], a["at"]) for a in rep["actions"]}, {
            "open_door": ("ATTESTED", None, 1, [{"trace": "t.json", "step": 1}]),
            "lock(alice)": ("UNATTESTED", "SRC_MISSING", 1, [{"trace": "t.json", "step": 2}]),
        })
        self.assertEqual(rep["unattested_actions"], ["lock(alice)"])
        self.assertEqual(rep["unfired_actions"], ["lock(bob)"])
        self.assertNotIn("@", json.dumps(rep))

    def test_indexed_action_inherits_src_mixed_with_plain_action(self):
        ann = "#: src: svc.py#fn:lock\n"
        # lock never ran: the inherited src of lock(alice) is not executed -> exit 4.
        rep = self.map_attest(lock_hits=0, ann_lock=ann)
        self.assertEqual((rep["status"], rep["reason_code"], rep["exit_code"]),
                         ("UNATTESTED_SOURCE_EXECUTION", "UNATTESTED_ACTION", 4), rep)
        acts = {a["action"]: a for a in rep["actions"]}
        self.assertEqual({k: (a["status"], a["reason_code"]) for k, a in acts.items()},
                         {"open_door": ("ATTESTED", None), "lock(alice)": ("UNATTESTED", "SRC_NOT_EXECUTED")})
        self.assertEqual([(l["src"], l["function"], l["result"]) for l in acts["lock(alice)"]["locations"]],
                         [("map_svc.py#fn:lock", "lock", "NOT_EXECUTED")])
        self.assertEqual(acts["open_door"]["locations"][0]["src"], "map_svc.py#fn:open_door")
        self.assertEqual(rep["unattested_actions"], ["lock(alice)"])
        # lock ran: both are attested.
        rep = self.map_attest(lock_hits=1, ann_lock=ann)
        self.assertEqual((rep["status"], rep["exit_code"]), ("ATTESTED", 0), rep)
        self.assertEqual([(a["action"], a["steps"]) for a in rep["actions"]], [("open_door", 1), ("lock(alice)", 1)])
        self.assertEqual(rep["unfired_actions"], ["lock(bob)"])

    def test_quantified_guard(self):
        # Issue #119 Phase 1b: the lock guard written with quantifiers; trace refine and attest see the
        # expanded guard and report public names only.
        ann = "#: src: svc.py#fn:lock\n"
        q = ("action lock(k in locked): opened and not locked[k] =>",
             "action lock(k in locked): opened and count(j in locked: locked[j]) <= 1 and "
             "not exists(j in locked: locked[j] and locked[k]) =>")
        spec = MAP_SPEC.format(ann_lock=ann).replace("svc.py", "map_svc.py")
        self.assertIn(q[0], spec)
        rep = self.attest(spec.replace(*q), MAP_OBS, MAP_TRACE, _map_lcov(1).replace("SF:svc.py", "SF:map_svc.py"))
        self.assertEqual((rep["status"], rep["exit_code"]), ("ATTESTED", 0), rep)
        self.assertEqual([(a["action"], a["steps"]) for a in rep["actions"]], [("open_door", 1), ("lock(alice)", 1)])
        self.assertEqual(rep["unfired_actions"], ["lock(bob)"])
        self.assertNotIn("@", json.dumps(rep))
        # A guard that forbids the trace's lock: the trace does not refine the spec, so nothing is attested.
        bad = spec.replace(q[0], "action lock(k in locked): opened and forall(j in locked: locked[j]) =>")
        rep = self.attest(bad, MAP_OBS, MAP_TRACE, _map_lcov(1).replace("SF:svc.py", "SF:map_svc.py"))
        self.assertEqual((rep["status"], rep["exit_code"]), ("REFINEMENT_VIOLATED", 1), rep)
        self.assertNotIn("@", json.dumps(rep))

    def test_attest_reading_display_labels_is_an_error_not_attested(self):
        # Fault: the internal field carries the public (display) labels, i.e. the label conversion is
        # applied on one side only.  Must be exit 2, never a verdict with lock(alice) silently unfired.
        def public_in_internal(rep):
            for info in rep["traces"][0]["steps"]:
                info["internal"]["explanations"] = list(info["explanations"])
                info["internal"]["certain_label"] = info["certain_label"]
        with self.assertRaises(sa.AttestError) as cm:
            self.map_attest(mutate=public_in_internal)
        self.assertIn("t.json step 2: the trace refine report", str(cm.exception))



def _set(path, value):
    """Tamper: set report[...path] = value (a missing key in `path`'s last place is created)."""
    def mutate(rep):
        cur = rep
        for k in path[:-1]:
            cur = cur[k]
        cur[path[-1]] = value
    return mutate


def _delete(path):
    def mutate(rep):
        cur = rep
        for k in path[:-1]:
            cur = cur[k]
        del cur[path[-1]]
    return mutate


T0 = ("traces", 0)
S = lambda i: (*T0, "steps", i)  # noqa: E731
I = lambda i: (*S(i), "internal")  # noqa: E731


class AttestReportConsistencyTest(unittest.TestCase):
    """Every field `trace attest` reads from the `trace refine` report, tampered one at a time.  The
    unmodified report is UNATTESTED (exit 4: lock(alice)'s inherited src never ran); no tampering may
    turn it into a verdict, least of all ATTESTED -- each must be exit 2 (AttestError)."""

    ANN = "#: src: svc.py#fn:lock\n"
    setUp, tearDown, attest = AttestLabelTest.setUp, AttestLabelTest.tearDown, AttestLabelTest.attest

    def run_map(self, trace, mutate=None, lock_hits=0):
        spec = MAP_SPEC.format(ann_lock=self.ANN).replace("svc.py", "map_svc.py")
        lcov = _map_lcov(lock_hits).replace("SF:svc.py", "SF:map_svc.py")
        return self.attest(spec, MAP_OBS, trace, lcov, mutate)

    def test_unmodified_reports(self):
        self.assertEqual(self.run_map(MAP_TRACE)["exit_code"], 4)
        self.assertEqual(self.run_map(MAP_TRACE, lock_hits=1)["exit_code"], 0)
        unlabelled = copy.deepcopy(MAP_TRACE)
        del unlabelled["steps"][2]["action"]
        self.assertEqual(self.run_map(unlabelled)["exit_code"], 4)

    def test_each_field_tampered_is_exit_2(self):
        # Step 2 is `lock(alice)` (internal `@a1.0`), step 3 its rejection; hand-derived from MAP_SPEC.
        cases = {
            # report and trace level
            "report status": _set(("status",), "COVERAGE_INSUFFICIENT"),
            "report status missing": _delete(("status",)),
            "traces emptied": _set(("traces",), []),
            "trace status": _set((*T0, "status"), "REFINEMENT_VIOLATED"),
            "trace name": _set((*T0, "trace"), "other.json"),
            "trace partition": _set((*T0, "partition"), "x"),
            "steps: lock step removed": lambda r: r["traces"][0]["steps"].pop(2),
            "steps: truncated": lambda r: r["traces"][0].__setitem__("steps", r["traces"][0]["steps"][:2]),
            "steps: emptied": _set((*T0, "steps"), []),
            # step level
            "index": _set((*S(2), "index"), 5),
            "outcome": _set((*S(2), "outcome"), "rejected"),
            "outcome missing": _delete((*S(2), "outcome")),
            "internal missing": _delete(I(2)),
            "internal not an object": _set(I(2), ["@a1.0"]),
            "internal.action None": _set((*I(2), "action"), None),
            "internal.action other": _set((*I(2), "action"), "open_door"),
            "internal.action missing": _delete((*I(2), "action")),
            "explanations missing": _delete((*I(2), "explanations")),
            "explanations []": _set((*I(2), "explanations"), []),
            "explanations other action": _set((*I(2), "explanations"), ["open_door"]),
            "explanations <stutter>": _set((*I(2), "explanations"), ["<stutter>"]),
            "explanations public name": _set((*I(2), "explanations"), ["lock(alice)"]),
            "explanations not a list": _set((*I(2), "explanations"), "@a1.0"),
            "explanations duplicated": _set((*I(2), "explanations"), ["@a1.0", "@a1.0"]),
            "explanations extra": _set((*I(2), "explanations"), ["@a1.0", "open_door"]),
            "certain_label missing": _delete((*I(2), "certain_label")),
            "certain_label None": _set((*I(2), "certain_label"), None),
            "certain_label other": _set((*I(2), "certain_label"), "open_door"),
            "step 0 explanations": _set((*I(0), "explanations"), ["@a1.0"]),
            "step 0 action": _set((*I(0), "action"), "@a1.0"),
            "rejected step explanations []": _set((*I(3), "explanations"), []),
            "rejected step fires lock": _set((*I(3), "explanations"), ["@a1.0"]),
            "rejected step certain_label": _set((*I(3), "certain_label"), None),
        }
        for name, mutate in cases.items():
            with self.subTest(name), self.assertRaises(sa.AttestError):
                self.run_map(MAP_TRACE, mutate)

    def test_unlabelled_step_tampered_is_exit_2(self):
        unlabelled = copy.deepcopy(MAP_TRACE)
        del unlabelled["steps"][2]["action"]
        cases = {
            "explanations []": _set((*I(2), "explanations"), []),
            "explanations <stutter> on a changed state": _set((*I(2), "explanations"), ["<stutter>"]),
            "explanations and certain_label <stutter> on a changed state": lambda r: (
                _set((*I(2), "explanations"), ["<stutter>"])(r), _set((*I(2), "certain_label"), "<stutter>")(r)),
            "explanations <rejected>": _set((*I(2), "explanations"), ["<rejected>"]),
            "explanations <trans> with actions": _set((*I(2), "explanations"), ["<trans>"]),
            "explanations unknown": _set((*I(2), "explanations"), ["@a9.0"]),
            "certain_label not the only explanation": _set((*I(2), "certain_label"), None),
            "internal.action set": _set((*I(2), "action"), "@a1.0"),
            # Fits the structural rule; caught by recomputing the labels between the unique states.
            "explanations another action": lambda r: (
                _set((*I(2), "explanations"), ["open_door"])(r), _set((*I(2), "certain_label"), "open_door")(r)),
        }
        for name, mutate in cases.items():
            with self.subTest(name), self.assertRaises(sa.AttestError):
                self.run_map(unlabelled, mutate)

    def test_rule_catches_a_consistently_wrong_producer(self):
        # A producer bug that the recomputation repeats: only the explanation rule (part 3) can see it.
        orig = sa.trace_refine._check_one_trace
        unlabelled = copy.deepcopy(MAP_TRACE)
        del unlabelled["steps"][2]["action"]

        def wrong(how):
            def run(*a, **k):
                res = orig(*a, **k)
                if len(res["steps"]) > 2 and "explanations" in res["steps"][2]:
                    how(res["steps"][2])
                return res
            return run

        def stutter(st):  # `<stutter>` on a changed observation
            st["explanations"] = ["<stutter>"]; st["certain_label"] = "<stutter>"
            st["internal"].update(explanations=["<stutter>"], certain_label="<stutter>")

        def empty(st):
            st["explanations"] = []; st["internal"]["explanations"] = []

        for trace, how in ((unlabelled, stutter), (MAP_TRACE, empty)):
            with self.subTest(how.__name__), mock.patch.object(sa.trace_refine, "_check_one_trace", wrong(how)):
                with self.assertRaises(sa.AttestError) as cm:
                    self.run_map(trace)
                self.assertIn("do not fit the step", str(cm.exception))

        def rejected_unknown(*a, **k):  # the rejected step names an action the spec does not declare
            res = orig(*a, **k)
            if len(res["steps"]) > 3:
                res["steps"][3]["internal"]["action"] = "@a9.9"
            return res

        with mock.patch.object(sa.trace_refine, "_check_one_trace", rejected_unknown):
            with self.assertRaises(sa.AttestError) as cm:
                self.run_map(MAP_TRACE)
            self.assertIn("t.json step 3: the trace refine report disagrees with the input step", str(cm.exception))

    def test_rule_accepts_unmodified_dsfl_report(self):
        # The same explanation rule on a `.dsl` report, whose `internal` holds the emitted `.xry` names.
        from helpers import cadical_path, KERNEL_BIN
        if cadical_path() is None or not Path(KERNEL_BIN).exists():
            self.skipTest("needs CaDiCaL and xiryu-kernel")
        ex = EXAMPLES / "trace_refine"
        dsl_obs = (ex / "obs_dsl.toml").read_text(encoding="utf-8")
        text = (ex / "good_dsl.jsonl").read_text(encoding="utf-8")
        rep = sa.trace_refine.check_traces("", dsl_obs, [("g", text)], jsonl=True, domain="state_machine",
                                           spec_path=ex / "approval.dsl")
        spec, _decl = sa.trace_refine.load_declarative_spec(ex / "approval.dsl", "state_machine")
        names = [a.name for a in spec.actions]
        sa._check_explanation_rule(rep["traces"], names)  # no error
        self.assertTrue(any(s["internal"]["action"] not in (None, s["action"]) for s in rep["traces"][0]["steps"]))
        labelled = next(i for i, s in enumerate(rep["traces"][0]["steps"]) if s["internal"]["action"] is not None)
        rep["traces"][0]["steps"][labelled]["internal"]["explanations"] = []
        with self.assertRaises(sa.AttestError):
            sa._check_explanation_rule(rep["traces"], names)

    def test_examples_without_maps_keep_their_verdicts(self):
        for lcov, code in (("real.lcov", 0), ("mock.lcov", 4)):
            with self.subTest(lcov):
                rep = sa.attest((EX / "order.xry").read_text(encoding="utf-8"), (EX / "obs.toml").read_text(encoding="utf-8"),
                                [("trace.json", (EX / "trace.json").read_text(encoding="utf-8"))],
                                [(lcov, (EX / lcov).read_text(encoding="utf-8"))],
                                base_dir=EX, source_name="order.xry", src_root=EX)
                self.assertEqual(rep["exit_code"], code, rep)



class AttestReportBindingTest(unittest.TestCase):
    """Second review (Issue #119): every value the report claims is bound to the input (re-projected
    snapshots, recomputed belief graph), types are strict, and the check runs before any field is used.
    Legitimate reports of every shape still get their verdict."""

    ANN = "#: src: svc.py#fn:lock\n"

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.dir = Path(self._td.name)
        (self.dir / "map_svc.py").write_text(MAP_SRC, encoding="utf-8")

    def tearDown(self):
        self._td.cleanup()

    def attest_many(self, traces, *, mutate=None, obs=MAP_OBS, spec=None, lock_hits=0, jsonl=False):
        spec = (spec if spec is not None else MAP_SPEC.format(ann_lock=self.ANN)).replace("svc.py", "map_svc.py")
        lcov = _map_lcov(lock_hits).replace("SF:svc.py", "SF:map_svc.py")
        orig = sa.trace_refine.check_traces

        calls = []

        def patched(*a, **k):
            # Only the report attest judges is tampered; attest's own recomputation (2nd call) is not.
            rep = orig(*a, **k)
            calls.append(1)
            if mutate is not None and len(calls) == 1:
                mutate(rep)
            return rep

        texts = [(n, t if isinstance(t, str) else json.dumps(t)) for n, t in traces]
        with mock.patch.object(sa.trace_refine, "check_traces", patched):
            return sa.attest(spec, obs, texts, [("c.lcov", lcov)], base_dir=self.dir, source_name="s.xry",
                             src_root=self.dir, jsonl=jsonl)

    # ---------------------------------------------------------------- tampering: exit 2
    def test_review2_tampering_is_exit_2(self):
        unlabelled = copy.deepcopy(MAP_TRACE)
        del unlabelled["steps"][2]["action"]
        # A self-consistent report of other input states: step 2 keeps the state (a stutter).
        other = copy.deepcopy(unlabelled)
        other["steps"][2]["state"] = dict(other["steps"][1]["state"])
        other["steps"][3]["state"] = dict(other["steps"][1]["state"])
        del other["steps"][3]["action"], other["steps"][3]["outcome"]
        other_report = sa.trace_refine.check_traces(
            MAP_SPEC.format(ann_lock=""), MAP_OBS, [("t.json", json.dumps(other))])
        self.assertEqual(other_report["status"], "CONFORMS")

        def replace_traces(rep):
            rep["traces"] = copy.deepcopy(other_report["traces"])

        def abstract_none_other_action(rep):
            st = rep["traces"][0]["steps"][2]
            st["abstract"] = None
            st["internal"].update(explanations=["open_door"], certain_label="open_door")

        def abstract_none_size_2(rep):
            abstract_none_other_action(rep)
            rep["traces"][0]["steps"][2]["explained_belief_size"] = 2

        cases = {
            # (trace, mutate)
            "abstract None + other action (unlabelled)": (unlabelled, abstract_none_other_action),
            "abstract None + explained_belief_size 2": (unlabelled, abstract_none_size_2),
            "abstract incomplete": (unlabelled, lambda r: r["traces"][0]["steps"][2]["abstract"].pop("opened")),
            "abstract value": (unlabelled, _set((*S(2), "abstract", "opened"), False)),
            "explained_belief_size": (MAP_TRACE, _set((*S(2), "explained_belief_size"), 2)),
            "explained_belief_size bool": (MAP_TRACE, _set((*S(2), "explained_belief_size"), True)),
            "belief_size": (MAP_TRACE, _set((*S(2), "belief_size"), 3)),
            "report of other input states": (unlabelled, replace_traces),
            "observed value": (MAP_TRACE, _set((*S(2), "observed", "locked[alice]"), False)),
            "observed values of two cells swapped": (MAP_TRACE, lambda r: r["traces"][0]["steps"][2]["observed"].update(
                {"locked[alice]": False, "locked[bob]": True})),
            "observed missing": (MAP_TRACE, _delete((*S(2), "observed"))),
            "step: extra field": (MAP_TRACE, _set((*S(2), "extra"), 1)),
            "ghost": (MAP_TRACE, _set((*S(2), "ghost"), {"g": True})),
            "rank": (MAP_TRACE, _set((*S(2), "rank"), 1)),
            "display action": (MAP_TRACE, _set((*S(2), "action"), "lock(bob)")),
            "trace status missing": (MAP_TRACE, _delete((*T0, "status"))),
            "trace name missing": (MAP_TRACE, _delete((*T0, "trace"))),
            "trace name not a string": (MAP_TRACE, _set((*T0, "trace"), 1)),
            "reason_code missing": (MAP_TRACE, _delete((*T0, "reason_code"))),
            "failed_step missing": (MAP_TRACE, _delete((*T0, "failed_step"))),
            "failed_step / reason_code on CONFORMS": (MAP_TRACE, lambda r: r["traces"][0].update(
                failed_step=2, reason_code="NO_MATCHING_TRANSITION")),
            "failed_step only": (MAP_TRACE, _set((*T0, "failed_step"), 2)),
            "failed_step bool": (MAP_TRACE, _set((*T0, "failed_step"), True)),
            "diagnostic on CONFORMS": (MAP_TRACE, _set((*T0, "diagnostic"), {"detail": "x"})),
            "index True": (MAP_TRACE, _set((*S(1), "index"), True)),
            "index 2.0": (MAP_TRACE, _set((*S(2), "index"), 2.0)),
            "rejected step: unknown action": (MAP_TRACE, _set((*I(3), "action"), "@a9.9")),
            "rejected step: other instance": (MAP_TRACE, _set((*I(3), "action"), "@a1.1")),
            "rejected step: public name": (MAP_TRACE, _set((*I(3), "action"), "lock(alice)")),
            "report not an object": (MAP_TRACE, lambda r: r.clear()),
            "traces not a list": (MAP_TRACE, _set(("traces",), {"t": 1})),
            "trace not an object": (MAP_TRACE, _set(("traces",), ["t.json"])),
        }
        for name, (trace, mutate) in cases.items():
            with self.subTest(name), self.assertRaises(sa.AttestError):
                self.attest_many([("t.json", trace)], mutate=mutate)

    def test_summary_fields_of_a_failing_report(self):
        # Not CONFORMS: no binding check, but every field the summary reads must be there (no KeyError).
        bad_trace = copy.deepcopy(MAP_TRACE)
        bad_trace["steps"][2]["state"]["held"] = ["bob"]  # lock(alice) observed as bob: REFINEMENT_VIOLATED
        self.assertEqual(self.attest_many([("t.json", bad_trace)])["exit_code"], 1)
        for key in ("trace", "status", "reason_code", "failed_step"):
            with self.subTest(key), self.assertRaises(sa.AttestError):
                self.attest_many([("t.json", bad_trace)], mutate=_delete((*T0, key)))
        with self.assertRaises(sa.AttestError):
            self.attest_many([("t.json", bad_trace)], mutate=_set((*T0, "failed_step"), "2"))

    def test_internal_name_written_in_the_input_is_an_error(self):
        for step in (2, 3):  # applied and rejected
            bad = copy.deepcopy(MAP_TRACE)
            bad["steps"][step]["action"] = "@a1.0"
            with self.subTest(step), self.assertRaises(runner.XiryuError) as cm:
                self.attest_many([("t.json", bad)])
            self.assertIn("undeclared action '@a1.0'", str(cm.exception))

    # ---------------------------------------------------------------- legitimate reports: a verdict
    def test_legitimate_reports_keep_their_verdicts(self):
        unlabelled = copy.deepcopy(MAP_TRACE)
        del unlabelled["steps"][2]["action"]
        bob = copy.deepcopy(MAP_TRACE)
        for st in bob["steps"][2:]:
            st["action"] = "lock(bob)"
            st["state"]["held"] = ["bob"]
        cases = {
            "one trace, rejected instance": ([("t.json", MAP_TRACE)], {}, 4, 0),
            "unlabelled step": ([("t.json", unlabelled)], {}, 4, 0),
            "two traces": ([("a.json", MAP_TRACE), ("b.json", bob)], {}, 4, 0),
        }
        for name, (traces, kw, code_unrun, code_run) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.attest_many(traces, **kw)["exit_code"], code_unrun)
                self.assertEqual(self.attest_many(traces, lock_hits=1, **kw)["exit_code"], code_run)
        rep = self.attest_many([("a.json", MAP_TRACE), ("b.json", bob)], lock_hits=1)
        self.assertEqual([(a["action"], a["steps"]) for a in rep["actions"]],
                         [("open_door", 2), ("lock(alice)", 1), ("lock(bob)", 1)])

    def test_legitimate_partitioned_trace(self):
        obs = MAP_OBS.replace("[map]", 'partition_by = "$.id"\n[map]')
        rows = []
        for i, st in enumerate(MAP_TRACE["steps"]):
            for oid in ("o1", "o2"):
                rows.append({**st, "state": {**st["state"], "id": oid}})
        text = "".join(json.dumps(r) + "\n" for r in rows)
        rep = self.attest_many([("p.jsonl", text)], obs=obs, jsonl=True, lock_hits=1)
        self.assertEqual((rep["status"], rep["exit_code"]), ("ATTESTED", 0), rep)
        self.assertEqual([r["trace"] for r in rep["refinement"]["traces"]], ['p.jsonl["o1"]', 'p.jsonl["o2"]'])
        self.assertEqual({a["action"]: a["steps"] for a in rep["actions"]}, {"open_door": 2, "lock(alice)": 2})
        self.assertEqual(self.attest_many([("p.jsonl", text)], obs=obs, jsonl=True)["exit_code"], 4)

    def test_legitimate_hidden_variable_non_unique_then_unique(self):
        # `opened` hidden and unconstrained at step 0: step 0 is non-unique ({false, true}), step 1 is an
        # unlabelled step explained by open_door (false -> true) or a stutter (true -> true), then unique.
        spec = MAP_SPEC.format(ann_lock=self.ANN).replace("init not opened\n", "")
        obs = MAP_OBS.replace("opened = '$.open'\n", "").replace("[map]", 'hidden = ["opened"]\n[map]')
        trace = {"steps": [{"state": {"held": []}}, {"state": {"held": []}},
                           {"action": "lock(alice)", "state": {"held": ["alice"]}}]}
        refine = sa.trace_refine.check_traces(spec.replace("svc.py", "map_svc.py"), obs, [("h.json", json.dumps(trace))])
        steps = refine["traces"][0]["steps"]
        self.assertEqual([s["explained_belief_size"] for s in steps], [2, 1, 1])
        self.assertEqual(steps[0]["abstract"], None)
        self.assertEqual(steps[1]["internal"]["explanations"], ["<stutter>", "open_door"])
        rep = self.attest_many([("h.json", trace)], spec=spec, obs=obs, lock_hits=1)
        self.assertEqual((rep["status"], rep["exit_code"]), ("ATTESTED", 0), rep)
        self.assertEqual({a["action"]: a["fired"] for a in rep["actions"]}, {"open_door": "possible", "lock(alice)": "certain"})
        self.assertEqual(self.attest_many([("h.json", trace)], spec=spec, obs=obs)["exit_code"], 4)

    def test_legitimate_spec_without_actions(self):
        spec = "mode bmc\nsteps 2\nvar a\ninit not a\ntrans next.a\nforbid false\n"
        obs = 'schema = "xiryu-obs/v1"\n[map]\na = \'$.a\'\n'
        trace = {"steps": [{"state": {"a": False}}, {"state": {"a": True}}, {"state": {"a": True}}]}
        refine = sa.trace_refine.check_traces(spec, obs, [("n.json", json.dumps(trace))])
        self.assertEqual([s["internal"]["explanations"] for s in refine["traces"][0]["steps"]],
                         [[], ["<trans>"], ["<stutter>"]])
        rep = self.attest_many([("n.json", trace)], spec=spec, obs=obs)
        self.assertEqual((rep["status"], rep["reason_code"], rep["exit_code"]),
                         ("UNATTESTED_SOURCE_EXECUTION", "NO_FIRED_ACTION", 4), rep)



class AttestProducerFaultTest(unittest.TestCase):
    """Third review (Issue #119): faults injected into the producer (`trace refine`), not into the
    report afterwards.  Each must end as exit 2, never as a verdict."""

    ANN = AttestReportBindingTest.ANN
    setUp, tearDown = AttestReportBindingTest.setUp, AttestReportBindingTest.tearDown
    attest_many = AttestReportBindingTest.attest_many

    def attest_with(self, traces, *, check_traces=None, check_one=None, check_init=True, **kw):
        spec = MAP_SPEC.format(ann_lock=self.ANN).replace("svc.py", "map_svc.py")
        lcov = _map_lcov(kw.pop("lock_hits", 0)).replace("SF:svc.py", "SF:map_svc.py")
        texts = [(n, json.dumps(t)) for n, t in traces]
        patches = []
        if check_traces is not None:
            patches.append(mock.patch.object(sa.trace_refine, "check_traces", check_traces))
        if check_one is not None:
            patches.append(mock.patch.object(sa.trace_refine, "_check_one_trace", check_one))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            return sa.attest(spec, MAP_OBS, texts, [("c.lcov", lcov)], base_dir=self.dir, source_name="s.xry",
                             src_root=self.dir, check_init=check_init)

    def test_producer_shortening_the_shared_input_list(self):
        orig = sa.trace_refine.check_traces
        short = copy.deepcopy(MAP_TRACE)
        short["steps"] = short["steps"][:2]  # drops lock(alice)

        def shortening(spec_text, obs_text, traces, **k):
            traces[:] = [("t.json", json.dumps(short))]  # edits the caller's list in place
            return orig(spec_text, obs_text, traces, **k)

        with self.assertRaises(sa.AttestError) as cm:
            self.attest_with([("t.json", MAP_TRACE)], check_traces=shortening)
        self.assertIn("does not list the 4 input step(s)", str(cm.exception))

    def test_consistently_wrong_producer_on_a_labelled_step(self):
        orig = sa.trace_refine._check_one_trace

        def wrong(how):
            def run(*a, **k):
                res = orig(*a, **k)
                if len(res["steps"]) > 3 and "explanations" in res["steps"][2]:
                    how(res["steps"])
                return res
            return run

        def unlabel(steps):  # lock(alice) (labelled in the input) reported as an unlabelled stutter
            steps[2]["internal"].update(action=None, explanations=["<stutter>"], certain_label="<stutter>")

        def relabel(steps):  # ... reported as open_door
            steps[2]["internal"].update(action="open_door", explanations=["open_door"], certain_label="open_door")

        def applied(steps):  # the rejected step reported as applied
            steps[3]["outcome"] = "applied"

        def index(steps):
            steps[1]["index"] = True

        for how in (unlabel, relabel, applied, index):
            with self.subTest(how.__name__), self.assertRaises(sa.AttestError) as cm:
                self.attest_with([("t.json", MAP_TRACE)], check_one=wrong(how))
            self.assertIn("disagrees with the input step", str(cm.exception))

    def test_top_level_fields_are_bound(self):
        cases = {
            "check_init": _set(("check_init",), False),
            "exit_code": _set(("exit_code",), 1),
            "exit_code bool": _set(("exit_code",), False),
            "coverage": lambda r: r["coverage"]["actions_covered"].append("lock(bob)"),
            "hidden": _set(("hidden",), ["opened"]),
            "premises": _set(("premises", "max_abstract_depth_upper_bound"), 9),
            "assurance_warnings": lambda r: r["assurance_warnings"].append("x"),
            "schema": _set(("schema",), "other"),
            "extra key": _set(("extra",), 1),
            "key removed": _delete(("scope",)),
        }
        for name, mutate in cases.items():
            with self.subTest(name), self.assertRaises(sa.AttestError) as cm:
                self.attest_many([("t.json", MAP_TRACE)], mutate=mutate)
            self.assertIn("differs from the recomputation", str(cm.exception))

    def test_report_made_with_another_check_init(self):
        orig = sa.trace_refine.check_traces

        def no_init(*a, **k):
            return orig(*a, **{**k, "check_init": False})

        calls = []

        def first_only(*a, **k):
            calls.append(1)
            return (no_init if len(calls) == 1 else orig)(*a, **k)

        with self.assertRaises(sa.AttestError) as cm:
            self.attest_with([("t.json", MAP_TRACE)], check_traces=first_only)
        self.assertIn("check_init", str(cm.exception))

    def test_legitimate_no_check_init(self):
        for hits, code in ((0, 4), (1, 0)):
            with self.subTest(hits):
                rep = self.attest_with([("t.json", MAP_TRACE)], check_init=False, lock_hits=hits)
                self.assertEqual((rep["exit_code"], rep["check_init"]), (code, False), rep)

    def test_non_string_keys_end_as_attest_error(self):
        for name, mutate in {
            "step": lambda r: r["traces"][0]["steps"][2].__setitem__(1, "x"),
            "trace": lambda r: r["traces"][0].__setitem__(None, "x"),
            "top level": lambda r: r.__setitem__(("t",), "x"),
            "step, mixed with a string key": lambda r: r["traces"][0]["steps"][2].update({1: "x", "rank": 5}),
            "top level, mixed with a string key": lambda r: r.update({None: "x", "exit_code": 3}),
        }.items():
            with self.subTest(name), self.assertRaises(sa.AttestError):
                self.attest_many([("t.json", MAP_TRACE)], mutate=mutate)


if __name__ == "__main__":
    unittest.main()
