"""End-to-end smoke tests for OpenAPI 3.x / API Gateway extraction, the built-in
`guard openapi` pack, waivers, fail-closed rejections, and `diff` relaxation
using `examples/api/openapi_security/` (Issue #403)."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel

XIRYU_BIN = REPO / "xiryu-forge-rs" / "target" / "release" / "xiryu"
OPENAPI_EXAMPLES = REPO / "examples" / "api" / "openapi_security"


def _run_xiryu(*args: str, cwd: Path = REPO) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(XIRYU_BIN), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


@requires_cadical
@requires_kernel
class OpenApiGuardExamplesTest(unittest.TestCase):
    def test_guard_openapi_safe_passes(self) -> None:
        proc = _run_xiryu(
            "guard", "--json", "openapi", "examples/api/openapi_security/openapi_safe.yaml"
        )
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["schema"], "xiryu-guard/v1")
        self.assertEqual(doc["result"], "PASS")

    def test_guard_openapi_unsafe_fails_all_four_checks(self) -> None:
        proc = _run_xiryu(
            "guard", "--json", "openapi", "examples/api/openapi_security/openapi_unsafe.yaml"
        )
        self.assertEqual(proc.returncode, 1, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["result"], "FAIL")
        failed_checks = {
            r["check"] for r in doc["results"] if r["status"] == "VIOLATION"
        }
        self.assertEqual(
            failed_checks,
            {
                "openapi.require-auth",
                "openapi.no-unauth-admin",
                "openapi.no-http-server",
                "openapi.no-query-apikey",
            },
        )

    def test_guard_openapi_public_health_waiver_passes(self) -> None:
        proc = _run_xiryu(
            "guard",
            "--json",
            "openapi",
            "--waivers",
            "examples/api/openapi_security/waivers.toml",
            "examples/api/openapi_security/openapi_public_health.yaml",
        )
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["result"], "PASS")
        self.assertEqual(doc["summary"]["results"]["WAIVED"], 1)

    def test_domain_extract_openapi_and_auto_verify_config_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            facts = tdir / "safe_facts.dsl"
            for fmt in ("openapi", "auto"):
                with self.subTest(fmt=fmt):
                    ext = _run_xiryu(
                        "domain",
                        "extract",
                        fmt,
                        str(OPENAPI_EXAMPLES / "openapi_safe.yaml"),
                        "-o",
                        str(facts),
                    )
                    self.assertEqual(ext.returncode, 0, f"stderr:\n{ext.stderr}")
                    policy = tdir / f"policy_{fmt}.dsl"
                    policy.write_text(
                        "mode bmc\nsteps 0\ninclude safe_facts.dsl\n"
                        "forbid_flag has_unauthenticated_endpoint\n"
                        "forbid_flag has_unauthenticated_admin_endpoint\n"
                        "forbid_flag has_insecure_http_server\n"
                        "forbid_flag has_query_apikey_scheme\n"
                        "require_auth ep_get_orders_auth\n"
                        "require_auth ep_get_admin_audit_auth\n",
                        encoding="utf-8",
                    )
                    chk = _run_xiryu("check", "--domain", "config_policy", str(policy))
                    self.assertEqual(
                        chk.returncode, 0, f"stdout:\n{chk.stdout}\nstderr:\n{chk.stderr}"
                    )
                    self.assertIn("[xiryu] Result: VERIFIED", chk.stdout)

    def test_openapi_v1_to_v2_auth_relaxation_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            for src, dst in (
                ("openapi_v1.yaml", "v1_facts.dsl"),
                ("openapi_v2_relaxed.yaml", "v2_facts.dsl"),
            ):
                ext = _run_xiryu(
                    "domain",
                    "extract",
                    "openapi",
                    str(OPENAPI_EXAMPLES / src),
                    "-o",
                    str(tdir / dst),
                )
                self.assertEqual(ext.returncode, 0, f"stderr:\n{ext.stderr}")
            shutil.copy2(OPENAPI_EXAMPLES / "policy_v1.dsl", tdir / "policy_v1.dsl")
            shutil.copy2(OPENAPI_EXAMPLES / "policy_v2.dsl", tdir / "policy_v2.dsl")
            diff = _run_xiryu(
                "diff",
                "--domain",
                "config_policy",
                "--json",
                str(tdir / "policy_v1.dsl"),
                str(tdir / "policy_v2.dsl"),
            )
            self.assertEqual(
                diff.returncode, 1, f"stdout:\n{diff.stdout}\nstderr:\n{diff.stderr}"
            )
            doc = json.loads(diff.stdout)
            self.assertEqual(doc["schema"], "xiryu-diff/v1")

    def test_openapi_fail_closed_exit_2(self) -> None:
        cases = {
            "swagger2.yaml": 'swagger: "2.0"\npaths: {}\n',
            "ext_ref.yaml": 'openapi: "3.0.3"\npaths:\n  /a:\n    $ref: "https://example.com/a.yaml#/a"\n',
            "nested_ext_ref_block.yaml": (
                'openapi: "3.0.3"\nservers:\n  - url: https://api.example.com\n'
                'components:\n  securitySchemes:\n    bearerAuth:\n      type: http\n      scheme: bearer\n'
                'paths:\n  /a:\n    get:\n      security:\n        - bearerAuth: []\n'
                '      responses:\n        "200":\n          $ref: "https://evil.example/a.json"\n'
            ),
            "nested_ext_ref_flow.yaml": (
                'openapi: "3.0.3"\nservers:\n  - url: https://api.example.com\n'
                'components:\n  securitySchemes:\n    bearerAuth:\n      type: http\n      scheme: bearer\n'
                'paths:\n  /a: {get: {security: [{bearerAuth: []}], responses: {"200": {$ref: "https://evil.example/a.json"}}}}\n'
            ),
            "unknown_scheme.yaml": (
                'openapi: "3.0.3"\npaths:\n  /a:\n    get:\n      security:\n'
                '        - missing: []\n      responses:\n        "200":\n          description: ok\n'
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            for name, body in cases.items():
                p = tdir / name
                p.write_text(body, encoding="utf-8")
                with self.subTest(case=name):
                    ext = _run_xiryu("domain", "extract", "openapi", str(p))
                    self.assertEqual(ext.returncode, 2)
                    self.assertTrue(ext.stderr.strip())
                    grd = _run_xiryu("guard", "openapi", str(p))
                    self.assertEqual(grd.returncode, 2)


if __name__ == "__main__":
    unittest.main()
