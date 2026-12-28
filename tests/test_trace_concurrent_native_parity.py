"""Parity tests between native Rust `xiryu trace refine --concurrent` and Python
reference `python3 xiryu-forge/delegate.py trace refine --concurrent` (Issue #457 Step 3).

Strictly compares exit codes, `xiryu-trace-refine/v1` (`mode: "concurrent"`) JSON key
presence and insertion order (`observed`, `linearization_states[]`, `reachable_sample[]`,
`start_belief_sample[]`, and absence of internal `var_order`), text report structure,
verdicts, reason codes, DRAT certificates rechecked with `xiryu-kernel`, native exit-4
`REJECTED` zero-cert batch promotion, `keep_inputs` / symlink / hardlink / `./-` guards,
strict history JSON rules, `--strict-obs`, stdin `-`, `--jsonl`, `--json`, `--json-out`,
and native `xiryu trace --help` / group usage errors.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, KERNEL_BIN, REPO, cadical_path, requires_cadical, requires_kernel

TDIR = EXAMPLES / "trace_refine"
_EXE = "xiryu.exe" if sys.platform == "win32" else "xiryu"
NATIVE_BIN = REPO / "xiryu-forge-rs" / "target" / "release" / _EXE


def _state_key_orders(obj, path: str = "") -> list[tuple[str, tuple[str, ...]]]:
    """Capture insertion order of state dictionaries across a concurrent report."""
    out: list[tuple[str, tuple[str, ...]]] = []
    if isinstance(obj, dict):
        leaf = path.rsplit(".", 1)[-1]
        if (
            leaf == "observed"
            or leaf.startswith("linearization_states[")
            or leaf.startswith("reachable_sample[")
            or leaf.startswith("start_belief_sample[")
        ):
            out.append((path, tuple(obj.keys())))
        for k, v in obj.items():
            out.extend(_state_key_orders(v, f"{path}.{k}" if path else k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out.extend(_state_key_orders(v, f"{path}[{i}]"))
    return out


def _norm_report(r: dict) -> dict:
    """Normalize only non-deterministic solver counts and filesystem/prose strings."""
    out = dict(r)
    for k in ("assurance", "scope", "unmodeled"):
        if k in out:
            out[k] = "<text>"
    if "premises" in out and isinstance(out["premises"], dict):
        p = dict(out["premises"])
        p["spec_properties"] = "<text>"
        if p.get("depth_note") is not None:
            p["depth_note"] = "<text>"
        out["premises"] = p
    if "assurance_warnings" in out and isinstance(out["assurance_warnings"], list):
        out["assurance_warnings"] = [w.split(":", 1)[0] for w in out["assurance_warnings"]]
    if "coverage" in out and isinstance(out["coverage"], dict):
        cov = dict(out["coverage"])
        cov["counted_over"] = "<text>"
        out["coverage"] = cov
    traces = []
    for tr in out.get("traces", []):
        t = dict(tr)
        if t.get("certificate") is not None:
            c = dict(t["certificate"])
            for ck in ("claim", "detail", "cross_check", "trusted", "cnf", "drat", "num_vars", "num_clauses"):
                if c.get(ck) is not None:
                    c[ck] = "<cert>"
            t["certificate"] = c
        if isinstance(t.get("diagnostic"), dict):
            d = dict(t["diagnostic"])
            d["detail"] = "<detail>"
            t["diagnostic"] = d
        if t.get("replay") is not None:
            t["replay"] = "<replay>"
        traces.append(t)
    out["traces"] = traces
    return out


def _run_pair(argv: list[str], *, cwd: Path, stdin: str | None = None, env_extra: dict | None = None):
    base_env = dict(os.environ)
    base_env.setdefault("XIRYU_CADICAL", cadical_path() or "")
    base_env.setdefault("XIRYU_KERNEL", str(KERNEL_BIN))
    if env_extra:
        base_env.update(env_extra)
    nat = subprocess.run(
        [str(NATIVE_BIN), *argv],
        cwd=str(cwd),
        env=base_env,
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    py = subprocess.run(
        [sys.executable, str(REPO / "xiryu-forge" / "delegate.py"), *argv],
        cwd=str(cwd),
        env=base_env,
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    return nat, py


def _run_native(argv: list[str], *, cwd: Path, stdin: str | None = None, env_extra: dict | None = None):
    base_env = dict(os.environ)
    base_env.setdefault("XIRYU_CADICAL", cadical_path() or "")
    base_env.setdefault("XIRYU_KERNEL", str(KERNEL_BIN))
    if env_extra:
        base_env.update(env_extra)
    return subprocess.run(
        [str(NATIVE_BIN), *argv],
        cwd=str(cwd),
        env=base_env,
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )


def _write_fake_reject_kernel(path: Path) -> None:
    """Fake xiryu-kernel implementing protocol 2 that always rejects DRAT proofs (exit 1)."""
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--protocol" ]; then\n'
        '  echo "xiryu-kernel protocol 2"\n'
        "  exit 0\n"
        "fi\n"
        "echo 'REJECTED: fake kernel rejection'\n"
        "exit 1\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@requires_cadical
@requires_kernel
class TraceConcurrentNativeParityTest(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        self.assertTrue(NATIVE_BIN.is_file(), f"native binary not built: {NATIVE_BIN}")
        self._td = tempfile.TemporaryDirectory()
        self.t = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _assert_json_parity(self, argv: list[str], *, stdin: str | None = None, expected_exit: int | None = None):
        nat, py = _run_pair(argv, cwd=self.t, stdin=stdin)
        self.assertEqual(nat.returncode, py.returncode, f"exit mismatch\nnat: {nat.stdout}{nat.stderr}\npy: {py.stdout}{py.stderr}")
        if expected_exit is not None:
            self.assertEqual(nat.returncode, expected_exit, nat.stdout + nat.stderr)
        self.assertEqual(nat.stderr, "", nat.stderr)
        self.assertEqual(py.stderr, "", py.stderr)
        nat_obj = json.loads(nat.stdout)
        py_obj = json.loads(py.stdout)
        self.assertNotIn("var_order", nat_obj)
        self.assertEqual(list(nat_obj.keys()), list(py_obj.keys()))
        self.assertEqual(_state_key_orders(nat_obj), _state_key_orders(py_obj))
        self.assertEqual(_norm_report(nat_obj), _norm_report(py_obj))
        return nat_obj, py_obj, nat.stdout, py.stdout

    def test_shipped_counter_examples_conforms_and_non_linearizable_and_certs(self):
        spec = str(TDIR / "counter.xry")
        obs = str(TDIR / "obs_counter.toml")
        lin = str(TDIR / "counter_linearizable.jsonl")
        lost = str(TDIR / "counter_lost_update.jsonl")

        # 1. CONFORMS (0), compact --json & text
        nat_obj, _, nat_raw, _ = self._assert_json_parity(
            ["trace", "refine", "--concurrent", "--jsonl", "--json", spec, obs, lin],
            expected_exit=0,
        )
        self.assertEqual(nat_raw.count("\n"), 1)
        self.assertEqual(nat_obj["status"], "CONFORMS")
        self.assertEqual(nat_obj["linearizability"], "linearized")
        self.assertEqual(nat_obj["mode"], "concurrent")
        nat_txt, py_txt = _run_pair(["trace", "refine", "--concurrent", "--jsonl", spec, obs, lin], cwd=self.t)
        self.assertEqual((nat_txt.returncode, nat_txt.stderr), (0, ""))
        self.assertEqual(nat_txt.stdout, py_txt.stdout)

        # 2. NON_LINEARIZABLE (1) + --emit-certificate DRAT recheck
        nat_certs = self.t / "nat_certs"
        py_certs = self.t / "py_certs"
        nat = _run_native(
            ["trace", "refine", "--concurrent", "--jsonl", "--json", "--emit-certificate", str(nat_certs), spec, obs, lost],
            cwd=self.t,
        )
        py = subprocess.run(
            [sys.executable, str(REPO / "xiryu-forge" / "delegate.py"),
             "trace", "refine", "--concurrent", "--jsonl", "--json", "--emit-certificate", str(py_certs), spec, obs, lost],
            cwd=str(self.t),
            env={**os.environ, "XIRYU_CADICAL": cadical_path() or "", "XIRYU_KERNEL": str(KERNEL_BIN)},
            capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        self.assertEqual((nat.returncode, py.returncode), (1, 1), nat.stdout + nat.stderr)
        nat_j = json.loads(nat.stdout)
        py_j = json.loads(py.stdout)
        self.assertEqual(list(nat_j.keys()), list(py_j.keys()))
        self.assertEqual(_norm_report(nat_j), _norm_report(py_j))
        cert = nat_j["traces"][0]["certificate"]
        self.assertEqual(cert["status"], "KERNEL_ACCEPTED")
        self.assertIn("xiryu-kernel", cert["trusted"])
        self.assertIn("satisfiable", cert["cross_check"])
        cnf_p = Path(cert["cnf"])
        drat_p = Path(cert["drat"])
        self.assertTrue(cnf_p.is_file() and drat_p.is_file())
        recheck = subprocess.run(
            [str(KERNEL_BIN), str(cnf_p), str(drat_p)],
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
        self.assertEqual(recheck.returncode, 0, recheck.stdout + recheck.stderr)
        self.assertIn("VERIFIED", recheck.stdout)

        # Text report with certificate line
        nat_t = _run_native(
            ["trace", "refine", "--concurrent", "--jsonl", "--emit-certificate", str(self.t / "txt_certs"), spec, obs, lost],
            cwd=self.t,
        )
        self.assertEqual(nat_t.returncode, 1, nat_t.stderr)
        self.assertIn("[trace] Result: NON_LINEARIZABLE", nat_t.stdout)
        self.assertIn("[trace]   certificate: KERNEL_ACCEPTED", nat_t.stdout)

    def test_outcome_error_init_assume_coverage_and_invalid_trace(self):
        spec = self.t / "s.xry"
        obs = self.t / "o.toml"
        spec.write_text(
            "mode bmc\nsteps 4\nint ctr 0..3\ninit ctr == 0\nassume ctr != 3\n"
            "action inc: ctr < 2 => next.ctr == ctr + 1\n"
            "action noop: ctr >= 0 => unchanged(ctr)\n"
            "forbid false\n",
            encoding="utf-8",
        )
        obs.write_text(
            'schema = "xiryu-obs/v1"\n'
            '[map]\nctr = "$.ctr"\n'
            '[op.inc]\npost = { ctr = "$.response.value" }\n'
            '[op.noop]\npost = { ctr = "$.response.value" }\n',
            encoding="utf-8",
        )

        def write_hist(name: str, recs: list[dict]) -> str:
            p = self.t / name
            p.write_text(json.dumps({"history": recs}), encoding="utf-8")
            return str(p)

        # OUTCOME_ERROR (1) with --emit-certificate -> NOT_APPLICABLE
        h_err = write_hist("err.json", [
            {"seq": 0, "state": {"ctr": 0}},
            {"id": "e1", "action": "inc", "outcome": "error", "start_seq": 1, "end_seq": 2},
            {"seq": 3, "state": {"ctr": 0}},
        ])
        nat_e = _run_native(
            ["trace", "refine", "--concurrent", "--json", "--emit-certificate", str(self.t / "ec"), str(spec), str(obs), h_err],
            cwd=self.t,
        )
        py_e = subprocess.run(
            [sys.executable, str(REPO / "xiryu-forge" / "delegate.py"),
             "trace", "refine", "--concurrent", "--json", "--emit-certificate", str(self.t / "ecp"), str(spec), str(obs), h_err],
            cwd=str(self.t),
            env={**os.environ, "XIRYU_CADICAL": cadical_path() or "", "XIRYU_KERNEL": str(KERNEL_BIN)},
            capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        self.assertEqual((nat_e.returncode, py_e.returncode), (1, 1), nat_e.stderr)
        ne_j, pe_j = json.loads(nat_e.stdout), json.loads(py_e.stdout)
        self.assertEqual(_norm_report(ne_j), _norm_report(pe_j))
        self.assertEqual(ne_j["traces"][0]["reason_code"], "OUTCOME_ERROR")
        self.assertEqual(ne_j["traces"][0]["certificate"]["status"], "NOT_APPLICABLE")
        self.assertFalse((self.t / "ec").exists())

        # INIT_VIOLATED (1) + --no-check-init (0)
        h_init = write_hist("init_bad.json", [{"seq": 0, "state": {"ctr": 1}}])
        nj, _, _, _ = self._assert_json_parity(
            ["trace", "refine", "--concurrent", "--json", str(spec), str(obs), h_init],
            expected_exit=1,
        )
        self.assertEqual(nj["traces"][0]["reason_code"], "INIT_VIOLATED")
        nj_noinit, _, _, _ = self._assert_json_parity(
            ["trace", "refine", "--concurrent", "--no-check-init", "--json", str(spec), str(obs), h_init],
            expected_exit=0,
        )
        self.assertIn("UNCHECKED_START", nj_noinit["assurance_warnings"][0])

        # ASSUME_VIOLATED (1)
        h_assume = write_hist("assume_bad.json", [{"seq": 0, "state": {"ctr": 3}}])
        nj, _, _, _ = self._assert_json_parity(
            ["trace", "refine", "--concurrent", "--no-check-init", "--json", str(spec), str(obs), h_assume],
            expected_exit=1,
        )
        self.assertEqual(nj["traces"][0]["reason_code"], "ASSUME_VIOLATED")

        # COVERAGE_INSUFFICIENT (3)
        h_cov = write_hist("cov.json", [
            {"seq": 0, "state": {"ctr": 0}},
            {"id": "i1", "action": "inc", "start_seq": 1, "end_seq": 2, "response": {"value": 1}},
            {"seq": 3, "state": {"ctr": 1}},
        ])
        nj, _, _, _ = self._assert_json_parity(
            ["trace", "refine", "--concurrent", "--require-action-coverage", "--json", str(spec), str(obs), h_cov],
            expected_exit=3,
        )
        self.assertEqual(nj["status"], "COVERAGE_INSUFFICIENT")
        self.assertEqual(nj["coverage"]["actions_uncovered"], ["noop"])

        # INVALID_TRACE (5): all 4 diagnostic.item paths (snapshot/op x MAP_NOT_TOTAL/UNMAPPED_FIELD)
        h_mt = write_hist("mt.json", [{"seq": 0, "state": {"ctr": 9}}])
        nj, _, _, _ = self._assert_json_parity(
            ["trace", "refine", "--concurrent", "--json", str(spec), str(obs), h_mt],
            expected_exit=5,
        )
        self.assertEqual(nj["traces"][0]["reason_code"], "MAP_NOT_TOTAL")
        self.assertEqual(nj["traces"][0]["diagnostic"]["item"], "map ctr")

        h_sum = write_hist("snap_um.json", [{"seq": 0, "state": {"ctr": 0, "extra": 1}}])
        nj, _, _, _ = self._assert_json_parity(
            ["trace", "refine", "--concurrent", "--json", str(spec), str(obs), h_sum],
            expected_exit=5,
        )
        self.assertEqual(nj["traces"][0]["reason_code"], "UNMAPPED_FIELD")
        self.assertEqual(nj["traces"][0]["diagnostic"]["item"], "$.extra")

        h_omt = write_hist("op_mt.json", [
            {"seq": 0, "state": {"ctr": 0}},
            {"id": "i1", "action": "inc", "start_seq": 1, "end_seq": 2, "response": {"value": 9}},
            {"seq": 3, "state": {"ctr": 1}},
        ])
        nj, _, _, _ = self._assert_json_parity(
            ["trace", "refine", "--concurrent", "--json", str(spec), str(obs), h_omt],
            expected_exit=5,
        )
        self.assertEqual(nj["traces"][0]["reason_code"], "MAP_NOT_TOTAL")
        self.assertEqual(nj["traces"][0]["diagnostic"]["item"], "operation 'i1' [op.inc] post.ctr")

        h_um = write_hist("um.json", [
            {"seq": 0, "state": {"ctr": 0}},
            {"id": "i1", "action": "inc", "start_seq": 1, "end_seq": 2, "response": {"value": 1, "extra": 42}},
            {"seq": 3, "state": {"ctr": 1}},
        ])
        nj, _, _, _ = self._assert_json_parity(
            ["trace", "refine", "--concurrent", "--json", str(spec), str(obs), h_um],
            expected_exit=5,
        )
        self.assertEqual(nj["traces"][0]["reason_code"], "UNMAPPED_FIELD")
        self.assertEqual(nj["traces"][0]["diagnostic"]["item"], "$.response.extra")

    def test_stdin_json_out_hidden_and_rejected_operations(self):
        spec = self.t / "lock.xry"
        obs = self.t / "lock.toml"
        spec.write_text(
            "mode bmc\nsteps 4\nvar held\nvar secret\ninit not held and not secret\n"
            "action acquire: not held => next.held and next.secret\n"
            "action release: held => not next.held and not next.secret\n"
            "forbid false\n",
            encoding="utf-8",
        )
        obs.write_text(
            'schema = "xiryu-obs/v1"\nhidden = ["secret"]\n[map]\nheld = "$.held"\n',
            encoding="utf-8",
        )
        body = json.dumps({"history": [
            {"seq": 0, "state": {"held": False}},
            {"id": "a1", "action": "acquire", "outcome": "applied", "start_seq": 1, "end_seq": 4},
            {"id": "r1", "action": "acquire", "outcome": "rejected", "start_seq": 2, "end_seq": 3},
            {"id": "rel", "action": "release", "outcome": "applied", "start_seq": 5, "end_seq": 6},
            {"seq": 7, "state": {"held": False}},
        ]})
        nat_j, _, _, _ = self._assert_json_parity(
            ["trace", "refine", "--concurrent", "--json", str(spec), str(obs), "-"],
            stdin=body,
            expected_exit=0,
        )
        self.assertEqual(nat_j["traces"][0]["trace"], "<stdin>")
        self.assertEqual(nat_j["coverage"]["rejected_operations"], 1)
        self.assertEqual(nat_j["coverage"]["overlapping_action_pairs"], ["acquire || acquire"])

        # --json-out PATH and --json-out -
        out_path = self.t / "out" / "report.json"
        nat_out = _run_native(
            ["trace", "refine", "--concurrent", "--json-out", str(out_path), str(spec), str(obs), "-"],
            stdin=body,
            cwd=self.t,
        )
        self.assertEqual((nat_out.returncode, nat_out.stderr), (0, ""))
        self.assertIn("[trace] Result: CONFORMS (linearized)", nat_out.stdout)
        self.assertEqual(json.loads(out_path.read_text(encoding="utf-8"))["status"], "CONFORMS")

        nat_dash = _run_native(
            ["trace", "refine", "--concurrent", "--json-out", "-", str(spec), str(obs), "-"],
            stdin=body,
            cwd=self.t,
        )
        self.assertEqual((nat_dash.returncode, nat_dash.stderr), (0, ""))
        self.assertIn("\n", nat_dash.stdout.rstrip("\n"))
        self.assertEqual(json.loads(nat_dash.stdout)["status"], "CONFORMS")

    def test_error_cases_parity_and_overwrite_guards(self):
        spec = self.t / "e.xry"
        obs = self.t / "e.toml"
        spec.write_text(
            "mode bmc\nsteps 2\nint ctr 0..30\ninit ctr == 0\n"
            "action inc: ctr < 30 => next.ctr == ctr + 1\nforbid false\n",
            encoding="utf-8",
        )
        obs.write_text('schema = "xiryu-obs/v1"\n[map]\nctr = "$.ctr"\n', encoding="utf-8")
        good = self.t / "good.json"
        good.write_text(json.dumps({"history": [{"seq": 0, "state": {"ctr": 0}}]}), encoding="utf-8")

        def write_raw(name: str, text: str) -> str:
            p = self.t / name
            p.write_text(text, encoding="utf-8")
            return str(p)

        # Malformed histories (all exit 2)
        bad_histories = {
            "empty": '{"history": []}',
            "unknown_top": '{"history": [{"seq": 0, "state": {"ctr": 0}}], "extra": 1}',
            "dup_key": '{"history": [{"seq": 0, "seq": 0, "state": {"ctr": 0}}]}',
            "nan": '{"history": [{"seq": 0, "state": {"ctr": NaN}}]}',
            "bool_seq": '{"history": [{"seq": true, "state": {"ctr": 0}}]}',
            "dup_seq": json.dumps({"history": [
                {"seq": 0, "state": {"ctr": 0}},
                {"action": "inc", "start_seq": 0, "end_seq": 1},
            ]}),
            "bad_interval": json.dumps({"history": [
                {"seq": 0, "state": {"ctr": 0}},
                {"action": "inc", "start_seq": 2, "end_seq": 2},
            ]}),
            "unmatched_missing_end": json.dumps({"history": [
                {"seq": 0, "state": {"ctr": 0}},
                {"action": "inc", "start_seq": 1},
            ]}),
            "no_init_snap": json.dumps({"history": [
                {"action": "inc", "start_seq": 1, "end_seq": 2},
                {"seq": 3, "state": {"ctr": 1}},
            ]}),
            "non_quiescent": json.dumps({"history": [
                {"seq": 0, "state": {"ctr": 0}},
                {"action": "inc", "start_seq": 1, "end_seq": 3},
                {"seq": 2, "state": {"ctr": 0}},
            ]}),
            "unknown_action": json.dumps({"history": [
                {"seq": 0, "state": {"ctr": 0}},
                {"action": "bogus", "start_seq": 1, "end_seq": 2},
            ]}),
            "max_concurrency_25": json.dumps({"history": [
                {"seq": 0, "state": {"ctr": 0}},
                *[{"id": f"o{i}", "action": "inc", "start_seq": i + 1, "end_seq": 100 + i} for i in range(25)],
                {"seq": 200, "state": {"ctr": 25}},
            ]}),
        }
        for label, text in bad_histories.items():
            with self.subTest(case=label):
                hp = write_raw(f"bad_{label}.json", text)
                nat, py = _run_pair(["trace", "refine", "--concurrent", str(spec), str(obs), hp], cwd=self.t)
                self.assertEqual((nat.returncode, py.returncode), (2, 2), f"{label}: nat={nat.stderr} py={py.stderr}")
                self.assertEqual(nat.stdout, "")

        # Rejected obs features: partition_by, ghost, rank
        for label, body in (
            ("partition_by", 'schema = "xiryu-obs/v1"\npartition_by = "$.id"\n[map]\nctr = "$.ctr"\n'),
            ("ghost", 'schema = "xiryu-obs/v1"\n[map]\nctr = "$.ctr"\n[ghost.g]\ntype = "bool"\ninit = "false"\nnext = "ghost.g"\n'),
            ("rank", 'schema = "xiryu-obs/v1"\nrank = "$.ctr"\n[map]\nctr = "$.ctr"\n'),
        ):
            with self.subTest(obs=label):
                op = write_raw(f"obs_{label}.toml", body)
                nat, py = _run_pair(["trace", "refine", "--concurrent", str(spec), op, str(good)], cwd=self.t)
                self.assertEqual((nat.returncode, py.returncode), (2, 2), f"{label}: nat={nat.stderr} py={py.stderr}")

        # --domain / --check-properties conflicts (exact message match)
        for flag, extra in (("--domain", ["workflow"]), ("--check-properties", [])):
            with self.subTest(conflict=flag):
                nat, py = _run_pair(
                    ["trace", "refine", "--concurrent", flag, *extra, str(spec), str(obs), str(good)],
                    cwd=self.t,
                )
                self.assertEqual((nat.returncode, py.returncode), (2, 2))
                self.assertEqual(nat.stderr, py.stderr)

        # Unsupported map / set declarations (Issue #119) fail closed with exit 2.
        for label, mspec, mobs, mhist in (
            (
                "map",
                "mode bmc\nsteps 2\nmap m : a | b -> bool = false\naction flip: not m[a] => next.m[a]\nforbid false\n",
                'schema = "xiryu-obs/v1"\n[map]\n"m[a]" = "$.a"\n"m[b]" = "$.b"\n',
                [{"seq": 0, "state": {"a": False, "b": False}}],
            ),
            (
                "set",
                "mode bmc\nsteps 2\nset s : a | b = {}\naction add: not s[a] => next.s[a]\nforbid false\n",
                'schema = "xiryu-obs/v1"\n[map]\n"s[a]" = "$.a"\n"s[b]" = "$.b"\n',
                [{"seq": 0, "state": {"a": False, "b": False}}],
            ),
        ):
            with self.subTest(unsupported_decl=label):
                mp = write_raw(f"{label}.xry", mspec)
                mo = write_raw(f"{label}.toml", mobs)
                mh = write_raw(f"{label}.json", json.dumps({"history": mhist}))
                nat, py = _run_pair(["trace", "refine", "--concurrent", mp, mo, mh], cwd=self.t)
                self.assertEqual((nat.returncode, py.returncode), (2, 2), f"nat={nat.stderr} py={py.stderr}")
                self.assertEqual(nat.stdout, "")
                self.assertIn("does not support `map` / `set` declarations", nat.stderr)
                self.assertEqual(nat.stderr, py.stderr)

        # --strict-obs warning rejection
        obs_const = write_raw(
            "obs_const.toml",
            'schema = "xiryu-obs/v1"\n[map]\nctr = "$.ctr"\n[op.inc]\npre = { ctr = "0" }\n',
        )
        nat, py = _run_pair(["trace", "refine", "--concurrent", "--strict-obs", str(spec), obs_const, str(good)], cwd=self.t)
        self.assertEqual((nat.returncode, py.returncode), (2, 2), f"nat={nat.stderr} py={py.stderr}")

        # Overwrite guards: spec.xry/, symlink, hardlink, and input `./-` / `./-/` / abs `-`
        sym_to_spec = self.t / "sym_spec.json"
        os.symlink(spec, sym_to_spec)
        hard_to_spec = self.t / "hard_spec.json"
        os.link(spec, hard_to_spec)
        spec_orig = spec.read_text(encoding="utf-8")
        for out_arg in (f"{spec}/", str(sym_to_spec), str(hard_to_spec)):
            with self.subTest(out_arg=out_arg):
                p = _run_native(
                    ["trace", "refine", "--concurrent", "--json-out", out_arg, str(spec), str(obs), str(good)],
                    cwd=self.t,
                )
                self.assertEqual(p.returncode, 2, f"{out_arg}: {p.stdout}{p.stderr}")
        self.assertEqual(spec.read_text(encoding="utf-8"), spec_orig)

        # Input `./-` protected from overwrite via `--json-out` `./-`, `./-/`, and absolute path
        dash_hist = self.t / "-"
        dash_body = json.dumps({"history": [{"seq": 0, "state": {"ctr": 0}}]})
        dash_hist.write_text(dash_body, encoding="utf-8")
        for out_arg in (str(dash_hist), "./-", "./-/"):
            with self.subTest(dash_out_arg=out_arg):
                p = _run_native(
                    ["trace", "refine", "--concurrent", "--json-out", out_arg, str(spec), str(obs), "./-"],
                    cwd=self.t,
                )
                self.assertEqual(p.returncode, 2, f"{out_arg}: {p.stdout}{p.stderr}")
        self.assertEqual(dash_hist.read_text(encoding="utf-8"), dash_body)

        # Redirected regular-file stdin (`-` and `/dev/stdin`) protected on Unix (Step 2 #191 hardening).
        if os.name != "nt":
            good_orig = good.read_text(encoding="utf-8")
            for in_arg in ("-", "/dev/stdin"):
                with self.subTest(stdin_overwrite=in_arg), open(good, "r", encoding="utf-8") as fh:
                    p = subprocess.run(
                        [str(NATIVE_BIN), "trace", "refine", "--concurrent", "--json-out", str(good), str(spec), str(obs), in_arg],
                        cwd=str(self.t),
                        env={**os.environ, "XIRYU_CADICAL": cadical_path() or "", "XIRYU_KERNEL": str(KERNEL_BIN)},
                        stdin=fh,
                        capture_output=True, text=True, encoding="utf-8", timeout=60,
                    )
                    self.assertEqual(p.returncode, 2, f"{in_arg}: {p.stdout}{p.stderr}")
            self.assertEqual(good.read_text(encoding="utf-8"), good_orig)

    def test_kernel_rejection_exits_4_with_zero_certificates_written(self):
        fake_k = self.t / "fake_kernel.sh"
        _write_fake_reject_kernel(fake_k)
        certs = self.t / "certs_rej"
        nat = _run_native(
            [
                "trace", "refine", "--concurrent", "--jsonl", "--json",
                "--emit-certificate", str(certs),
                str(TDIR / "counter.xry"),
                str(TDIR / "obs_counter.toml"),
                str(TDIR / "counter_lost_update.jsonl"),
            ],
            cwd=self.t,
            env_extra={"XIRYU_KERNEL": str(fake_k)},
        )
        self.assertEqual(nat.returncode, 4, nat.stdout + nat.stderr)
        obj = json.loads(nat.stdout)
        self.assertEqual(obj["status"], "REJECTED")
        self.assertEqual(obj["exit_code"], 4)
        self.assertEqual(obj["traces"][0]["certificate"]["status"], "KERNEL_REJECTED")
        self.assertNotIn("cnf", obj["traces"][0]["certificate"])
        self.assertNotIn("drat", obj["traces"][0]["certificate"])
        self.assertFalse(certs.exists())

    def test_trace_group_help_and_usage_errors_are_native(self):
        for argv, want_code in (
            (["trace", "--help"], 0),
            (["trace", "-h"], 0),
            (["trace", "-hx=x"], 0),
            (["trace", "-h=x"], 2),
            (["trace", "--he"], 0),
            (["trace", "--bogus", "--help"], 0),
            (["trace", "--bogus", "refine"], 2),
            (["trace", "--bogus", "refine", "--concurrent", "--domain", "foo", "a", "b", "c"], 2),
            (["trace"], 2),
            (["trace", "--"], 2),
            (["trace", "bogus"], 2),
            (["trace", "--", "--help"], 2),
            (["trace", "--help=x"], 2),
            (["trace", "-h-"], 2),
            (["trace", "--jsonl", "check", "a", "b"], 2),
            (["trace", "--bogus", "check", "--help"], 0),
            (["trace", "--bogus", "refine", "--help"], 0),
            (["trace", "--bogus", "attest", "--help"], 0),
        ):
            with self.subTest(argv=argv):
                nat, py = _run_pair(argv, cwd=self.t)
                self.assertEqual(nat.returncode, py.returncode, f"nat={nat.stderr} py={py.stderr}")
                self.assertEqual(nat.returncode, want_code)
                if argv in (["trace", "--help"], ["trace", "-h"], ["trace", "-hx=x"], ["trace", "--he"], ["trace", "--bogus", "--help"]):
                    self.assertIn("usage: xiryu trace [-h] {check,refine,attest} ...", nat.stdout)
                    self.assertIn("native xiryu binary", nat.stdout)
                elif want_code == 2 and "unrecognized" in py.stderr:
                    self.assertEqual(nat.stderr, py.stderr)
                elif want_code == 2:
                    self.assertIn(py.stderr.splitlines()[-1], nat.stderr)

    def test_codex_r1_regressions_parity(self):
        # Major #2: 17 explicit `next.x == x` bool vars stay in write set and hit MAX_SUCCESSOR_ENUM (exit 2).
        names = [f"v{i}" for i in range(17)]
        decls = "\n".join(f"var {n}" for n in names)
        inits = " and ".join(f"not {n}" for n in names)
        eff = " and ".join(f"next.{n} == {n}" for n in names)
        sp2 = self.t / "frame17.xry"
        ob2 = self.t / "frame17.toml"
        hi2 = self.t / "frame17.json"
        sp2.write_text(f"mode bmc\nsteps 2\n{decls}\ninit {inits}\naction stay: true => {eff}\nforbid false\n", encoding="utf-8")
        map_lines = "\n".join(f'{n} = "$.{n}"' for n in names)
        ob2.write_text(f'schema = "xiryu-obs/v1"\n[map]\n{map_lines}\n', encoding="utf-8")
        st = {n: False for n in names}
        hi2.write_text(json.dumps({"history": [
            {"seq": 0, "state": st},
            {"id": "s1", "action": "stay", "start_seq": 1, "end_seq": 2},
            {"seq": 3, "state": st},
        ]}), encoding="utf-8")
        nat, py = _run_pair(["trace", "refine", "--concurrent", str(sp2), str(ob2), str(hi2)], cwd=self.t)
        self.assertEqual((nat.returncode, py.returncode), (2, 2), f"nat={nat.stderr} py={py.stderr}")

        # Major #3: ignore container with descendant mapping gives 1 read + 1 ignored -> CONFORMS under --strict-obs.
        sp3 = self.t / "ign.xry"
        ob3 = self.t / "ign.toml"
        hi3 = self.t / "ign.json"
        sp3.write_text("mode bmc\nsteps 2\nvar x\ninit not x\naction flip: not x => next.x\nforbid false\n", encoding="utf-8")
        ob3.write_text('schema = "xiryu-obs/v1"\nignore = ["$.obj"]\n[map]\nx = "$.obj.x"\n', encoding="utf-8")
        hi3.write_text(json.dumps({"history": [{"seq": 0, "state": {"obj": {"x": False, "extra": 0}}}]}), encoding="utf-8")
        nj3, _, _, _ = self._assert_json_parity(
            ["trace", "refine", "--concurrent", "--strict-obs", "--json", str(sp3), str(ob3), str(hi3)],
            expected_exit=0,
        )
        self.assertEqual(nj3["obs_audit"]["leaf_values"], {"read": 1, "ignored": 1, "unmapped": 0})

        # Minor #5: valid LTL spec with `fair flip` -> CONFORMS (exit 0).
        sp5 = self.t / "ltl_fair.xry"
        ob5 = self.t / "ltl_fair.toml"
        hi5 = self.t / "ltl_fair.json"
        sp5.write_text("mode ltl\nsteps 2\nvar x\ninit not x\naction flip: not x => next.x\nfair flip\neventually x\n", encoding="utf-8")
        ob5.write_text('schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n', encoding="utf-8")
        hi5.write_text(json.dumps({"history": [
            {"seq": 0, "state": {"x": False}},
            {"id": "f1", "action": "flip", "start_seq": 1, "end_seq": 2},
            {"seq": 3, "state": {"x": True}},
        ]}), encoding="utf-8")
        self._assert_json_parity(["trace", "refine", "--concurrent", "--json", str(sp5), str(ob5), str(hi5)], expected_exit=0)

        # Minor #6: deterministic witness across repeated runs on 3 overlapping rejected ops.
        hi6 = self.t / "det.json"
        hi6.write_text(json.dumps({"history": [
            {"seq": 0, "state": {"x": True}},
            {"id": "r1", "action": "flip", "outcome": "rejected", "start_seq": 1, "end_seq": 6},
            {"id": "r2", "action": "flip", "outcome": "rejected", "start_seq": 2, "end_seq": 5},
            {"id": "r3", "action": "flip", "outcome": "rejected", "start_seq": 3, "end_seq": 4},
            {"seq": 7, "state": {"x": True}},
        ]}), encoding="utf-8")
        orders = set()
        for _ in range(5):
            r = _run_native(["trace", "refine", "--concurrent", "--no-check-init", "--json", str(sp3), str(ob5), str(hi6)], cwd=self.t)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            orders.add(tuple(o["id"] for o in json.loads(r.stdout)["traces"][0]["linearization"]))
        self.assertEqual(len(orders), 1, f"nondeterministic witnesses: {orders}")

        # Minor #7: snapshot unmapped key containing comma preserves full path `$["x, y"]`.
        hi7 = self.t / "comma.json"
        hi7.write_text(json.dumps({"history": [{"seq": 0, "state": {"x": False, "x, y": 1}}]}), encoding="utf-8")
        nj7, _, _, _ = self._assert_json_parity(
            ["trace", "refine", "--concurrent", "--json", str(sp3), str(ob5), str(hi7)],
            expected_exit=5,
        )
        self.assertEqual(nj7["traces"][0]["diagnostic"]["item"], '$["x, y"]')

        # Minor #8: arbitrary-precision seq (> u64::MAX) -> CONFORMS (exit 0).
        hi8 = self.t / "bigseq.json"
        hi8.write_text(
            '{"history": ['
            '{"seq": 18446744073709551616, "state": {"x": false}}, '
            '{"id": "f1", "action": "flip", "start_seq": 18446744073709551617, "end_seq": 18446744073709551618}, '
            '{"seq": 18446744073709551619, "state": {"x": true}}]}',
            encoding="utf-8",
        )
        nj8, _, _, _ = self._assert_json_parity(
            ["trace", "refine", "--concurrent", "--json", str(sp3), str(ob5), str(hi8)],
            expected_exit=0,
        )
        self.assertEqual(nj8["traces"][0]["linearization"][0]["start_seq"], 18446744073709551617)
        self.assertEqual(nj8["traces"][0]["linearization"][0]["end_seq"], 18446744073709551618)


if __name__ == "__main__":
    unittest.main()
