"""Differential A/B parity tests between Rust `xiryu-forge config-extract` and pure Python."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO

import config_extract
import rust_bridge

FIXTURES_DIR = REPO / "examples" / "infra" / "fixtures"
XIRYU_PY = str(REPO / "xiryu.py")


def _find_forge() -> Path:
    bin_path = rust_bridge.resolve_forge_bin()
    if not bin_path.is_file() or not os.access(bin_path, os.X_OK):
        raise AssertionError(
            f"xiryu-forge binary not built or not executable: {bin_path} "
            "(run `cd xiryu-forge-rs && cargo build --release`)"
        )
    rust_bridge._require_forge(bin_path)
    return bin_path


def _extract_python(
    text: str,
    *,
    fmt: str = "auto",
    filename: str = "",
    max_replicas: int = 4,
    emit_pools: bool = False,
    ignore_kinds: tuple[str, ...] | list[str] = (),
) -> tuple[str, str]:
    err_buf = io.StringIO()
    with mock.patch.object(rust_bridge, "active_forge_bin", return_value=None):
        with contextlib.redirect_stderr(err_buf):
            dsl = config_extract.extract_config(
                text,
                fmt=fmt,
                filename=filename,
                max_replicas=max_replicas,
                emit_pools=emit_pools,
                ignore_kinds=ignore_kinds,
            )
    return dsl, err_buf.getvalue()


def _detect_python(text: str, filename: str = "") -> str:
    with mock.patch.object(rust_bridge, "active_forge_bin", return_value=None):
        return config_extract.detect_format(text, filename=filename)


class RustConfigExtractParityTest(unittest.TestCase):
    def _assert_extract_parity(
        self,
        text: str,
        *,
        fmt: str = "auto",
        filename: str = "",
        max_replicas: int = 4,
        emit_pools: bool = False,
        ignore_kinds: tuple[str, ...] | list[str] = (),
        check_standalone: bool = True,
    ) -> str:
        forge_bin = _find_forge()
        py_dsl, py_err = _extract_python(
            text,
            fmt=fmt,
            filename=filename,
            max_replicas=max_replicas,
            emit_pools=emit_pools,
            ignore_kinds=ignore_kinds,
        )
        rs_err_buf = io.StringIO()
        with contextlib.redirect_stderr(rs_err_buf):
            rs_dsl = rust_bridge.config_extract_rust(
                text,
                fmt=fmt,
                filename=filename,
                max_replicas=max_replicas,
                emit_pools=emit_pools,
                ignore_kinds=ignore_kinds,
                forge_bin_path=forge_bin,
            )
        self.assertEqual(rs_dsl, py_dsl)
        self.assertEqual(rs_err_buf.getvalue(), py_err)

        if check_standalone:
            cmd = [str(forge_bin), "config-extract", fmt, "-"]
            if max_replicas != 4:
                cmd.extend(["--max-replicas", str(max_replicas)])
            if emit_pools:
                cmd.append("--emit-pools")
            for k in ignore_kinds:
                cmd.extend(["--ignore-kind", k])
            proc = subprocess.run(
                cmd,
                cwd=str(REPO),
                input=text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout, py_dsl)
            self.assertEqual(proc.stderr, py_err)
        return py_dsl

    def _assert_error_parity(
        self,
        text: str,
        *,
        fmt: str = "auto",
        filename: str = "",
        max_replicas: int = 4,
        emit_pools: bool = False,
        ignore_kinds: tuple[str, ...] | list[str] = (),
        expected_substr: str = "",
    ) -> None:
        forge_bin = _find_forge()
        with self.assertRaises(config_extract.ConfigExtractError) as py_cm:
            _extract_python(
                text,
                fmt=fmt,
                filename=filename,
                max_replicas=max_replicas,
                emit_pools=emit_pools,
                ignore_kinds=ignore_kinds,
            )
        with self.assertRaises(config_extract.ConfigExtractError) as rs_cm:
            rust_bridge.config_extract_rust(
                text,
                fmt=fmt,
                filename=filename,
                max_replicas=max_replicas,
                emit_pools=emit_pools,
                ignore_kinds=ignore_kinds,
                forge_bin_path=forge_bin,
            )
        if expected_substr:
            self.assertIn(expected_substr, str(py_cm.exception))
            self.assertIn(expected_substr, str(rs_cm.exception))

    def test_shipped_fixtures_parity_and_pools(self) -> None:
        fixtures = [
            "compose_safe.yml",
            "compose_unsafe.yml",
            "k8s_deploy_safe.yml",
            "k8s_deploy_unsafe.yml",
            "tf_plan_safe.json",
            "tf_plan_unsafe.json",
        ]
        for fname in fixtures:
            text = (FIXTURES_DIR / fname).read_text(encoding="utf-8")
            with self.subTest(fixture=fname, emit_pools=False):
                self._assert_extract_parity(text, filename=fname, emit_pools=False)
            with self.subTest(fixture=fname, emit_pools=True):
                self._assert_extract_parity(text, filename=fname, emit_pools=True, max_replicas=6)

    def test_detect_format_and_yaml_edge_cases_parity(self) -> None:
        forge_bin = _find_forge()
        compose_bom = (
            "\ufeff# header comment\n"
            "services:\n"
            "  api:\n"
            "    image: 'ghcr.io/example/api:1.0'\n"
            "    ports: [\"127.0.0.1:8080:80\"]\n"
            "    healthcheck:\n"
            "      test: [\"CMD\", \"curl\", \"http://localhost\"]\n"
            "  worker:\n"
            "    image: worker:1\n"
            "    depends_on: [api]\n"
            "    deploy:\n"
            "      replicas: 2\n"
            "    command: |\n"
            "      echo ok [bracketed]\n"
        )
        self.assertEqual(
            rust_bridge.config_detect_format_rust(compose_bom, "compose.yml", forge_bin_path=forge_bin),
            _detect_python(compose_bom, "compose.yml"),
        )
        self._assert_extract_parity(compose_bom, fmt="auto", emit_pools=True)

    def test_broken_json_reports_the_json_error_not_only_yaml(self) -> None:
        """Issue #75: input that looks like JSON (a Terraform plan) and is neither JSON nor YAML is reported as a
        JSON parse error (then the YAML one), not as a bare "YAML parse error". Valid YAML flow style still parses.
        The JSON message text comes from each JSON parser (Python's differs between versions), so only the
        line number and the YAML part are compared."""
        forge_bin = _find_forge()
        for text, line in (
            ('{"resource": {"aws_s3_bucket": {"b": {"acl": "private",}}\n', 1),
            ('{\n  "planned_values": {\n    "root_module": [1, 2,\n}\n', 4),
            ("[1, 2\n", 2),
        ):
            with self.subTest(text=text):
                errs = {}
                with mock.patch.object(rust_bridge, "active_forge_bin", return_value=None):
                    with self.assertRaises(config_extract.ConfigExtractError) as py_cm:
                        config_extract.detect_format(text, filename="plan.json")
                errs["python"] = str(py_cm.exception)
                with self.assertRaises(config_extract.ConfigExtractError) as rs_cm:
                    rust_bridge.config_detect_format_rust(text, "plan.json", forge_bin_path=forge_bin)
                errs["rust"] = str(rs_cm.exception)
                for impl, msg in errs.items():
                    self.assertTrue(msg.startswith(f"JSON parse error at line {line}: "), (impl, msg))
                    self.assertIn(" (not YAML either: YAML parse error at line ", msg)
                self.assertEqual(errs["python"].split(" (not YAML either: ", 1)[1],
                                 errs["rust"].split(" (not YAML either: ", 1)[1])
        flow = '{"services": {"web": {"image": "nginx"}}}\n'.replace('"', "")  # YAML flow mapping, not JSON
        with mock.patch.object(rust_bridge, "active_forge_bin", return_value=None):
            self.assertEqual(config_extract.detect_format(flow), "compose")
        self.assertEqual(rust_bridge.config_detect_format_rust(flow, "", forge_bin_path=forge_bin), "compose")

    def test_k8s_ignore_kind_netpol_and_pdb_parity(self) -> None:
        manifest = textwrap.dedent(
            """\
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: web
              namespace: prod
            spec:
              replicas: 3
              selector:
                matchLabels:
                  app: web
              template:
                metadata:
                  labels:
                    app: web
                spec:
                  containers:
                    - name: web
                      image: web:1
            ---
            apiVersion: policy/v1
            kind: PodDisruptionBudget
            metadata:
              name: web-pdb
              namespace: prod
            spec:
              minAvailable: 50%
              selector:
                matchLabels:
                  app: web
            ---
            apiVersion: networking.k8s.io/v1
            kind: NetworkPolicy
            metadata:
              name: allow-ext
              namespace: prod
            spec:
              podSelector: {}
              policyTypes: ["Ingress"]
              ingress:
                - from:
                    - ipBlock:
                        cidr: 0.0.0.0/0
                        except:
                          - 10.0.0.0/8
            ---
            apiVersion: v1
            kind: ConfigMap
            metadata:
              name: settings
              namespace: prod
            data:
              key: value
            """
        )
        dsl = self._assert_extract_parity(
            manifest,
            fmt="k8s",
            emit_pools=True,
            max_replicas=5,
            ignore_kinds=("ConfigMap",),
        )
        self.assertIn("assume has_pdb\n", dsl)
        self.assertIn("assume has_broad_public_ingress\n", dsl)

    def test_terraform_multicloud_parity(self) -> None:
        tf_plan = {
            "format_version": "1.2",
            "terraform_version": "1.6.0",
            "planned_values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_security_group.db_sg",
                            "type": "aws_security_group",
                            "values": {
                                "id": "sg-123",
                                "ingress": [
                                    {
                                        "from_port": 5432,
                                        "to_port": 5432,
                                        "protocol": "tcp",
                                        "cidr_blocks": ["203.0.113.10/32"],
                                    }
                                ],
                            },
                        },
                        {
                            "address": "aws_db_instance.main",
                            "type": "aws_db_instance",
                            "values": {
                                "publicly_accessible": False,
                                "storage_encrypted": False,
                                "vpc_security_group_ids": ["sg-123"],
                            },
                        },
                        {
                            "address": "azurerm_network_security_group.nsg",
                            "type": "azurerm_network_security_group",
                            "values": {
                                "id": "/subscriptions/sub/resourceGroups/rg1/providers/Microsoft.Network/networkSecurityGroups/nsg1",
                                "security_rule": [
                                    {
                                        "direction": "Inbound",
                                        "access": "Allow",
                                        "protocol": "*",
                                        "source_address_prefix": "AzureLoadBalancer",
                                        "destination_port_range": "443",
                                    }
                                ],
                            },
                        },
                        {
                            "address": "google_sql_database_instance.db",
                            "type": "google_sql_database_instance",
                            "values": {
                                "settings": [
                                    {
                                        "ip_configuration": [
                                            {
                                                "ipv4_enabled": True,
                                                "authorized_networks": [
                                                    {"name": "office", "value": "198.51.100.0/24"}
                                                ],
                                            }
                                        ]
                                    }
                                ]
                            },
                        },
                    ]
                }
            },
        }
        dsl = self._assert_extract_parity(
            json.dumps(tf_plan), fmt="terraform", emit_pools=True, max_replicas=4
        )
        self.assertIn("assume external_db_exposed\n", dsl)
        self.assertIn("assume has_unencrypted_storage\n", dsl)

    def test_fail_closed_error_matrix_parity_and_cli(self) -> None:
        forge_bin = _find_forge()
        self._assert_error_parity("", fmt="auto", expected_substr="empty input")
        self._assert_error_parity(
            '{"services": {"web": {"image": "nginx"}, "web": {"image": "httpd"}}}',
            fmt="compose",
            expected_substr="duplicate object key",
        )
        self._assert_error_parity(
            "services:\n  web:\n    image: nginx\n",
            fmt="auto",
            ignore_kinds=("ConfigMap",),
            expected_substr="--ignore-kind is only supported for 'k8s'",
        )
        self._assert_error_parity(
            'services:\n  "bad\\nname":\n    image: nginx\n',
            fmt="compose",
            expected_substr="control or newline characters",
        )
        self._assert_error_parity(
            json.dumps(
                {
                    "planned_values": {"root_module": {"resources": []}},
                    "resource_changes": [
                        {
                            "address": "aws_db_instance.db",
                            "type": "aws_db_instance",
                            "change": {
                                "actions": ["create"],
                                "after_unknown": {"publicly_accessible": True},
                            },
                        }
                    ],
                }
            ),
            fmt="terraform",
        )

        # Standalone CLI file + -o output + exit 2 on bad CLI invocation
        compose_text = (FIXTURES_DIR / "compose_safe.yml").read_text(encoding="utf-8")
        py_dsl, _ = _extract_python(compose_text, fmt="compose", emit_pools=True)
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "sub" / "out.dsl"
            proc = subprocess.run(
                [
                    str(forge_bin),
                    "config-extract",
                    "compose",
                    str(FIXTURES_DIR / "compose_safe.yml"),
                    "--emit-pools",
                    "-o",
                    str(out_file),
                ],
                cwd=str(REPO),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("[domain-extract] Wrote", proc.stdout)
            self.assertEqual(out_file.read_text(encoding="utf-8"), py_dsl)

        bad_cli = subprocess.run(
            [str(forge_bin), "config-extract", "bogus", "-"],
            cwd=str(REPO),
            input="{}",
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(bad_cli.returncode, 2)
        self.assertIn("[xiryu] ERROR:", bad_cli.stderr)


if __name__ == "__main__":
    unittest.main()
