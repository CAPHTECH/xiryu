"""Differential A/B parity tests between Rust declarative DSFL engine (`xiryu-forge`) and pure Python."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, requires_cadical, requires_kernel

import bmc_compiler as bc
import declarative_domain as dd
import declarative_gate
import declarative_schema
import domain_tv
import rust_bridge

ALL_SCHEMAS = [
    *[p for _, p in declarative_schema.list_declarative_templates()],
    REPO / "examples/declarative/order_flow.toml",
    REPO / "examples/declarative/peterson_dsl.toml",
    REPO / "examples/declarative/approval_declarative.toml",
]


class RustDeclarativeParityTest(unittest.TestCase):
    def test_cargo_dag_isolation_and_zero_external_crates(self) -> None:
        proc = subprocess.run(
            [
                "cargo",
                "metadata",
                "--manifest-path",
                str(REPO / "xiryu-forge-rs/Cargo.toml"),
                "--format-version",
                "1",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        meta = json.loads(proc.stdout)
        ws = set(meta["workspace_members"])
        pkgs = {p["name"]: p for p in meta["packages"] if p["id"] in ws}
        ext = [p["name"] for p in meta["packages"] if p["id"] not in ws]
        self.assertEqual(ext, [], f"unexpected external crates: {ext}")
        self.assertEqual(
            {d["name"] for d in pkgs["xiryu-decl-xry"]["dependencies"]},
            {"xiryu-decl-ir"},
        )
        self.assertEqual(
            {d["name"] for d in pkgs["xiryu-decl-semantics"]["dependencies"]},
            {"xiryu-decl-ir"},
        )

    def test_decl_compile_exact_xry_and_semantics_parity(self) -> None:
        forge_bin = rust_bridge.resolve_forge_bin()
        self.assertTrue(forge_bin.is_file(), f"missing forge binary: {forge_bin}")

        for schema_path in ALL_SCHEMAS:
            schema = dd.load_declarative_schema(schema_path)
            for ex in schema.examples:
                sname = f"{schema_path.name}#example:{ex.name}"
                with self.subTest(example=sname):
                    if ex.expect == "SPEC ERROR":
                        with self.assertRaises(bc.XrySpecError) as py_exc:
                            py_spec = dd.parse_declarative_spec(
                                schema, ex.spec, base_dir=schema_path.parent, source_name=sname
                            )
                            bc.parse_spec(dd.emit_xry(py_spec))
                        with self.assertRaises(bc.XrySpecError) as rs_exc:
                            rust_bridge.decl_compile_rust(
                                schema_path,
                                ex.spec,
                                base_dir=schema_path.parent,
                                source_name=sname,
                                forge_bin_path=forge_bin,
                            )
                        if ex.expect_error:
                            self.assertIn(ex.expect_error, str(py_exc.exception))
                            self.assertIn(ex.expect_error, str(rs_exc.exception))
                        continue

                    py_spec = dd.parse_declarative_spec(
                        schema, ex.spec, base_dir=schema_path.parent, source_name=sname
                    )
                    py_xry = dd.emit_xry(py_spec)
                    py_sem = dd.build_semantics(py_spec)
                    domain_tv.parse_semantics(py_sem)

                    rs_res = rust_bridge.decl_compile_rust(
                        schema_path,
                        ex.spec,
                        base_dir=schema_path.parent,
                        source_name=sname,
                        forge_bin_path=forge_bin,
                    )
                    self.assertEqual(rs_res["xry"], py_xry, f"{sname}: Path A .xry mismatch")
                    self.assertEqual(rs_res["semantics"], py_sem, f"{sname}: Path B semantics mismatch")
                    self.assertEqual(rs_res["mode"], py_spec.mode)
                    self.assertEqual(rs_res["steps"], py_spec.steps)
                    self.assertEqual(tuple(rs_res["used_macros"]), py_spec.used_macros)
                    self.assertEqual(tuple(rs_res["used_expr_macros"]), py_spec.used_expr_macros)
                    self.assertEqual(tuple(rs_res["used_effect_macros"]), py_spec.used_effect_macros)

    @requires_cadical
    @requires_kernel
    def test_decl_gate_rust_vs_python_parity(self) -> None:
        forge_bin = rust_bridge.resolve_forge_bin()
        self.assertTrue(forge_bin.is_file(), f"missing forge binary: {forge_bin}")

        for schema_path in ALL_SCHEMAS:
            with self.subTest(schema=schema_path.name):
                with mock.patch.dict(os.environ, {"XIRYU_NO_RUST_FORGE": "1"}):
                    py_passed, py_report = declarative_gate.run_declarative_gate(schema_path)
                rs_passed, rs_report, _logs = rust_bridge.decl_gate_rust(
                    schema_path,
                    __import__("runner").find_cadical(),
                    __import__("runner")._require_kernel(__import__("runner").KERNEL_BIN, "xiryu-kernel"),
                    forge_bin_path=forge_bin,
                )
                self.assertEqual(rs_passed, py_passed)
                self.assertTrue(rs_passed, f"{schema_path.name}: {rs_report}")
                self.assertEqual(rs_report["domain"], py_report["domain"])
                self.assertEqual(rs_report["examples_total"], py_report["examples_total"])
                self.assertEqual(rs_report["examples_passed"], py_report["examples_passed"])
                self.assertEqual(rs_report["failures"], py_report["failures"])

    @requires_cadical
    @requires_kernel
    def test_standalone_cli_decl_gate_and_check_without_python(self) -> None:
        forge_bin = rust_bridge.resolve_forge_bin()
        self.assertTrue(forge_bin.is_file(), f"missing forge binary: {forge_bin}")

        gate_proc = subprocess.run(
            [str(forge_bin), "decl-gate", "workflow"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(gate_proc.returncode, 0, gate_proc.stdout + gate_proc.stderr)
        self.assertIn("Declarative gate PASSED: workflow", gate_proc.stdout)

        with tempfile.TemporaryDirectory() as td:
            emit_p = Path(td) / "emitted.xry"
            check_proc = subprocess.run(
                [
                    str(forge_bin),
                    "decl-check",
                    "--domain",
                    str(REPO / "examples/declarative/order_flow.toml"),
                    "--emit-xry",
                    str(emit_p),
                    str(REPO / "examples/declarative/order_safe.dsl"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(check_proc.returncode, 0, check_proc.stdout + check_proc.stderr)
            self.assertIn("[xiryu] Result: VERIFIED", check_proc.stdout)
            self.assertTrue(emit_p.is_file())
            self.assertIn("mode bmc", emit_p.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
