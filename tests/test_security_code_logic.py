"""End-to-end smoke tests for code-level logical security examples:
BOLA/IDOR serial conformance, parallel TOCTOU double redemption,
trace check --map --require-action, trace attest, and contract check
(Issue #398)."""
from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel

XIRYU_BIN = REPO / "xiryu-forge-rs" / "target" / "release" / "xiryu"
BASE = "examples/security/code_logic"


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
class SecurityCodeLogicTest(unittest.TestCase):
    def test_models_verify(self) -> None:
        r_bola = _run("check", "--domain", "security_protocol", f"{BASE}/bola.dsl")
        self.assertEqual(r_bola.returncode, 0, r_bola.stdout + r_bola.stderr)
        self.assertIn("[xiryu] Result: VERIFIED", r_bola.stdout)

        r_coupon = _run("check", f"{BASE}/coupon_toctou.xry")
        self.assertEqual(r_coupon.returncode, 0, r_coupon.stdout + r_coupon.stderr)
        self.assertIn("[xiryu] Result: VERIFIED", r_coupon.stdout)

    def test_serial_bola_conformance(self) -> None:
        ok = _run(
            "conformance",
            "--domain",
            "security_protocol",
            f"{BASE}/bola.dsl",
            f"{BASE}/bola_obs.toml",
            "--plan",
            f"{BASE}/bola_plan.json",
            "--cmd",
            f"python3 {BASE}/bola_impl.py correct",
            "--check-properties",
        )
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertIn("CONFORMS", ok.stdout)

        bug = _run(
            "conformance",
            "--domain",
            "security_protocol",
            f"{BASE}/bola.dsl",
            f"{BASE}/bola_obs.toml",
            "--plan",
            f"{BASE}/bola_plan.json",
            "--cmd",
            f"python3 {BASE}/bola_impl.py bola_bug",
            "--check-properties",
        )
        self.assertEqual(bug.returncode, 1, bug.stdout + bug.stderr)
        self.assertIn("GUARD_FALSE", bug.stdout)

    def test_parallel_coupon_toctou_conformance(self) -> None:
        ok = _run(
            "conformance",
            f"{BASE}/coupon_toctou.xry",
            f"{BASE}/coupon_obs.toml",
            "--cmd",
            f"python3 {BASE}/coupon_impl.py correct",
            "--parallel-rate",
            "1.0",
            "--episodes",
            "4",
            "--depth",
            "3",
        )
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertIn("CONFORMS", ok.stdout)

        race = _run(
            "conformance",
            f"{BASE}/coupon_toctou.xry",
            f"{BASE}/coupon_obs.toml",
            "--cmd",
            f"python3 {BASE}/coupon_impl.py toctou_racy",
            "--parallel-rate",
            "1.0",
            "--episodes",
            "4",
            "--depth",
            "3",
        )
        self.assertEqual(race.returncode, 1, race.stdout + race.stderr)
        self.assertIn("NON_LINEARIZABLE", race.stdout)

    def test_trace_check_map_and_attest(self) -> None:
        ok_log = _run(
            "trace",
            "check",
            "--domain",
            "security_protocol",
            "--jsonl",
            "--map",
            f"{BASE}/bola_trace_map.toml",
            "--require-action",
            "read_order_a",
            f"{BASE}/bola.dsl",
            f"{BASE}/bola_audit_ok.jsonl",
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
            f"{BASE}/bola_trace_map.toml",
            "--require-action",
            "read_order_a",
            f"{BASE}/bola.dsl",
            f"{BASE}/bola_audit_bypass.jsonl",
        )
        self.assertEqual(bad_log.returncode, 5, bad_log.stdout + bad_log.stderr)
        self.assertIn("GUARD_FALSE", bad_log.stdout)

        real = _run(
            "trace",
            "attest",
            "--lcov",
            f"{BASE}/bola_real.lcov",
            "--src-root",
            BASE,
            f"{BASE}/bola_attest.xry",
            f"{BASE}/bola_obs.toml",
            f"{BASE}/bola_attest_trace.json",
        )
        self.assertEqual(real.returncode, 0, real.stdout + real.stderr)
        self.assertIn("ATTESTED", real.stdout)

        mock = _run(
            "trace",
            "attest",
            "--lcov",
            f"{BASE}/bola_mock.lcov",
            "--src-root",
            BASE,
            f"{BASE}/bola_attest.xry",
            f"{BASE}/bola_obs.toml",
            f"{BASE}/bola_attest_trace.json",
        )
        self.assertEqual(mock.returncode, 4, mock.stdout + mock.stderr)
        self.assertIn("UNATTESTED_SOURCE_EXECUTION", mock.stdout)

    def test_contract_check(self) -> None:
        r = _run("contract", "check", "--json", f"{BASE}/xiryu-contract.toml")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        doc = json.loads(r.stdout)
        self.assertEqual(doc["result"], "PASS")


if __name__ == "__main__":
    unittest.main()
