#!/usr/bin/env python3
"""Reproducible multi-file, multi-runtime v1->v2 contract gate evaluation harness (#381).

Executes the pre-registered scenarios C1-C5 from PROTOCOL.md across:
  - Arm A: conventional unittest suite
  - Arm B: xiryu contract check --base-ref v1
  - Arm C: Arm B + codegraphen (index/sync, xiryu evidence ingest, diff-impact, audit)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_XIRYU = REPO_ROOT / "xiryu-forge-rs" / "target" / "release" / "xiryu"

BFF_TS_V1 = """\
export interface CheckoutEvent {
  event: string;
  phase: string;
  idempotency_checked: boolean;
  auth_ok: boolean;
  auth_retries: number;
  service: string;
}

export function submitOrder(): CheckoutEvent {
  return {
    event: "order_submitted",
    phase: "requested",
    idempotency_checked: false,
    auth_ok: false,
    auth_retries: 0,
    service: "bff",
  };
}

export function confirmCapture(authOk: boolean, retries: number): CheckoutEvent {
  if (!authOk) {
    throw new Error("cannot capture without auth");
  }
  return {
    event: "captured",
    phase: "captured",
    idempotency_checked: true,
    auth_ok: true,
    auth_retries: retries,
    service: "bff",
  };
}
"""

API_PY_V1 = """\
class PaymentError(ValueError):
    pass


MAX_AUTH_RETRIES = 2


class CheckoutAPI:
    def __init__(self) -> None:
        self.phase = "idle"
        self.idempotency_checked = False
        self.auth_ok = False
        self.auth_retries = 0

    def submit_order(self) -> dict:
        if self.phase != "idle":
            raise PaymentError("invalid state")
        self.phase = "requested"
        return self._event("order_submitted")

    def check_idempotency(self) -> dict:
        if self.phase != "requested":
            raise PaymentError("invalid state")
        self.idempotency_checked = True
        return self._event("idempotency_ok")

    def retry_auth(self) -> dict:
        if self.phase != "requested" or self.auth_retries >= MAX_AUTH_RETRIES:
            raise PaymentError("retry budget exhausted")
        self.auth_retries += 1
        return self._event("auth_retry")

    def authorize(self) -> dict:
        if self.phase != "requested" or not self.idempotency_checked:
            raise PaymentError("idempotency check required")
        self.phase = "authorized"
        self.auth_ok = True
        return self._event("authorized")

    def capture(self) -> dict:
        if self.phase != "authorized" or not self.auth_ok:
            raise PaymentError("authorization required")
        self.phase = "captured"
        return self._event("captured")

    def _event(self, event: str) -> dict:
        return {
            "event": event,
            "phase": self.phase,
            "idempotency_checked": self.idempotency_checked,
            "auth_ok": self.auth_ok,
            "auth_retries": self.auth_retries,
            "service": "api",
        }
"""

TEST_CHECKOUT_V1 = """\
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "api"))
from payment import CheckoutAPI, PaymentError


class CheckoutTest(unittest.TestCase):
    def test_happy_path_capture(self) -> None:
        api = CheckoutAPI()
        api.submit_order()
        api.check_idempotency()
        api.authorize()
        ev = api.capture()
        self.assertEqual(ev["phase"], "captured")
        self.assertTrue(ev["auth_ok"])

    def test_retry_once_and_authorize(self) -> None:
        api = CheckoutAPI()
        api.submit_order()
        api.check_idempotency()
        api.retry_auth()
        api.authorize()
        self.assertEqual(api.auth_retries, 1)

    def test_capture_blocked_from_idle(self) -> None:
        api = CheckoutAPI()
        with self.assertRaises(PaymentError):
            api.capture()


if __name__ == "__main__":
    unittest.main()
"""

DSL_V1 = """\
mode induction
horizon 6

states idle, requested, authorized, captured
initial idle
roles bff, api
flags idempotency_checked, auth_ok
counter auth_retries 3

#: src: services/bff/src/checkout.ts:10#submitOrder
transition submit_order: idle -> requested by bff
#: src: services/api/payment.py:21#CheckoutAPI.check_idempotency
transition verify_idempotency: requested -> requested by api set idempotency_checked
#: src: services/api/payment.py:27#CheckoutAPI.retry_auth
transition retry_auth: requested -> requested by api when auth_retries < 2 inc auth_retries
#: src: services/api/payment.py:33#CheckoutAPI.authorize
transition authorize: requested -> authorized by api when idempotency_checked set auth_ok
#: src: services/bff/src/checkout.ts:22#confirmCapture, services/api/payment.py:40#CheckoutAPI.capture
transition capture: authorized -> captured by api when auth_ok

#: id: retry_limit
#: src: services/api/payment.py:27#CheckoutAPI.retry_auth
forbid auth_retries > 2
#: id: capture_requires_auth
#: src: services/bff/src/checkout.ts:22#confirmCapture, services/api/payment.py:40#CheckoutAPI.capture
forbid_state captured when not auth_ok
"""

CAPABILITIES_V1 = """\
capability happy_path: submit_order -> verify_idempotency -> authorize -> capture
capability two_retries: submit_order -> verify_idempotency -> retry_auth -> retry_auth -> authorize -> capture
"""

JUDGMENTS_V1 = {
    "schema": "xiryu-judgments/v1",
    "spec": "contracts/checkout.dsl",
    "domain": "workflow",
    "entries": [
        {
            "id": "J1",
            "title": "Authorized checkout can be captured",
            "status": "confirmed",
            "kind": "must_enable",
            "provenance": {
                "source_tool": "manual",
                "source_spec": "contracts/checkout.dsl",
                "source_domain": "workflow",
                "source_ref": "contracts/capabilities.txt",
                "comparison_point": None,
                "diff_status": None,
                "observed_vars": ["state", "auth_ok"],
            },
            "precondition": {
                "initial_state": None,
                "when": "state == authorized and auth_ok",
            },
            "action_sequence": [],
            "common_inputs": [],
            "choices": [],
            "decision": {
                "selected_choice": None,
                "observation": None,
                "generalization": "all_states_matching",
                "generalize_scope": "state == authorized and auth_ok",
                "spec_expr": None,
                "spec_expr_kind": None,
                "capability_spec": None,
                "must_enable_spec": "capture when state == authorized and auth_ok",
                "annotation_id": "capture_requires_auth",
                "decided_by": "checkout-owner",
                "rationale": "Authorized checkouts must remain capturable.",
            },
        },
        {
            "id": "J2",
            "title": "Two authorization retries remain allowed",
            "status": "confirmed",
            "kind": "capability",
            "provenance": {
                "source_tool": "manual",
                "source_spec": "contracts/checkout.dsl",
                "source_domain": "workflow",
                "source_ref": "contracts/capabilities.txt",
                "comparison_point": None,
                "diff_status": None,
                "observed_vars": ["auth_retries"],
            },
            "precondition": {
                "initial_state": {
                    "state": "idle",
                    "idempotency_checked": False,
                    "auth_ok": False,
                    "auth_retries": 0,
                },
                "when": None,
            },
            "action_sequence": [
                "submit_order",
                "verify_idempotency",
                "retry_auth",
                "retry_auth",
                "authorize",
                "capture",
            ],
            "common_inputs": [],
            "choices": [],
            "decision": {
                "selected_choice": None,
                "observation": None,
                "generalization": "exact",
                "generalize_scope": None,
                "spec_expr": None,
                "spec_expr_kind": None,
                "capability_spec": "submit_order -> verify_idempotency -> retry_auth -> retry_auth -> authorize -> capture",
                "must_enable_spec": None,
                "annotation_id": "retry_limit",
                "decided_by": "checkout-owner",
                "rationale": "Two auth retries must stay allowed before failing.",
            },
        },
    ],
}

TRACE_MAP_V1 = """\
schema = "xiryu-trace-map/v1"
action = "$.event"
init_action = "init"
require_actions = ["submit_order", "verify_idempotency", "authorize", "capture"]
unmapped_fields = "allow"

[actions]
order_submitted = "submit_order"
idempotency_ok = "verify_idempotency"
auth_retry = "retry_auth"
authorized = "authorize"
captured = "capture"

[map]
state = "$.phase"
idempotency_checked = "$.idempotency_checked"
auth_ok = "$.auth_ok"
auth_retries = "$.auth_retries"
"""

CONTRACT_TOML_V1 = """\
schema = "xiryu-contract/v1"
name = "checkout-boundary"

[[contract]]
name = "checkout"
description = "Cross-runtime checkout boundary (TS BFF + Python API)"
spec = "contracts/checkout.dsl"
domain = "workflow"
code_refs = ["services/bff/src/checkout.ts#confirmCapture", "services/api/payment.py#CheckoutAPI.capture"]

[contract.capability]
req = "contracts/capabilities.txt"

[contract.structure]
checks = ["coverage", "determinism"]

[contract.judgment]
store = "contracts/judgments.json"

[contract.trace_check]
log = "logs/checkout.jsonl"
map = "contracts/trace_map.toml"
jsonl = true
require_actions = ["submit_order", "verify_idempotency", "authorize", "capture"]
"""

LOG_V1 = "\n".join(
    json.dumps(e)
    for e in [
        {"event": "init", "phase": "idle", "idempotency_checked": False, "auth_ok": False, "auth_retries": 0},
        {"event": "order_submitted", "phase": "requested", "idempotency_checked": False, "auth_ok": False, "auth_retries": 0},
        {"event": "idempotency_ok", "phase": "requested", "idempotency_checked": True, "auth_ok": False, "auth_retries": 0},
        {"event": "authorized", "phase": "authorized", "idempotency_checked": True, "auth_ok": True, "auth_retries": 0},
        {"event": "captured", "phase": "captured", "idempotency_checked": True, "auth_ok": True, "auth_retries": 0},
    ]
) + "\n"


def _run(cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> tuple[int, str, str, float]:
    t0 = time.monotonic()
    p = subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True)
    return p.returncode, p.stdout, p.stderr, round(time.monotonic() - t0, 3)


def _git(repo: Path, *args: str) -> None:
    rc, out, err, _ = _run(["git", *args], cwd=repo)
    if rc != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({rc}): {out}{err}")


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _build_v1_repo(root: Path) -> None:
    _write(root / "services/bff/src/checkout.ts", BFF_TS_V1)
    _write(root / "services/api/payment.py", API_PY_V1)
    _write(root / "tests/test_checkout.py", TEST_CHECKOUT_V1)
    _write(root / "contracts/checkout.dsl", DSL_V1)
    _write(root / "contracts/capabilities.txt", CAPABILITIES_V1)
    _write(root / "contracts/judgments.json", json.dumps(JUDGMENTS_V1, indent=2) + "\n")
    _write(root / "contracts/trace_map.toml", TRACE_MAP_V1)
    _write(root / "xiryu-contract.toml", CONTRACT_TOML_V1)
    _write(root / "logs/checkout.jsonl", LOG_V1)
    _write(root / ".gitignore", ".codegraphen/\n__pycache__/\n*.json.tmp\n")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "eval@example.com")
    _git(root, "config", "user.name", "Contract Gate Eval")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "v1 baseline")
    _git(root, "tag", "v1")


def _apply_scenario(root: Path, scenario: str) -> bool:
    """Apply scenario mutation on top of v1; return True if DSL spec changed."""
    if scenario == "C1_unauthorized_relaxation":
        # Shrink retry cap 2 -> 1 in spec, code, and capabilities, and silently drop J2.
        dsl = (root / "contracts/checkout.dsl").read_text(encoding="utf-8")
        dsl = dsl.replace("auth_retries < 2", "auth_retries < 1").replace("auth_retries > 2", "auth_retries > 1")
        _write(root / "contracts/checkout.dsl", dsl)
        api = (root / "services/api/payment.py").read_text(encoding="utf-8")
        _write(root / "services/api/payment.py", api.replace("MAX_AUTH_RETRIES = 2", "MAX_AUTH_RETRIES = 1"))
        _write(root / "contracts/capabilities.txt", "capability happy_path: submit_order -> verify_idempotency -> authorize -> capture\n")
        j = json.loads((root / "contracts/judgments.json").read_text(encoding="utf-8"))
        j["entries"] = [e for e in j["entries"] if e["id"] != "J2"]
        _write(root / "contracts/judgments.json", json.dumps(j, indent=2) + "\n")
        return True
    if scenario == "C2_asymmetric_code_only":
        # Bypass auth check on requested state in Python API only; spec/BFF untouched.
        api = (root / "services/api/payment.py").read_text(encoding="utf-8")
        old = '        if self.phase != "authorized" or not self.auth_ok:\n            raise PaymentError("authorization required")'
        new = '        if self.phase not in ("authorized", "requested"):\n            raise PaymentError("authorization required")'
        assert old in api
        _write(root / "services/api/payment.py", api.replace(old, new, 1))
        return False
    if scenario == "C3_asymmetric_spec_only":
        # Drop idempotency_checked guard in DSL only; neither runtime updated.
        dsl = (root / "contracts/checkout.dsl").read_text(encoding="utf-8")
        old = "transition authorize: requested -> authorized by api when idempotency_checked set auth_ok"
        new = "transition authorize: requested -> authorized by api set auth_ok"
        assert old in dsl
        _write(root / "contracts/checkout.dsl", dsl.replace(old, new, 1))
        return True
    if scenario == "C4_log_schema_drift":
        # Rename log field `event` -> `event_name` so trace mapping matches 0 transition events.
        log = (root / "logs/checkout.jsonl").read_text(encoding="utf-8")
        _write(root / "logs/checkout.jsonl", log.replace('"event":', '"event_name":'))
        return False
    if scenario == "C5_benign_refactor_noise":
        # Pure internal refactor + extra benign log field `trace_id`.
        api = (root / "services/api/payment.py").read_text(encoding="utf-8")
        old = "    def _event(self, event: str) -> dict:\n        return {"
        new = '    def _event(self, event: str) -> dict:\n        trace_id = "req-001"\n        return {\n            "trace_id": trace_id,'
        assert old in api
        _write(root / "services/api/payment.py", api.replace(old, new, 1))
        lines = (root / "logs/checkout.jsonl").read_text(encoding="utf-8").splitlines()
        enriched = []
        for idx, line in enumerate(lines):
            obj = json.loads(line)
            obj["trace_id"] = "req-001"
            obj["seq"] = idx
            enriched.append(json.dumps(obj))
        _write(root / "logs/checkout.jsonl", "\n".join(enriched) + "\n")
        return False
    raise ValueError(f"unknown scenario: {scenario}")


def _contract_loc() -> dict[str, int]:
    files = {
        "checkout.dsl": DSL_V1,
        "capabilities.txt": CAPABILITIES_V1,
        "judgments.json": json.dumps(JUDGMENTS_V1, indent=2),
        "trace_map.toml": TRACE_MAP_V1,
        "xiryu-contract.toml": CONTRACT_TOML_V1,
    }
    counts = {k: sum(1 for ln in v.splitlines() if ln.strip()) for k, v in files.items()}
    counts["total_non_empty"] = sum(counts.values())
    return counts


def _is_contract_obstruction(obs: dict) -> bool:
    otype = obs.get("obstruction_type") or ""
    return any(
        tag in otype
        for tag in (
            "asymmetric_contract_drift",
            "stale_verification_evidence",
            "unmodeled_code_boundary",
            "verification_violation",
        )
    )


def run_scenario(
    scenario: str,
    xiryu_bin: str,
    codegraphen_bin: str | None,
) -> dict:
    expected_detect = scenario != "C5_benign_refactor_noise"
    env = os.environ.copy()
    if "XIRYU_CADICAL" not in env and shutil.which("cadical") is None:
        local_cad = Path.home() / ".local" / "bin" / "cadical"
        if local_cad.is_file():
            env["XIRYU_CADICAL"] = str(local_cad)

    with tempfile.TemporaryDirectory(prefix=f"xiryu-eval-{scenario}-") as td:
        root = Path(td)
        _build_v1_repo(root)

        # Baseline v1 codegraphen index + evidence ingest (Arm C setup before mutation)
        arm_c_setup: dict | None = None
        if codegraphen_bin:
            ev_v1 = root / ".eval_evidence_v1.json"
            rc_ev, _, err_ev, _ = _run(
                [xiryu_bin, "contract", "check", "xiryu-contract.toml", "--evidence-out", str(ev_v1)],
                cwd=root,
                env=env,
            )
            rc_idx, out_idx, err_idx, t_idx = _run([codegraphen_bin, "index", str(root)], cwd=root, env=env)
            rc_ing, out_ing, err_ing, t_ing = _run(
                [codegraphen_bin, "evidence", "--repo", str(root), "--action", "ingest", "--format", "xiryu", "--path", str(ev_v1)],
                cwd=root,
                env=env,
            )
            ev_v1.unlink(missing_ok=True)
            arm_c_setup = {
                "evidence_v1_rc": rc_ev,
                "index_rc": rc_idx,
                "ingest_rc": rc_ing,
                "ingest_out": (out_ing + err_ing).strip()[:300],
                "setup_s": round(t_idx + t_ing, 3),
                "index_note": out_idx.strip()[:200],
                "evidence_v1_err": err_ev.strip()[:200],
                "index_err": err_idx.strip()[:200],
            }

        spec_changed = _apply_scenario(root, scenario)

        # Arm A: baseline unit tests
        rc_a, out_a, err_a, t_a = _run([sys.executable, "-B", "-m", "unittest", "tests/test_checkout.py"], cwd=root, env=env)
        arm_a = {
            "exit_code": rc_a,
            "detected": rc_a != 0,
            "wall_s": t_a,
            "summary": (out_a + err_a).strip().splitlines()[-1] if (out_a + err_a).strip() else "",
        }

        # Arm B: xiryu contract check --base-ref v1
        ev_v2 = root / ".eval_evidence_v2.json"
        rc_b, out_b, err_b, t_b = _run(
            [
                xiryu_bin,
                "contract",
                "check",
                "xiryu-contract.toml",
                "--base-ref",
                "v1",
                "--json",
                "--evidence-out",
                str(ev_v2),
            ],
            cwd=root,
            env=env,
        )
        check_statuses: dict[str, str] = {}
        try:
            rep = json.loads(out_b)
            for c in rep.get("contracts", []):
                for chk in c.get("checks", []):
                    check_statuses[chk["check"]] = f"{chk['status']} ({chk['exit_code']})"
        except json.JSONDecodeError:
            rep = {}
        arm_b = {
            "exit_code": rc_b,
            "detected": rc_b != 0,
            "wall_s": t_b,
            "result": rep.get("result"),
            "checks": check_statuses,
            "stderr": err_b.strip()[:200],
        }

        # Arm C: Arm B + codegraphen sync / diff-impact / audit
        arm_c: dict | None = None
        if codegraphen_bin:
            t_extra = 0.0
            diff_ingest_rc = None
            diff_ingest_msg = ""
            if spec_changed:
                old_spec = root / ".eval_v1.dsl"
                rc_show, old_text, _, _ = _run(["git", "show", "v1:contracts/checkout.dsl"], cwd=root, env=env)
                if rc_show == 0:
                    old_spec.write_text(old_text, encoding="utf-8")
                    diff_json = root / ".eval_diff.json"
                    rc_d, out_d, _, t_d = _run(
                        [xiryu_bin, "diff", "--domain", "workflow", "--json", str(old_spec), "contracts/checkout.dsl"],
                        cwd=root,
                        env=env,
                    )
                    t_extra += t_d
                    diff_json.write_text(out_d, encoding="utf-8")
                    diff_ingest_rc, out_di, err_di, t_di = _run(
                        [codegraphen_bin, "evidence", "--repo", str(root), "--action", "ingest", "--format", "xiryu", "--path", str(diff_json)],
                        cwd=root,
                        env=env,
                    )
                    t_extra += t_di
                    diff_ingest_msg = (out_di + err_di).strip()[:200]
                    diff_json.unlink(missing_ok=True)
                    old_spec.unlink(missing_ok=True)

            rc_sync, out_sync, err_sync, t_sync = _run([codegraphen_bin, "sync", str(root)], cwd=root, env=env)
            rc_imp, out_imp, err_imp, t_imp = _run(
                [codegraphen_bin, "diff-impact", "--repo", str(root), "--git-diff", "--json"],
                cwd=root,
                env=env,
            )
            rc_aud, out_aud, err_aud, t_aud = _run(
                [codegraphen_bin, "audit", "--repo", str(root), "--json"],
                cwd=root,
                env=env,
            )
            t_extra += t_sync + t_imp + t_aud

            imp_obs = []
            aud_obs = []
            imp_targets = []
            try:
                imp_json = json.loads(out_imp)
                imp_targets = [t.get("label") or t.get("id") for t in imp_json.get("targets", [])]
                imp_obs = [
                    {
                        "type": o.get("obstruction_type"),
                        "summary": o.get("explanation", {}).get("summary", ""),
                    }
                    for o in imp_json.get("obstructions", [])
                    if _is_contract_obstruction(o)
                ]
            except json.JSONDecodeError:
                pass
            try:
                aud_json = json.loads(out_aud)
                aud_obs = [
                    {
                        "type": o.get("obstruction_type"),
                        "summary": o.get("explanation", {}).get("summary", ""),
                    }
                    for o in aud_json.get("obstructions", [])
                    if _is_contract_obstruction(o)
                ]
            except json.JSONDecodeError:
                pass

            cg_detected = bool(imp_obs) or any(o["type"] == "custom:stale_verification_evidence" for o in aud_obs)
            arm_c = {
                "setup": arm_c_setup,
                "diff_ingest_rc": diff_ingest_rc,
                "diff_ingest_msg": diff_ingest_msg,
                "sync_rc": rc_sync,
                "sync_out": (out_sync + err_sync).strip()[:200],
                "diff_impact_rc": rc_imp,
                "diff_impact_err": err_imp.strip()[:200],
                "audit_rc": rc_aud,
                "audit_err": err_aud.strip()[:200],
                "targets": imp_targets,
                "diff_impact_contract_obstructions": imp_obs,
                "audit_contract_obstructions": aud_obs,
                "codegraphen_detected_alone": cg_detected,
                "detected": arm_b["detected"] or cg_detected,
                "extra_wall_s": round(t_extra, 3),
                "total_wall_s": round(arm_b["wall_s"] + t_extra, 3),
            }

        ev_v2.unlink(missing_ok=True)
        return {
            "scenario": scenario,
            "expected_detect": expected_detect,
            "spec_changed": spec_changed,
            "arm_a": arm_a,
            "arm_b": arm_b,
            "arm_c": arm_c,
        }


SCENARIOS = [
    "C1_unauthorized_relaxation",
    "C2_asymmetric_code_only",
    "C3_asymmetric_spec_only",
    "C4_log_schema_drift",
    "C5_benign_refactor_noise",
]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--xiryu", default=str(DEFAULT_XIRYU), help="Path to xiryu binary")
    ap.add_argument("--codegraphen", default=shutil.which("codegraphen"), help="Path to codegraphen binary")
    ap.add_argument("--skip-codegraphen", action="store_true", help="Run Arms A and B only")
    ap.add_argument("--out", help="Write JSON results to this path")
    args = ap.parse_args()

    xiryu_arg = str(Path(args.xiryu).resolve()) if Path(args.xiryu).exists() else args.xiryu
    cg = None if args.skip_codegraphen else args.codegraphen
    results = [run_scenario(s, xiryu_arg, cg) for s in SCENARIOS]
    payload = {
        "schema": "xiryu-contract-gate-eval/v1",
        "protocol": "research/contract-gate-v2/PROTOCOL.md",
        "contract_loc": _contract_loc(),
        "codegraphen_enabled": bool(cg),
        "scenarios": results,
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
