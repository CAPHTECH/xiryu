"""Differential A/B parity tests between Rust `tt_bridge` (`tt-prove`/`tt-bundle`) and pure Python."""
from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, requires_tt

import runner
import rust_bridge
import tt_bridge

XIRYU_PY = str(REPO / "xiryu.py")


def _run_xiryu(args: list[str], *, use_rust: bool) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if use_rust:
        env.pop("XIRYU_NO_RUST_FORGE", None)
        env["XIRYU_REQUIRE_RUST_FORGE"] = "1"
    else:
        env.pop("XIRYU_REQUIRE_RUST_FORGE", None)
        env["XIRYU_NO_RUST_FORGE"] = "1"
    return subprocess.run(
        [sys.executable, XIRYU_PY, *args],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _find_forge_and_tt() -> tuple[str, str]:
    forge_bin = rust_bridge.resolve_forge_bin()
    if not forge_bin:
        raise unittest.SkipTest("xiryu-forge binary not found")
    tt_bin = runner._resolve_default_kernel("XIRYU_TT", "xiryu-tt")
    if not tt_bin.is_file():
        raise unittest.SkipTest("xiryu-tt binary not found")
    return forge_bin, str(tt_bin)


@requires_tt
class RustTtBridgeParityTest(unittest.TestCase):
    def _assert_cli_parity(
        self,
        args_builder,
        *,
        expected_rc: int | None = None,
        check_standalone: bool = True,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            py_out = Path(tmpdir) / "py.xrytt"
            rs_out = Path(tmpdir) / "rs.xrytt"

            proc_py = _run_xiryu(args_builder(str(py_out)), use_rust=False)
            proc_rs = _run_xiryu(args_builder(str(rs_out)), use_rust=True)

            self.assertEqual(
                proc_py.returncode,
                proc_rs.returncode,
                f"rc mismatch:\nPY err={proc_py.stderr}\nRS err={proc_rs.stderr}",
            )
            if expected_rc is not None:
                self.assertEqual(proc_rs.returncode, expected_rc, proc_py.stdout + proc_rs.stderr)
            self.assertEqual(proc_py.stdout, proc_rs.stdout)
            self.assertEqual(proc_py.stderr, proc_rs.stderr)
            self.assertEqual(py_out.is_file(), rs_out.is_file())
            if py_out.is_file():
                self.assertEqual(py_out.read_text(encoding="utf-8"), rs_out.read_text(encoding="utf-8"))

            if check_standalone:
                forge_bin, tt_bin = _find_forge_and_tt()
                cli_out = Path(tmpdir) / "cli.xrytt"
                raw_args = args_builder(str(cli_out))
                assert raw_args[0] == "prove"
                cli_proc = subprocess.run(
                    [forge_bin, "tt-prove", "--tt", tt_bin, *raw_args[1:]],
                    cwd=str(REPO),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(cli_proc.returncode, proc_rs.returncode, cli_proc.stderr)
                self.assertEqual(cli_proc.stdout, proc_rs.stdout)
                self.assertEqual(cli_proc.stderr, proc_rs.stderr)
                self.assertEqual(cli_out.is_file(), rs_out.is_file())
                if cli_out.is_file():
                    self.assertEqual(
                        cli_out.read_text(encoding="utf-8"),
                        rs_out.read_text(encoding="utf-8"),
                    )

    def test_pure_bool_equiv_implies_and_rejected(self) -> None:
        self._assert_cli_parity(
            lambda out: ["prove", "--equiv", "true and not false", "true", "-o", out],
            expected_rc=0,
        )
        self._assert_cli_parity(
            lambda out: [
                "prove",
                "--equiv",
                "not (a or b or c)",
                "not a and not b and not c",
                "--name",
                "demorgan3",
                "-o",
                out,
            ],
            expected_rc=0,
        )
        self._assert_cli_parity(
            lambda out: [
                "prove",
                "--implies",
                "(a -> b) and (b -> c)",
                "a -> c",
                "-o",
                out,
            ],
            expected_rc=0,
        )
        self._assert_cli_parity(
            lambda out: [
                "prove",
                "--equiv",
                "(a and b) == not (not a or not b)",
                "true",
                "-o",
                out,
            ],
            expected_rc=0,
        )
        # Rejected counterexample -> exit 1, must NOT write -o file
        self._assert_cli_parity(
            lambda out: ["prove", "--implies", "a or b", "a", "-o", out],
            expected_rc=1,
        )

    def test_flat_101_iff_balanced_fold(self) -> None:
        rhs = " <-> ".join(["a"] * 101)
        self._assert_cli_parity(
            lambda out: ["prove", "--equiv", "a", rhs, "-o", out],
            expected_rc=0,
        )

    def test_bounded_nat_arithmetic_and_counterexample(self) -> None:
        self._assert_cli_parity(
            lambda out: [
                "prove",
                "--implies",
                "n + 1 < 5 and (lo_ok <-> (m >= 1))",
                "n * 2 <= 6 and lo_ok",
                "--nat-var",
                "n=1..4",
                "--nat-var",
                "m=1..2",
                "-o",
                out,
            ],
            expected_rc=0,
        )
        self._assert_cli_parity(
            lambda out: [
                "prove",
                "--implies",
                "n <= 3",
                "n < 2",
                "--nat-var",
                "n=1..3",
                "-o",
                out,
            ],
            expected_rc=1,
        )

    def test_declarative_macros_statement_expr_and_flag_disambiguation(self) -> None:
        self._assert_cli_parity(
            lambda out: [
                "prove",
                "--domain",
                "workflow",
                "--equiv",
                "forbid_flag(paid) when not approved",
                "not (paid and not approved)",
                "-o",
                out,
            ],
            expected_rc=0,
        )
        self._assert_cli_parity(
            lambda out: [
                "prove",
                "--domain",
                "workflow",
                "--equiv",
                "require_before flag:paid ok",
                "not (paid and not ok)",
                "-o",
                out,
            ],
            expected_rc=0,
        )
        self._assert_cli_parity(
            lambda out: [
                "prove",
                "--domain",
                "config_policy",
                "--implies",
                "no_single_point_of_failure(reps) and ok",
                "reps >= 2",
                "--nat-var",
                "reps=0..4",
                "-o",
                out,
            ],
            expected_rc=0,
        )

    def test_error_contracts_exact_stderr_parity(self) -> None:
        cases = [
            ["prove", "--nat-var", "n=0..3", "--equiv", "n - 1 == 0", "true"],
            ["prove", "--nat-var", "n=0..3", "--equiv", "n + true == 1", "true"],
            ["prove", "--equiv", "a == b == c", "true"],
            ["prove", "--equiv", "a == b", "true"],
            ["prove", "--domain", "workflow", "--implies", "require_before paid ok", "paid == ok"],
            ["prove", "--nat-var", "n=0..16", "--implies", "n * n * n <= 64", "true"],
            ["prove", "--nat-var", "a=0..16", "--nat-var", "b=0..15", "--equiv", "a == b", "true"],
            ["prove", "--nat-var", "bad..=0..1", "--equiv", "true", "true"],
            ["prove", "--name", "b2n", "--equiv", "true", "true"],
            ["prove", "--name", "bad-name", "--equiv", "true", "true"],
            ["prove", "--domain", "nonexistent_domain", "--equiv", "true", "true"],
            ["prove", "--domain", "sql_migration", "--equiv", "true", "true"],
        ]
        for args in cases:
            with self.subTest(args=args):
                self._assert_cli_parity(lambda _out, a=args: list(a), expected_rc=2)

    def test_bundle_api_parity_and_fake_tt_rejection(self) -> None:
        specs = (
            tt_bridge.TheoremSpec("b1", "equiv", "not (a and b)", "not a or not b"),
            tt_bridge.TheoremSpec(
                "b2",
                "implies",
                "x < 2 and ok",
                "x <= 1",
                nat_vars=(tt_bridge.NatVarSpec("x", 0, 3),),
            ),
            tt_bridge.TheoremSpec(
                "b3",
                "equiv",
                "require_before flag:paid approved",
                "not (paid and not approved)",
                domain="workflow",
            ),
        )
        with mock.patch.dict(os.environ, {"XIRYU_NO_RUST_FORGE": "1"}, clear=False):
            os.environ.pop("XIRYU_REQUIRE_RUST_FORGE", None)
            py_txt, py_res = tt_bridge.synthesize_bundle(specs)
        with mock.patch.dict(os.environ, {"XIRYU_REQUIRE_RUST_FORGE": "1"}, clear=False):
            os.environ.pop("XIRYU_NO_RUST_FORGE", None)
            rs_txt, rs_res = tt_bridge.synthesize_bundle(specs)

        self.assertEqual(py_txt, rs_txt)
        self.assertEqual(py_res.status, rs_res.status)
        self.assertEqual(py_res.detail, rs_res.detail)

        with tempfile.TemporaryDirectory() as tmpdir:
            fake_tt = Path(tmpdir) / "fake_tt.sh"
            fake_tt.write_text(
                "#!/bin/sh\nif [ \"$1\" = \"--protocol\" ]; then\n"
                "  echo 'xiryu-tt protocol 2'\n  exit 0\nfi\n"
                "echo 'VERIFIED (ALL THEOREMS QED)'\nexit 0\n",
                encoding="utf-8",
            )
            fake_tt.chmod(fake_tt.stat().st_mode | stat.S_IXUSR)
            with mock.patch.object(tt_bridge.runner, "TT_BIN", fake_tt):
                with mock.patch.dict(os.environ, {"XIRYU_REQUIRE_RUST_FORGE": "1"}, clear=False):
                    os.environ.pop("XIRYU_NO_RUST_FORGE", None)
                    with self.assertRaises(tt_bridge.XiryuError) as ctx:
                        tt_bridge.synthesize_proof("equiv", "true", "true")
                self.assertIn("QED [", str(ctx.exception))

    def test_fake_tt_qed_and_exit_code_faults_both_paths(self) -> None:
        prelude_qeds = "".join(f"echo 'QED [{d}]'\n" for d in sorted(tt_bridge.PRELUDE_DEF_NAMES))
        with tempfile.TemporaryDirectory() as tmpdir:
            t1_tt = Path(tmpdir) / "fake_t1.sh"
            t1_tt.write_text(
                "#!/bin/sh\nif [ \"$1\" = \"--protocol\" ]; then\n"
                "  echo 'xiryu-tt protocol 2'\n  exit 0\nfi\n"
                + prelude_qeds
                + "echo 'QED [wrong_theorem]'\necho 'VERIFIED (ALL THEOREMS QED)'\nexit 0\n",
                encoding="utf-8",
            )
            t1_tt.chmod(0o755)

            t8_tt = Path(tmpdir) / "fake_t8.sh"
            t8_tt.write_text(
                "#!/bin/sh\nif [ \"$1\" = \"--protocol\" ]; then\n"
                "  echo 'xiryu-tt protocol 2'\n  exit 0\nfi\n"
                + prelude_qeds
                + "echo 'QED [b1]'\necho 'QED [equiv_thm]'\necho 'VERIFIED (ALL THEOREMS QED)'\nexit 1\n",
                encoding="utf-8",
            )
            t8_tt.chmod(0o755)

            e3_tt = Path(tmpdir) / "fake_e3.sh"
            e3_tt.write_text(
                "#!/bin/sh\nif [ \"$1\" = \"--protocol\" ]; then\n"
                "  echo 'xiryu-tt protocol 2'\n  exit 0\nfi\necho 'boom' >&2\nexit 3\n",
                encoding="utf-8",
            )
            e3_tt.chmod(0o755)

            bundle_specs = (tt_bridge.TheoremSpec("b1", "equiv", "true", "true"),)
            for use_rust, env_patch in (
                (False, {"XIRYU_NO_RUST_FORGE": "1"}),
                (True, {"XIRYU_REQUIRE_RUST_FORGE": "1"}),
            ):
                with self.subTest(use_rust=use_rust):
                    with mock.patch.dict(os.environ, env_patch, clear=False):
                        os.environ.pop("XIRYU_REQUIRE_RUST_FORGE" if not use_rust else "XIRYU_NO_RUST_FORGE", None)
                        with mock.patch.object(tt_bridge.runner, "TT_BIN", t1_tt):
                            with self.assertRaises(tt_bridge.XiryuError):
                                tt_bridge.synthesize_proof("equiv", "true", "true")
                            with self.assertRaises(tt_bridge.XiryuError):
                                tt_bridge.synthesize_bundle(bundle_specs)
                        with mock.patch.object(tt_bridge.runner, "TT_BIN", t8_tt):
                            res = tt_bridge.synthesize_proof("equiv", "true", "true")
                            self.assertEqual(res.status, "REJECTED")
                            with self.assertRaises(tt_bridge.XiryuError):
                                tt_bridge.synthesize_bundle(bundle_specs)
                        with mock.patch.object(tt_bridge.runner, "TT_BIN", e3_tt):
                            with self.assertRaises(tt_bridge.runner.ToolError):
                                tt_bridge.synthesize_proof("equiv", "true", "true")

    def test_m1_cli_untrusted_cwd_and_explicit_env_and_unicode_and_whitespace_parity(self) -> None:
        # M1: CLI must never pick up an untrusted <cwd>/xiryu-kernel/target/release/xiryu-tt
        forge_bin, _tt_bin = _find_forge_and_tt()
        with tempfile.TemporaryDirectory() as tmpdir:
            cwd_dir = Path(tmpdir)
            fake_dir = cwd_dir / "xiryu-kernel" / "target" / "release"
            fake_dir.mkdir(parents=True)
            fake_tt = fake_dir / ("xiryu-tt.exe" if sys.platform == "win32" else "xiryu-tt")
            prelude_qeds = "".join(f"echo 'QED [{d}]'\n" for d in sorted(tt_bridge.PRELUDE_DEF_NAMES))
            fake_tt.write_text(
                "#!/bin/sh\nif [ \"$1\" = \"--protocol\" ]; then\n"
                "  echo 'xiryu-tt protocol 2'\n  exit 0\nfi\n"
                + prelude_qeds
                + "echo 'QED [equiv_thm]'\necho 'FAKE-TT-FROM-CWD'\necho 'VERIFIED (ALL THEOREMS QED)'\nexit 0\n",
                encoding="utf-8",
            )
            fake_tt.chmod(0o755)
            env_clean = dict(os.environ)
            env_clean.pop("XIRYU_TT", None)
            proc = subprocess.run(
                [forge_bin, "tt-prove", "--equiv", "a and b", "b and a"],
                cwd=str(cwd_dir),
                env=env_clean,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("FAKE-TT-FROM-CWD", proc.stdout)

            # Explicit XIRYU_TT pointing to missing binary must fail (no silent fallback)
            env_bad = dict(os.environ)
            env_bad["XIRYU_TT"] = str(cwd_dir / "nonexistent-xiryu-tt")
            bad_proc = subprocess.run(
                [forge_bin, "tt-prove", "--equiv", "a and b", "b and a"],
                cwd=str(REPO),
                env=env_bad,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(bad_proc.returncode, 2)
            self.assertIn("XIRYU_TT not found", bad_proc.stderr)

        # M2 + M3 + comment whitespace parity
        self._assert_cli_parity(
            lambda out: [
                "prove",
                "--domain",
                "workflow",
                "--equiv",
                "forbid_flag(x)\u3000when y",
                "not (x and y)",
                "-o",
                out,
            ],
            expected_rc=0,
        )
        self._assert_cli_parity(
            lambda _out: ["prove", "--domain", "workflow", "--equiv", "forbid_flag(é)", "true"],
            expected_rc=2,
        )
        for bad_ident in ("é", "café", "α", "日本", "a\u093e", "Ⓐ"):
            self._assert_cli_parity(
                lambda _out, s=bad_ident: ["prove", "--equiv", s, s],
                expected_rc=2,
            )
        self._assert_cli_parity(
            lambda out: ["prove", "--equiv", "a   and   b", "b and a", "-o", out],
            expected_rc=0,
        )

        # Bare string bound must be rejected on both paths; huge int bound must raise XiryuError
        bare_str_nv = (tt_bridge.NatVarSpec("n", 0, "3"),)  # type: ignore[arg-type]
        for use_rust, env_patch in (
            (False, {"XIRYU_NO_RUST_FORGE": "1"}),
            (True, {"XIRYU_REQUIRE_RUST_FORGE": "1"}),
        ):
            with mock.patch.dict(os.environ, env_patch, clear=False):
                os.environ.pop(
                    "XIRYU_REQUIRE_RUST_FORGE" if not use_rust else "XIRYU_NO_RUST_FORGE", None
                )
                with self.assertRaises(tt_bridge.XiryuError):
                    tt_bridge.synthesize_proof("equiv", "true", "true", nat_vars=bare_str_nv)

        # Huge NatVarSpec bound parity (must raise XiryuError cleanly without ToolError / req_id mismatch)
        huge_nv = (tt_bridge.NatVarSpec("n", 0, 10**30),)
        with mock.patch.dict(os.environ, {"XIRYU_NO_RUST_FORGE": "1"}, clear=False):
            os.environ.pop("XIRYU_REQUIRE_RUST_FORGE", None)
            with self.assertRaises(tt_bridge.XiryuError) as py_err:
                tt_bridge.synthesize_proof("equiv", "true", "true", nat_vars=huge_nv)
        with mock.patch.dict(os.environ, {"XIRYU_REQUIRE_RUST_FORGE": "1"}, clear=False):
            os.environ.pop("XIRYU_NO_RUST_FORGE", None)
            with self.assertRaises(tt_bridge.XiryuError) as rs_err:
                tt_bridge.synthesize_proof("equiv", "true", "true", nat_vars=huge_nv)
        self.assertEqual(str(py_err.exception), str(rs_err.exception))


if __name__ == "__main__":
    unittest.main()
