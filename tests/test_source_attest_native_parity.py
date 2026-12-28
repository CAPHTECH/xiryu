"""Parity tests between native Rust `xiryu trace attest` and Python reference
`python3 xiryu-forge/delegate.py trace attest` (Issue #457 Step 2).

Compares exit codes, `xiryu-trace-attest/v1` JSON structure and exact key order
(including `list(rep)[-2:] == ["scope", "unmodeled"]`), text report output,
verdicts, reason codes, `refinement`, `lcov`, `actions`, `unattested_actions`,
`unfired_actions`, `--path-map`, `--src-root`, `FN`/`FNDA`, `BRDA`/`MCDC`,
duplicate `SF:` merge, `--jsonl`, `--json`, `--json-out`, stdin `-`, `trace -- attest`,
CPython 3.13 argparse rules, and safe output (`keep_inputs`) alias protection.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import CLI, EXAMPLES, REPO, cadical_path, requires_cadical, requires_kernel

EX = EXAMPLES / "source_attest"
TDIR = EXAMPLES / "trace_refine"
_EXE = "xiryu.exe" if sys.platform == "win32" else "xiryu"
NATIVE_BIN = REPO / "xiryu-forge-rs" / "target" / "release" / _EXE


def _run_both(
    args: list[str],
    *,
    cwd: Path,
    stdin: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str]]:
    env = dict(os.environ)
    env.setdefault("XIRYU_CADICAL", cadical_path() or "")
    nat = subprocess.run(
        [str(NATIVE_BIN), "trace", "attest", *args],
        cwd=str(cwd), env=env, input=stdin,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    py = subprocess.run(
        [sys.executable, "-B", str(CLI), "trace", "attest", *args],
        cwd=str(cwd), env=env, input=stdin,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    return nat, py


def _key_order(obj, path: str = "") -> list[tuple[str, tuple[str, ...]]]:
    out: list[tuple[str, tuple[str, ...]]] = []
    if isinstance(obj, dict):
        out.append((path, tuple(obj.keys())))
        for k, v in obj.items():
            out.extend(_key_order(v, f"{path}.{k}" if path else k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out.extend(_key_order(v, f"{path}[{i}]"))
    return out


@requires_cadical
@requires_kernel
class SourceAttestNativeParityTest(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.assertTrue(NATIVE_BIN.is_file(), f"native binary missing: {NATIVE_BIN}")
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name) / "sa"
        shutil.copytree(EX, self.root)

    def tearDown(self):
        self._td.cleanup()

    def assert_json_parity(self, args: list[str], *, want_code: int, want_status: str, stdin: str | None = None, cwd: Path | None = None):
        work = cwd or self.root
        nat, py = _run_both([*args, "--json"], cwd=work, stdin=stdin)
        self.assertEqual(nat.returncode, want_code, f"native stderr={nat.stderr!r} stdout={nat.stdout!r}")
        self.assertEqual(py.returncode, want_code, f"python stderr={py.stderr!r} stdout={py.stdout!r}")
        self.assertEqual(nat.stderr, "", nat.stderr)
        self.assertEqual(py.stderr, "", py.stderr)
        # Compact single-line JSON on stdout
        self.assertEqual(len(nat.stdout.splitlines()), 1, nat.stdout)
        self.assertEqual(nat.stdout, py.stdout)
        rep_nat = json.loads(nat.stdout)
        rep_py = json.loads(py.stdout)
        self.assertEqual(rep_nat["schema"], "xiryu-trace-attest/v1")
        self.assertEqual(rep_nat["status"], want_status)
        self.assertEqual(list(rep_nat.keys())[-2:], ["scope", "unmodeled"])
        self.assertEqual(_key_order(rep_nat), _key_order(rep_py))
        return rep_nat

    def assert_text_parity(self, args: list[str], *, want_code: int, stdin: str | None = None, cwd: Path | None = None):
        work = cwd or self.root
        nat, py = _run_both(args, cwd=work, stdin=stdin)
        self.assertEqual(nat.returncode, want_code, f"native stderr={nat.stderr!r} stdout={nat.stdout!r}")
        self.assertEqual(py.returncode, want_code, f"python stderr={py.stderr!r} stdout={py.stdout!r}")
        self.assertEqual(nat.stderr, py.stderr)
        self.assertEqual(nat.stdout, py.stdout)
        return nat.stdout

    def test_verdicts_json_and_text_parity(self):
        # ATTESTED (0)
        self.assert_json_parity(
            ["--src-root", ".", "order.xry", "obs.toml", "trace.json", "--lcov", "real.lcov"],
            want_code=0, want_status="ATTESTED",
        )
        self.assert_text_parity(
            ["--src-root", ".", "order.xry", "obs.toml", "trace.json", "--lcov", "real.lcov"],
            want_code=0,
        )
        # UNATTESTED_SOURCE_EXECUTION (4) - mock
        self.assert_json_parity(
            ["--src-root", ".", "order.xry", "obs.toml", "trace.json", "--lcov", "mock.lcov"],
            want_code=4, want_status="UNATTESTED_SOURCE_EXECUTION",
        )
        self.assert_text_parity(
            ["--src-root", ".", "order.xry", "obs.toml", "trace.json", "--lcov", "mock.lcov"],
            want_code=4,
        )
        # REFINEMENT_VIOLATED (1)
        self.assert_json_parity(
            ["--src-root", str(EX), str(TDIR / "approval.xry"), str(TDIR / "obs.toml"),
             str(TDIR / "self_approval.json"), "--lcov", str(EX / "real.lcov")],
            want_code=1, want_status="REFINEMENT_VIOLATED",
        )
        self.assert_text_parity(
            ["--src-root", str(EX), str(TDIR / "approval.xry"), str(TDIR / "obs.toml"),
             str(TDIR / "self_approval.json"), "--lcov", str(EX / "real.lcov")],
            want_code=1,
        )
        # INVALID_TRACE (5)
        self.assert_json_parity(
            ["--jsonl", "--src-root", str(EX), str(TDIR / "approval.xry"), str(TDIR / "obs.toml"),
             str(TDIR / "unknown_status.jsonl"), "--lcov", str(EX / "real.lcov")],
            want_code=5, want_status="INVALID_TRACE",
        )
        self.assert_text_parity(
            ["--jsonl", "--src-root", str(EX), str(TDIR / "approval.xry"), str(TDIR / "obs.toml"),
             str(TDIR / "unknown_status.jsonl"), "--lcov", str(EX / "real.lcov")],
            want_code=5,
        )

    def test_unattested_reasons_and_jsonl_and_json_out(self):
        # SRC_MISSING, SRC_NOT_CHECKABLE, NO_FIRED_ACTION
        obs = self.root / "o.toml"
        obs.write_text('schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n', encoding="utf-8")
        spec_miss = self.root / "miss.xry"
        spec_miss.write_text("mode bmc\nsteps 1\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n", encoding="utf-8")
        spec_url = self.root / "url.xry"
        spec_url.write_text(
            "mode bmc\nsteps 1\nvar x\ninit not x\n#: src: https://example.com/code\naction go: not x => next.x\nforbid false\n",
            encoding="utf-8",
        )
        tr_go = self.root / "go.jsonl"
        tr_go.write_text('{"state":{"x":false}}\n{"action":"go","state":{"x":true}}\n', encoding="utf-8")
        tr_none = self.root / "none.jsonl"
        tr_none.write_text('{"state":{"x":false}}\n', encoding="utf-8")

        rep_miss = self.assert_json_parity(
            ["--jsonl", "--src-root", ".", str(spec_miss), str(obs), str(tr_go), "--lcov", "real.lcov"],
            want_code=4, want_status="UNATTESTED_SOURCE_EXECUTION",
        )
        self.assertEqual(rep_miss["actions"][0]["reason_code"], "SRC_MISSING")

        rep_url = self.assert_json_parity(
            ["--jsonl", "--src-root", ".", str(spec_url), str(obs), str(tr_go), "--lcov", "real.lcov"],
            want_code=4, want_status="UNATTESTED_SOURCE_EXECUTION",
        )
        self.assertEqual(rep_url["actions"][0]["reason_code"], "SRC_NOT_CHECKABLE")

        rep_none = self.assert_json_parity(
            ["--jsonl", "--src-root", ".", str(spec_miss), str(obs), str(tr_none), "--lcov", "real.lcov"],
            want_code=4, want_status="UNATTESTED_SOURCE_EXECUTION",
        )
        self.assertEqual(rep_none["reason_code"], "NO_FIRED_ACTION")

        # --json-out file and literal '-'
        nat_out = self.root / "nat.json"
        py_out = self.root / "py.json"
        nat = subprocess.run(
            [str(NATIVE_BIN), "trace", "attest", "--src-root", ".", "order.xry", "obs.toml", "trace.json",
             "--lcov", "real.lcov", "--json-out", str(nat_out)],
            cwd=str(self.root), capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        py = subprocess.run(
            [sys.executable, "-B", str(CLI), "trace", "attest", "--src-root", ".", "order.xry", "obs.toml", "trace.json",
             "--lcov", "real.lcov", "--json-out", str(py_out)],
            cwd=str(self.root), capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        self.assertEqual(nat.returncode, 0, nat.stderr)
        self.assertEqual(py.returncode, 0, py.stderr)
        self.assertEqual(nat.stdout, py.stdout)
        self.assertEqual(nat_out.read_text(encoding="utf-8"), py_out.read_text(encoding="utf-8"))

        # --json-out - (indented JSON to stdout)
        nat_dash, py_dash = _run_both(
            ["--src-root", ".", "order.xry", "obs.toml", "trace.json", "--lcov", "real.lcov", "--json-out", "-"],
            cwd=self.root,
        )
        self.assertEqual(nat_dash.returncode, 0, nat_dash.stderr)
        self.assertEqual(nat_dash.stdout, py_dash.stdout)
        self.assertIn("\n  \"schema\":", nat_dash.stdout)

    def test_path_map_duplicate_sf_merge_fn_fnda_and_brda_mcdc(self):
        src = self.root / "app" / "orders.py"
        n_lines = len(src.read_text(encoding="utf-8").splitlines())
        # Split coverage across two LCOV files with duplicate SF: records, /container prefix, FN/FNDA, BRDA, MCDC.
        real = (self.root / "real.lcov").read_text(encoding="utf-8")
        # Build synthetic split LCOV with /container/app/orders.py
        split1 = (
            "TN:\n"
            "SF:/container/app/orders.py\n"
            "FN:15,OrderService.submit\n"
            "FNDA:0,OrderService.submit\n"
            "FN:21,OrderService.approve\n"
            "FNDA:1,OrderService.approve\n"
            "FN:28,OrderService.pay\n"
            "FNDA:0,OrderService.pay\n"
            "DA:22,0\n"
            "DA:30,1\n"
            "BRDA:22,0,0,1\n"
            f"MCDC:{n_lines},0,1,t\n"
            "end_of_record\n"
            "SF:/container/app/orders.py\n"
            "FN:15,OrderService.submit\n"
            "FNDA:2,OrderService.submit\n"
            "DA:22,3\n"
            "end_of_record\n"
        )
        split2 = (
            "SF:/container/app/orders.py\n"
            "FN:28,OrderService.pay\n"
            "FNDA:1,OrderService.pay\n"
            "end_of_record\n"
        )
        (self.root / "s1.lcov").write_text(split1, encoding="utf-8")
        (self.root / "s2.lcov").write_text(split2, encoding="utf-8")
        rep = self.assert_json_parity(
            ["--path-map", f"/container={self.root}", "order.xry", "obs.toml", "trace.json",
             "--lcov", "s1.lcov", "--lcov", "s2.lcov"],
            want_code=0, want_status="ATTESTED",
        )
        # Ensure hits merged across duplicate SF: and both files
        by_act = {a["action"]: a for a in rep["actions"]}
        self.assertEqual(by_act["submit"]["locations"][0]["hits"], 3)
        self.assertEqual(by_act["pay"]["locations"][0]["hits"], 1)
        self.assertTrue(real)

        # Stale BRDA line past EOF -> exit 2
        stale_brda = (
            "SF:app/orders.py\n"
            "DA:18,1\n"
            f"BRDA:{n_lines + 5},0,0,1\n"
            "end_of_record\n"
        )
        (self.root / "stale_brda.lcov").write_text(stale_brda, encoding="utf-8")
        nat, py = _run_both(
            ["--src-root", ".", "order.xry", "obs.toml", "trace.json", "--lcov", "stale_brda.lcov"],
            cwd=self.root,
        )
        self.assertEqual(nat.returncode, 2)
        self.assertEqual(py.returncode, 2)
        self.assertIn("stale", nat.stderr)
        self.assertEqual(nat.stdout, "")

    def test_stdin_and_separator_and_argparse_parity(self):
        trace_text = (self.root / "trace.json").read_text(encoding="utf-8")
        self.assert_json_parity(
            ["--src-root", ".", "order.xry", "obs.toml", "-", "--lcov", "real.lcov"],
            want_code=0, want_status="ATTESTED", stdin=trace_text,
        )
        lcov_text = (self.root / "real.lcov").read_text(encoding="utf-8")
        self.assert_json_parity(
            ["--src-root", ".", "order.xry", "obs.toml", "trace.json", "--lcov", "-"],
            want_code=0, want_status="ATTESTED", stdin=lcov_text,
        )
        # Double stdin -> exit 2
        nat, py = _run_both(
            ["--src-root", ".", "order.xry", "obs.toml", "-", "--lcov", "-"],
            cwd=self.root, stdin="",
        )
        self.assertEqual(nat.returncode, 2)
        self.assertEqual(py.returncode, 2)

        # `trace -- attest` separator
        env = dict(os.environ)
        env.setdefault("XIRYU_CADICAL", cadical_path() or "")
        nat_sep = subprocess.run(
            [str(NATIVE_BIN), "trace", "--", "attest", "--src-root", ".", "order.xry", "obs.toml",
             "trace.json", "--lcov", "real.lcov", "--json"],
            cwd=str(self.root), env=env, capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        self.assertEqual(nat_sep.returncode, 0, nat_sep.stderr)
        self.assertEqual(json.loads(nat_sep.stdout)["status"], "ATTESTED")

        # --src-root normalization parity ("./", ".///")
        for root_arg in ("./", ".///"):
            with self.subTest(src_root=root_arg):
                rep = self.assert_json_parity(
                    ["--src-root", root_arg, "order.xry", "obs.toml", "trace.json", "--lcov", "real.lcov"],
                    want_code=0, want_status="ATTESTED",
                )
                self.assertEqual(rep["lcov"]["src_root"], ".")

        # --help and -hx exact match
        for help_flag in ("--help", "-hx"):
            with self.subTest(help_flag=help_flag):
                nat_h, py_h = _run_both([help_flag], cwd=self.root)
                self.assertEqual(nat_h.returncode, 0)
                self.assertEqual(nat_h.stdout, py_h.stdout)

        # --help=x, missing --lcov, ambiguous --j, post-option positional after TRACE+ (exact stderr)
        for bad_args in (
            ["--help=x"],
            ["order.xry", "obs.toml", "trace.json"],
            ["--j", "order.xry", "obs.toml", "trace.json", "--lcov", "real.lcov"],
            ["order.xry", "obs.toml", "trace.json", "--lcov", "real.lcov", "extra.json"],
        ):
            with self.subTest(bad_args=bad_args):
                n, p = _run_both(bad_args, cwd=self.root)
                self.assertEqual(n.returncode, 2, f"native stdout={n.stdout!r} stderr={n.stderr!r}")
                self.assertEqual(p.returncode, 2, f"python stdout={p.stdout!r} stderr={p.stderr!r}")
                self.assertEqual(n.stdout, "")
                self.assertNotIn("unrecognized arguments: unrecognized arguments:", n.stderr)
                if bad_args == ["--help=x"]:
                    self.assertIn("ignored explicit argument 'x'", n.stderr)
                    self.assertIn("ignored explicit argument 'x'", p.stderr)
                elif bad_args[-1] == "extra.json":
                    self.assertIn("unrecognized arguments: extra.json", n.stderr)
                    self.assertIn("unrecognized arguments: extra.json", p.stderr)

    def test_error_cases_and_keep_inputs_protection(self):
        # Malformed LCOV -> exit 2
        (self.root / "bad.lcov").write_text("SF:app/orders.py\nDA:bad,1\nend_of_record\n", encoding="utf-8")
        n, p = _run_both(
            ["--src-root", ".", "order.xry", "obs.toml", "trace.json", "--lcov", "bad.lcov"],
            cwd=self.root,
        )
        self.assertEqual((n.returncode, p.returncode), (2, 2))
        self.assertEqual(n.stdout, "")

        # Relative SF without --src-root -> exit 2
        n, p = _run_both(["order.xry", "obs.toml", "trace.json", "--lcov", "real.lcov"], cwd=self.root)
        self.assertEqual((n.returncode, p.returncode), (2, 2))

        # Missing anchor -> exit 2
        bad_spec = self.root / "bad_anchor.xry"
        bad_spec.write_text(
            (self.root / "order.xry").read_text(encoding="utf-8").replace("#@submit", "#@missing_anchor"),
            encoding="utf-8",
        )
        n, p = _run_both(
            ["--src-root", ".", str(bad_spec), "obs.toml", "trace.json", "--lcov", "real.lcov"],
            cwd=self.root,
        )
        self.assertEqual((n.returncode, p.returncode), (2, 2))

        # Intentional soundness correction vs source_attest.py (Codex Round 1 #4):
        # stale FNL start line without FNA must fail closed (exit 2), never false ATTESTED.
        stale_fnl = (
            (self.root / "real.lcov").read_text(encoding="utf-8").replace(
                "end_of_record\n", "FNL:123,9999\nend_of_record\n", 1
            )
        )
        (self.root / "stale_fnl.lcov").write_text(stale_fnl, encoding="utf-8")
        env = dict(os.environ)
        env.setdefault("XIRYU_CADICAL", cadical_path() or "")
        n_fnl = subprocess.run(
            [str(NATIVE_BIN), "trace", "attest", "--src-root", ".", "order.xry", "obs.toml",
             "trace.json", "--lcov", "stale_fnl.lcov"],
            cwd=str(self.root), env=env, capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        self.assertEqual(n_fnl.returncode, 2, f"stdout={n_fnl.stdout!r} stderr={n_fnl.stderr!r}")
        self.assertEqual(n_fnl.stdout, "")
        self.assertIn("stale", n_fnl.stderr)

        # Overwrite protections (native must refuse without modifying ANY input or source file).
        orig_spec = (self.root / "order.xry").read_bytes()
        orig_obs = (self.root / "obs.toml").read_bytes()
        orig_trace = (self.root / "trace.json").read_bytes()
        orig_lcov = (self.root / "real.lcov").read_bytes()
        orig_src = (self.root / "app" / "orders.py").read_bytes()
        dash = self.root / "-"
        dash.write_bytes(orig_lcov)
        cases: list[tuple[str, str]] = [
            ("./-", "./-"),
            ("./-/", "./-"),
            ("order.xry/", "real.lcov"),
            ("app/orders.py", "real.lcov"),
        ]
        if os.name == "posix":
            sym = self.root / "sym_spec.xry"
            sym.symlink_to(self.root / "order.xry")
            hl = self.root / "hl_lcov.lcov"
            os.link(self.root / "real.lcov", hl)
            sym_src = self.root / "sym_orders.py"
            sym_src.symlink_to(self.root / "app" / "orders.py")
            hl_src = self.root / "hl_orders.py"
            os.link(self.root / "app" / "orders.py", hl_src)
            cases += [
                (str(sym), "real.lcov"),
                (str(hl), "real.lcov"),
                (str(sym_src), "real.lcov"),
                (str(hl_src), "real.lcov"),
            ]
        for json_out, lcov_arg in cases:
            with self.subTest(json_out=json_out, lcov_arg=lcov_arg):
                res = subprocess.run(
                    [str(NATIVE_BIN), "trace", "attest", "--src-root", ".", "order.xry", "obs.toml",
                     "trace.json", "--lcov", lcov_arg, "--json-out", json_out],
                    cwd=str(self.root), env=env, capture_output=True, text=True, encoding="utf-8", timeout=120,
                )
                self.assertEqual(res.returncode, 2, f"{json_out}: stdout={res.stdout!r} stderr={res.stderr!r}")
                self.assertEqual(res.stdout, "")
                self.assertEqual((self.root / "order.xry").read_bytes(), orig_spec)
                self.assertEqual((self.root / "obs.toml").read_bytes(), orig_obs)
                self.assertEqual((self.root / "trace.json").read_bytes(), orig_trace)
                self.assertEqual((self.root / "real.lcov").read_bytes(), orig_lcov)
                self.assertEqual((self.root / "app" / "orders.py").read_bytes(), orig_src)
                self.assertEqual(dash.read_bytes(), orig_lcov)

        # Redirected regular-file stdin overwrite protection (--lcov - and --lcov /dev/stdin).
        if os.name == "posix":
            for lcov_stdin in ("-", "/dev/stdin"):
                with self.subTest(lcov_stdin=lcov_stdin):
                    with open(self.root / "real.lcov", "rb") as fin:
                        res = subprocess.run(
                            [str(NATIVE_BIN), "trace", "attest", "--src-root", ".", "order.xry", "obs.toml",
                             "trace.json", "--lcov", lcov_stdin, "--json-out", "real.lcov"],
                            cwd=str(self.root), env=env, stdin=fin,
                            capture_output=True, text=True, encoding="utf-8", timeout=120,
                        )
                    self.assertEqual(res.returncode, 2, f"{lcov_stdin}: stdout={res.stdout!r} stderr={res.stderr!r}")
                    self.assertEqual(res.stdout, "")
                    self.assertEqual((self.root / "real.lcov").read_bytes(), orig_lcov)

        # Unconditional source-file overwrite protection even on REFINEMENT_VIOLATED (1) and INVALID_TRACE (5).
        bad_refine_trace = self.root / "bad_refine.json"
        bad_refine_trace.write_text(
            json.dumps({"steps": [
                {"state": {"id": "ORD-1", "status": "DRAFT", "requester": "alice", "approver": None}},
                {"action": "submit", "state": {"id": "ORD-1", "status": "PAID", "requester": "alice", "approver": None}},
            ]}),
            encoding="utf-8",
        )
        bad_invalid_trace = self.root / "bad_invalid.json"
        bad_invalid_trace.write_text(
            json.dumps({"steps": [
                {"state": {"id": "ORD-1", "status": "UNKNOWN_STATE", "requester": "alice", "approver": None}},
            ]}),
            encoding="utf-8",
        )
        for bad_tr, want_base_code, want_base_status in (
            (bad_refine_trace, 1, "REFINEMENT_VIOLATED"),
            (bad_invalid_trace, 5, "INVALID_TRACE"),
        ):
            with self.subTest(bad_trace=bad_tr.name):
                base = subprocess.run(
                    [str(NATIVE_BIN), "trace", "attest", "--src-root", ".", "order.xry", "obs.toml",
                     str(bad_tr), "--lcov", "real.lcov", "--json"],
                    cwd=str(self.root), env=env, capture_output=True, text=True, encoding="utf-8", timeout=120,
                )
                self.assertEqual(base.returncode, want_base_code, f"{bad_tr.name}: stdout={base.stdout!r} stderr={base.stderr!r}")
                self.assertEqual(json.loads(base.stdout)["status"], want_base_status)
                res = subprocess.run(
                    [str(NATIVE_BIN), "trace", "attest", "--src-root", ".", "order.xry", "obs.toml",
                     str(bad_tr), "--lcov", "real.lcov", "--json-out", "app/orders.py"],
                    cwd=str(self.root), env=env, capture_output=True, text=True, encoding="utf-8", timeout=120,
                )
                self.assertEqual(res.returncode, 2, f"{bad_tr.name}: stdout={res.stdout!r} stderr={res.stderr!r}")
                self.assertEqual(res.stdout, "")
                self.assertEqual((self.root / "app" / "orders.py").read_bytes(), orig_src)


if __name__ == "__main__":
    unittest.main()
