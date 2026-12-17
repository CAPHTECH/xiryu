"""The Rust `tt_bridge` (`xiryu prove`, `xiryu-forge tt-prove` / `tt-bundle`): proofs, error contracts and the
`xiryu-tt` trust boundary (fake, lying or untrusted kernels).

Until Issue #137 Phase 1b these tests compared the Rust bridge with the pure-Python one. Rust is canonical
now: each `prove` case runs the native `xiryu` and the standalone `xiryu-forge tt-prove`, pins the exit code and
requires both entry points to agree byte for byte; the native outputs and the written `.xrytt` files are golden
corpus `messages`. Since Phase 2b `prove` is native only (xiryu-forge/delegate.py and its `tt_bridge` are gone), so the fake
`xiryu-tt` cases drive the native binary through `XIRYU_TT`."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, make_python_exe, requires_tt

import runner
import rust_bridge

# The definitions of the `.xrytt` prelude every synthesized proof starts with: `xiryu-tt` must print `QED [<name>]`
# for each, then for the theorem (Rust `tt_bridge::PRELUDE_DEF_NAMES`).
PRELUDE_DEF_NAMES = ("b2n", "bnot", "band", "bor", "bimp", "biff", "bxor", "add", "mul", "le_nat", "eq_nat",
                     "ne_nat", "lt_nat", "ge_nat", "gt_nat", "add_zero_r", "add_succ_r", "bnot_b2n_involutive")


def _native_xiryu() -> Path:
    exe = ".exe" if sys.platform == "win32" else ""
    for profile in ("release", "debug"):
        p = REPO / "xiryu-forge-rs" / "target" / profile / f"xiryu{exe}"
        if p.is_file() and os.access(p, os.X_OK):
            return p
    raise AssertionError("native xiryu binary not built (cd xiryu-forge-rs && cargo build --release)")


def _run_xiryu(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(_native_xiryu()), *args],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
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

    def _fake_tt(self, tmpdir: str, stem: str, body: str) -> dict:
        tt = make_python_exe(
            Path(tmpdir), stem,
            "if len(sys.argv) > 1 and sys.argv[1] == '--protocol':\n"
            "    print('xiryu-tt protocol 2'); sys.exit(0)\n" + body,
        )
        return {**os.environ, "XIRYU_TT": str(tt)}

    def test_fake_tt_rejection(self) -> None:
        """A kernel that answers only the final banner, without the QED lines of the prelude and the theorem, is an
        ERROR (exit 2) that names the missing QED lines, never VERIFIED."""
        with tempfile.TemporaryDirectory() as tmpdir:
            env = self._fake_tt(tmpdir, "fake_tt", "print('VERIFIED (ALL THEOREMS QED)'); sys.exit(0)\n")
            proc = _run_xiryu(["prove", "--equiv", "true", "true"], env=env)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertEqual(proc.stdout, "")
            self.assertIn("QED [", proc.stderr)
            self.assertIn("[xiryu] ERROR: xiryu-tt exited 0 without expected QED certification lines", proc.stderr)

    def test_fake_tt_qed_and_exit_code_faults(self) -> None:
        prelude_qeds = "".join(f"print('QED [{d}]')\n" for d in sorted(PRELUDE_DEF_NAMES))
        with tempfile.TemporaryDirectory() as tmpdir:
            # Every prelude QED, but the wrong theorem: ERROR.
            t1 = self._fake_tt(tmpdir, "fake_t1", prelude_qeds
                               + "print('QED [wrong_theorem]')\nprint('VERIFIED (ALL THEOREMS QED)')\nsys.exit(0)\n")
            p1 = _run_xiryu(["prove", "--equiv", "true", "true"], env=t1)
            self.assertEqual(p1.returncode, 2, p1.stdout + p1.stderr)
            self.assertNotIn("Result: VERIFIED", p1.stdout)
            self.assertIn("[xiryu] ERROR:", p1.stderr)
            # Exit 1 is the kernel's rejection, whatever QED lines it printed: REJECTED (exit 1).
            t8 = self._fake_tt(tmpdir, "fake_t8", prelude_qeds
                               + "print('QED [b1]')\nprint('QED [equiv_thm]')\nprint('VERIFIED (ALL THEOREMS QED)')\n"
                               "sys.exit(1)\n")
            p8 = _run_xiryu(["prove", "--equiv", "true", "true"], env=t8)
            self.assertEqual(p8.returncode, 1, p8.stdout + p8.stderr)
            self.assertIn("[xiryu-tt] Result: REJECTED", p8.stdout)
            # Any other exit code: a tool error, no verdict (exit 2).
            e3 = self._fake_tt(tmpdir, "fake_e3", "sys.stderr.write('boom\\n'); sys.exit(3)\n")
            p3 = _run_xiryu(["prove", "--equiv", "true", "true"], env=e3)
            self.assertEqual((p3.returncode, p3.stdout), (2, ""), p3.stderr)
            self.assertEqual(p3.stderr, "[xiryu] ERROR: xiryu-tt exited with unexpected code 3: boom; no verdict\n")

    def test_m1_cli_untrusted_cwd_and_explicit_env_and_unicode_and_whitespace(self) -> None:
        # M1: CLI must never pick up an untrusted <cwd>/xiryu-kernel/target/release/xiryu-tt
        forge_bin, _tt_bin = _find_forge_and_tt()
        with tempfile.TemporaryDirectory() as tmpdir:
            cwd_dir = Path(tmpdir)
            fake_dir = cwd_dir / "xiryu-kernel" / "target" / "release"
            fake_dir.mkdir(parents=True)
            fake_tt = fake_dir / ("xiryu-tt.exe" if sys.platform == "win32" else "xiryu-tt")
            prelude_qeds = "".join(f"echo 'QED [{d}]'\n" for d in sorted(PRELUDE_DEF_NAMES))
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

        # A bound beyond u64 is a usage error (exit 2), not a crash. The native message names the saturated u64 value,
        # not the typed digits (the removed Python API named them).
        big = "1000000000000000000000000000000"
        proc = _run_xiryu(["prove", "--nat-var", f"n=0..{big}", "--equiv", "true", "true"])
        self.assertEqual((proc.returncode, proc.stdout), (2, ""), proc.stderr)
        self.assertEqual(
            proc.stderr,
            f"[xiryu] ERROR: invalid --nat-var 'n=0..{big}': upper bound 18446744073709551615 exceeds maximum (16)\n",
        )

if __name__ == "__main__":
    unittest.main()
