"""End-to-end smoke tests for K8s RBAC (`guard k8s_rbac`) and AWS IAM
(`guard aws_iam`) multi-hop privilege escalation extraction, JSON/SARIF output,
SCP removal `diff`, and fail-closed exit 2 rejections (Issue #404)."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import REPO, requires_cadical, requires_kernel

XIRYU_BIN = REPO / "xiryu-forge-rs" / "target" / "release" / "xiryu"
GUARD_EXAMPLES = REPO / "examples" / "guard"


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
class RbacIamGuardExamplesTest(unittest.TestCase):
    def test_guard_k8s_rbac_safe_and_unsafe(self) -> None:
        safe = _run_xiryu("guard", "--json", "k8s_rbac", "examples/guard/k8s_rbac_safe")
        self.assertEqual(safe.returncode, 0, f"stdout:\n{safe.stdout}\nstderr:\n{safe.stderr}")
        self.assertEqual(json.loads(safe.stdout)["result"], "PASS")

        with tempfile.TemporaryDirectory() as tmp:
            sarif = Path(tmp) / "rbac.sarif"
            bad = _run_xiryu(
                "guard",
                "--json",
                "--sarif",
                str(sarif),
                "k8s_rbac",
                "examples/guard/k8s_rbac_unsafe",
            )
            self.assertEqual(bad.returncode, 1, f"stdout:\n{bad.stdout}\nstderr:\n{bad.stderr}")
            doc = json.loads(bad.stdout)
            self.assertEqual(doc["result"], "FAIL")
            failed_checks = {r["check"] for r in doc["results"] if r["status"] == "VIOLATION"}
            self.assertEqual(
                failed_checks,
                {
                    "k8s-rbac.no-escalation-to-admin",
                    "k8s-rbac.no-wildcard-privilege",
                    "k8s-rbac.no-secret-read-escalation",
                    "k8s-rbac.no-unrestricted-impersonate",
                },
            )
            self.assertTrue(sarif.is_file())
            sarif_doc = json.loads(sarif.read_text(encoding="utf-8"))
            self.assertEqual(sarif_doc["version"], "2.1.0")

    def test_guard_aws_iam_safe_and_unsafe(self) -> None:
        safe = _run_xiryu("guard", "--json", "aws_iam", "examples/guard/aws_iam_safe")
        self.assertEqual(safe.returncode, 0, f"stdout:\n{safe.stdout}\nstderr:\n{safe.stderr}")
        self.assertEqual(json.loads(safe.stdout)["result"], "PASS")

        with tempfile.TemporaryDirectory() as tmp:
            sarif = Path(tmp) / "iam.sarif"
            bad = _run_xiryu(
                "guard",
                "--json",
                "--sarif",
                str(sarif),
                "aws_iam",
                "examples/guard/aws_iam_unsafe",
            )
            self.assertEqual(bad.returncode, 1, f"stdout:\n{bad.stdout}\nstderr:\n{bad.stderr}")
            doc = json.loads(bad.stdout)
            self.assertEqual(doc["result"], "FAIL")
            failed_checks = {r["check"] for r in doc["results"] if r["status"] == "VIOLATION"}
            self.assertEqual(
                failed_checks,
                {
                    "aws-iam.no-escalation-to-admin",
                    "aws-iam.no-wildcard-admin",
                    "aws-iam.no-unbounded-passrole",
                    "aws-iam.no-public-trust",
                },
            )
            self.assertTrue(sarif.is_file())
            sarif_doc = json.loads(sarif.read_text(encoding="utf-8"))
            self.assertEqual(sarif_doc["version"], "2.1.0")

    def test_fail_closed_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            agg = tdir / "agg.yaml"
            agg.write_text(
                "apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\n"
                "metadata:\n  name: agg\naggregationRule:\n  clusterRoleSelectors: []\nrules: []\n",
                encoding="utf-8",
            )
            r_agg = _run_xiryu("domain", "extract", "k8s_rbac", str(agg))
            self.assertEqual(r_agg.returncode, 2)

            cond = tdir / "cond.json"
            cond.write_text(
                '{"schema":"xiryu-aws-iam/v1","principals":[{"name":"r",'
                '"arn":"arn:aws:iam::111111111111:role/r","type":"role",'
                '"policies":[{"Statement":[{"Effect":"Allow","Action":"s3:GetObject",'
                '"Resource":"*","Condition":{"Bool":{"aws:SecureTransport":"true"}}}]}]}]}',
                encoding="utf-8",
            )
            r_cond_ext = _run_xiryu("domain", "extract", "aws_iam", str(cond))
            self.assertEqual(r_cond_ext.returncode, 2)
            r_cond_grd = _run_xiryu("guard", "aws_iam", str(cond))
            self.assertEqual(r_cond_grd.returncode, 2)


if __name__ == "__main__":
    unittest.main()
