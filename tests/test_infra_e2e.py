"""End-to-end CLI tests for `cluster`/`config_policy` templates, `domain extract`, and `examples/infra/`."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, REPO, requires_cadical, requires_kernel, result_line, run_cli

INFRA_DIR = EXAMPLES / "infra"
FIXTURES_DIR = INFRA_DIR / "fixtures"


class DomainExtractCLITest(unittest.TestCase):
    """CLI tests for `xiryu.py domain extract` (stdout, -o, --emit-pools, --max-replicas, errors)."""

    def test_domain_list_shows_cluster_and_config_policy(self):
        proc = run_cli("domain", "list")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("cluster: READY (built-in declarative template: cluster.toml)", proc.stdout)
        self.assertIn("config_policy: READY (built-in declarative template: config_policy.toml)", proc.stdout)

    def test_extract_formats_stdout_and_output_file(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            for fmt, fname, expected_substr in (
                ("auto", "compose_safe.yml", "assume not has_public_port"),
                ("compose", "compose_unsafe.yml", "assume svc_db_public"),
                ("k8s", "k8s_deploy_safe.yml", "assume default_deny_ingress"),
                ("terraform", "tf_plan_unsafe.json", "assume public_db_exposed"),
            ):
                with self.subTest(fmt=fmt, fixture=fname):
                    p_stdout = run_cli("domain", "extract", fmt, str(FIXTURES_DIR / fname))
                    self.assertEqual(p_stdout.returncode, 0, p_stdout.stdout + p_stdout.stderr)
                    self.assertIn(expected_substr, p_stdout.stdout)

                    out_file = td_p / "nested" / f"{fname}.dsl"
                    p_out = run_cli("domain", "extract", fmt, str(FIXTURES_DIR / fname), "-o", str(out_file))
                    self.assertEqual(p_out.returncode, 0, p_out.stdout + p_out.stderr)
                    self.assertIn("[domain-extract] Wrote", p_out.stdout)
                    self.assertTrue(out_file.is_file())
                    self.assertEqual(out_file.read_text(encoding="utf-8"), p_stdout.stdout)

    def test_extract_emit_pools_max_replicas_and_stdin(self):
        p_pool = run_cli(
            "domain",
            "extract",
            "compose",
            str(FIXTURES_DIR / "compose_safe.yml"),
            "--emit-pools",
            "--max-replicas",
            "6",
        )
        self.assertEqual(p_pool.returncode, 0, p_pool.stdout + p_pool.stderr)
        self.assertIn("# max_replicas: 6", p_pool.stdout)
        self.assertIn("pool services 2 {", p_pool.stdout)
        self.assertIn("replicas: int 0..6", p_pool.stdout)

        # Stdin (`-`) with explicit format
        tf_text = (FIXTURES_DIR / "tf_plan_safe.json").read_text(encoding="utf-8")
        p_stdin = subprocess.run(
            [sys.executable, str(REPO / "xiryu.py"), "domain", "extract", "auto", "-"],
            input=tf_text,
            capture_output=True,
            text=True,
            cwd=REPO,
        )
        self.assertEqual(p_stdin.returncode, 0, p_stdin.stdout + p_stdin.stderr)
        self.assertIn("assume not public_db_exposed", p_stdin.stdout)

    def test_extract_error_cases_exit_2(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            bad_yaml = td_p / "anchor.yml"
            bad_yaml.write_text("services:\n  web: &w\n    image: nginx\n", encoding="utf-8")

            unknown_yaml = td_p / "unknown.yml"
            unknown_yaml.write_text("foo: bar\n", encoding="utf-8")

            cases = [
                ("missing file", ["domain", "extract", "auto", str(td_p / "missing.yml")]),
                ("unsupported yaml anchor", ["domain", "extract", "compose", str(bad_yaml)]),
                ("undetectable format", ["domain", "extract", "auto", str(unknown_yaml)]),
                ("max_replicas 0", ["domain", "extract", "compose", str(FIXTURES_DIR / "compose_safe.yml"), "--max-replicas", "0"]),
                ("replicas exceed max", ["domain", "extract", "k8s", str(FIXTURES_DIR / "k8s_deploy_safe.yml"), "--max-replicas", "2"]),
                ("invalid format", ["domain", "extract", "bogus", str(FIXTURES_DIR / "compose_safe.yml")]),
            ]
            for label, argv in cases:
                with self.subTest(label=label):
                    proc = run_cli(*argv)
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)

    def test_extract_k8s_ignore_kind_cli_and_guards(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            manifest = td_p / "manifest.yml"
            manifest.write_text(
                "apiVersion: v1\n"
                "kind: Namespace\n"
                "metadata:\n"
                "  name: prod\n"
                "---\n"
                "apiVersion: v1\n"
                "kind: ConfigMap\n"
                "metadata:\n"
                "  name: cfg\n"
                "  namespace: prod\n"
                "data:\n"
                "  ENV: prod\n"
                "---\n"
                "apiVersion: apps/v1\n"
                "kind: Deployment\n"
                "metadata:\n"
                "  name: web\n"
                "  namespace: prod\n"
                "spec:\n"
                "  replicas: 2\n",
                encoding="utf-8",
            )
            only_cfg = td_p / "only_cfg.yml"
            only_cfg.write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cfg\ndata:\n  ENV: prod\n",
                encoding="utf-8",
            )

            # Default fails closed
            p_default = run_cli("domain", "extract", "k8s", str(manifest))
            self.assertEqual(p_default.returncode, 2, p_default.stdout + p_default.stderr)

            # Repeatable & comma-separated --ignore-kind succeed with header warning
            p_rep = run_cli(
                "domain", "extract", "k8s", str(manifest),
                "--ignore-kind", "ConfigMap", "--ignore-kind", "Namespace",
            )
            self.assertEqual(p_rep.returncode, 0, p_rep.stdout + p_rep.stderr)
            self.assertIn("# WARNING: ignored unmodeled K8s kinds (opt-in): ConfigMap, Namespace", p_rep.stdout)
            self.assertIn("assume cfg_web_replicas == 2", p_rep.stdout)

            p_csv = run_cli("domain", "extract", "auto", str(manifest), "--ignore-kind", "ConfigMap,Namespace")
            self.assertEqual(p_csv.returncode, 0, p_csv.stdout + p_csv.stderr)
            self.assertEqual(p_csv.stdout, p_rep.stdout)

            # Error cases: modeled kinds, *List, empty kind, all-ignored, non-k8s format
            for label, argv in (
                ("refuse Ingress", ["domain", "extract", "k8s", str(manifest), "--ignore-kind", "Ingress"]),
                ("refuse Deployment", ["domain", "extract", "k8s", str(manifest), "--ignore-kind", "Deployment"]),
                ("refuse List", ["domain", "extract", "k8s", str(manifest), "--ignore-kind", "List"]),
                ("refuse DeploymentList", ["domain", "extract", "k8s", str(manifest), "--ignore-kind", "DeploymentList"]),
                ("empty kind", ["domain", "extract", "k8s", str(manifest), "--ignore-kind", ""]),
                ("trailing comma", ["domain", "extract", "k8s", str(manifest), "--ignore-kind", "ConfigMap,"]),
                ("all ignored", ["domain", "extract", "k8s", str(only_cfg), "--ignore-kind", "ConfigMap"]),
                ("non-k8s compose", ["domain", "extract", "compose", str(FIXTURES_DIR / "compose_safe.yml"), "--ignore-kind", "ConfigMap"]),
                ("auto-detected tf", ["domain", "extract", "auto", str(FIXTURES_DIR / "tf_plan_safe.json"), "--ignore-kind", "ConfigMap"]),
            ):
                with self.subTest(label=label):
                    proc = run_cli(*argv)
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)

    def test_extract_terraform_azure_any_and_invalid_cidr_cli(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            az_any = td_p / "azure_any.json"
            az_any.write_text(
                json.dumps({
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "azurerm_network_security_group.nsg",
                                    "mode": "managed",
                                    "type": "azurerm_network_security_group",
                                    "name": "nsg",
                                    "values": {
                                        "security_rule": [
                                            {
                                                "direction": "Inbound",
                                                "access": "Allow",
                                                "source_address_prefix": "Any",
                                                "destination_port_range": "443",
                                            }
                                        ]
                                    },
                                }
                            ]
                        }
                    }
                }),
                encoding="utf-8",
            )
            p_az = run_cli("domain", "extract", "terraform", str(az_any))
            self.assertEqual(p_az.returncode, 0, p_az.stdout + p_az.stderr)
            self.assertIn("assume has_public_ingress", p_az.stdout)

            bad_cidr = td_p / "bad_cidr.json"
            bad_cidr.write_text(
                json.dumps({
                    "planned_values": {
                        "root_module": {
                            "resources": [
                                {
                                    "address": "aws_security_group.bad",
                                    "mode": "managed",
                                    "type": "aws_security_group",
                                    "name": "bad",
                                    "values": {"ingress": [{"from_port": 443, "to_port": 443, "protocol": "tcp", "cidr_blocks": ["not-a-cidr"]}]},
                                }
                            ]
                        }
                    }
                }),
                encoding="utf-8",
            )
            p_bad = run_cli("domain", "extract", "terraform", str(bad_cidr))
            self.assertEqual(p_bad.returncode, 2, p_bad.stdout + p_bad.stderr)
            self.assertNotIn("Traceback", p_bad.stderr)


@requires_cadical
@requires_kernel
class InfraTemplatesAndE2EPipelineTest(unittest.TestCase):
    """End-to-end verification of `cluster`, `config_policy`, extracted pipelines, and `examples/infra/`."""

    def test_domain_check_builtin_templates(self):
        for tmpl in ("cluster", "config_policy"):
            with self.subTest(template=tmpl):
                proc = run_cli("domain", "check", tmpl)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(f"Declarative gate PASSED: {tmpl}", proc.stdout)

    def test_extract_include_verify_e2e_all_formats(self):
        """Extract Compose/K8s/Terraform safe+unsafe fixtures via CLI -> include -> `xiryu check --domain`."""
        scenarios = [
            (
                "compose",
                "config_policy",
                "compose_safe.yml",
                "compose_unsafe.yml",
                False,
                (
                    "mode bmc\n"
                    "steps 0\n"
                    "forbid_flag has_public_port\n"
                    "forbid_public_db svc_db_public\n"
                    "require_healthy svc_api_healthcheck and svc_db_healthcheck\n"
                    "no_single_point_of_failure cfg_api_replicas\n"
                ),
            ),
            (
                "k8s",
                "config_policy",
                "k8s_deploy_safe.yml",
                "k8s_deploy_unsafe.yml",
                False,
                (
                    "mode bmc\n"
                    "steps 0\n"
                    "forbid_flag has_public_ingress\n"
                    "require_auth default_deny_ingress and has_network_policy\n"
                    "require_healthy cfg_web_api_has_pdb and (cfg_web_api_replicas - cfg_web_api_max_unavailable) >= 2\n"
                    "no_single_point_of_failure cfg_web_api_replicas\n"
                ),
            ),
            (
                "terraform",
                "config_policy",
                "tf_plan_safe.json",
                "tf_plan_unsafe.json",
                False,
                (
                    "mode bmc\n"
                    "steps 0\n"
                    "forbid_flag has_public_ingress\n"
                    "forbid_public_db public_db_exposed\n"
                    "require_encryption not has_unencrypted_storage\n"
                    "no_single_point_of_failure cfg_app_count\n"
                ),
            ),
            (
                "compose_pools",
                "cluster",
                "compose_safe.yml",
                "compose_unsafe.yml",
                True,
                (
                    "mode bmc\n"
                    "steps 0\n"
                    "invariant forall(s in services: not s.public and s.healthcheck and s.replicas >= 2)\n"
                ),
            ),
        ]

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            for name, dom, safe_fx, unsafe_fx, use_pools, policy_body in scenarios:
                for kind, fx, exp_status, exp_code in (
                    ("safe", safe_fx, "VERIFIED", 0),
                    ("unsafe", unsafe_fx, "VIOLATION", 1),
                ):
                    with self.subTest(scenario=name, kind=kind):
                        inc_path = td_p / f"{name}_{kind}_extracted.dsl"
                        extract_args = ["domain", "extract", "auto", str(FIXTURES_DIR / fx), "-o", str(inc_path)]
                        if use_pools:
                            extract_args.append("--emit-pools")
                        p_ext = run_cli(*extract_args)
                        self.assertEqual(p_ext.returncode, 0, p_ext.stdout + p_ext.stderr)

                        spec_path = td_p / f"{name}_{kind}_policy.dsl"
                        spec_path.write_text(f"include {inc_path.name}\n{policy_body}", encoding="utf-8")

                        p_chk = run_cli("check", "--domain", dom, str(spec_path))
                        self.assertEqual(p_chk.returncode, exp_code, p_chk.stdout + p_chk.stderr)
                        self.assertEqual(result_line(p_chk.stdout), exp_status, p_chk.stdout + p_chk.stderr)
                        self.assertIn("Assurance: declarative+tv+explore", p_chk.stdout)
                        self.assertIn("1-step TV passed", p_chk.stdout)
                        if exp_status == "VIOLATION":
                            self.assertIn("Counterexample (confirmed in domain terms):", p_chk.stdout)

    def test_shipped_infra_examples_e2e(self):
        cases = [
            ("cluster", "rolling_deploy_safe.dsl", "VERIFIED", 0, "INFINITE-STEP VERIFIED (complete LTL"),
            ("cluster", "rolling_deploy_unsafe.dsl", "VIOLATION", 1, "Counterexample (confirmed in domain terms):"),
            ("cluster", "outbox_network_safe.dsl", "VERIFIED", 0, "INFINITE-STEP VERIFIED (k-Induction)"),
            ("cluster", "outbox_network_unsafe.dsl", "VIOLATION", 1, "Counterexample (confirmed in domain terms):"),
            ("config_policy", "k8s_policy_safe.dsl", "VERIFIED", 0, "VERIFIED UP TO 0 STEPS (BMC)"),
            ("config_policy", "k8s_policy_unsafe.dsl", "VIOLATION", 1, "Counterexample (confirmed in domain terms):"),
        ]
        for dom, fname, exp_status, exp_code, exp_snippet in cases:
            with self.subTest(file=fname):
                proc = run_cli("check", "--domain", dom, str(INFRA_DIR / fname))
                self.assertEqual(proc.returncode, exp_code, proc.stdout + proc.stderr)
                self.assertEqual(result_line(proc.stdout), exp_status, proc.stdout + proc.stderr)
                self.assertIn("Assurance: declarative+tv+explore", proc.stdout)
                self.assertIn(exp_snippet, proc.stdout)


if __name__ == "__main__":
    unittest.main()
