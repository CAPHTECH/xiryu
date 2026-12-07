"""Tests for `--version`, release+debug kernel auto-resolution, and `install.sh`."""
from __future__ import annotations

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

from helpers import CLI, REPO  # noqa: E402
import runner  # noqa: E402

INSTALL_SH = REPO / "install.sh"


def _make_exec(path: Path, mtime_ns: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(path, 0o755)
    if mtime_ns is not None:
        os.utime(path, ns=(mtime_ns, mtime_ns))
    return path


class VersionAndKernelResolutionTest(unittest.TestCase):
    def test_cli_version_flag(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(CLI), "--version"],
            cwd=REPO,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.strip(), "xiryu 0.3.0")

    def test_resolve_default_kernel_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rel = root / "xiryu-kernel/target/release/xiryu-kernel"
            dbg = root / "xiryu-kernel/target/debug/xiryu-kernel"

            with mock.patch.object(runner, "_REPO_ROOT", root), \
                 mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("XIRYU_KERNEL", None)

                # Neither built -> falls back to debug path
                self.assertEqual(runner._resolve_default_kernel("XIRYU_KERNEL", "xiryu-kernel"), dbg)

                # Debug only -> returns debug
                _make_exec(dbg, mtime_ns=1_000_000_000)
                self.assertEqual(runner._resolve_default_kernel("XIRYU_KERNEL", "xiryu-kernel"), dbg)

                # Both exist, release newer -> returns release
                _make_exec(rel, mtime_ns=2_000_000_000)
                self.assertEqual(runner._resolve_default_kernel("XIRYU_KERNEL", "xiryu-kernel"), rel)

                # Both exist, equal mtime -> prefers release
                _make_exec(dbg, mtime_ns=2_000_000_000)
                self.assertEqual(runner._resolve_default_kernel("XIRYU_KERNEL", "xiryu-kernel"), rel)

                # Both exist, debug newer -> returns debug
                _make_exec(dbg, mtime_ns=3_000_000_000)
                self.assertEqual(runner._resolve_default_kernel("XIRYU_KERNEL", "xiryu-kernel"), dbg)

                # Env var overrides everything
                custom = root / "custom-kernel"
                with mock.patch.dict(os.environ, {"XIRYU_KERNEL": str(custom)}):
                    self.assertEqual(
                        runner._resolve_default_kernel("XIRYU_KERNEL", "xiryu-kernel"),
                        custom.resolve(),
                    )

                # Release only -> returns release
                dbg.unlink()
                self.assertEqual(runner._resolve_default_kernel("XIRYU_KERNEL", "xiryu-kernel"), rel)


class InstallScriptTest(unittest.TestCase):
    def test_install_sh_syntax_and_help(self) -> None:
        syn = subprocess.run(["sh", "-n", str(INSTALL_SH)], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(syn.returncode, 0, syn.stdout + syn.stderr)

        hlp = subprocess.run(["sh", str(INSTALL_SH), "--help"], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(hlp.returncode, 0, hlp.stdout + hlp.stderr)
        self.assertIn("--prefix", hlp.stdout)
        self.assertIn("--install-skill", hlp.stdout)
        self.assertIn("--uninstall", hlp.stdout)

    def test_local_install_skill_and_uninstall_preserve_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            prefix = td_path / "prefix dir"
            skill_dir = td_path / "skills_dest" / "xiryu"
            env = {**os.environ, "XIRYU_SKILL_DIR": str(skill_dir)}

            inst = subprocess.run(
                ["sh", str(INSTALL_SH), "--prefix", str(prefix), "--no-build", "--install-skill"],
                cwd=REPO,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)

            wrapper = prefix / "bin" / "xiryu"
            self.assertTrue(wrapper.is_file(), inst.stdout + inst.stderr)
            self.assertTrue((skill_dir / "SKILL.md").is_file())
            self.assertFalse((REPO / ".xiryu-managed-install").exists())

            # Wrapper executes cleanly even outside the repo directory
            ver = subprocess.run([str(wrapper), "--version"], cwd=td_path, capture_output=True, text=True)
            self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
            self.assertEqual(ver.stdout.strip(), "xiryu 0.3.0")

            # Uninstall removes wrapper while preserving the local checkout
            uninst = subprocess.run(
                ["sh", str(INSTALL_SH), "--prefix", str(prefix), "--uninstall"],
                cwd=REPO,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(uninst.returncode, 0, uninst.stdout + uninst.stderr)
            self.assertFalse(wrapper.exists())
            self.assertTrue((REPO / "xiryu.py").is_file())


if __name__ == "__main__":
    unittest.main()
