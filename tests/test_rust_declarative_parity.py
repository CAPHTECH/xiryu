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
import runner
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
            self.assertIn("[xiryu] Assurance:", check_proc.stdout)
            self.assertTrue(emit_p.is_file())
            self.assertIn("mode bmc", emit_p.read_text(encoding="utf-8"))

            # M5: VACUOUS exits 3, VIOLATION exits 1, invalid CLI flags exit 2
            vac_dsl = Path(td) / "vac.dsl"
            vac_dsl.write_text(
                "mode bmc\nsteps 1\nstates a, b\ninitial a\nassume false\ntransition go: a -> b\nnever state == b\n",
                encoding="utf-8",
            )
            p_vac = subprocess.run(
                [str(forge_bin), "decl-check", "--domain", "state_machine", str(vac_dsl)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_vac.returncode, 3, p_vac.stdout + p_vac.stderr)
            self.assertIn("[xiryu] Result: VACUOUS", p_vac.stdout)
            self.assertIn("[xiryu] Assurance: none (not a verdict)", p_vac.stdout)

            p_bad_ms = subprocess.run(
                [str(forge_bin), "decl-check", "--domain", "state_machine", "--max-states", "abc", str(vac_dsl)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_bad_ms.returncode, 2)

            p_bad_th = subprocess.run(
                [str(forge_bin), "decl-check", "--domain", "state_machine", "--threads", "xyz", str(vac_dsl)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_bad_th.returncode, 2)

    @requires_cadical
    @requires_kernel
    def test_review_blocker_and_major_parity_regressions(self) -> None:
        forge_bin = rust_bridge.resolve_forge_bin()
        self.assertTrue(forge_bin.is_file(), f"missing forge binary: {forge_bin}")

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)

            # B2: duplicate state target with `do next.state == ...` must raise XrySpecError in both Rust & Python
            b2_toml = td_p / "b2.toml"
            b2_toml.write_text(
                '[domain]\nname = "b2"\nextends = "state_machine"\n',
                encoding="utf-8",
            )
            b2_dsl = (
                "mode bmc\nsteps 2\nstates s0, s1, s2\ninitial s0\n"
                "transition go: s0 -> s1 do next.state == s2\n"
                "forbid state == s1\n"
            )
            b2_schema = dd.load_declarative_schema(b2_toml)
            with self.assertRaises(bc.XrySpecError):
                dd.parse_declarative_spec(b2_schema, b2_dsl, base_dir=td_p, source_name="b2.dsl")
            with self.assertRaises(bc.XrySpecError):
                rust_bridge.decl_check_rust(
                    b2_toml, b2_dsl,
                    __import__("runner").find_cadical(),
                    __import__("runner")._require_kernel(__import__("runner").KERNEL_BIN, "xiryu-kernel"),
                    base_dir=td_p, source_name="b2.dsl", forge_bin_path=forge_bin,
                )

            # B3: i64 addition overflow must NOT wrap (both Python & Rust report VIOLATION)
            b3_toml = td_p / "b3.toml"
            b3_toml.write_text(
                '[domain]\nname = "b3"\nextends = "state_machine"\n[features]\nints = true\n',
                encoding="utf-8",
            )
            b3_dsl = (
                "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\nint v 2..2\n"
                "transition go: s0 -> s1\n"
                "forbid v + 9223372036854775807 > 1\n"
            )
            b3_path = td_p / "b3.dsl"
            b3_path.write_text(b3_dsl, encoding="utf-8")
            with mock.patch.dict(os.environ, {"XIRYU_NO_RUST_FORGE": "1"}):
                py_b3 = dd.verify_declarative_specs(b3_toml, [b3_path])[0][1]
            with mock.patch.dict(os.environ, {"XIRYU_REQUIRE_RUST_FORGE": "1"}):
                rs_b3 = dd.verify_declarative_specs(b3_toml, [b3_path])[0][1]
            self.assertEqual(py_b3.status, "VIOLATION")
            self.assertEqual(rs_b3.status, "VIOLATION")

            # Issue #11 / M4: +inf allowed, whereas nan and negative --reference-timeout rejected everywhere
            ok_dsl = td_p / "ok.dsl"
            ok_dsl.write_text(
                "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\ntransition go: s0 -> s1\nnever false\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"XIRYU_NO_RUST_FORGE": "1"}):
                py_t = dd.verify_declarative_specs(
                    declarative_schema.TEMPLATES_DIR / "state_machine.toml",
                    [ok_dsl],
                    reference_timeout=float("inf"),
                )[0][1]
            with mock.patch.dict(os.environ, {"XIRYU_REQUIRE_RUST_FORGE": "1"}):
                rs_t = dd.verify_declarative_specs(
                    declarative_schema.TEMPLATES_DIR / "state_machine.toml",
                    [ok_dsl],
                    reference_timeout=float("inf"),
                )[0][1]
            self.assertEqual(py_t.status, "VERIFIED")
            self.assertEqual(rs_t.status, "VERIFIED")
            self.assertEqual(rs_t.assurance, py_t.assurance)

            for bad_t, bad_str in ((float("nan"), "nan"), (-1.0, "-1"), (float("-inf"), "-inf")):
                with mock.patch.dict(os.environ, {"XIRYU_NO_RUST_FORGE": "1"}):
                    _, _, py_err = dd.verify_declarative_specs(
                        declarative_schema.TEMPLATES_DIR / "state_machine.toml",
                        [ok_dsl],
                        reference_timeout=bad_t,
                    )[0]
                with mock.patch.dict(os.environ, {"XIRYU_REQUIRE_RUST_FORGE": "1"}):
                    _, _, rs_err = dd.verify_declarative_specs(
                        declarative_schema.TEMPLATES_DIR / "state_machine.toml",
                        [ok_dsl],
                        reference_timeout=bad_t,
                    )[0]
                self.assertIsInstance(py_err, runner.XiryuError)
                self.assertIsInstance(rs_err, runner.XiryuError)
                with self.assertRaises(rust_bridge.ToolError):
                    rust_bridge.decl_check_rust(
                        declarative_schema.TEMPLATES_DIR / "state_machine.toml",
                        ok_dsl.read_text(encoding="utf-8"),
                        runner.find_cadical(),
                        runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel"),
                        reference_timeout_s=bad_t,
                        forge_bin_path=forge_bin,
                    )
                for env_over in ({"XIRYU_NO_RUST_FORGE": "1"}, {"XIRYU_REQUIRE_RUST_FORGE": "1"}):
                    p_cli = subprocess.run(
                        [
                            sys.executable,
                            str(REPO / "xiryu.py"),
                            "check",
                            "--domain",
                            "state_machine",
                            "--reference-timeout",
                            bad_str,
                            str(ok_dsl),
                        ],
                        cwd=REPO,
                        env={**os.environ, **env_over},
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(p_cli.returncode, 2, p_cli.stderr)
                p_rs = subprocess.run(
                    [
                        str(forge_bin),
                        "decl-check",
                        "--domain",
                        "state_machine",
                        "--cadical",
                        runner.find_cadical(),
                        "--kernel",
                        runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel"),
                        "--reference-timeout",
                        bad_str,
                        str(ok_dsl),
                    ],
                    cwd=REPO,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_rs.returncode, 2, p_rs.stderr)

            # Multi-mode decl-check verdict parity & decl-gate failure parity
            for dpath, dtext, exp_status in [
                ("ind.dsl", "mode induction\nsteps 1\nstates s0, s1\ninitial s0\ntransition go: s0 -> s1\ninvariant state == s0 or state == s1\n", "VERIFIED"),
                ("inc.dsl", "mode induction\nsteps 0\nstates s0, s1\ninitial s0\ntransition go: s0 -> s1\ninvariant state == s0\n", "INCONCLUSIVE"),
                ("vac2.dsl", "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\nassume false\ntransition go: s0 -> s1\nnever state == s1\n", "VACUOUS"),
            ]:
                sp = td_p / dpath
                sp.write_text(dtext, encoding="utf-8")
                with mock.patch.dict(os.environ, {"XIRYU_NO_RUST_FORGE": "1"}):
                    py_r = dd.verify_declarative_specs(declarative_schema.TEMPLATES_DIR / "state_machine.toml", [sp])[0][1]
                with mock.patch.dict(os.environ, {"XIRYU_REQUIRE_RUST_FORGE": "1"}):
                    rs_r = dd.verify_declarative_specs(declarative_schema.TEMPLATES_DIR / "state_machine.toml", [sp])[0][1]
                self.assertEqual(py_r.status, exp_status)
                self.assertEqual(rs_r.status, exp_status)
                self.assertEqual(rs_r.assurance, py_r.assurance)

            fail_gate_toml = td_p / "fail_gate.toml"
            fail_gate_toml.write_text(
                '[domain]\nname = "fail_gate"\nextends = "state_machine"\n'
                '[properties.dead]\nkind = "forbid"\nparams = [{name = "s", type = "state"}]\nexpr = "state == {s}"\n'
                '[[examples]]\nname = "v"\nexpect = "VERIFIED"\n'
                'spec = "mode bmc\\nsteps 1\\nstates s0, s1\\ninitial s0\\ntransition go: s0 -> s0\\nforbid state == s1"\n'
                '[[examples]]\nname = "bad"\nexpect = "VIOLATION"\n'
                'spec = "mode bmc\\nsteps 1\\nstates s0, s1\\ninitial s0\\ntransition go: s0 -> s1\\nforbid state == s1"\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"XIRYU_NO_RUST_FORGE": "1"}):
                py_fg_ok, py_fg_rep = declarative_gate.run_declarative_gate(fail_gate_toml)
            with mock.patch.dict(os.environ, {"XIRYU_REQUIRE_RUST_FORGE": "1"}):
                rs_fg_ok, rs_fg_rep = declarative_gate.run_declarative_gate(fail_gate_toml)
            self.assertFalse(py_fg_ok)
            self.assertEqual(rs_fg_ok, py_fg_ok)
            self.assertEqual(rs_fg_rep["failures"], py_fg_rep["failures"])

            # M2: [[examples]] followed by [examples.extra] valid TOML accepted by both Python & Rust loader
            aot_ok_toml = td_p / "aot_ok.toml"
            aot_ok_toml.write_text(
                '[domain]\nname = "aot_ok"\nextends = "state_machine"\n'
                '[[examples]]\nname = "v"\nexpect = "VERIFIED"\n'
                'spec = "mode bmc\\nsteps 1\\nstates s0, s1\\ninitial s0\\ntransition go: s0 -> s0\\nnever state == s1"\n'
                '[examples.meta]\nnote = "ok"\n',
                encoding="utf-8",
            )
            dd.load_declarative_schema(aot_ok_toml)
            rust_bridge.decl_compile_rust(
                aot_ok_toml,
                "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\ntransition go: s0 -> s0\nnever state == s1\n",
                forge_bin_path=forge_bin,
            )

            # M6: `var forall` with pools=false accepted; transition name containing `__` rejected
            m6_dsl_path = td_p / "m6_forall.dsl"
            m6_dsl_path.write_text(
                "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\nvar forall\n"
                "transition go: s0 -> s1 do next.forall\nforbid not forall and state == s1\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"XIRYU_NO_RUST_FORGE": "1"}):
                py_m6 = dd.verify_declarative_specs(
                    declarative_schema.TEMPLATES_DIR / "state_machine.toml", [m6_dsl_path]
                )[0][1]
            with mock.patch.dict(os.environ, {"XIRYU_REQUIRE_RUST_FORGE": "1"}):
                rs_m6 = dd.verify_declarative_specs(
                    declarative_schema.TEMPLATES_DIR / "state_machine.toml", [m6_dsl_path]
                )[0][1]
            self.assertEqual(py_m6.status, rs_m6.status)

            bad_tr_dsl = "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\ntransition a__b: s0 -> s1\nforbid state == s1\n"
            with self.assertRaises(bc.XrySpecError):
                rust_bridge.decl_compile_rust(
                    declarative_schema.TEMPLATES_DIR / "state_machine.toml",
                    bad_tr_dsl,
                    forge_bin_path=forge_bin,
                )

            # M2: TOML validation parity (`0_6_4`, `\u`+non-ASCII, inline array+`[[a]]` rejected; `[[a]]`+`[a.b]` accepted)
            for bad_toml_body in (
                '[domain]\nname = "bad_num"\nextends = "state_machine"\n[limits]\nmax_steps = 0_6_4\n',
                '[domain]\nname = "bad_uni"\ndesc = "\\uあ123"\nextends = "state_machine"\n',
                'examples = []\n[domain]\nname = "bad_aot"\nextends = "state_machine"\n[[examples]]\nname = "x"\nexpect = "VERIFIED"\nspec = ""\n',
            ):
                p_bad = td_p / "bad_toml.toml"
                p_bad.write_text(bad_toml_body, encoding="utf-8")
                with self.assertRaises(Exception):
                    dd.load_declarative_schema(p_bad)
                with self.assertRaises(Exception):
                    rust_bridge.decl_gate_rust(
                        p_bad,
                        __import__("runner").find_cadical(),
                        __import__("runner")._require_kernel(__import__("runner").KERNEL_BIN, "xiryu-kernel"),
                        forge_bin_path=forge_bin,
                    )

            # Issue #11: --auto-steps progress stderr parity + SPEC ERROR wording/filename parity
            auto_dsl = td_p / "auto_step.dsl"
            auto_dsl.write_text(
                "mode ltl_complete\nsteps 1\nstates s0, s1\ninitial s0\n"
                "transition go: s0 -> s1\ntransition stay: s1 -> s1\neventually state == s1\n",
                encoding="utf-8",
            )
            p_auto_py = subprocess.run(
                [sys.executable, str(REPO / "xiryu.py"), "check", "--domain", "state_machine", "--auto-steps", "4", str(auto_dsl)],
                cwd=REPO,
                env={**os.environ, "XIRYU_NO_RUST_FORGE": "1"},
                capture_output=True,
                text=True,
            )
            p_auto_rs = subprocess.run(
                [sys.executable, str(REPO / "xiryu.py"), "check", "--domain", "state_machine", "--auto-steps", "4", str(auto_dsl)],
                cwd=REPO,
                env={**os.environ, "XIRYU_REQUIRE_RUST_FORGE": "1"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_auto_py.returncode, 0, p_auto_py.stderr)
            self.assertEqual(p_auto_rs.returncode, 0, p_auto_rs.stderr)
            self.assertIn("[xiryu] steps=1: VACUOUS (fair_run), trying steps=2...", p_auto_py.stderr)
            self.assertIn("[xiryu] steps=1: VACUOUS (fair_run), trying steps=2...", p_auto_rs.stderr)
            self.assertEqual(p_auto_rs.stderr, p_auto_py.stderr)

            p_auto_bin = subprocess.run(
                [
                    str(forge_bin),
                    "decl-check",
                    "--domain",
                    "state_machine",
                    "--cadical",
                    runner.find_cadical(),
                    "--kernel",
                    runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel"),
                    "--auto-steps",
                    "4",
                    str(auto_dsl),
                ],
                cwd=REPO,
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_auto_bin.returncode, 0, p_auto_bin.stderr)
            self.assertIn("[xiryu] steps=1: VACUOUS (fair_run), trying steps=2...", p_auto_bin.stderr)

            p_mod_py = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "xiryu.py"),
                    "check",
                    "--domain",
                    "examples/declarative/peterson_dsl.toml",
                    "examples/declarative/peterson_model.dsl",
                ],
                cwd=REPO,
                env={**os.environ, "XIRYU_NO_RUST_FORGE": "1"},
                capture_output=True,
                text=True,
            )
            p_mod_rs = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "xiryu.py"),
                    "check",
                    "--domain",
                    "examples/declarative/peterson_dsl.toml",
                    "examples/declarative/peterson_model.dsl",
                ],
                cwd=REPO,
                env={**os.environ, "XIRYU_REQUIRE_RUST_FORGE": "1"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_mod_py.returncode, 2)
            self.assertEqual(p_mod_rs.returncode, 2)
            self.assertEqual(p_mod_rs.stderr, p_mod_py.stderr)


if __name__ == "__main__":
    unittest.main()
