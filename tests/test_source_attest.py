"""Tests for source-execution attestation (`xiryu.py trace attest`, issue #29 Phase 2).

`#: src:` annotations of the actions that explain trace steps are matched against LCOV coverage; a
fired action whose production location was not executed is `UNATTESTED_SOURCE_EXECUTION` (exit 4).
The example in `examples/source_attest/` is re-run under `tests/lcov_tracer.py`, so the committed
LCOV / trace files are checked against a real execution of the real and the mock harness.
"""
from __future__ import annotations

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

        def patched(*a, **k):
            rep = orig(*a, **k)
            if mutate is not None:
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
            self.assertIn("t.json step 2: the trace refine report has no explanations", str(cm.exception))

    def test_unknown_label_is_an_error(self):
        def rename(rep):
            rep["traces"][0]["steps"][2]["internal"]["explanations"] = ["Finish"]
        with self.assertRaises(sa.AttestError) as cm:
            self.plain([("D", None, None), ("S", "submit", None), ("F", "finish", None)], rename)
        self.assertIn("not actions of the spec: 'Finish'", str(cm.exception))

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

    def test_attest_reading_display_labels_is_an_error_not_attested(self):
        # Fault: the internal field carries the public (display) labels, i.e. the label conversion is
        # applied on one side only.  Must be exit 2, never a verdict with lock(alice) silently unfired.
        def public_in_internal(rep):
            for info in rep["traces"][0]["steps"]:
                info["internal"]["explanations"] = list(info["explanations"])
                info["internal"]["certain_label"] = info["certain_label"]
        with self.assertRaises(sa.AttestError) as cm:
            self.map_attest(mutate=public_in_internal)
        self.assertIn("'lock(alice)'", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
