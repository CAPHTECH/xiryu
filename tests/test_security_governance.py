"""End-to-end smoke tests for the organization governance & audit evidence pack
under `examples/security/governance/` (Issue #405)."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import KERNEL_BIN, REPO, requires_cadical, requires_kernel

XIRYU_BIN = REPO / "xiryu-forge-rs" / "target" / "release" / "xiryu"
D = "examples/security/governance"


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(XIRYU_BIN), *args],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@requires_cadical
@requires_kernel
class SecurityGovernanceTest(unittest.TestCase):
    def test_break_glass_and_release_control_models(self) -> None:
        self.assertEqual(_run("check", "--domain", "security_protocol", f"{D}/break_glass_unsafe.dsl").returncode, 1)
        self.assertEqual(_run("check", "--domain", "security_protocol", f"{D}/break_glass_safe.dsl").returncode, 0)
        cap_bg = _run("capability", "--domain", "security_protocol", "--req", f"{D}/break_glass_capabilities.txt", f"{D}/break_glass_safe.dsl")
        self.assertEqual(cap_bg.returncode, 0, cap_bg.stdout + cap_bg.stderr)
        self.assertIn("SATISFIED", cap_bg.stdout)

        self.assertEqual(_run("check", "--domain", "security_protocol", f"{D}/release_control_unsafe.dsl").returncode, 1)
        self.assertEqual(_run("check", "--domain", "security_protocol", f"{D}/release_control_safe.dsl").returncode, 0)
        cap_rel = _run("capability", "--domain", "security_protocol", "--req", f"{D}/release_control_capabilities.txt", f"{D}/release_control_safe.dsl")
        self.assertEqual(cap_rel.returncode, 0, cap_rel.stdout + cap_rel.stderr)
        self.assertIn("SATISFIED", cap_rel.stdout)

    def test_judgment_baseline_tampering_and_trace_logs(self) -> None:
        j_ok = _run("judgment", "--domain", "security_protocol", "--store", f"{D}/break_glass.judgments.json", f"{D}/break_glass_safe.dsl")
        self.assertEqual(j_ok.returncode, 0, j_ok.stdout + j_ok.stderr)
        self.assertIn("SATISFIED", j_ok.stdout)

        j_bad = _run(
            "judgment",
            "--domain",
            "security_protocol",
            "--store",
            f"{D}/break_glass_tampered.judgments.json",
            "--baseline",
            f"{D}/break_glass.judgments.json",
            f"{D}/break_glass_safe.dsl",
        )
        self.assertEqual(j_bad.returncode, 1, j_bad.stdout + j_bad.stderr)
        self.assertIn("TAMPERED", j_bad.stdout)

        ok_log = _run(
            "trace",
            "check",
            "--domain",
            "security_protocol",
            "--jsonl",
            "--map",
            f"{D}/break_glass_trace_map.toml",
            f"{D}/break_glass_safe.dsl",
            f"{D}/break_glass_audit_ok.jsonl",
        )
        self.assertEqual(ok_log.returncode, 0, ok_log.stdout + ok_log.stderr)
        self.assertIn("CONFORMS", ok_log.stdout)

        bad_log = _run(
            "trace",
            "check",
            "--domain",
            "security_protocol",
            "--jsonl",
            "--map",
            f"{D}/break_glass_trace_map.toml",
            f"{D}/break_glass_safe.dsl",
            f"{D}/break_glass_audit_tamper.jsonl",
        )
        self.assertEqual(bad_log.returncode, 5, bad_log.stdout + bad_log.stderr)
        self.assertIn("GUARD_FALSE", bad_log.stdout)

    def test_contract_gate_and_solver_free_proof_bundle_recheck(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ev = tdir / "evidence.json"
            r_c = _run("contract", "check", "--json", "--evidence-out", str(ev), f"{D}/xiryu-contract.toml")
            self.assertEqual(r_c.returncode, 0, r_c.stdout + r_c.stderr)
            doc = json.loads(r_c.stdout)
            self.assertEqual(doc["result"], "PASS")
            self.assertEqual(doc["summary"]["contracts_total"], 2)
            self.assertEqual(doc["summary"]["checks_total"], 10)
            self.assertTrue(ev.is_file())

            bundle = tdir / "bundle"
            r_exp = _run("check", "--proof-bundle", str(bundle), f"{D}/break_glass_audit.xry")
            self.assertEqual(r_exp.returncode, 0, r_exp.stdout + r_exp.stderr)
            sha = hashlib.sha256((bundle / "manifest.json").read_bytes()).hexdigest()

            env = dict(os.environ)
            env["PATH"] = ""
            env["XIRYU_CADICAL"] = "/nonexistent"
            r_rec = _run(
                "check",
                "--recheck-bundle",
                "--manifest-sha256",
                sha,
                "--kernel",
                str(KERNEL_BIN),
                "--json",
                "--evidence",
                str(bundle),
                env=env,
            )
            self.assertEqual(r_rec.returncode, 0, r_rec.stdout + r_rec.stderr)
            self.assertIn("unsat_drat_kernel_rechecked", r_rec.stdout)


if __name__ == "__main__":
    unittest.main()
