"""Tests for `--version`, release+debug kernel auto-resolution, and `install.sh`."""
from __future__ import annotations

import hashlib
import io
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

sys.path.insert(0, str(REPO / "packaging"))
import package_release as pr  # noqa: E402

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
        self.assertEqual(proc.stdout.strip(), "xiryu 0.12.0")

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
            self.assertEqual(ver.stdout.strip(), "xiryu 0.12.0")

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
            self.assertTrue((REPO / "xiryu-forge/delegate.py").is_file())

    def _prepare_prebuilt_checkout(self, checkout: Path) -> None:
        checkout.mkdir()
        shutil.copy2(INSTALL_SH, checkout / "install.sh")
        shutil.copytree(REPO / "xiryu-forge", checkout / "xiryu-forge", ignore=shutil.ignore_patterns("__pycache__"))
        (checkout / "xiryu-kernel").mkdir()
        shutil.copy2(REPO / "xiryu-kernel" / "Cargo.toml", checkout / "xiryu-kernel" / "Cargo.toml")
        (checkout / "xiryu-forge-rs").mkdir()
        shutil.copy2(REPO / "xiryu-forge-rs" / "Cargo.toml", checkout / "xiryu-forge-rs" / "Cargo.toml")

    def test_macos_prebuilt_only_targets_apple_silicon(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            checkout = root / "checkout"
            self._prepare_prebuilt_checkout(checkout)
            uname = _make_exec(root / "uname")
            uname.write_text('#!/bin/sh\ncase "$1" in -s) echo Darwin;; -m) echo "$ARCH";; esac\n')
            curl = _make_exec(root / "curl")
            # Serve a manifest only. Stop after recording which asset the installer requests.
            curl.write_text(
                '#!/bin/sh\necho "$2" >> "$REQUESTS"\n'
                'case "$2" in */SHA256SUMS.txt) echo "' + "0" * 64 + '  xiryu-darwin-aarch64.tar.gz" > "$4";;\n'
                '*) exit 1;; esac\n'
            )
            requests = root / "requests"
            for arch in ("x86_64", "amd64", "arm64", "aarch64"):
                with self.subTest(arch=arch):
                    requests.unlink(missing_ok=True)
                    env = dict(os.environ, ARCH=arch, REQUESTS=str(requests), XIRYU_RELEASE_BASE_URL=root.as_uri(),
                               PATH=f"{root}:{os.environ['PATH']}")
                    proc = subprocess.run(["sh", "install.sh", "--prefix", str(root / "prefix"), "--prebuilt"],
                                          cwd=checkout, env=env, text=True, capture_output=True)
                    self.assertNotEqual(proc.returncode, 0)
                    if arch in ("arm64", "aarch64"):
                        self.assertEqual([url.split("/")[-1] for url in requests.read_text().splitlines()],
                                         ["SHA256SUMS.txt", "xiryu-darwin-aarch64.tar.gz"])
                    else:
                        self.assertIn(f"No prebuilt kernels available for Darwin/{arch}", proc.stderr)
                        self.assertFalse(requests.exists())

    def test_prebuilt_download_sha256_verify_and_tamper_rejection(self) -> None:
        plat = _host_platform()
        if plat is None or shutil.which("curl") is None:
            self.skipTest("host platform mapping or curl unavailable")

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # Build an isolated local checkout copy (so real repo target/ is never touched)
            checkout = td_path / "checkout"
            self._prepare_prebuilt_checkout(checkout)

            # Prepare synthetic protocol-compliant archives + SHA256SUMS.txt served via file://
            rel_dir = td_path / "release_assets"
            rel_dir.mkdir()
            stage = td_path / "stage"
            stage.mkdir()
            k_bin = stage / "xiryu-kernel"
            tt_bin = stage / "xiryu-tt"
            fg_bin = stage / "xiryu-forge"
            k_bin.write_text("#!/bin/sh\necho 'xiryu-kernel protocol 2'\n", encoding="utf-8")
            tt_bin.write_text("#!/bin/sh\necho 'xiryu-tt protocol 2'\n", encoding="utf-8")
            fg_bin.write_text("#!/bin/sh\necho 'xiryu-forge protocol 9'\n", encoding="utf-8")
            # The native `xiryu` is mandatory (no `python3 xiryu.py` wrapper since Issue #137 P2b).
            cli_bin = stage / "xiryu"
            cli_bin.write_text("#!/bin/sh\nif [ \"${1:-}\" = \"--version\" ]; then echo 'xiryu 0.12.0'; fi\n", encoding="utf-8")
            os.chmod(k_bin, 0o755)
            os.chmod(tt_bin, 0o755)
            os.chmod(fg_bin, 0o755)
            os.chmod(cli_bin, 0o755)

            archive_name = f"xiryu-kernels-{plat}.tar.gz"
            archive_path = rel_dir / archive_name
            with tarfile.open(archive_path, "w:gz") as tf:
                tf.add(k_bin, arcname="xiryu-kernel")
                tf.add(tt_bin, arcname="xiryu-tt")

            forge_archive_name = f"xiryu-forge-{plat}.tar.gz"
            forge_archive_path = rel_dir / forge_archive_name
            with tarfile.open(forge_archive_path, "w:gz") as tf:
                tf.add(fg_bin, arcname="xiryu-forge")
                tf.add(cli_bin, arcname="xiryu")

            digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
            forge_digest = hashlib.sha256(forge_archive_path.read_bytes()).hexdigest()
            (rel_dir / "SHA256SUMS.txt").write_text(
                f"{digest}  {archive_name}\n{forge_digest}  {forge_archive_name}\n",
                encoding="utf-8",
            )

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
            self.assertTrue((checkout / "xiryu-forge-rs/target/release/xiryu-forge").is_file())
            ver = subprocess.run([str(prefix / "bin" / "xiryu"), "--version"], cwd=td_path, capture_output=True, text=True)
            self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
            self.assertEqual(ver.stdout.strip(), "xiryu 0.12.0")

            # Tamper 1 byte in kernel tarball -> install.sh must fail closed on SHA-256 mismatch
            shutil.rmtree(checkout / "xiryu-kernel/target")
            shutil.rmtree(checkout / "xiryu-forge-rs/target")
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
            self.assertFalse((checkout / "xiryu-forge-rs/target/release/xiryu-forge").exists())

    def test_prebuilt_forge_verify_tamper_unexpected_member_missing_and_legacy_fallback(self) -> None:
        plat = _host_platform()
        if plat is None or shutil.which("curl") is None:
            self.skipTest("host platform mapping or curl unavailable")

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            checkout = td_path / "checkout"
            self._prepare_prebuilt_checkout(checkout)

            rel_dir = td_path / "release_assets"
            rel_dir.mkdir()
            stage = td_path / "stage"
            stage.mkdir()
            k_bin = stage / "xiryu-kernel"
            tt_bin = stage / "xiryu-tt"
            fg_bin = stage / "xiryu-forge"
            evil_file = stage / "evil"
            k_bin.write_text("#!/bin/sh\necho 'xiryu-kernel protocol 2'\n", encoding="utf-8")
            tt_bin.write_text("#!/bin/sh\necho 'xiryu-tt protocol 2'\n", encoding="utf-8")
            fg_bin.write_text("#!/bin/sh\necho 'xiryu-forge protocol 9'\n", encoding="utf-8")
            evil_file.write_text("#!/bin/sh\necho evil\n", encoding="utf-8")
            for p in (k_bin, tt_bin, fg_bin, evil_file):
                os.chmod(p, 0o755)

            k_archive = f"xiryu-kernels-{plat}.tar.gz"
            k_path = rel_dir / k_archive
            with tarfile.open(k_path, "w:gz") as tf:
                tf.add(k_bin, arcname="xiryu-kernel")
                tf.add(tt_bin, arcname="xiryu-tt")
            k_digest = hashlib.sha256(k_path.read_bytes()).hexdigest()

            f_archive = f"xiryu-forge-{plat}.tar.gz"
            f_path = rel_dir / f_archive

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

            # 1. Tampered forge tarball -> fail closed on SHA-256 mismatch
            with tarfile.open(f_path, "w:gz") as tf:
                tf.add(fg_bin, arcname="xiryu-forge")
            f_digest = hashlib.sha256(f_path.read_bytes()).hexdigest()
            (rel_dir / "SHA256SUMS.txt").write_text(
                f"{k_digest}  {k_archive}\n{f_digest}  {f_archive}\n",
                encoding="utf-8",
            )
            tampered = bytearray(f_path.read_bytes())
            tampered[-1] ^= 0xFF
            f_path.write_bytes(bytes(tampered))

            p_tamper = subprocess.run(
                ["sh", str(checkout / "install.sh"), "--prefix", str(prefix), "--prebuilt"],
                cwd=checkout,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(p_tamper.returncode, 0, p_tamper.stdout + p_tamper.stderr)
            self.assertIn("SHA-256", p_tamper.stderr)
            self.assertFalse((checkout / "xiryu-forge-rs/target/release/xiryu-forge").exists())

            # 2. Extra unexpected archive member in forge tarball (even with valid SHA-256) -> fail closed
            shutil.rmtree(checkout / "xiryu-kernel/target")
            with tarfile.open(f_path, "w:gz") as tf:
                tf.add(fg_bin, arcname="xiryu-forge")
                tf.add(evil_file, arcname="evil")
            evil_digest = hashlib.sha256(f_path.read_bytes()).hexdigest()
            (rel_dir / "SHA256SUMS.txt").write_text(
                f"{k_digest}  {k_archive}\n{evil_digest}  {f_archive}\n",
                encoding="utf-8",
            )
            p_member = subprocess.run(
                ["sh", str(checkout / "install.sh"), "--prefix", str(prefix), "--prebuilt"],
                cwd=checkout,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(p_member.returncode, 0, p_member.stdout + p_member.stderr)
            self.assertIn("unexpected archive member", p_member.stderr)
            self.assertFalse((checkout / "xiryu-forge-rs/target/release/xiryu-forge").exists())

            # 3. Missing forge tarball when listed in SHA256SUMS.txt -> fail closed
            shutil.rmtree(checkout / "xiryu-kernel/target")
            f_path.unlink()
            p_missing = subprocess.run(
                ["sh", str(checkout / "install.sh"), "--prefix", str(prefix), "--prebuilt"],
                cwd=checkout,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(p_missing.returncode, 0, p_missing.stdout + p_missing.stderr)
            self.assertIn(f_archive, p_missing.stderr)
            self.assertFalse((checkout / "xiryu-forge-rs/target/release/xiryu-forge").exists())

            # 4. Legacy v0.3.0/v0.3.1 manifest without xiryu-forge entry -> installs kernels, warns, then fails
            #    closed: no native `xiryu`, and the `python3 xiryu.py` wrapper is gone (Issue #137 P2b).
            shutil.rmtree(checkout / "xiryu-kernel/target")
            (rel_dir / "SHA256SUMS.txt").write_text(f"{k_digest}  {k_archive}\n", encoding="utf-8")
            p_legacy = subprocess.run(
                ["sh", str(checkout / "install.sh"), "--prefix", str(prefix), "--prebuilt"],
                cwd=checkout,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_legacy.returncode, 1, p_legacy.stdout + p_legacy.stderr)
            self.assertIn("No prebuilt xiryu-forge entry", p_legacy.stderr)
            self.assertIn("Native xiryu binary not found at", p_legacy.stderr)
            self.assertFalse((prefix / "bin" / "xiryu").exists())
            self.assertTrue((checkout / "xiryu-kernel/target/release/xiryu-kernel").is_file())
            self.assertTrue((checkout / "xiryu-kernel/target/release/xiryu-tt").is_file())
            self.assertFalse((checkout / "xiryu-forge-rs/target/release/xiryu-forge").exists())

    def test_prebuilt_native_xiryu_installs_with_zero_python(self) -> None:
        plat = _host_platform()
        if plat is None or shutil.which("curl") is None:
            self.skipTest("host platform mapping or curl unavailable")

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            checkout = td_path / "checkout"
            self._prepare_prebuilt_checkout(checkout)

            rel_dir = td_path / "release_assets"
            rel_dir.mkdir()
            stage = td_path / "stage"
            stage.mkdir()
            k_bin = stage / "xiryu-kernel"
            tt_bin = stage / "xiryu-tt"
            fg_bin = stage / "xiryu-forge"
            cli_bin = stage / "xiryu"
            k_bin.write_text("#!/bin/sh\necho 'xiryu-kernel protocol 2'\n", encoding="utf-8")
            tt_bin.write_text("#!/bin/sh\necho 'xiryu-tt protocol 2'\n", encoding="utf-8")
            fg_bin.write_text("#!/bin/sh\necho 'xiryu-forge protocol 9'\n", encoding="utf-8")
            cli_bin.write_text("#!/bin/sh\nif [ \"${1:-}\" = \"--version\" ]; then echo 'xiryu 0.12.0'; fi\n", encoding="utf-8")
            for p in (k_bin, tt_bin, fg_bin, cli_bin):
                os.chmod(p, 0o755)

            k_archive = f"xiryu-kernels-{plat}.tar.gz"
            k_path = rel_dir / k_archive
            with tarfile.open(k_path, "w:gz") as tf:
                tf.add(k_bin, arcname="xiryu-kernel")
                tf.add(tt_bin, arcname="xiryu-tt")

            f_archive = f"xiryu-forge-{plat}.tar.gz"
            f_path = rel_dir / f_archive
            with tarfile.open(f_path, "w:gz") as tf:
                tf.add(fg_bin, arcname="xiryu-forge")
                tf.add(cli_bin, arcname="xiryu")

            k_digest = hashlib.sha256(k_path.read_bytes()).hexdigest()
            f_digest = hashlib.sha256(f_path.read_bytes()).hexdigest()
            (rel_dir / "SHA256SUMS.txt").write_text(
                f"{k_digest}  {k_archive}\n{f_digest}  {f_archive}\n",
                encoding="utf-8",
            )

            # Poison cargo, python3, and python on PATH to prove zero Python / Cargo dependency.
            poison = td_path / "poison"
            poison.mkdir()
            for blocked in ("cargo", "python3", "python"):
                b = poison / blocked
                b.write_text(f"#!/bin/sh\necho 'UNEXPECTED CALL TO {blocked}' >&2\nexit 99\n", encoding="utf-8")
                os.chmod(b, 0o755)

            prefix = td_path / "prefix"
            env = {
                **os.environ,
                "PATH": f"{poison}{os.pathsep}{os.environ.get('PATH', '')}",
                "XIRYU_RELEASE_BASE_URL": rel_dir.as_uri(),
            }
            env.pop("XIRYU_CADICAL", None)

            proc = subprocess.run(
                ["sh", str(checkout / "install.sh"), "--prefix", str(prefix), "--prebuilt"],
                cwd=checkout,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertNotIn("UNEXPECTED CALL", proc.stderr)
            self.assertTrue((checkout / "xiryu-forge-rs/target/release/xiryu").is_file())
            ver = subprocess.run([str(prefix / "bin" / "xiryu"), "--version"], env=env, cwd=td_path, capture_output=True, text=True)
            self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
            self.assertEqual(ver.stdout.strip(), "xiryu 0.12.0")

            # Path traversal / symlink member inside forge tarball must fail closed without Python
            sym_path = stage / "xiryu-forge-sym"
            os.symlink("/bin/sh", sym_path)
            with tarfile.open(f_path, "w:gz") as tf:
                tf.add(fg_bin, arcname="xiryu-forge")
                tf.add(sym_path, arcname="../evil")
            sym_digest = hashlib.sha256(f_path.read_bytes()).hexdigest()
            (rel_dir / "SHA256SUMS.txt").write_text(
                f"{k_digest}  {k_archive}\n{sym_digest}  {f_archive}\n",
                encoding="utf-8",
            )
            shutil.rmtree(checkout / "xiryu-kernel/target")
            shutil.rmtree(checkout / "xiryu-forge-rs/target")
            bad_sym = subprocess.run(
                ["sh", str(checkout / "install.sh"), "--prefix", str(prefix), "--prebuilt"],
                cwd=checkout,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad_sym.returncode, 0, bad_sym.stdout + bad_sym.stderr)
            self.assertIn("unexpected archive member", bad_sym.stderr)
            self.assertFalse((checkout / "xiryu-forge-rs/target/release/xiryu").exists())

    def test_prebuilt_single_archive_with_bundled_cadical(self) -> None:
        """Issue #24: one `xiryu-<platform>.tar.gz` (5 binaries + licenses) is preferred over
        legacy split archives, SHA-256 verified, extracted fail-closed, and the bundled
        `cadical` is placed next to both the CLI and the kernels."""
        plat = _host_platform()
        if plat is None or shutil.which("curl") is None:
            self.skipTest("host platform mapping or curl unavailable")

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            checkout = td_path / "checkout"
            self._prepare_prebuilt_checkout(checkout)
            rel_dir = td_path / "release_assets"
            rel_dir.mkdir()
            stage = td_path / "stage"
            stage.mkdir()
            bodies = {
                "xiryu-kernel": "echo 'xiryu-kernel protocol 2'\n",
                "xiryu-tt": "echo 'xiryu-tt protocol 2'\n",
                "xiryu-forge": "echo 'xiryu-forge protocol 9'\n",
                "xiryu": "if [ \"${1:-}\" = \"--version\" ]; then echo 'xiryu 0.12.0'; fi\n",
                "cadical": "echo 'fake cadical'\n",
            }
            for name, body in bodies.items():
                b = stage / name
                b.write_text("#!/bin/sh\n" + body, encoding="utf-8")
                os.chmod(b, 0o755)
            for name in ("THIRD_PARTY_LICENSES", "LICENSE"):
                (stage / name).write_text(name + "\n", encoding="utf-8")
            members = sorted(bodies) + ["THIRD_PARTY_LICENSES", "LICENSE"]

            single = f"xiryu-{plat}.tar.gz"
            s_path = rel_dir / single

            def build(names: list[str], extra: dict[str, Path] | None = None) -> str:
                with tarfile.open(s_path, "w:gz") as tf:
                    for n in names:
                        tf.add(stage / n, arcname=n)
                    for arc, src in (extra or {}).items():
                        tf.add(src, arcname=arc)
                return hashlib.sha256(s_path.read_bytes()).hexdigest()

            # A legacy kernel archive is also listed: the single archive must win.
            legacy = f"xiryu-kernels-{plat}.tar.gz"
            with tarfile.open(rel_dir / legacy, "w:gz") as tf:
                tf.add(stage / "xiryu-kernel", arcname="xiryu-kernel")
                tf.add(stage / "xiryu-tt", arcname="xiryu-tt")
            legacy_digest = hashlib.sha256((rel_dir / legacy).read_bytes()).hexdigest()

            def write_sums(digest: str) -> None:
                (rel_dir / "SHA256SUMS.txt").write_text(
                    f"{legacy_digest}  {legacy}\n{digest}  {single}\n", encoding="utf-8"
                )

            # A poisoned `cadical` first on PATH: the bundled one must be preferred over PATH
            # (dropping PATH entries instead would also drop /usr/bin, where apt puts cadical).
            poison = td_path / "poison"
            poison.mkdir()
            (poison / "cadical").write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            os.chmod(poison / "cadical", 0o755)
            path_no_cargo = os.pathsep.join(
                d for d in os.environ.get("PATH", "").split(os.pathsep)
                if d and not (Path(d) / "cargo").exists()
            )
            prefix = td_path / "prefix"
            env = {**os.environ, "PATH": f"{poison}{os.pathsep}{path_no_cargo}",
                   "XIRYU_RELEASE_BASE_URL": rel_dir.as_uri()}
            env.pop("XIRYU_CADICAL", None)

            def install() -> subprocess.CompletedProcess:
                return subprocess.run(
                    ["sh", str(checkout / "install.sh"), "--prefix", str(prefix), "--prebuilt"],
                    cwd=checkout, env=env, capture_output=True, text=True,
                )

            def wipe() -> None:
                for d in ("xiryu-kernel/target", "xiryu-forge-rs/target"):
                    shutil.rmtree(checkout / d, ignore_errors=True)

            write_sums(build(members))
            ok = install()
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertIn("bundled CaDiCaL", ok.stdout)
            self.assertNotIn("legacy split archives", ok.stdout)
            self.assertNotIn("CaDiCaL SAT solver was not found", ok.stderr)
            k_out = checkout / "xiryu-kernel/target/release"
            f_out = checkout / "xiryu-forge-rs/target/release"
            for f in ("xiryu-kernel", "xiryu-tt", "cadical"):
                self.assertTrue(os.access(k_out / f, os.X_OK), f)
            for f in ("xiryu", "xiryu-forge", "cadical"):
                self.assertTrue(os.access(f_out / f, os.X_OK), f)
            self.assertEqual((f_out / "THIRD_PARTY_LICENSES").read_text(encoding="utf-8"), "THIRD_PARTY_LICENSES\n")
            self.assertFalse(os.access(f_out / "THIRD_PARTY_LICENSES", os.X_OK))
            ver = subprocess.run([str(prefix / "bin" / "xiryu"), "--version"], env=env, cwd=td_path,
                                 capture_output=True, text=True)
            self.assertEqual(ver.stdout.strip(), "xiryu 0.12.0", ver.stdout + ver.stderr)

            # Tampered archive -> fail closed, nothing installed.
            wipe()
            digest = build(members)
            write_sums(digest)
            raw = bytearray(s_path.read_bytes())
            raw[-1] ^= 0xFF
            s_path.write_bytes(bytes(raw))
            bad = install()
            self.assertNotEqual(bad.returncode, 0, bad.stdout + bad.stderr)
            self.assertIn("SHA-256", bad.stderr)
            self.assertFalse((f_out / "xiryu").exists())
            self.assertFalse((k_out / "cadical").exists())

            # Unexpected member (valid SHA-256) -> fail closed.
            wipe()
            evil = stage / "evil"
            evil.write_text("#!/bin/sh\necho evil\n", encoding="utf-8")
            write_sums(build(members, {"evil": evil}))
            bad = install()
            self.assertNotEqual(bad.returncode, 0, bad.stdout + bad.stderr)
            self.assertIn("unexpected archive member", bad.stderr)
            self.assertFalse((f_out / "xiryu").exists())

            # Missing bundled cadical -> incomplete archive, fail closed (no silent legacy fallback).
            wipe()
            write_sums(build([m for m in members if m != "cadical"]))
            bad = install()
            self.assertNotEqual(bad.returncode, 0, bad.stdout + bad.stderr)
            self.assertIn("incomplete binary archive", bad.stderr)
            self.assertFalse((k_out / "xiryu-kernel").exists())

    @unittest.skipIf(_host_platform() is None or shutil.which("curl") is None or shutil.which("git") is None,
                     "host platform mapping, curl or git unavailable")
    def test_remote_install_from_the_archive_without_a_clone(self) -> None:
        """install.sh outside a checkout: the archive's share/xiryu replaces the clone. A clone from an
        earlier install is replaced, except that added domains stay and edited files stop the install."""
        with tempfile.TemporaryDirectory(prefix="xiryu remote ") as td:
            root = Path(td).resolve()
            script = root / "dl" / "install.sh"
            script.parent.mkdir()
            shutil.copy2(INSTALL_SH, script)
            single = f"xiryu-{_host_platform()}.tar.gz"
            rel_dir = root / "rel"
            rel_dir.mkdir()
            bodies = {
                "xiryu-kernel": "echo 'xiryu-kernel protocol 2'\n",
                "xiryu-tt": "echo 'xiryu-tt protocol 2'\n",
                "xiryu-forge": "echo 'xiryu-forge protocol 9'\n",
                "xiryu": "if [ \"${1:-}\" = --version ]; then echo 'xiryu 0.12.0'; else echo \"$XIRYU_HOME\"; fi\n",
                "cadical": "exit 0\n",
            }
            flat = {n: ("#!/bin/sh\n" + b, 0o755) for n, b in bodies.items()}
            flat.update({"LICENSE": ("l\n", 0o644), "THIRD_PARTY_LICENSES": ("t\n", 0o644)})
            files = {
                "xiryu-forge/delegate.py": "# new\n",
                "domains/sql_migration/translator.py": "# new\n",
                "skills/xiryu/SKILL.md": "new skill\n",
                "examples/poc_rbac/policy.xry": "steps 0\n",
            }
            bundled = {**flat, **{f"share/xiryu/{n}": (t, 0o644) for n, t in files.items()}}

            def publish(members: dict[str, tuple[str, int]], symlink: str | None = None) -> None:
                with tarfile.open(rel_dir / single, "w:gz", format=tarfile.USTAR_FORMAT) as tf:
                    for name, (text, mode) in members.items():
                        info = tarfile.TarInfo(name)
                        info.size, info.mode = len(text.encode()), mode
                        tf.addfile(info, io.BytesIO(text.encode()))
                    if symlink:
                        info = tarfile.TarInfo(symlink)
                        info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
                        tf.addfile(info)
                digest = hashlib.sha256((rel_dir / single).read_bytes()).hexdigest()
                (rel_dir / "SHA256SUMS.txt").write_text(f"{digest}  {single}\n", encoding="utf-8")

            # The repository that older releases still need: the files of a clone, on branch main.
            upstream = root / "upstream"
            git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
            for name, text in {**files, "xiryu-forge/delegate.py": "# old\n", "skills/xiryu/SKILL.md": "old skill\n",
                               ".gitignore": "target/\n"}.items():
                (upstream / name).parent.mkdir(parents=True, exist_ok=True)
                (upstream / name).write_text(text, encoding="utf-8")
            for cmd in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "x"]):
                subprocess.run([*git, *cmd], cwd=upstream, check=True, capture_output=True)

            poison = root / "poison"
            for tool in ("git", "cargo", "python3", "python"):
                _fake = _make_exec(poison / tool)
                _fake.write_text(f"#!/bin/sh\necho 'UNEXPECTED CALL TO {tool}' >&2\nexit 99\n", encoding="utf-8")
            prefix, skill = root / "prefix", root / "skills" / "xiryu"
            home = prefix / "share" / "xiryu"
            base = {k: v for k, v in os.environ.items() if not k.startswith("XIRYU_")}
            base.update(XIRYU_RELEASE_BASE_URL=rel_dir.as_uri(), XIRYU_REPO_URL=upstream.as_uri(),
                        XIRYU_SKILL_DIR=str(skill))

            def install(*args: str, no_git: bool = False) -> subprocess.CompletedProcess:
                env = {**base, "PATH": f"{poison}{os.pathsep}{base['PATH']}"} if no_git else base
                return subprocess.run(["sh", str(script), "--prefix", str(prefix), *args], cwd=root, env=env,
                                      capture_output=True, text=True)

            def wrapper_home() -> str:
                return subprocess.run([str(prefix / "bin/xiryu"), "home"], env=base, capture_output=True,
                                      text=True, check=True).stdout.strip()

            # 1. A new install needs neither git, cargo nor Python; the skill comes from the archive.
            publish(bundled)
            p = install("--install-skill", no_git=True)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertNotIn("UNEXPECTED CALL", p.stderr)
            self.assertFalse((home / ".git").exists())
            self.assertEqual(wrapper_home(), str(home / "share/xiryu"))
            self.assertEqual((skill / "SKILL.md").read_text(encoding="utf-8"), "new skill\n")
            self.assertTrue(os.access(home / "xiryu", os.X_OK))

            # 2. An update keeps a domain the user added and drops files the release no longer has.
            added = home / "share/xiryu/domains/mine/translator.py"
            added.parent.mkdir()
            added.write_text("# mine\n", encoding="utf-8")
            (home / "share/xiryu/scripts").mkdir()
            p = install(no_git=True)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(added.read_text(encoding="utf-8"), "# mine\n")
            self.assertFalse((home / "share/xiryu/scripts").exists())

            # 3. Members outside share/xiryu, hidden or escaping names and links: refused, install unchanged.
            for bad, link in (("share/xiryu/../../evil", False), ("share/other/evil", False), ("share/xiryu/.hid", False),
                              ("share/xiryu//evil", False), ("share/xiryu/a/../../../evil", False),
                              ("share/xiryu/a/.hid", False), ("share/xiryu/a b", False), ("other/evil", False), ("share/xiryu/evil", True)):
                with self.subTest(member=bad, link=link):
                    publish(bundled if link else {**bundled, bad: ("evil\n", 0o644)}, symlink=bad if link else None)
                    p = install(no_git=True)
                    self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                    self.assertIn("unexpected archive member", p.stderr)
                    self.assertTrue(added.is_file())
            publish({k: v for k, v in bundled.items() if not k.endswith("delegate.py")})
            p = install(no_git=True)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("incomplete binary archive", p.stderr)

            # 4. An archive without share/xiryu (v0.8.1 and earlier) still gets its sources from git.
            publish(flat)
            p = install("--install-skill")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertTrue((home / ".git").is_dir())
            self.assertEqual(wrapper_home(), str(home))
            self.assertEqual((skill / "SKILL.md").read_text(encoding="utf-8"), "old skill\n")
            self.assertTrue((home / "domains/mine/translator.py").is_file())

            # 5. That clone is replaced by the next bundled release, unless it has edited or added files.
            publish(bundled)
            for name in ("skills/xiryu/SKILL.md", "notes.txt"):
                with self.subTest(changed=name):
                    before = (home / name).read_text(encoding="utf-8") if (home / name).exists() else None
                    (home / name).write_text("local\n", encoding="utf-8")
                    p = install()
                    self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                    self.assertIn("edited or added files", p.stderr)
                    self.assertEqual((home / name).read_text(encoding="utf-8"), "local\n")
                    (home / name).unlink() if before is None else (home / name).write_text(before, encoding="utf-8")
            p = install()
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertFalse((home / ".git").exists())
            self.assertTrue(added.is_file())

            # 6. No leftovers next to the install; uninstall removes it, and a foreign directory is refused.
            self.assertEqual([d.name for d in home.parent.iterdir()], ["xiryu"])
            p = install("--uninstall")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertFalse(home.exists())
            (home / "keep").mkdir(parents=True)
            p = install()
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("is not a managed xiryu install", p.stderr)
            self.assertTrue((home / "keep").is_dir())

    def test_failed_native_build_fails_the_install(self) -> None:
        """A failed `cargo build` of xiryu-forge-rs is fatal: no `python3 xiryu-forge/delegate.py` wrapper (Issue #137 P2b)."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            checkout = td_path / "checkout"
            self._prepare_prebuilt_checkout(checkout)
            fake_bin = td_path / "fake_bin"
            fake_bin.mkdir()
            cargo = fake_bin / "cargo"
            # Builds the kernel, fails on xiryu-forge-rs.
            cargo.write_text(
                "#!/bin/sh\ncase \"$(pwd)\" in */xiryu-forge-rs) echo 'error: fake build failure' >&2; exit 101;; esac\n"
                "mkdir -p target/release\nexit 0\n",
                encoding="utf-8",
            )
            os.chmod(cargo, 0o755)
            prefix = td_path / "prefix"
            env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"}
            proc = subprocess.run(
                ["sh", str(checkout / "install.sh"), "--prefix", str(prefix), "--build-from-source"],
                cwd=checkout,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn(
                "[xiryu-install] ERROR: Building the native xiryu binary (xiryu-forge-rs) failed; there is no pure-Python fallback",
                proc.stderr,
            )
            self.assertFalse((prefix / "bin" / "xiryu").exists())

    def test_install_ps1_exists_and_declares_prebuilt_contract(self) -> None:
        ps1 = REPO / "install.ps1"
        self.assertTrue(ps1.is_file())
        text = ps1.read_text(encoding="utf-8")
        self.assertIn("xiryu-windows-x86_64.zip", text)
        self.assertIn("cadical.exe", text)
        self.assertIn("THIRD_PARTY_LICENSES", text)
        # Legacy (<= v0.3.2) split archives remain accepted.
        self.assertIn("xiryu-kernels-windows-x86_64.zip", text)
        self.assertIn("xiryu-forge-windows-x86_64.zip", text)
        self.assertIn("Get-FileHash", text)
        self.assertIn("xiryu.exe", text)
        for path in pr.BUNDLE_PATHS:  # the source build installs what the archive bundles
            self.assertIn('"' + path.replace("/", "\\") + '"', text)


if __name__ == "__main__":
    unittest.main()
