"""Clear one-line errors (no traceback, non-zero exit) when CaDiCaL or the kernels are missing."""
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import CLI, KERNEL_BIN, REPO, cadical_path, requires_cadical, requires_kernel, result_line, run_cli, run_xiryu
from native_cli import native_xiryu

SPEC = "examples/poc_approval/approval.xry"


def env_without_cadical(empty_dir: str) -> dict:
    env = os.environ.copy()
    env.pop("XIRYU_CADICAL", None)
    env["PATH"] = empty_dir
    # Isolate XIRYU_KERNEL so runner._sibling_cadical() does not pick up a prebuilt
    # cadical placed next to xiryu-kernel by `install.sh --prebuilt`.
    empty_path = Path(empty_dir)
    if KERNEL_BIN.is_file():
        isolated_kernel = empty_path / KERNEL_BIN.name
        if not isolated_kernel.exists():
            shutil.copy2(KERNEL_BIN, isolated_kernel)
        env["XIRYU_KERNEL"] = str(isolated_kernel)
    else:
        exe = ".exe" if os.name == "nt" else ""
        env["XIRYU_KERNEL"] = str(empty_path / f"xiryu-kernel{exe}")
    return env


class MissingCadicalTest(unittest.TestCase):
    def assert_clean_error(self, proc):
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        lines = proc.stderr.strip().splitlines()
        self.assertEqual(len(lines), 1, proc.stderr)
        self.assertTrue(lines[0].startswith("[xiryu] ERROR: "), lines[0])
        self.assertIn("apt install cadical", lines[0])
        self.assertIn("brew install cadical", lines[0])
        self.assertIn("XIRYU_CADICAL", lines[0])
        self.assertIsNone(result_line(proc.stdout))

    def test_check_without_cadical(self):
        with tempfile.TemporaryDirectory() as empty:
            proc = run_cli("check", SPEC, env=env_without_cadical(empty))
        self.assert_clean_error(proc)
        self.assertIn("not found on PATH", proc.stderr)

    def test_meta_without_cadical(self):
        # `meta` is native only (Issue #137 P2b). Copy xiryu into an empty temp dir so
        # find_cadical() does not pick up a sibling cadical from `install.sh --prebuilt`.
        with tempfile.TemporaryDirectory() as empty:
            src_bin = native_xiryu()
            isolated_xiryu = Path(empty) / src_bin.name
            shutil.copy2(src_bin, isolated_xiryu)
            env = env_without_cadical(empty)
            env["XIRYU_HOME"] = str(REPO)
            proc = subprocess.run(
                [str(isolated_xiryu), "meta", SPEC],
                cwd=REPO,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=120,
            )
        self.assert_clean_error(proc)
        self.assertIn("not found on PATH", proc.stderr)

    def test_invalid_xiryu_cadical_overrides_path(self):
        env = os.environ.copy()
        env["XIRYU_CADICAL"] = "/nonexistent/cadical"
        proc = run_cli("check", SPEC, env=env)
        self.assert_clean_error(proc)
        self.assertIn("XIRYU_CADICAL=/nonexistent/cadical", proc.stderr)

    @requires_cadical
    @requires_kernel
    def test_xiryu_cadical_used_when_not_on_path(self):
        with tempfile.TemporaryDirectory() as empty:
            env = env_without_cadical(empty)
            env["XIRYU_CADICAL"] = cadical_path()
            proc = run_cli("check", SPEC, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout), "VERIFIED")


class MissingKernelTest(unittest.TestCase):
    """Patch the kernel paths in-process and drive xiryu.main()."""

    def run_main(self, *argv):
        import importlib.util
        import runner

        spec = importlib.util.spec_from_file_location("xiryu_cli", CLI)
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        out, err = io.StringIO(), io.StringIO()
        missing = Path(tempfile.gettempdir()) / "xiryu-no-such-dir" / "bin"
        with mock.patch.object(runner, "KERNEL_BIN", missing), \
             mock.patch.object(runner, "TT_BIN", missing), \
             mock.patch.object(sys, "argv", ["xiryu", *argv]), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                cli.main()
        return cm.exception.code, out.getvalue(), err.getvalue()

    def assert_kernel_error(self, code, out, err):
        self.assertEqual(code, 2, out + err)
        lines = err.strip().splitlines()
        self.assertEqual(len(lines), 1, err)
        self.assertIn("kernel binary not built", lines[0])
        self.assertIn("cargo build", lines[0])

    def test_prove_without_tt(self):
        # `prove` is native only (Issue #137 P2b): the missing xiryu-tt goes in through XIRYU_TT.
        missing = Path(tempfile.gettempdir()) / "xiryu-no-such-dir" / "bin"
        p = run_xiryu("prove", str(REPO / "examples/poc_theorem/add_zero.xrytt"),
                      env={**os.environ, "XIRYU_TT": str(missing)})
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(p.stdout, "")
        self.assert_kernel_error(p.returncode, p.stdout, p.stderr)

    @requires_cadical
    def test_check_unsat_without_kernel(self):
        self.assert_kernel_error(*self.run_main("check", str(REPO / SPEC)))


if __name__ == "__main__":
    unittest.main()
