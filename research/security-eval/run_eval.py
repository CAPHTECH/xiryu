#!/usr/bin/env python3
"""Reproducible security verification evaluation harness for Issue #406.

Runs 18 deterministic cases across four categories:
  - S01..S09: defect detection across M1-M3 security layers
  - F01..F02: fail-closed refusals (must exit 2, never silent PASS)
  - B01..B04: benign controls (must exit 0, zero false alarms)
  - M01..M03: explicit blind-spot controls (exit 0 by design; documents what xiryu misses)
"""
from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]


def _loc(paths: list[str]) -> int:
    total = 0
    for rel in paths:
        p = REPO / rel
        if p.is_file():
            total += sum(1 for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip())
        elif p.is_dir():
            for child in sorted(p.iterdir()):
                if child.is_file():
                    total += sum(1 for ln in child.read_text(encoding="utf-8").splitlines() if ln.strip())
    return total


def _first_verdict(stdout: str, stderr: str) -> str:
    for line in (stdout + "\n" + stderr).splitlines():
        if "Result:" in line or "ERROR:" in line:
            return line.strip()
    return (stdout.strip() or stderr.strip())[:120]


def _run_case(xiryu: Path, args: list[str], cwd: Path = REPO) -> tuple[int, float, str]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [str(xiryu), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    elapsed = round(time.perf_counter() - t0, 4)
    return proc.returncode, elapsed, _first_verdict(proc.stdout, proc.stderr)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--xiryu", default=str(REPO / "xiryu-forge-rs/target/release/xiryu"))
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    xiryu = Path(args.xiryu).resolve()
    if not xiryu.is_file():
        raise SystemExit(f"xiryu binary not found: {xiryu}")

    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        tdir = Path(tmp)

        ext_ref = tdir / "openapi_ext_ref.yaml"
        ext_ref.write_text('openapi: "3.0.3"\npaths:\n  /a:\n    $ref: "https://evil.example/a.yaml#/a"\n', encoding="utf-8")

        iam_cond = tdir / "iam_cond.json"
        iam_cond.write_text(
            '{"schema":"xiryu-aws-iam/v1","principals":[{"name":"r","arn":"arn:aws:iam::111111111111:role/r",'
            '"type":"role","policies":[{"Statement":[{"Effect":"Allow","Action":"s3:GetObject",'
            '"Resource":"*","Condition":{"Bool":{"aws:MultiFactorAuthPresent":"true"}}}]}]}]}',
            encoding="utf-8",
        )

        # M01: 2-trace implicit timing/error side channel (1-trace safety check stays VERIFIED)
        m01 = tdir / "m01_implicit_timing.dsl"
        m01.write_text(
            "mode bmc\nsteps 2\nenum secret = low | high\nvar secret_sent\n"
            "init not secret_sent\n"
            "action check_user: true => true\n"
            "forbid_secret_leak secret_sent\n",
            encoding="utf-8",
        )

        # M02: unmodeled SQLi taint bug in an implementation that still obeys the coarse BOLA state guard
        m02_impl = tdir / "m02_sqli_impl.py"
        m02_impl.write_text(
            'import json, sys\n'
            'caller, read = "anon", False\n'
            'for line in sys.stdin:\n'
            '    r = json.loads(line)\n'
            '    if r["op"] == "handshake":\n'
            '        out = {"protocol":"xiryu-stdio/v1","env":[],"parallel":False}\n'
            '    elif r["op"] == "reset":\n'
            '        caller, read = "anon", False\n'
            '        out = {"state":{"caller":caller,"order_a_read":read,"order_id":"\' OR 1=1--"}}\n'
            '    else:\n'
            '        a = r["action"]\n'
            '        if a == "set_caller_a": caller, read, oc = "tenant_a", False, "applied"\n'
            '        elif a == "set_caller_b": caller, read, oc = "tenant_b", False, "applied"\n'
            '        elif a == "read_order_a" and caller == "tenant_a": read, oc = True, "applied"\n'
            '        else: oc = "rejected"\n'
            '        out = {"outcome":oc,"state":{"caller":caller,"order_a_read":read,"order_id":"\' OR 1=1--"}}\n'
            '    sys.stdout.write(json.dumps(out)+"\\n"); sys.stdout.flush()\n',
            encoding="utf-8",
        )

        # M03: unlogged out-of-band bypass (trace log records only legitimate events)
        m03_log = tdir / "m03_clean_subset_log.jsonl"
        m03_log.write_text(
            '{"ts":"2026-12-26T00:00:00Z","event":"init","caller":"anon","order_a_read":false,"order_id":"ORD-A-1"}\n'
            '{"ts":"2026-12-26T00:00:01Z","event":"set_caller_a","caller":"tenant_a","order_a_read":false,"order_id":"ORD-A-1"}\n'
            '{"ts":"2026-12-26T00:00:02Z","event":"read_order_a","caller":"tenant_a","order_a_read":true,"order_id":"ORD-A-1"}\n',
            encoding="utf-8",
        )

        cases: list[tuple[str, str, str, int, list[str], list[str]]] = [
            ("S01", "defect", "Code BOLA/IDOR serial conformance", 1,
             ["conformance", "--domain", "security_protocol", "examples/security/code_logic/bola.dsl",
              "examples/security/code_logic/bola_obs.toml", "--plan", "examples/security/code_logic/bola_plan.json",
              "--cmd", "python3 examples/security/code_logic/bola_impl.py bola_bug", "--check-properties"],
             ["examples/security/code_logic/bola.dsl", "examples/security/code_logic/bola_obs.toml", "examples/security/code_logic/bola_plan.json"]),
            ("S02", "defect", "Parallel TOCTOU coupon double-redemption", 1,
             ["conformance", "examples/security/code_logic/coupon_toctou.xry", "examples/security/code_logic/coupon_obs.toml",
              "--cmd", "python3 examples/security/code_logic/coupon_impl.py toctou_racy",
              "--parallel-rate", "1.0", "--episodes", "4", "--depth", "3"],
             ["examples/security/code_logic/coupon_toctou.xry", "examples/security/code_logic/coupon_obs.toml"]),
            ("S03", "defect", "Mock-trap unexecuted guard (trace attest)", 4,
             ["trace", "attest", "--lcov", "examples/security/code_logic/bola_mock.lcov",
              "--src-root", "examples/security/code_logic", "examples/security/code_logic/bola_attest.xry",
              "examples/security/code_logic/bola_obs.toml", "examples/security/code_logic/bola_attest_trace.json"],
             ["examples/security/code_logic/bola_attest.xry", "examples/security/code_logic/bola_mock.lcov"]),
            ("S04", "defect", "Multi-vendor IdP x Pay x App fail-open", 1,
             ["compose", "examples/security/multi_vendor/cross_boundary_unsafe.toml"],
             ["examples/security/multi_vendor/cross_boundary_unsafe.toml", "examples/security/multi_vendor/cb_idp.dsl",
              "examples/security/multi_vendor/cb_pay.dsl", "examples/security/multi_vendor/cb_app.dsl"]),
            ("S05", "defect", "Zombie PII resurrection via delayed sync", 1,
             ["check", "--domain", "security_protocol", "examples/security/multi_vendor/zombie_pii_unsafe.dsl"],
             ["examples/security/multi_vendor/zombie_pii_unsafe.dsl"]),
            ("S06", "defect", "OpenAPI 3.x unauth/admin/HTTP/query-apikey", 1,
             ["guard", "openapi", "examples/api/openapi_security/openapi_unsafe.yaml"],
             ["examples/api/openapi_security/openapi_unsafe.yaml"]),
            ("S07", "defect", "K8s RBAC multi-hop escalation to admin", 1,
             ["guard", "k8s_rbac", "examples/guard/k8s_rbac_unsafe"],
             ["examples/guard/k8s_rbac_unsafe"]),
            ("S08", "defect", "AWS IAM multi-hop + TF plan escalation", 1,
             ["guard", "aws_iam", "examples/guard/aws_iam_unsafe"],
             ["examples/guard/aws_iam_unsafe"]),
            ("S09", "defect", "Break-glass judgment baseline tampering", 1,
             ["judgment", "--domain", "security_protocol",
              "--store", "examples/security/governance/break_glass_tampered.judgments.json",
              "--baseline", "examples/security/governance/break_glass.judgments.json",
              "examples/security/governance/break_glass_safe.dsl"],
             ["examples/security/governance/break_glass_tampered.judgments.json", "examples/security/governance/break_glass.judgments.json"]),
            ("F01", "fail_closed", "OpenAPI external $ref refused (exit 2)", 2,
             ["guard", "openapi", str(ext_ref)],
             []),
            ("F02", "fail_closed", "AWS IAM Condition clause refused (exit 2)", 2,
             ["guard", "aws_iam", str(iam_cond)],
             []),
            ("B01", "benign", "Correct BOLA implementation conforms", 0,
             ["conformance", "--domain", "security_protocol", "examples/security/code_logic/bola.dsl",
              "examples/security/code_logic/bola_obs.toml", "--plan", "examples/security/code_logic/bola_plan.json",
              "--cmd", "python3 examples/security/code_logic/bola_impl.py correct", "--check-properties"],
             ["examples/security/code_logic/bola.dsl", "examples/security/code_logic/bola_obs.toml", "examples/security/code_logic/bola_plan.json"]),
            ("B02", "benign", "Waived intentional public /health probe", 0,
             ["guard", "openapi", "--waivers", "examples/api/openapi_security/waivers.toml",
              "examples/api/openapi_security/openapi_public_health.yaml"],
             ["examples/api/openapi_security/openapi_public_health.yaml", "examples/api/openapi_security/waivers.toml"]),
            ("B03", "benign", "SCP-blocked AWS IAM safe directory", 0,
             ["guard", "aws_iam", "examples/guard/aws_iam_safe"],
             ["examples/guard/aws_iam_safe"]),
            ("B04", "benign", "Governance unified contract gate PASS", 0,
             ["contract", "check", "examples/security/governance/xiryu-contract.toml"],
             ["examples/security/governance/xiryu-contract.toml"]),
            ("M01", "blind_spot", "Unmodeled implicit timing/error side channel", 0,
             ["check", "--domain", "security_protocol", str(m01)],
             []),
            ("M02", "blind_spot", "Unmodeled SQLi taint string outside obs/spec", 0,
             ["conformance", "--domain", "security_protocol", "examples/security/code_logic/bola.dsl",
              "examples/security/code_logic/bola_obs.toml", "--plan", "examples/security/code_logic/bola_plan.json",
              "--cmd", f"python3 {m02_impl}", "--check-properties"],
             []),
            ("M03", "blind_spot", "Unlogged out-of-band bypass absent from JSONL", 0,
             ["trace", "check", "--domain", "security_protocol", "--jsonl",
              "--map", "examples/security/code_logic/bola_trace_map.toml",
              "examples/security/code_logic/bola.dsl", str(m03_log)],
             []),
        ]

        for cid, cat, title, expected_rc, cmd_args, loc_paths in cases:
            rc, elapsed, verdict = _run_case(xiryu, cmd_args)
            loc = _loc(loc_paths) if loc_paths else None
            results.append({
                "id": cid,
                "category": cat,
                "title": title,
                "expected_rc": expected_rc,
                "actual_rc": rc,
                "matched": rc == expected_rc,
                "elapsed_s": elapsed,
                "artifact_loc": loc,
                "verdict": verdict,
            })

    summary = {
        "total": len(results),
        "all_matched": all(r["matched"] for r in results),
        "defects_detected": sum(1 for r in results if r["category"] == "defect" and r["matched"]),
        "defects_total": sum(1 for r in results if r["category"] == "defect"),
        "fail_closed_refused": sum(1 for r in results if r["category"] == "fail_closed" and r["matched"]),
        "fail_closed_total": sum(1 for r in results if r["category"] == "fail_closed"),
        "benign_false_alarms": sum(1 for r in results if r["category"] == "benign" and r["actual_rc"] != 0),
        "benign_total": sum(1 for r in results if r["category"] == "benign"),
        "blind_spots_missed_by_design": sum(1 for r in results if r["category"] == "blind_spot" and r["actual_rc"] == 0),
        "blind_spots_total": sum(1 for r in results if r["category"] == "blind_spot"),
        "total_elapsed_s": round(sum(r["elapsed_s"] for r in results), 4),
    }

    payload = {"schema": "xiryu-security-eval/v1", "summary": summary, "results": results}
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary["all_matched"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
