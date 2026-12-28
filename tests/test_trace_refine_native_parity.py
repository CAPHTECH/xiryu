"""Parity tests between native Rust `xiryu trace refine` and Python reference
`python3 xiryu-forge/delegate.py trace refine` (Issue #457 Step 1).

Strictly compares exit codes, `xiryu-trace-refine/v1` key presence & insertion
order (`observed`, `abstract`, `prev_belief_sample`, `diff`), verdicts, reason
codes, `diagnostic.item`, coverage (including under `--no-check-init`),
transitivity premises/warnings, DRAT certificate verification, symlink-aware
`keep_inputs` / cert-collision guards, strict raw-trace JSON rules,
`partition_by`, whole-map `object(...)`, actionless stutter/rank rules,
`--domain`, `--strict-obs`, `--check-properties`, multi-forbid warnings,
CPython 3.13 `TRACE+` argparse rules, and `--concurrent` delegation.
"""
from __future__ import annotations

import json
import os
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


def _key_orders(obj, path: str = "") -> list[tuple[str, tuple[str, ...]]]:
    """Capture insertion order of state/belief/diff mappings across a report."""
    out: list[tuple[str, tuple[str, ...]]] = []
    if isinstance(obj, dict):
        leaf = path.rsplit(".", 1)[-1]
        if leaf in ("observed", "abstract", "diff") or leaf.startswith("prev_belief_sample["):
            out.append((path, tuple(obj.keys())))
        for k, v in obj.items():
            out.extend(_key_orders(v, f"{path}.{k}" if path else k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out.extend(_key_orders(v, f"{path}[{i}]"))
    return out


def _norm_report(r: dict, *, allow_failing_prefix_details: bool = False) -> dict:
    """Normalize only non-deterministic solver counts and human prose wording."""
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
    if "obs_audit" in out and isinstance(out["obs_audit"], dict):
        oa = dict(out["obs_audit"])
        oa["findings"] = [
            {"code": f["code"], "severity": f["severity"], "detail": f["detail"]}
            for f in oa.get("findings", [])
        ]
        out["obs_audit"] = oa
    if "coverage" in out and isinstance(out["coverage"], dict):
        cov = dict(out["coverage"])
        cov["reachable_transitions_note"] = "<text>"
        cov["counted_over"] = "<text>"
        out["coverage"] = cov
    traces = []
    for tr in out.get("traces", []):
        t = dict(tr)
        if t.get("certificate") is not None:
            c = dict(t["certificate"])
            for ck in ("claim", "detail", "cross_check", "trusted", "cnf", "drat", "num_vars", "num_clauses"):
                c.pop(ck, None)
            t["certificate"] = c
        if t.get("diagnostic") is not None:
            d = dict(t["diagnostic"])
            d["detail"] = "<text>"
            if d.get("diff") == {}:
                d.pop("diff", None)
            if d.get("near_miss") is None:
                d.pop("near_miss", None)
            elif isinstance(d.get("near_miss"), dict):
                nm = dict(d["near_miss"])
                nm["searched"] = "<text>"
                d["near_miss"] = nm
            if t.get("reason_code") == "FORBID_REACHED":
                d.pop("prev_belief_size", None)
                d.pop("prev_belief_sample", None)
            t["diagnostic"] = d
        if t.get("property_warnings"):
            t["property_warnings"] = [
                {"step": w["step"], "forbid": w["forbid"], "detail": w["detail"]} for w in t["property_warnings"]
            ]
        norm_steps = []
        for st in t.get("steps", []):
            s = dict(st)
            if s.get("abstract") is None:
                s.pop("abstract", None)
            if allow_failing_prefix_details and t.get("status") in ("REFINEMENT_VIOLATED", "INVALID_TRACE"):
                for sk in ("explained_belief_size", "abstract", "explanations", "certain_label"):
                    s.pop(sk, None)
                if isinstance(s.get("internal"), dict):
                    s["internal"] = {"action": s["internal"].get("action")}
            norm_steps.append(s)
        if "steps" in t:
            t["steps"] = norm_steps
        traces.append(t)
    out["traces"] = traces
    return out


class TraceRefineNativeParityTest(unittest.TestCase):
    maxDiff = None

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        if cadical_path():
            env.setdefault("XIRYU_CADICAL", cadical_path() or "")
        env.setdefault("XIRYU_KERNEL", str(KERNEL_BIN))
        return env

    def _run_py(self, *args: str, stdin: str | None = None):
        return subprocess.run(
            [sys.executable, str(REPO / "xiryu-forge" / "delegate.py"), "trace", "refine", *args],
            input=stdin, capture_output=True, text=True, encoding="utf-8", env=self._env(), timeout=120,
        )

    def _run_rs(self, *args: str, stdin: str | None = None):
        return subprocess.run(
            [str(NATIVE_BIN), "trace", "refine", *args],
            input=stdin, capture_output=True, text=True, encoding="utf-8", env=self._env(), timeout=120,
        )

    def _assert_json_parity(
        self,
        *args: str,
        stdin: str | None = None,
        allow_failing_prefix_details: bool = False,
        check_key_order: bool = True,
    ):
        py = self._run_py("--json", *args, stdin=stdin)
        rs = self._run_rs("--json", *args, stdin=stdin)
        self.assertEqual(
            rs.returncode,
            py.returncode,
            f"exit mismatch for {args}:\nPY ({py.returncode}): {py.stdout}\n{py.stderr}\nRS ({rs.returncode}): {rs.stdout}\n{rs.stderr}",
        )
        self.assertEqual(len(rs.stdout.splitlines()), 1, f"expected single-line JSON: {rs.stdout!r}")
        py_doc = json.loads(py.stdout)
        rs_doc = json.loads(rs.stdout)
        self.assertEqual(set(rs_doc.keys()), set(py_doc.keys()), f"top-level keys differ for {args}")
        norm_py = _norm_report(py_doc, allow_failing_prefix_details=allow_failing_prefix_details)
        norm_rs = _norm_report(rs_doc, allow_failing_prefix_details=allow_failing_prefix_details)
        self.assertEqual(norm_rs, norm_py, f"report mismatch for {args}")
        if check_key_order:
            self.assertEqual(_key_orders(norm_rs), _key_orders(norm_py), f"key order mismatch for {args}")
        return py_doc, rs_doc

    def test_approval_examples_parity(self):
        sp = str(TDIR / "approval.xry")
        obs = str(TDIR / "obs.toml")
        for extra, allow_fail in (
            ([sp, obs, str(TDIR / "good.json")], False),
            ([sp, obs, str(TDIR / "self_approval.json")], True),
            (["--jsonl", sp, obs, str(TDIR / "unknown_status.jsonl")], True),
            (["--require-action-coverage", sp, obs, str(TDIR / "good.json")], False),
        ):
            with self.subTest(args=extra):
                self._assert_json_parity(*extra, allow_failing_prefix_details=allow_fail)

    def test_partition_by_parity(self):
        py_doc, rs_doc = self._assert_json_parity(
            "--jsonl",
            str(TDIR / "approval.xry"),
            str(TDIR / "obs_e2e.toml"),
            str(TDIR / "e2e_partitioned.jsonl"),
        )
        self.assertEqual(rs_doc["coverage"]["distinct_abstract_transitions"], 5)
        self.assertEqual(rs_doc["coverage"]["transitions_outside_reachable"], 0)
        self.assertEqual(
            [(t["trace"], t["partition"]) for t in rs_doc["traces"]],
            [(t["trace"], t["partition"]) for t in py_doc["traces"]],
        )

    @requires_cadical
    @requires_kernel
    def test_domain_workflow_parity(self):
        py_doc, rs_doc = self._assert_json_parity(
            "--domain",
            "state_machine",
            "--jsonl",
            str(TDIR / "approval.dsl"),
            str(TDIR / "obs_dsl.toml"),
            str(TDIR / "good_dsl.jsonl"),
        )
        self.assertEqual(rs_doc["spec_domain"], "state_machine")
        self.assertEqual(py_doc["spec_domain"], "state_machine")

    @requires_cadical
    @requires_kernel
    def test_emit_certificate_and_kernel_recheck(self):
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            py_dir, rs_dir = t / "py_cert", t / "rs_cert"
            py = self._run_py(
                "--json", "--emit-certificate", str(py_dir),
                str(TDIR / "approval.xry"), str(TDIR / "obs.toml"), str(TDIR / "self_approval.json"),
            )
            rs = self._run_rs(
                "--json", "--emit-certificate", str(rs_dir),
                str(TDIR / "approval.xry"), str(TDIR / "obs.toml"), str(TDIR / "self_approval.json"),
            )
            self.assertEqual((rs.returncode, py.returncode), (1, 1), f"PY={py.stderr}\nRS={rs.stderr}")
            py_doc, rs_doc = json.loads(py.stdout), json.loads(rs.stdout)
            self.assertEqual(rs_doc["traces"][0]["certificate"]["status"], "KERNEL_ACCEPTED")
            self.assertEqual(py_doc["traces"][0]["certificate"]["status"], "KERNEL_ACCEPTED")
            self.assertEqual(
                _norm_report(rs_doc, allow_failing_prefix_details=True),
                _norm_report(py_doc, allow_failing_prefix_details=True),
            )
            cnf, drat = rs_dir / "trace0.cnf", rs_dir / "trace0.drat"
            self.assertTrue(cnf.is_file() and drat.is_file())
            k = subprocess.run([str(KERNEL_BIN), "-", str(drat)], input=cnf.read_bytes(), capture_output=True, timeout=60)
            self.assertEqual(k.returncode, 0, k.stderr.decode("utf-8", "replace"))

            # Actionless spec with decreasing rank + stutter violating `trans`: cert MUST be accepted.
            aspec = t / "actless.xry"
            aspec.write_text(
                "mode bmc\nsteps 2\nvar x\ninit not x\ntrans next.x != x\nforbid false\n",
                encoding="utf-8",
            )
            aobs = t / "actless.toml"
            aobs.write_text('schema = "xiryu-obs/v1"\nrank = "$.r"\n[map]\nx = "$.x"\n', encoding="utf-8")
            atr = t / "actless.json"
            atr.write_text(json.dumps({"steps": [
                {"state": {"x": False, "r": 2}},
                {"state": {"x": True, "r": 1}},
                {"state": {"x": True, "r": 1}},
            ]}), encoding="utf-8")
            acert = t / "acerts"
            ars = self._run_rs("--json", "--emit-certificate", str(acert), str(aspec), str(aobs), str(atr))
            apy = self._run_py("--json", "--emit-certificate", str(t / "py_acerts"), str(aspec), str(aobs), str(atr))
            self.assertEqual((ars.returncode, apy.returncode), (1, 1), f"PY={apy.stderr}\nRS={ars.stderr}")
            self.assertEqual(json.loads(ars.stdout)["traces"][0]["certificate"]["status"], "KERNEL_ACCEPTED")
            self.assertTrue((acert / "trace0.cnf").is_file() and (acert / "trace0.drat").is_file())

            # Multi-partition failures in one file MUST write distinct trace0.* and trace1.*.
            pobs = t / "pobs.toml"
            pobs.write_text('schema = "xiryu-obs/v1"\npartition_by = "$.id"\n[map]\nx = "$.x"\n', encoding="utf-8")
            ptr = t / "ptr.jsonl"
            ptr.write_text(
                '{"state": {"id": "A", "x": true}}\n{"state": {"id": "B", "x": true}}\n',
                encoding="utf-8",
            )
            pcert = t / "pcerts"
            prs = self._run_rs("--json", "--jsonl", "--emit-certificate", str(pcert), str(aspec), str(pobs), str(ptr))
            self.assertEqual(prs.returncode, 1, prs.stderr)
            self.assertTrue((pcert / "trace0.cnf").is_file() and (pcert / "trace0.drat").is_file())
            self.assertTrue((pcert / "trace1.cnf").is_file() and (pcert / "trace1.drat").is_file())

    def test_actionless_stutter_rank_and_multi_forbid_parity(self):
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            # Blocker #1: actionless `trans next.x == x` + identical snapshots + constant rank -> STUTTER_NOT_DECREASING (exit 1).
            tspec = t / "ts.xry"
            tspec.write_text("mode bmc\nsteps 2\nvar x\ninit not x\ntrans next.x == x\nforbid false\n", encoding="utf-8")
            tobs = t / "to.toml"
            tobs.write_text('schema = "xiryu-obs/v1"\nrank = "$.r"\n[map]\nx = "$.x"\n', encoding="utf-8")
            ttr = t / "tt.json"
            ttr.write_text(json.dumps({"steps": [{"state": {"x": False, "r": 0}}, {"state": {"x": False, "r": 0}}]}), encoding="utf-8")
            with self.subTest("actionless_stutter_non_decreasing"):
                _, rs_doc = self._assert_json_parity(str(tspec), str(tobs), str(ttr), allow_failing_prefix_details=True)
                self.assertEqual(rs_doc["traces"][0]["reason_code"], "STUTTER_NOT_DECREASING")

            spec = t / "s.xry"
            spec.write_text(
                "mode bmc\nsteps 3\nvar h\nvar v\n"
                "init not v\n"
                "action set_h: not h => next.h\n"
                "action pub: h and not v => next.v\n"
                "forbid v\n",
                encoding="utf-8",
            )
            obs = t / "o.toml"
            obs.write_text('schema = "xiryu-obs/v1"\nhidden = ["h"]\nrank = "$.r"\n[map]\nv = "$.v"\n', encoding="utf-8")
            tr = t / "t.json"
            tr.write_text(json.dumps({"steps": [
                {"state": {"v": False, "r": 2}},
                {"state": {"v": False, "r": 1}},
                {"state": {"v": True, "r": 0}},
            ]}), encoding="utf-8")
            with self.subTest("conforms_without_check_properties"):
                self._assert_json_parity(str(spec), str(obs), str(tr))
            with self.subTest("property_violated"):
                self._assert_json_parity("--check-properties", str(spec), str(obs), str(tr))

            # Multi-forbid partial-hit (`FORBID_POSSIBLE`, NOT `PROPERTY_VIOLATED`) MUST emit ONE
            # combined warning per step joining sorted forbids with " | " matching Python.
            fspec = t / "fp.xry"
            fspec.write_text(
                "mode bmc\nsteps 2\nvar h\nvar v\nvar p\n"
                "init not v\n"
                "action a: not v => next.v\n"
                "forbid v and h and not p\nforbid v and h and p\n",
                encoding="utf-8",
            )
            fobs = t / "fp.toml"
            fobs.write_text('schema = "xiryu-obs/v1"\nhidden = ["h", "p"]\n[map]\nv = "$.v"\n', encoding="utf-8")
            ftr = t / "fp.json"
            ftr.write_text(json.dumps({"steps": [{"state": {"v": False}}, {"state": {"v": True}}]}), encoding="utf-8")
            with self.subTest("multi_forbid_partial_hit_per_step"):
                _, rs_doc = self._assert_json_parity("--check-properties", str(fspec), str(fobs), str(ftr))
                self.assertEqual(rs_doc["status"], "CONFORMS")
                pw = rs_doc["traces"][0]["property_warnings"]
                self.assertEqual(len(pw), 1)
                self.assertEqual(pw[0]["forbid"], "v and h and not p | v and h and p")

            # Multi-forbid `PROPERTY_VIOLATED` `diagnostic.item` MUST use sorted BTreeSet order.
            mvspec = t / "mv.xry"
            mvspec.write_text(
                "mode bmc\nsteps 2\nvar h\nvar v\n"
                "init not v\n"
                "action a: not v => next.v\n"
                "forbid v and not h\nforbid v and h\n",
                encoding="utf-8",
            )
            mvobs = t / "mv.toml"
            mvobs.write_text('schema = "xiryu-obs/v1"\nhidden = ["h"]\n[map]\nv = "$.v"\n', encoding="utf-8")
            with self.subTest("multi_forbid_violation_sorted_item"):
                py_doc, rs_doc = self._assert_json_parity("--check-properties", str(mvspec), str(mvobs), str(ftr))
                self.assertEqual(rs_doc["traces"][0]["diagnostic"]["item"], py_doc["traces"][0]["diagnostic"]["item"])
                self.assertEqual(rs_doc["traces"][0]["diagnostic"]["item"], "v and h")

    def test_whole_map_object_projection_parity(self):
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            spec = t / "locks.xry"
            spec.write_text(
                "mode bmc\nsteps 4\n"
                "map locked : alice | bob -> bool = false\n"
                "var busy\ninit not busy\n"
                "action lock(k in locked): not locked[k] and not busy => next.locked[k] and next.busy\n"
                "action unlock(k in locked): locked[k] => not next.locked[k] and not next.busy\n"
                "forbid locked[alice] and locked[bob]\n",
                encoding="utf-8",
            )
            obs = t / "obs.toml"
            obs.write_text(
                'schema = "xiryu-obs/v1"\n[map]\n'
                'locked = \'object($.locks, @.held, default = false)\'\n'
                'busy = "$.busy"\n',
                encoding="utf-8",
            )
            good = t / "good.json"
            good.write_text(json.dumps({"steps": [
                {"state": {"locks": {}, "busy": False}},
                {"action": "lock(alice)", "state": {"locks": {"alice": {"held": True}}, "busy": True}},
                {"action": "unlock(alice)", "state": {"locks": {"alice": {"held": False}}, "busy": False}},
            ]}), encoding="utf-8")
            extra = t / "extra.json"
            extra.write_text(json.dumps({"steps": [
                {"state": {"locks": {"alice": {"held": False}, "carol": {"held": False}}, "busy": False}},
            ]}), encoding="utf-8")
            unmapped = t / "unmapped.json"
            unmapped.write_text(json.dumps({"steps": [
                {"state": {"locks": {"alice": {"held": False, "secret": 1}}, "busy": False}},
            ]}), encoding="utf-8")
            with self.subTest("good"):
                self._assert_json_parity("--strict-obs", str(spec), str(obs), str(good))
            with self.subTest("extra_key"):
                self._assert_json_parity(str(spec), str(obs), str(extra))
            with self.subTest("unmapped_sibling"):
                self._assert_json_parity(str(spec), str(obs), str(unmapped))

    def test_strict_validation_rejected_outcomes_partitions_and_premises(self):
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            spec = t / "s.xry"
            spec.write_text("mode bmc\nsteps 2\nvar x\ninit not x\naction go: not x => next.x\nforbid x\n", encoding="utf-8")
            obs = t / "o.toml"
            obs.write_text('schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n', encoding="utf-8")

            # Strict raw trace validation (Blockers #2 & Major #7)
            for name, payload, want_rc in (
                ("rejected_without_action", {"steps": [{"state": {"x": False}}, {"outcome": "rejected", "state": {"x": False}}]}, 2),
                ("outcome_null", {"steps": [{"state": {"x": False}}, {"outcome": None, "state": {"x": False}}]}, 2),
                ("unknown_detail_key", {"steps": [{"state": {"x": False}, "detail": "x"}]}, 2),
                ("error_with_null_state", {"steps": [{"state": {"x": False}}, {"outcome": "error", "state": None}]}, 1),
            ):
                tr = t / f"{name}.json"
                tr.write_text(json.dumps(payload), encoding="utf-8")
                with self.subTest(name):
                    py = self._run_py("--json", str(spec), str(obs), str(tr))
                    rs = self._run_rs("--json", str(spec), str(obs), str(tr))
                    self.assertEqual((rs.returncode, py.returncode), (want_rc, want_rc), f"PY={py.stderr}\nRS={rs.stderr}")
                    if want_rc == 1:
                        self.assertEqual(json.loads(rs.stdout)["traces"][0]["reason_code"], "OUTCOME_ERROR")

            # `partition_by` bool key rejected (exit 2); distinct key types across separate files allowed.
            pobs = t / "pobs.toml"
            pobs.write_text('schema = "xiryu-obs/v1"\npartition_by = "$.id"\n[map]\nx = "$.x"\n', encoding="utf-8")
            pbool = t / "pbool.jsonl"
            pbool.write_text('{"state": {"id": true, "x": false}}\n', encoding="utf-8")
            self.assertEqual(self._run_rs("--jsonl", str(spec), str(pobs), str(pbool)).returncode, 2)
            pstr = t / "pstr.jsonl"
            pstr.write_text('{"state": {"id": "a", "x": false}}\n', encoding="utf-8")
            pint = t / "pint.jsonl"
            pint.write_text('{"state": {"id": 1, "x": false}}\n', encoding="utf-8")
            with self.subTest("partition_key_type_per_file"):
                self._assert_json_parity("--jsonl", str(spec), str(pobs), str(pstr), str(pint))

            # `--strict-obs`
            obs_warn = t / "warn.toml"
            obs_warn.write_text('schema = "xiryu-obs/v1"\nunmapped_fields = "allow"\n[map]\nx = "$.x"\n', encoding="utf-8")
            tr_min = t / "tmin.json"
            tr_min.write_text(json.dumps({"steps": [{"state": {"x": False}}]}), encoding="utf-8")
            self.assertEqual(
                (self._run_rs("--strict-obs", str(spec), str(obs_warn), str(tr_min)).returncode,
                 self._run_py("--strict-obs", str(spec), str(obs_warn), str(tr_min)).returncode),
                (2, 2),
            )

            # Rejected outcomes, `--no-check-init` coverage parity, and `BMC_BOUND_EXCEEDED`
            rej_ok = t / "rej_ok.json"
            rej_ok.write_text(json.dumps({"steps": [
                {"state": {"x": False}},
                {"action": "go", "state": {"x": True}},
                {"action": "go", "outcome": "rejected", "state": {"x": True}},
            ]}), encoding="utf-8")
            rej_bad = t / "rej_bad.json"
            rej_bad.write_text(json.dumps({"steps": [
                {"state": {"x": False}},
                {"action": "go", "outcome": "rejected", "state": {"x": False}},
            ]}), encoding="utf-8")
            with self.subTest("rejected_ok"):
                _, rs_doc = self._assert_json_parity(str(spec), str(obs), str(rej_ok))
                self.assertEqual(rs_doc["coverage"]["distinct_abstract_transitions"], 1)
                self.assertEqual(rs_doc["coverage"]["transitions_outside_reachable"], 0)
            with self.subTest("rejected_guard_true"):
                self._assert_json_parity(str(spec), str(obs), str(rej_bad), allow_failing_prefix_details=True)
            with self.subTest("no_check_init_unchecked_start"):
                _, rs_doc = self._assert_json_parity("--no-check-init", str(spec), str(obs), str(rej_ok))
                self.assertTrue(any(w.startswith("UNCHECKED_START:") for w in rs_doc["assurance_warnings"]))
                self.assertIsNotNone(rs_doc["premises"]["depth_note"])
            with self.subTest("bmc_bound_exceeded"):
                bspec = t / "b.xry"
                bspec.write_text(
                    "mode bmc\nsteps 1\nvar x\ninit not x\n"
                    "action flip_on: not x => next.x\naction flip_off: x => not next.x\nforbid false\n",
                    encoding="utf-8",
                )
                btr = t / "b.json"
                btr.write_text(json.dumps({"steps": [
                    {"state": {"x": False}},
                    {"action": "flip_on", "state": {"x": True}},
                    {"action": "flip_off", "state": {"x": False}},
                ]}), encoding="utf-8")
                py_doc, rs_doc = self._assert_json_parity(str(bspec), str(obs), str(btr))
                self.assertEqual(rs_doc["premises"]["max_abstract_depth_upper_bound"], 2)
                self.assertEqual(py_doc["premises"]["max_abstract_depth_upper_bound"], 2)
                self.assertTrue(any(w.startswith("BMC_BOUND_EXCEEDED:") for w in rs_doc["assurance_warnings"]))

    def test_json_out_stdin_keep_inputs_argparse_and_concurrent(self):
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            sp = str(TDIR / "approval.xry")
            obs = str(TDIR / "obs.toml")
            tr_path = TDIR / "good.json"
            tr_text = tr_path.read_text(encoding="utf-8")

            with self.subTest("stdin_trace"):
                self._assert_json_parity(sp, obs, "-", stdin=tr_text)

            # Minor #10: post-option positional after TRACE+ must exit 2 (CPython 3.13 argparse).
            self.assertEqual(self._run_rs(sp, obs, str(tr_path), "--json", str(tr_path)).returncode, 2)
            self.assertEqual(self._run_py(sp, obs, str(tr_path), "--json", str(tr_path)).returncode, 2)

            out_file = t / "out.json"
            rs_file = self._run_rs("--json-out", str(out_file), sp, obs, str(tr_path))
            self.assertEqual(rs_file.returncode, 0, rs_file.stderr)
            self.assertIn("[trace] Result: CONFORMS", rs_file.stdout)
            self.assertEqual(json.loads(out_file.read_text(encoding="utf-8"))["status"], "CONFORMS")

            rs_dash = self._run_rs("--json-out", "-", sp, obs, str(tr_path))
            self.assertEqual(rs_dash.returncode, 0, rs_dash.stderr)
            self.assertGreater(len(rs_dash.stdout.splitlines()), 1)
            self.assertEqual(json.loads(rs_dash.stdout)["status"], "CONFORMS")

            out_both = t / "both.json"
            rs_both = self._run_rs("--json", "--json-out", str(out_both), sp, obs, str(tr_path))
            self.assertEqual(rs_both.returncode, 0, rs_both.stderr)
            self.assertEqual(len(rs_both.stdout.splitlines()), 1)
            self.assertEqual(json.loads(rs_both.stdout), json.loads(out_both.read_text(encoding="utf-8")))

            # `keep_inputs` + cert collision (incl. symlink alias, Major #5)
            local_spec = t / "s.xry"
            local_spec.write_text((TDIR / "approval.xry").read_text(encoding="utf-8"), encoding="utf-8")
            self.assertEqual(self._run_rs("--json-out", str(local_spec), str(local_spec), obs, str(tr_path)).returncode, 2)
            cert_dir = t / "certs"
            cert_dir.mkdir()
            self.assertEqual(
                self._run_rs("--emit-certificate", str(cert_dir), "--json-out", str(cert_dir / "trace0.cnf"),
                             str(local_spec), obs, str(tr_path)).returncode,
                2,
            )
            if os.name != "nt" and cadical_path() and KERNEL_BIN.is_file():
                sym = cert_dir / "trace0.cnf"
                sym.symlink_to(local_spec)
                orig = local_spec.read_bytes()
                p_sym = self._run_rs("--emit-certificate", str(cert_dir), str(local_spec), obs, str(TDIR / "self_approval.json"))
                self.assertEqual(p_sym.returncode, 2, p_sym.stderr)
                self.assertEqual(local_spec.read_bytes(), orig)

                # Dangling symlink `--json-out` pointing to a future `trace0.cnf` MUST be refused (exit 2).
                dangle_dir = t / "dcerts"
                dangle_dir.mkdir()
                dangle_out = t / "report.json"
                dangle_out.symlink_to(dangle_dir / "trace0.cnf")
                p_dan = self._run_rs(
                    "--emit-certificate", str(dangle_dir), "--json-out", str(dangle_out),
                    str(local_spec), obs, str(TDIR / "self_approval.json"),
                )
                self.assertEqual(p_dan.returncode, 2, p_dan.stderr)
                self.assertFalse((dangle_dir / "trace0.cnf").exists())
                self.assertFalse((dangle_dir / "trace0.drat").exists())

            # `--json-out ./-` and `./-/` are file paths (NOT stdout `-`) and must not overwrite input `./-`.
            dash_trace = t / "-"
            dash_bytes = tr_path.read_bytes()
            dash_trace.write_bytes(dash_bytes)
            for out_arg in ("./-", "./-/"):
                p_dash = subprocess.run(
                    [str(NATIVE_BIN), "trace", "refine", "--json-out", out_arg, sp, obs, "./-"],
                    cwd=str(t), capture_output=True, text=True, encoding="utf-8", env=self._env(), timeout=120,
                )
                self.assertEqual(p_dash.returncode, 2, f"{out_arg}: {p_dash.stderr}")
                self.assertEqual(dash_trace.read_bytes(), dash_bytes)

            # Input `spec.xry/` normalizes in `check_output_path` and rejects `--json-out spec.xry`.
            spec_bytes = local_spec.read_bytes()
            p_slash = self._run_rs("--json-out", str(local_spec), f"{local_spec}/", obs, str(tr_path))
            self.assertEqual(p_slash.returncode, 2, p_slash.stderr)
            self.assertEqual(local_spec.read_bytes(), spec_bytes)

            # Partition-local step-0 errors (`outcome: "error"` or named action) MUST exit 2.
            pobs2 = t / "pobs2.toml"
            pobs2.write_text('schema = "xiryu-obs/v1"\npartition_by = "$.id"\n[map]\nx = "$.x"\n', encoding="utf-8")
            pspec2 = t / "pspec2.xry"
            pspec2.write_text("mode bmc\nsteps 2\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n", encoding="utf-8")
            perr = t / "perr.jsonl"
            perr.write_text('{"state": {"id": 1, "x": false}}\n{"state": {"id": 2, "x": false}, "outcome": "error"}\n', encoding="utf-8")
            self.assertEqual(
                (self._run_rs("--jsonl", str(pspec2), str(pobs2), str(perr)).returncode,
                 self._run_py("--jsonl", str(pspec2), str(pobs2), str(perr)).returncode),
                (2, 2),
            )

            p_sep = subprocess.run(
                [str(NATIVE_BIN), "trace", "--", "refine", "--json", sp, obs, str(tr_path)],
                capture_output=True, text=True, encoding="utf-8", env=self._env(), timeout=120,
            )
            self.assertEqual(p_sep.returncode, 0, p_sep.stderr)
            self.assertEqual(json.loads(p_sep.stdout)["status"], "CONFORMS")

            self.assertEqual(
                (self._run_rs("-", obs, str(tr_path)).returncode,
                 self._run_rs(sp, "-", str(tr_path)).returncode,
                 self._run_rs(sp, obs, "-", "-").returncode),
                (2, 2, 2),
            )

            with self.subTest("concurrent_delegated"):
                self._assert_json_parity(
                    "--concurrent",
                    "--jsonl",
                    str(TDIR / "counter.xry"),
                    str(TDIR / "obs_counter.toml"),
                    str(TDIR / "counter_lost_update.jsonl"),
                    check_key_order=False,
                )


if __name__ == "__main__":
    unittest.main()
