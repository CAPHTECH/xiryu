"""Tests for `--version`, release+debug kernel auto-resolution, and `install.sh`."""
from __future__ import annotations

import hashlib
import os
import platform as _platform
import shutil
import subprocess
import sys
import tarfile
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


def _host_platform() -> str | None:
    sys_name = _platform.system()
    mach = _platform.machine()
    mapping = {
        ("Linux", "x86_64"): "linux-x86_64",
        ("Linux", "amd64"): "linux-x86_64",
        ("Linux", "aarch64"): "linux-aarch64",
        ("Linux", "arm64"): "linux-aarch64",
        ("Darwin", "arm64"): "darwin-aarch64",
        ("Darwin", "aarch64"): "darwin-aarch64",
        ("Darwin", "x86_64"): "darwin-x86_64",
        ("Darwin", "amd64"): "darwin-x86_64",
    }
    return mapping.get((sys_name, mach))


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
        self.assertEqual(proc.stdout.strip(), "xiryu 0.3.1")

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
            self.assertEqual(ver.stdout.strip(), "xiryu 0.3.1")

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

    def test_prebuilt_download_sha256_verify_and_tamper_rejection(self) -> None:
        plat = _host_platform()
        if plat is None or shutil.which("curl") is None:
            self.skipTest("host platform mapping or curl unavailable")

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # Build an isolated local checkout copy (so real repo target/ is never touched)
            checkout = td_path / "checkout"
            checkout.mkdir()
            shutil.copy2(INSTALL_SH, checkout / "install.sh")
            shutil.copy2(REPO / "xiryu.py", checkout / "xiryu.py")
            shutil.copytree(REPO / "xiryu-forge", checkout / "xiryu-forge", ignore=shutil.ignore_patterns("__pycache__"))
            (checkout / "xiryu-kernel").mkdir()
            shutil.copy2(REPO / "xiryu-kernel" / "Cargo.toml", checkout / "xiryu-kernel" / "Cargo.toml")

            # Prepare synthetic protocol-compliant archive + SHA256SUMS.txt served via file://
            rel_dir = td_path / "release_assets"
            rel_dir.mkdir()
            stage = td_path / "stage"
            stage.mkdir()
            k_bin = stage / "xiryu-kernel"
            tt_bin = stage / "xiryu-tt"
            k_bin.write_text("#!/bin/sh\necho 'xiryu-kernel protocol 2'\n", encoding="utf-8")
            tt_bin.write_text("#!/bin/sh\necho 'xiryu-tt protocol 2'\n", encoding="utf-8")
            os.chmod(k_bin, 0o755)
            os.chmod(tt_bin, 0o755)

            archive_name = f"xiryu-kernels-{plat}.tar.gz"
            archive_path = rel_dir / archive_name
            with tarfile.open(archive_path, "w:gz") as tf:
                tf.add(k_bin, arcname="xiryu-kernel")
                tf.add(tt_bin, arcname="xiryu-tt")

            digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
            (rel_dir / "SHA256SUMS.txt").write_text(f"{digest}  {archive_name}\n", encoding="utf-8")

            # Construct PATH without any directory containing `cargo` (proving Rust is unnecessary)
            path_no_cargo = os.pathsep.join(
                d for d in os.environ.get("PATH", "").split(os.pathsep)
                if d and not (Path(d) / "cargo").exists()
            )
            prefix = td_path / "prefix"
            env = {
                **os.environ,
                "PATH": path_no_cargo or os.environ.get("PATH", ""),
                "XIRYU_RELEASE_BASE_URL": rel_dir.as_uri(),
            }
            env.pop("XIRYU_CADICAL", None)

            ok_proc = subprocess.run(
                ["sh", str(checkout / "install.sh"), "--prefix", str(prefix), "--prebuilt"],
                cwd=checkout,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
            self.assertIn("Verified SHA-256", ok_proc.stdout)
            self.assertTrue((checkout / "xiryu-kernel/target/release/xiryu-kernel").is_file())
            self.assertTrue((checkout / "xiryu-kernel/target/release/xiryu-tt").is_file())
            ver = subprocess.run([str(prefix / "bin" / "xiryu"), "--version"], cwd=td_path, capture_output=True, text=True)
            self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
            self.assertEqual(ver.stdout.strip(), "xiryu 0.3.1")

            # Tamper 1 byte in tarball -> install.sh must fail closed on SHA-256 mismatch
            shutil.rmtree(checkout / "xiryu-kernel/target")
            raw = bytearray(archive_path.read_bytes())
            raw[-1] ^= 0xFF
            archive_path.write_bytes(bytes(raw))

            bad_proc = subprocess.run(
                ["sh", str(checkout / "install.sh"), "--prefix", str(prefix), "--prebuilt"],
                cwd=checkout,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad_proc.returncode, 0, bad_proc.stdout + bad_proc.stderr)
            self.assertIn("SHA-256", bad_proc.stderr)
            self.assertFalse((checkout / "xiryu-kernel/target/release/xiryu-kernel").exists())


if __name__ == "__main__":
    unittest.main()
