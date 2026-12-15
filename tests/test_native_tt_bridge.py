"""The Rust `tt_bridge` (`xiryu prove`, `xiryu-forge tt-prove` / `tt-bundle`): proofs, error contracts and the
`xiryu-tt` trust boundary (fake, lying or untrusted kernels).

Until Issue #137 Phase 1b these tests compared the Rust bridge with the pure-Python one. Rust is canonical
now: each `prove` case runs the native `xiryu` and the standalone `xiryu-forge tt-prove` (which xiryu.py
uses), pins the exit code and requires both entry points to agree byte for byte; the native outputs and
the written `.xrytt` files are golden corpus `messages`."""
from __future__ import annotations

import hashlib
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

from helpers import REPO, make_python_exe, requires_tt

import runner
import rust_bridge
import tt_bridge

XIRYU_PY = str(REPO / "xiryu.py")


def _native_xiryu() -> Path:
    exe = ".exe" if sys.platform == "win32" else ""
    for profile in ("release", "debug"):
        p = REPO / "xiryu-forge-rs" / "target" / profile / f"xiryu{exe}"
        if p.is_file() and os.access(p, os.X_OK):
            return p
    raise AssertionError("native xiryu binary not built (cd xiryu-forge-rs && cargo build --release)")


def _run_xiryu(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(_native_xiryu()), *args],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


# `tt_bridge.synthesize_bundle` on the three theorems of `test_bundle_api_and_fake_tt_rejection`: the bundle
# text (deterministic: no solver) and the kernel's verdict, as the Python and the Rust bridge both gave them.
_BUNDLE_SHA256 = "21b5650ae9f75020c56faecf131ec3a00788042d1019246ed30beef37a9a2b1c"
_BUNDLE_DETAIL = "\n".join(
    [f"QED [{d}]" for d in ("b2n", "bnot", "band", "bor", "bimp", "biff", "bxor", "add", "mul", "le_nat", "eq_nat",
                            "ne_nat", "lt_nat", "ge_nat", "gt_nat", "add_zero_r", "add_succ_r", "bnot_b2n_involutive",
                            "b1", "b2", "b3")]
    + ["VERIFIED (ALL THEOREMS QED)"]
)


def _find_forge_and_tt() -> tuple[str, str]:
    forge_bin = rust_bridge.resolve_forge_bin()
    if not forge_bin or not Path(forge_bin).is_file():
        raise AssertionError(f"xiryu-forge binary not built: {forge_bin}")
    tt_bin = runner._resolve_default_kernel("XIRYU_TT", "xiryu-tt")
    if not tt_bin.is_file():
        raise AssertionError(f"xiryu-tt binary not built: {tt_bin}")
    return str(forge_bin), str(tt_bin)


@requires_tt
class NativeTtBridgeTest(unittest.TestCase):
    def _assert_cli_parity(
        self,
        args_builder,
        *,
        expected_rc: int | None = None,
        check_standalone: bool = True,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rs_out = Path(tmpdir) / "rs.xrytt"

            proc_rs = _run_xiryu(args_builder(str(rs_out)))
            if expected_rc is not None:
                self.assertEqual(proc_rs.returncode, expected_rc, proc_rs.stdout + proc_rs.stderr)
            # A proof file is written exactly when the kernel accepted it (exit 0).
            if "-o" in args_builder(str(rs_out)):
                self.assertEqual(rs_out.is_file(), proc_rs.returncode == 0, proc_rs.stdout + proc_rs.stderr)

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
                    encoding="utf-8",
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

    def test_error_contracts_exact_stderr(self) -> None:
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

    def test_bundle_api_and_fake_tt_rejection(self) -> None:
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
        rs_txt, rs_res = tt_bridge.synthesize_bundle(specs)
        self.assertEqual(hashlib.sha256(rs_txt.encode("utf-8")).hexdigest(), _BUNDLE_SHA256)
        self.assertEqual((rs_res.status, rs_res.detail), ("VERIFIED", _BUNDLE_DETAIL))

        with tempfile.TemporaryDirectory() as tmpdir:
            fake_tt = make_python_exe(
                Path(tmpdir),
                "fake_tt",
                "if len(sys.argv) > 1 and sys.argv[1] == '--protocol':\n"
                "    print('xiryu-tt protocol 2'); sys.exit(0)\n"
                "print('VERIFIED (ALL THEOREMS QED)'); sys.exit(0)\n",
            )
            with mock.patch.object(tt_bridge.runner, "TT_BIN", fake_tt):
                with self.assertRaises(tt_bridge.XiryuError) as ctx:
                    tt_bridge.synthesize_proof("equiv", "true", "true")
                self.assertIn("QED [", str(ctx.exception))

    def test_fake_tt_qed_and_exit_code_faults(self) -> None:
        prelude_qeds = "".join(f"print('QED [{d}]')\n" for d in sorted(tt_bridge.PRELUDE_DEF_NAMES))
        proto_hdr = (
            "if len(sys.argv) > 1 and sys.argv[1] == '--protocol':\n"
            "    print('xiryu-tt protocol 2'); sys.exit(0)\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            t1_tt = make_python_exe(
                Path(tmpdir),
                "fake_t1",
                proto_hdr
                + prelude_qeds
                + "print('QED [wrong_theorem]')\nprint('VERIFIED (ALL THEOREMS QED)')\nsys.exit(0)\n",
            )
            t8_tt = make_python_exe(
                Path(tmpdir),
                "fake_t8",
                proto_hdr
                + prelude_qeds
                + "print('QED [b1]')\nprint('QED [equiv_thm]')\nprint('VERIFIED (ALL THEOREMS QED)')\nsys.exit(1)\n",
            )
            e3_tt = make_python_exe(
                Path(tmpdir),
                "fake_e3",
                proto_hdr + "sys.stderr.write('boom\\n'); sys.exit(3)\n",
            )

            bundle_specs = (tt_bridge.TheoremSpec("b1", "equiv", "true", "true"),)
            for _ in (0,):
                with self.subTest():
                    if True:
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

    def test_m1_cli_untrusted_cwd_and_explicit_env_and_unicode_and_whitespace(self) -> None:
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
                encoding="utf-8",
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
                encoding="utf-8",
                timeout=60,
            )
            self.assertEqual(bad_proc.returncode, 2)
            self.assertIn("XIRYU_TT not found", bad_proc.stderr)

        # M2 + M3 + comment whitespace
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

        # A bare string bound is rejected; a huge int bound raises XiryuError cleanly (no ToolError / req_id mismatch)
        bare_str_nv = (tt_bridge.NatVarSpec("n", 0, "3"),)  # type: ignore[arg-type]
        with self.assertRaises(tt_bridge.XiryuError) as bare_err:
            tt_bridge.synthesize_proof("equiv", "true", "true", nat_vars=bare_str_nv)
        self.assertEqual(str(bare_err.exception), "invalid --nat-var 'n': bounds must be non-negative integers in 0..16")
        huge_nv = (tt_bridge.NatVarSpec("n", 0, 10**30),)
        with self.assertRaises(tt_bridge.XiryuError) as rs_err:
            tt_bridge.synthesize_proof("equiv", "true", "true", nat_vars=huge_nv)
        self.assertEqual(
            str(rs_err.exception),
            "invalid --nat-var 'n=0..1000000000000000000000000000000': upper bound "
            "1000000000000000000000000000000 exceeds maximum (16)",
        )


if __name__ == "__main__":
    unittest.main()
