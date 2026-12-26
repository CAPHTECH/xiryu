"""End-to-end smoke tests for the 5-scenario multi-vendor API security pack
under `examples/security/multi_vendor/` (Issue #402)."""
from __future__ import annotations

import subprocess
import unittest

from helpers import REPO, requires_cadical, requires_kernel

XIRYU_BIN = REPO / "xiryu-forge-rs" / "target" / "release" / "xiryu"
D = "examples/security/multi_vendor"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(XIRYU_BIN), *args],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        check=False,
    )


@requires_cadical
@requires_kernel
class SecurityMultiVendorTest(unittest.TestCase):
    def test_scenario_1_webhook_ttl_capability_ambiguity(self) -> None:
        self.assertEqual(_run("check", "--domain", "security_protocol", f"{D}/webhook_unsafe.dsl").returncode, 1)
        self.assertEqual(_run("check", "--domain", "security_protocol", f"{D}/webhook_safe.dsl").returncode, 0)
        cap = _run("capability", "--domain", "security_protocol", "--req", f"{D}/webhook_capabilities.txt", f"{D}/webhook_safe.dsl")
        self.assertEqual(cap.returncode, 0, cap.stdout + cap.stderr)
        self.assertIn("SATISFIED", cap.stdout)
        amb = _run(
            "ambiguity",
            "--domain",
            "security_protocol",
            "--input-actions",
            "recv_paid_webhook",
            "--internal-actions",
            "dedup_drop,ship_order",
            "--observe",
            "shipments",
            f"{D}/webhook_ambiguity.dsl",
        )
        self.assertEqual(amb.returncode, 1, amb.stdout + amb.stderr)
        self.assertIn("DIVERGENT", amb.stdout)

    def test_scenario_2_oauth_mixup(self) -> None:
        self.assertEqual(_run("check", "--domain", "security_protocol", f"{D}/oauth_mixup_unsafe.dsl").returncode, 1)
        self.assertEqual(_run("check", "--domain", "security_protocol", f"{D}/oauth_mixup_safe.dsl").returncode, 0)

    def test_scenario_3_cross_boundary_compose_and_judgment(self) -> None:
        bad = _run("compose", f"{D}/cross_boundary_unsafe.toml")
        self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
        self.assertIn("VIOLATION", bad.stdout)
        ok = _run("compose", f"{D}/cross_boundary_safe.toml")
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertIn("SAFE", ok.stdout)
        j = _run("judgment", "--domain", "security_protocol", "--store", f"{D}/cb_app_judgments.json", f"{D}/cb_app.dsl")
        self.assertEqual(j.returncode, 0, j.stdout + j.stderr)
        self.assertIn("SATISFIED", j.stdout)

    def test_scenario_4_zombie_pii_resurrection(self) -> None:
        self.assertEqual(_run("check", "--domain", "security_protocol", f"{D}/zombie_pii_unsafe.dsl").returncode, 1)
        self.assertEqual(_run("check", "--domain", "security_protocol", f"{D}/zombie_pii_safe.dsl").returncode, 0)

    def test_scenario_5_drift_allow_tampered_baseline_and_key_rotation(self) -> None:
        d_raw = _run("diff", "--domain", "security_protocol", f"{D}/drift_v1.dsl", f"{D}/drift_v2.dsl")
        self.assertEqual(d_raw.returncode, 1, d_raw.stdout + d_raw.stderr)
        self.assertIn("REMOVED", d_raw.stdout)
        d_ok = _run("diff", "--domain", "security_protocol", "--allow", f"{D}/drift_allow.toml", f"{D}/drift_v1.dsl", f"{D}/drift_v2.dsl")
        self.assertEqual(d_ok.returncode, 0, d_ok.stdout + d_ok.stderr)
        self.assertIn("ALLOWED", d_ok.stdout)
        j_ok = _run("judgment", "--domain", "security_protocol", "--store", f"{D}/drift_judgments_v1.json", f"{D}/drift_v1.dsl")
        self.assertEqual(j_ok.returncode, 0, j_ok.stdout + j_ok.stderr)
        j_bad = _run(
            "judgment",
            "--domain",
            "security_protocol",
            "--store",
            f"{D}/drift_judgments_tampered.json",
            "--baseline",
            f"{D}/drift_judgments_v1.json",
            f"{D}/drift_v1.dsl",
        )
        self.assertEqual(j_bad.returncode, 1, j_bad.stdout + j_bad.stderr)
        self.assertIn("TAMPERED", j_bad.stdout)
        self.assertEqual(_run("check", "--domain", "security_protocol", f"{D}/key_rotation_unsafe.dsl").returncode, 1)
        self.assertEqual(_run("check", "--domain", "security_protocol", f"{D}/key_rotation_safe.dsl").returncode, 0)


if __name__ == "__main__":
    unittest.main()
