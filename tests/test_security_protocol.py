"""End-to-end smoke tests for the built-in `security_protocol` DSFL template
and `examples/security/` suite (Issue #400)."""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel

XIRYU_BIN = REPO / "xiryu-forge-rs" / "target" / "release" / "xiryu"
SECURITY_EXAMPLES = REPO / "examples" / "security"


def _run_xiryu(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(XIRYU_BIN), *args],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        check=False,
    )


@requires_cadical
@requires_kernel
class SecurityProtocolTest(unittest.TestCase):
    def test_security_protocol_builtin_template_passes_domain_check(self) -> None:
        proc = _run_xiryu("domain", "check", "security_protocol")
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("Declarative gate PASSED: security_protocol", proc.stdout)

    def test_security_examples_check_verdicts_and_tv(self) -> None:
        cases = [
            ("fail_open_safe.dsl", "VERIFIED", 0),
            ("fail_open_unsafe.dsl", "VIOLATION", 1),
            ("ttl_replay_safe.dsl", "VERIFIED", 0),
            ("ttl_replay_unsafe.dsl", "VIOLATION", 1),
            ("revocation_safe.dsl", "VERIFIED", 0),
            ("revocation_unsafe.dsl", "VIOLATION", 1),
            ("info_flow_safe.dsl", "VERIFIED", 0),
            ("info_flow_unsafe.dsl", "VIOLATION", 1),
        ]
        for filename, expected_result, expected_rc in cases:
            with self.subTest(example=filename):
                path = SECURITY_EXAMPLES / filename
                self.assertTrue(path.is_file(), f"missing example: {path}")
                proc = _run_xiryu("check", "--domain", "security_protocol", str(path))
                self.assertEqual(
                    proc.returncode,
                    expected_rc,
                    f"{filename}: stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
                )
                self.assertIn(f"[xiryu] Result: {expected_result}", proc.stdout)
                self.assertIn("declarative+tv+explore", proc.stdout)

    def test_security_capability_proves_fail_closed_keeps_legitimate_access(self) -> None:
        proc = _run_xiryu(
            "capability",
            "--domain",
            "security_protocol",
            "--capability",
            "legit_access: verify_ok -> grant_checked",
            str(SECURITY_EXAMPLES / "fail_open_safe.dsl"),
        )
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("[xiryu] Result: SATISFIED", proc.stdout)
        self.assertIn("legit_access", proc.stdout)

    def test_security_ambiguity_checks_fail_closed_observable_uniqueness(self) -> None:
        proc = _run_xiryu(
            "ambiguity",
            "--domain",
            "security_protocol",
            "--input-actions",
            "dep_outage,dep_recover",
            "--internal-actions",
            "verify_ok,grant_checked,revoke_access",
            "--observe",
            "access_granted",
            str(SECURITY_EXAMPLES / "fail_open_safe.dsl"),
        )
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("[xiryu] Result: NO_DIVERGENCE", proc.stdout)

    def test_security_structure_audits_fail_closed_model(self) -> None:
        proc = _run_xiryu(
            "structure",
            "--domain",
            "security_protocol",
            str(SECURITY_EXAMPLES / "fail_open_safe.dsl"),
        )
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("1-step DRAT TV: PASS", proc.stdout)
        self.assertIn("COVERED (1-state DRAT-certified)", proc.stdout)


if __name__ == "__main__":
    unittest.main()
