"""Single release archive (Issue #24): packaging/package_release.py, adjacent-`cadical`
discovery (native CLI, `xiryu-forge`, Python runner), and the release workflow contract."""
from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, cadical_path, requires_cadical  # noqa: E402
import runner  # noqa: E402

sys.path.insert(0, str(REPO / "packaging"))
import package_release as pr  # noqa: E402

_EXE = ".exe" if sys.platform == "win32" else ""
RELEASE_YML = REPO / ".github" / "workflows" / "release.yml"
CI_YML = REPO / ".github" / "workflows" / "ci.yml"
BUILD_CADICAL = REPO / "packaging" / "build_cadical.sh"
AQUA_REGISTRY = REPO / "packaging" / "aqua" / "registry.yaml"
HOOKS_YAML = REPO / ".pre-commit-hooks.yaml"


def _fake_bin(path: Path, body: str = "exit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _fake_inputs(root: Path, exe: str = "") -> tuple[Path, Path, Path]:
    kdir, fdir = root / "k", root / "f"
    for name in ("xiryu-kernel", "xiryu-tt"):
        _fake_bin(kdir / f"{name}{exe}")
    for name in ("xiryu", "xiryu-forge"):
        _fake_bin(fdir / f"{name}{exe}")
    cad = _fake_bin(root / "cad" / f"cadical{exe}")
    return kdir, fdir, cad


def _member_bytes(name: str) -> bytes:
    """Archive member content that `verify` accepts: the real notice files and bundle, dummy binaries."""
    if name.startswith(pr.BUNDLE_PREFIX):
        return (REPO / name[len(pr.BUNDLE_PREFIX):]).read_bytes()
    if name == "THIRD_PARTY_LICENSES":
        return pr.THIRD_PARTY_LICENSES.read_bytes()
    if name == "LICENSE":
        return (REPO / "LICENSE").read_bytes()
    return b"x"


def _native(name: str) -> Path:
    crate = "xiryu-kernel" if name in ("xiryu-kernel", "xiryu-tt") else "xiryu-forge-rs"
    for prof in ("release", "debug"):
        p = REPO / crate / "target" / prof / f"{name}{_EXE}"
        if p.is_file() and os.access(p, os.X_OK):
            return p
    raise AssertionError(f"native {name} not built (run `cd {crate} && cargo build --release`)")


class ArchiveLayoutTest(unittest.TestCase):
    def test_names_and_member_sets(self) -> None:
        self.assertEqual(pr.archive_name("linux-x86_64"), "xiryu-linux-x86_64.tar.gz")
        self.assertEqual(pr.archive_name("windows-x86_64"), "xiryu-windows-x86_64.zip")
        self.assertEqual(
            [m for m in pr.expected_members("darwin-aarch64") if not m.startswith("share/xiryu/")],
            sorted(["xiryu", "xiryu-forge", "xiryu-kernel", "xiryu-tt", "cadical", "THIRD_PARTY_LICENSES", "LICENSE"]),
        )
        self.assertIn("cadical.exe", pr.expected_members("windows-x86_64"))
        with self.assertRaises(pr.PackagingError):
            pr.archive_name("plan9-mips")

    def test_bundle_holds_tracked_sources_and_skill_only(self) -> None:
        members = set(pr.expected_members("linux-x86_64"))
        for path in ("xiryu-forge/delegate.py", "domains/sql_migration/translator.py", "scripts/dsfl_source.py",
                     "skills/xiryu/SKILL.md", "examples/poc_rbac/policy.xry"):
            self.assertIn("share/xiryu/" + path, members)
        self.assertFalse([m for m in members if "__pycache__" in m or "/target/" in m])
        stray = REPO / "domains" / "untracked_probe.tmp"
        stray.write_text("x", encoding="utf-8")
        try:
            self.assertEqual(set(pr.expected_members("linux-x86_64")), members)
        finally:
            stray.unlink()

    def test_bundle_has_lf_line_endings_on_every_platform(self) -> None:
        names = [n[len(pr.BUNDLE_PREFIX):] for n in pr.bundle_sources()]
        out = subprocess.run(["git", "check-attr", "-z", "--stdin", "eol"], cwd=REPO, check=True, capture_output=True,
                             input="\0".join(names).encode()).stdout.decode().split("\0")
        self.assertEqual(dict(zip(out[0::3], out[2::3])), dict.fromkeys(names, "lf"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for path in pr.BUNDLE_PATHS:
                file = root / path if "." in path else root / path / "a.md"
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(b"a\n")
            for args in (["init", "-q"], ["-c", "core.autocrlf=false", "add", "."]):
                subprocess.run(["git", *args], cwd=root, check=True)
            with mock.patch.object(pr, "REPO", root):
                self.assertEqual(len(pr.bundle_sources()), len(pr.BUNDLE_PATHS))
                (root / "scripts/a.md").write_bytes(b"a\r\n")
                with self.assertRaisesRegex(pr.PackagingError, "CRLF line endings: scripts/a.md"):
                    pr.bundle_sources()

    def test_verify_rejects_a_changed_or_dropped_bundled_file(self) -> None:
        plat, victim = "linux-x86_64", "share/xiryu/xiryu-forge/delegate.py"
        with tempfile.TemporaryDirectory() as td:
            for content, why in ((b"print('x')\n", "delegate.py differs from"), (None, "missing: .*delegate.py")):
                entries = [(n, content if n == victim else _member_bytes(n),
                            0o755 if n in pr.binary_names(plat) else 0o644, tarfile.REGTYPE)
                           for n in pr.expected_members(plat) if n != victim or content is not None]
                with self.subTest(why=why), self.assertRaisesRegex(pr.PackagingError, why):
                    pr.verify(self._tar(Path(td) / pr.archive_name(plat), entries))

    def test_package_tar_is_exact_executable_and_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kdir, fdir, cad = _fake_inputs(root)
            a1 = pr.package("linux-x86_64", kdir, fdir, cad, root / "o1")
            a2 = pr.package("linux-x86_64", kdir, fdir, cad, root / "o2")
            self.assertEqual(a1.read_bytes(), a2.read_bytes(), "archive must be reproducible")
            self.assertEqual(pr.verify(a1), pr.expected_members("linux-x86_64"))
            with tarfile.open(a1, "r:gz") as tf:
                modes = {m.name: m.mode for m in tf.getmembers()}
            for b in pr.binary_names("linux-x86_64"):
                self.assertEqual(modes[b], 0o755, b)
            self.assertEqual(modes["THIRD_PARTY_LICENSES"], 0o644)

    def test_package_zip_for_windows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kdir, fdir, cad = _fake_inputs(root, ".exe")
            a = pr.package("windows-x86_64", kdir, fdir, cad, root / "o")
            self.assertEqual(a.name, "xiryu-windows-x86_64.zip")
            self.assertEqual(pr.verify(a), pr.expected_members("windows-x86_64"))

    def test_package_refuses_missing_input(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kdir, fdir, cad = _fake_inputs(root)
            (kdir / "xiryu-tt").unlink()
            with self.assertRaisesRegex(pr.PackagingError, "missing input for xiryu-tt"):
                pr.package("linux-x86_64", kdir, fdir, cad, root / "o")

    def test_license_must_match_built_cadical_revision(self) -> None:
        """Fault injection: a CaDiCaL LICENSE that THIRD_PARTY_LICENSES does not quote fails."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kdir, fdir, cad = _fake_inputs(root)
            lic = cad.with_name(cad.name + ".LICENSE")
            lic.write_text("MIT License\n\nCopyright (c) 2099 Somebody Else\n", encoding="utf-8")
            with self.assertRaisesRegex(pr.PackagingError, "verbatim"):
                pr.package("linux-x86_64", kdir, fdir, cad, root / "o")
            text = pr.THIRD_PARTY_LICENSES.read_text(encoding="utf-8")
            start = text.index("MIT License")
            lic.write_text(text[start:], encoding="utf-8")
            pr.package("linux-x86_64", kdir, fdir, cad, root / "o")

    def test_archives_carry_license_files_verbatim(self) -> None:
        """Issue #34: every archive ships THIRD_PARTY_LICENSES and LICENSE byte-for-byte."""
        want = {
            "THIRD_PARTY_LICENSES": pr.THIRD_PARTY_LICENSES.read_bytes(),
            "LICENSE": (REPO / "LICENSE").read_bytes(),
        }
        for name, data in want.items():
            self.assertFalse(b"\r" in data, f"{name} must use LF on every platform")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for plat, exe in (("linux-x86_64", ""), ("windows-x86_64", ".exe")):
                with self.subTest(platform=plat):
                    kdir, fdir, cad = _fake_inputs(root / plat, exe)
                    a = pr.package(plat, kdir, fdir, cad, root / plat / "o")
                    pr.verify(a)
                    if a.suffix == ".zip":
                        with zipfile.ZipFile(a) as zf:
                            got = {n: zf.read(n) for n in want}
                    else:
                        with tarfile.open(a, "r:gz") as tf:
                            got = {n: tf.extractfile(n).read() for n in want}  # type: ignore[union-attr]
                    self.assertEqual(got, want)

    def test_verify_rejects_archive_without_license_files(self) -> None:
        """Fault injection: an archive that drops THIRD_PARTY_LICENSES (or LICENSE) is refused."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for dropped in pr.TEXT_FILES:
                with self.subTest(dropped=dropped, kind="tar"):
                    entries = [
                        (n, b"x", 0o755 if n in pr.binary_names("linux-x86_64") else 0o644, tarfile.REGTYPE)
                        for n in pr.expected_members("linux-x86_64") if n != dropped
                    ]
                    a = self._tar(root / "xiryu-linux-x86_64.tar.gz", entries)
                    with self.assertRaisesRegex(pr.PackagingError, rf"missing: \['{dropped}'\]"):
                        pr.verify(a)
                with self.subTest(dropped=dropped, kind="zip"):
                    z = root / "xiryu-windows-x86_64.zip"
                    with zipfile.ZipFile(z, "w") as zf:
                        for n in pr.expected_members("windows-x86_64"):
                            if n != dropped:
                                zf.writestr(n, "x")
                    with self.assertRaisesRegex(pr.PackagingError, rf"missing: \['{dropped}'\]"):
                        pr.verify(z)

    def test_package_refuses_licenses_without_a_linked_component(self) -> None:
        """Fault injection: THIRD_PARTY_LICENSES must keep a section for every bundled or
        statically linked component (pr.LICENSE_COMPONENTS)."""
        text = pr.THIRD_PARTY_LICENSES.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kdir, fdir, cad = _fake_inputs(root)
            for component in pr.LICENSE_COMPONENTS:
                with self.subTest(component=component):
                    lines = text.split("\n")
                    kept = [l for l in lines if l.split("  (")[0].strip() != component]
                    self.assertEqual(len(kept), len(lines) - 1, f"exactly one heading for {component!r}")
                    broken = root / "THIRD_PARTY_LICENSES"
                    broken.write_text("\n".join(kept), encoding="utf-8")
                    with mock.patch.object(pr, "THIRD_PARTY_LICENSES", broken):
                        with self.assertRaisesRegex(pr.PackagingError, f"no section for: {re.escape(component)}$"):
                            pr.package("linux-x86_64", kdir, fdir, cad, root / "o")

    def _package_with_licenses(self, root: Path, text: str) -> None:
        kdir, fdir, cad = _fake_inputs(root)
        broken = root / "THIRD_PARTY_LICENSES"
        broken.write_text(text, encoding="utf-8")
        with mock.patch.object(pr, "THIRD_PARTY_LICENSES", broken):
            pr.package("linux-x86_64", kdir, fdir, cad, root / "o")

    def test_package_refuses_a_section_without_its_license_text(self) -> None:
        """Fault injection: keep every heading but drop a section's body (license text)."""
        text = pr.THIRD_PARTY_LICENSES.read_text(encoding="utf-8")
        lines = text.split("\n")
        heads = [i for i, l in enumerate(lines) if l.split("  (")[0].strip() in pr.LICENSE_COMPONENTS]
        self.assertEqual(len(heads), len(pr.LICENSE_COMPONENTS))
        for k, i in enumerate(heads):
            name = lines[i].split("  (")[0].strip()
            end = heads[k + 1] if k + 1 < len(heads) else len(lines)
            with self.subTest(component=name), tempfile.TemporaryDirectory() as td:
                stub = lines[:i + 1] + ["", "License:  (text removed)", ""] + lines[end:]
                with self.assertRaisesRegex(pr.PackagingError, f"section {re.escape(repr(name))} has no license text"):
                    self._package_with_licenses(Path(td), "\n".join(stub))

    def test_package_refuses_a_crate_entry_without_its_license_text(self) -> None:
        text = pr.THIRD_PARTY_LICENSES.read_text(encoding="utf-8")
        m = re.search(r"(?ms)^(=== gimli .*?\n)(.*?)(?=^=== )", text)
        assert m is not None
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(pr.PackagingError, "entry '=== gimli .* has no license text"):
                self._package_with_licenses(Path(td), text.replace(m.group(0), m.group(1) + "\n(removed)\n\n"))

    def test_package_refuses_a_missing_license_text_marker(self) -> None:
        """Fail closed: a [LICENSE-TEXT-MISSING] marker anywhere blocks packaging."""
        text = pr.THIRD_PARTY_LICENSES.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(pr.PackagingError, re.escape(pr.LICENSE_TEXT_MISSING)):
                self._package_with_licenses(Path(td), text + f"\n{pr.LICENSE_TEXT_MISSING} musl COPYRIGHT\n")

    def test_verify_rejects_archived_license_files_that_differ(self) -> None:
        """Fault injection: an archive whose notice files are empty or edited is refused."""
        plat = "linux-x86_64"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in pr.TEXT_FILES:
                for content in (b"", _member_bytes(name)[: len(_member_bytes(name)) // 2]):
                    with self.subTest(member=name, size=len(content)):
                        entries = [
                            (n, content if n == name else _member_bytes(n),
                             0o755 if n in pr.binary_names(plat) else 0o644, tarfile.REGTYPE)
                            for n in pr.expected_members(plat)
                        ]
                        a = self._tar(root / "xiryu-linux-x86_64.tar.gz", entries)
                        with self.assertRaisesRegex(pr.PackagingError, f"{name} differs from"):
                            pr.verify(a)
            z = root / "xiryu-windows-x86_64.zip"
            with zipfile.ZipFile(z, "w") as zf:
                for n in pr.expected_members("windows-x86_64"):
                    zf.writestr(n, b"" if n == "THIRD_PARTY_LICENSES" else _member_bytes(n))
            with self.assertRaisesRegex(pr.PackagingError, "THIRD_PARTY_LICENSES differs from"):
                pr.verify(z)

    def test_package_refuses_rust_binary_with_unlisted_crate(self) -> None:
        """Fault injection: a Rust binary that embeds an unlisted crate path is not packaged."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kdir, fdir, cad = _fake_inputs(root)
            with open(kdir / "xiryu-tt", "ab") as fh:
                fh.write(b"# /rust/deps/gimli-0.34.0/src/lib.rs /rust/deps/evil-1.0.0/src/lib.rs\n")
            with self.assertRaisesRegex(pr.PackagingError, "xiryu-tt: crate 'evil' is not in THIRD_PARTY_LICENSES"):
                pr.package("linux-x86_64", kdir, fdir, cad, root / "o")

    def _tar(self, path: Path, entries: list[tuple[str, bytes, int, bytes]]) -> Path:
        with tarfile.open(path, "w:gz") as tf:
            for name, data, mode, kind in entries:
                info = tarfile.TarInfo(name)
                info.mode = mode
                info.type = kind
                if kind == tarfile.SYMTYPE:
                    info.linkname = "/bin/sh"
                    tf.addfile(info)
                elif kind == tarfile.DIRTYPE:
                    tf.addfile(info)
                else:
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
        return path

    def test_verify_rejects_extra_missing_symlink_dir_and_nonexec(self) -> None:
        good = [(n, _member_bytes(n), 0o755 if n in pr.binary_names("linux-x86_64") else 0o644, tarfile.REGTYPE)
                for n in pr.expected_members("linux-x86_64")]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            name = root / "xiryu-linux-x86_64.tar.gz"
            self.assertEqual(pr.verify(self._tar(name, good)), pr.expected_members("linux-x86_64"))
            cases = {
                "unexpected": good + [("evil", b"x", 0o755, tarfile.REGTYPE)],
                "missing": [e for e in good if e[0] != "cadical"],
                "non-regular": good[:-1] + [(good[-1][0], b"", 0o755, tarfile.SYMTYPE)],
                "non-regular member: bin": good + [("bin", b"", 0o755, tarfile.DIRTYPE)],
                "not executable": [(n, d, 0o644, k) for n, d, _m, k in good],
                "unexpected archive member": good + [("../x", b"x", 0o755, tarfile.REGTYPE)],
            }
            for why, entries in cases.items():
                with self.subTest(why=why):
                    with self.assertRaisesRegex(pr.PackagingError, why):
                        pr.verify(self._tar(name, entries))

    def test_verify_rejects_zip_with_subdirectory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            a = Path(td) / "xiryu-windows-x86_64.zip"
            with zipfile.ZipFile(a, "w") as zf:
                for n in pr.expected_members("windows-x86_64"):
                    zf.writestr(n, "x")
                zf.writestr("sub/cadical.exe", "x")
            with self.assertRaises(pr.PackagingError):
                pr.verify(a)

    def test_sums_cover_only_release_archives(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "xiryu-linux-x86_64.tar.gz").write_bytes(b"a")
            (d / "xiryu-windows-x86_64.zip").write_bytes(b"b")
            (d / "notes.txt").write_bytes(b"c")
            out = pr.write_sums(d)
            want = (
                f"{hashlib.sha256(b'a').hexdigest()}  xiryu-linux-x86_64.tar.gz\n"
                f"{hashlib.sha256(b'b').hexdigest()}  xiryu-windows-x86_64.zip\n"
            )
            self.assertEqual(out.read_text(encoding="utf-8"), want)


@unittest.skipIf(sys.platform == "win32", "POSIX shell fakes")
class SiblingCadicalDiscoveryTest(unittest.TestCase):
    def test_python_runner_prefers_env_then_sibling_then_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kernel = _fake_bin(root / "bin" / "xiryu-kernel")
            sib = _fake_bin(root / "bin" / "cadical")
            on_path = _fake_bin(root / "path" / "cadical")
            env = {k: v for k, v in os.environ.items() if k != "XIRYU_CADICAL"}
            env["PATH"] = str(root / "path")
            with mock.patch.object(runner, "KERNEL_BIN", kernel), mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(runner.find_cadical(), str(sib))
                with mock.patch.dict(os.environ, {"XIRYU_CADICAL": str(on_path)}):
                    self.assertEqual(runner.find_cadical(), str(on_path))
                os.chmod(sib, 0o644)  # not executable -> ignored, PATH wins
                self.assertEqual(runner.find_cadical(), str(on_path))
                sib.unlink()
                self.assertEqual(runner.find_cadical(), str(on_path))
                on_path.unlink()
                with self.assertRaises(runner.ToolNotFoundError):
                    runner.find_cadical()

    def test_native_prefers_home_then_bundle_then_ancestor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shutil.copy2(_native("xiryu"), _fake_bin(root / "bin" / "xiryu"))
            homes = {"home": root / "home", "bundle": root / "bin/share/xiryu", "ancestor": root}
            for name, h in homes.items():
                (h / "xiryu-forge").mkdir(parents=True, exist_ok=True)
                (h / "xiryu-forge/delegate.py").write_text(f"print({name!r})\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith("XIRYU_")}
            env["XIRYU_PYTHON"] = sys.executable

            def used(extra: dict[str, str]) -> str:
                return subprocess.run([str(root / "bin/xiryu"), "trace", "refine", "--concurrent", "a", "b", "c"], env={**env, **extra}, cwd=root,
                                      capture_output=True, text=True, timeout=60).stdout.strip()

            self.assertEqual(used({"XIRYU_HOME": str(homes["home"])}), "home")
            self.assertEqual(used({}), "bundle")
            shutil.rmtree(root / "bin/share")
            self.assertEqual(used({}), "ancestor")

    def test_native_delegation_hands_sibling_cadical_to_python(self) -> None:
        """`xiryu trace` delegates to Python; the bundled solver next to the native binary
        must reach the Python runner via XIRYU_CADICAL unless the user set one."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bindir = root / "bin"
            bindir.mkdir()
            shutil.copy2(_native("xiryu"), bindir / "xiryu")
            sib = _fake_bin(bindir / "cadical")
            marker = root / "seen"
            fake_py = _fake_bin(
                root / "py" / "python3",
                'if [ "$1" = "-c" ]; then exit 0; fi\n'
                'printf "%s" "${XIRYU_CADICAL:-<unset>}" > "$MARKER"\nexit 0\n',
            )
            env = {k: v for k, v in os.environ.items() if not k.startswith("XIRYU_")}
            env.update({"XIRYU_HOME": str(REPO), "XIRYU_PYTHON": str(fake_py), "MARKER": str(marker)})
            p = subprocess.run([str(bindir / "xiryu"), "trace", "refine", "--concurrent", "a", "b", "c"], env=env, cwd=root,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(Path(marker.read_text()).resolve(), sib.resolve())

            env["XIRYU_CADICAL"] = "/explicit/cadical"
            subprocess.run([str(bindir / "xiryu"), "trace", "refine", "--concurrent", "a", "b", "c"], env=env, cwd=root,
                           capture_output=True, text=True, timeout=60)
            self.assertEqual(marker.read_text(), "/explicit/cadical")

            sib.unlink()
            env.pop("XIRYU_CADICAL")
            subprocess.run([str(bindir / "xiryu"), "trace", "refine", "--concurrent", "a", "b", "c"], env=env, cwd=root,
                           capture_output=True, text=True, timeout=60)
            self.assertEqual(marker.read_text(), "<unset>")


@requires_cadical
class RealArchiveSmokeTest(unittest.TestCase):
    """Package the locally built binaries with the host CaDiCaL and run the release smoke:
    verified with only the archive's files, VIOLATION from a SAT model, and exit 2 once the
    bundled solver is removed (proving the adjacent `cadical` is what was used)."""

    def test_package_and_smoke_with_bundled_solver_only(self) -> None:
        plat = {
            ("linux", "x86_64"): "linux-x86_64",
            ("linux", "aarch64"): "linux-aarch64",
            ("darwin", "arm64"): "darwin-aarch64",
            ("win32", "AMD64"): "windows-x86_64",
        }.get((sys.platform, os.uname().machine if hasattr(os, "uname") else "AMD64"))
        if plat is None:
            self.skipTest("no release platform for this host")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kdir, fdir = root / "k", root / "f"
            kdir.mkdir()
            fdir.mkdir()
            for n in ("xiryu-kernel", "xiryu-tt"):
                shutil.copy2(_native(n), kdir / f"{n}{_EXE}")
            for n in ("xiryu", "xiryu-forge"):
                shutil.copy2(_native(n), fdir / f"{n}{_EXE}")
            cad = root / "cad" / f"cadical{_EXE}"
            cad.parent.mkdir()
            shutil.copy2(cadical_path(), cad)
            archive = pr.package(plat, kdir, fdir, cad, root / "out")
            pr.verify(archive)
            pr.smoke(archive, REPO / "examples")


class ReleaseWorkflowContractTest(unittest.TestCase):
    def test_release_yml_builds_verifies_and_publishes_single_archives(self) -> None:
        text = RELEASE_YML.read_text(encoding="utf-8")
        self.assertEqual(set(pr.PLATFORMS), {"linux-x86_64", "linux-aarch64", "darwin-aarch64", "windows-x86_64"})
        self.assertCountEqual(re.findall(r"- platform: (\S+)", text), pr.PLATFORMS)
        self.assertIn('wc -l)" -eq 4', text)
        self.assertIn('test "$(lipo -archs dist/cadical/cadical)" = arm64', text)
        self.assertNotIn("-arch x86_64", BUILD_CADICAL.read_text(encoding="utf-8"))
        for step in ("package_release.py package", "package_release.py verify", "package_release.py smoke"):
            self.assertIn(step, text)
        self.assertIn("build_cadical.sh linux", text)
        self.assertIn("build_cadical.sh darwin", text)
        self.assertIn("build_cadical.sh windows", text)
        self.assertIn("sha256sum xiryu-*.tar.gz xiryu-*.zip > SHA256SUMS.txt", text)
        self.assertNotIn("xiryu-kernels-", text, "legacy split archives must no longer be produced")
        # Check the trigger even without PyYAML. A push without a tag must never start this matrix.
        self.assertIn('\non:\n  push:\n    tags:\n      - "v*"\n  workflow_dispatch:', text)
        self.assertNotIn("pull_request", text)
        self.assertIn(
            "if: (github.event_name == 'push' && startsWith(github.ref, 'refs/tags/'))"
            " || (github.event_name == 'workflow_dispatch' && (inputs.tag != '' || github.ref_type == 'tag'))",
            text,
        )
        try:
            import yaml  # type: ignore
        except ImportError:
            return
        doc = yaml.safe_load(text)
        triggers = doc.get("on", doc.get(True))  # YAML 1.1 treats "on" as a boolean.
        self.assertEqual(set(triggers), {"push", "workflow_dispatch"})
        self.assertEqual(triggers["push"], {"tags": ["v*"]})
        self.assertEqual({j for j in doc["jobs"]}, {"build", "release"})
        names = [s.get("name", "") for s in doc["jobs"]["build"]["steps"]]
        self.assertLess(names.index("Package single release archive"),
                        names.index("Upload platform archive"))

    def test_cadical_pin_is_consistent(self) -> None:
        pins = set(re.findall(r"\b[0-9a-f]{40}\b", BUILD_CADICAL.read_text(encoding="utf-8")))
        self.assertEqual(pins, {pr.CADICAL_SHA})
        self.assertIn(pr.CADICAL_SHA, pr.THIRD_PARTY_LICENSES.read_text(encoding="utf-8"))
        ci_pins = set(re.findall(r"cadical\.git ([0-9a-f]{40})", CI_YML.read_text(encoding="utf-8")))
        self.assertEqual(ci_pins, {pr.CADICAL_SHA})

    def test_third_party_licenses_carry_mit_text(self) -> None:
        text = pr.THIRD_PARTY_LICENSES.read_text(encoding="utf-8")
        self.assertIn("MIT License", text)
        self.assertIn("Armin Biere", text)
        self.assertIn("THE SOFTWARE IS PROVIDED \"AS IS\"", text)

    def test_built_binaries_pass_the_license_audit(self) -> None:
        """The locally built Rust binaries embed std / crates.io source paths, and every one of
        them is covered by THIRD_PARTY_LICENSES (what `package` enforces on release builds)."""
        bins = [_native(n) for n in ("xiryu", "xiryu-forge", "xiryu-kernel", "xiryu-tt")]
        for b in bins:
            crates, library, bad = pr.embedded_rust_sources(b.read_bytes())
            with self.subTest(binary=b.name):
                self.assertIn("std", library, "no /rustc/<sha>/library/std path found; parser out of date?")
                self.assertTrue(crates, "no crates.io source path found; parser out of date?")
                self.assertEqual(bad, set())
        pr.audit_rust_binaries(bins, pr.THIRD_PARTY_LICENSES.read_text(encoding="utf-8"))

    def test_cargo_locks_have_zero_external_dependencies(self) -> None:
        """THIRD_PARTY_LICENSES states xiryu's own crates have no crates.io dependencies."""
        expected = {
            "xiryu-kernel/Cargo.lock": {"xiryu-kernel"},
            "xiryu-forge-rs/Cargo.lock": {
                "xiryu-decl-ir",
                "xiryu-decl-semantics",
                "xiryu-decl-xry",
                "xiryu-forge-rs",
            },
        }
        for rel, want_pkgs in expected.items():
            text = (REPO / rel).read_text(encoding="utf-8")
            pkgs = set(re.findall(r'(?m)^name = "([^"]+)"$', text))
            with self.subTest(lockfile=rel):
                self.assertEqual(pkgs, want_pkgs)
                self.assertNotIn("source = ", text)


class AquaRegistryContractTest(unittest.TestCase):
    """Issue #34: keep packaging/aqua/registry.yaml aligned with packaging/package_release.py."""

    def test_aqua_registry_matches_release_archives(self) -> None:
        self.assertTrue(AQUA_REGISTRY.is_file())
        text = AQUA_REGISTRY.read_text(encoding="utf-8")
        try:
            import yaml  # type: ignore
        except ImportError:
            for needle in (
                "repo_owner: CAPHTECH",
                "repo_name: xiryu",
                'version_constraint: semver(">= 0.3.3")',
                "asset: xiryu-{{.OS}}-{{.Arch}}.{{.Format}}",
                "asset: SHA256SUMS.txt",
                "algorithm: sha256",
            ):
                self.assertIn(needle, text)
            return
        doc = yaml.safe_load(text)
        self.assertIsInstance(doc, dict)
        pkgs = doc.get("packages")
        self.assertIsInstance(pkgs, list)
        self.assertEqual(len(pkgs), 1)
        pkg = pkgs[0]
        self.assertEqual(pkg["type"], "github_release")
        self.assertEqual(pkg["repo_owner"], "CAPHTECH")
        self.assertEqual(pkg["repo_name"], "xiryu")
        self.assertEqual(pkg["version_constraint"], 'semver(">= 0.3.3")')
        self.assertEqual(pkg["checksum"], {"type": "github_release", "asset": "SHA256SUMS.txt", "algorithm": "sha256"})
        # `cadical` is intentionally omitted from `files` so aqua does not expose it on PATH;
        # `xiryu` locates the sibling `cadical` inside the package directory.
        files = [f["name"] for f in pkg["files"]]
        self.assertEqual(files, [b for b in pr.BINARIES if b != "cadical"])
        self.assertNotIn("cadical", files)
        # Supported environments match release.yml (no Intel macOS).
        self.assertEqual(set(pkg["supported_envs"]), {"darwin/arm64", "linux", "windows/amd64"})
        # Asset rendering for every supported GOOS/GOARCH matches package_release.archive_name.
        repl = pkg.get("replacements", {})
        fmt_override = {o["goos"]: o["format"] for o in pkg.get("overrides", []) if "goos" in o and "format" in o}
        env_to_platform = {
            ("linux", "amd64"): "linux-x86_64",
            ("linux", "arm64"): "linux-aarch64",
            ("darwin", "arm64"): "darwin-aarch64",
            ("windows", "amd64"): "windows-x86_64",
        }
        self.assertEqual(set(env_to_platform.values()), set(pr.PLATFORMS))
        for (goos, goarch), plat in env_to_platform.items():
            os_s = repl.get(goos, goos)
            arch_s = repl.get(goarch, goarch)
            fmt = fmt_override.get(goos, pkg["format"])
            rendered = (
                pkg["asset"]
                .replace("{{.OS}}", os_s)
                .replace("{{.Arch}}", arch_s)
                .replace("{{.Format}}", fmt)
            )
            self.assertEqual(rendered, pr.archive_name(plat), plat)
        # Pre-v0.3.3 split archives must remain marked no_asset.
        overrides = pkg.get("version_overrides", [])
        self.assertTrue(any(o.get("version_constraint") == "true" and o.get("no_asset") is True for o in overrides))


class EmbeddedRustSourceParserTest(unittest.TestCase):
    SHA = "20ddd01716a87c0fcf06ae4752d85a4abc15bcdf"

    def _scan(self, *paths: str) -> tuple[set[str], set[str], set[str]]:
        # Rust string data is not NUL-terminated: paths sit next to unrelated bytes.
        return pr.embedded_rust_sources(b"\x00junk".join(p.encode() for p in paths) + b"tail")

    def test_path_forms(self) -> None:
        cases = {
            "remapped deps": ("/rust/deps/gimli-0.34.0/src/read/mod.rs", "gimli"),
            "remapped registry": ("/cargo/registry/25cdd57fae9f0462/addr2line-0.27.1/src/lib.rs", "addr2line"),
            "plain registry (linux)": (
                "/home/u/.cargo/registry/src/index.crates.io-1949cf8c6b5b557f/miniz_oxide-0.9.1/src/inflate/core.rs",
                "miniz_oxide"),
            "plain registry (windows)": (
                "C:\\Users\\u\\.cargo\\registry\\src\\index.crates.io-1949cf8c6b5b557f\\memchr-2.8.3\\src\\lib.rs",
                "memchr"),
            "remapped deps, windows tail": ("/rust/deps\\rustc-demangle-0.1.28\\src\\v0.rs", "rustc-demangle"),
            "pre-release version": ("/rust/deps/wasip2-1.0.4+wasi-0.2.12/src/lib.rs", "wasip2"),
            "dir name glued to the next string": ("/rust/deps/cfg-if-1.0.4clang", "cfg-if"),
        }
        for why, (path, crate) in cases.items():
            with self.subTest(why=why):
                self.assertEqual(self._scan(path), ({crate}, set(), set()))

    def test_library_paths(self) -> None:
        crates, library, bad = self._scan(
            f"/rustc/{self.SHA}/library/core/src/fmt/mod.rs",
            f"/rustc/{self.SHA}/library/std/src/../../backtrace/src/symbolize/gimli.rs",
            f"/rustc/{self.SHA}\\library\\alloc\\src\\vec\\mod.rs",
        )
        self.assertEqual((crates, library, bad), (set(), {"core", "std", "backtrace", "alloc"}, set()))

    def test_unparseable_paths_are_reported(self) -> None:
        for path in ("/rust/deps/notacrate/src/lib.rs", "/rust/deps/", "/cargo/registry/abc/x-1/src/a.rs"):
            with self.subTest(path=path):
                self.assertNotEqual(self._scan(path)[2], set())

    def test_audit_fails_on_unknown_mixed_with_known(self) -> None:
        text = pr.THIRD_PARTY_LICENSES.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as td:
            b = Path(td) / "xiryu"
            ok = [f"/rustc/{self.SHA}/library/std/src/lib.rs", "/rust/deps/gimli-0.34.0/src/lib.rs"]
            b.write_bytes(b"\x00".join(p.encode() for p in ok))
            pr.audit_rust_binaries([b], text)
            for extra, why in (
                ("C:\\x\\.cargo\\registry\\src\\index.crates.io-1\\evil-1.0.0\\src\\lib.rs", "crate 'evil'"),
                (f"/rustc/{self.SHA}/library/windows-sys/src/lib.rs", "library/windows-sys is not covered"),
                ("/rust/deps/???/src/lib.rs", "unparseable"),
            ):
                with self.subTest(extra=extra):
                    b.write_bytes(b"\x00".join(p.encode() for p in ok + [extra]))
                    with self.assertRaisesRegex(pr.PackagingError, why):
                        pr.audit_rust_binaries([b], text)


class PreCommitHooksTest(unittest.TestCase):
    def test_hooks_manifest(self) -> None:
        self.assertTrue(HOOKS_YAML.is_file())
        try:
            import yaml  # type: ignore
        except ImportError:
            self.assertIn("id: xiryu-check", HOOKS_YAML.read_text(encoding="utf-8"))
            return
        hooks = yaml.safe_load(HOOKS_YAML.read_text(encoding="utf-8"))
        by_id = {h["id"]: h for h in hooks}
        self.assertIn("xiryu-check", by_id)
        for h in hooks:
            for key in ("id", "name", "entry", "language"):
                self.assertIn(key, h, h)
            self.assertTrue(h["entry"].startswith("xiryu "), h)
            re.compile(h.get("files", ""))
        self.assertEqual(by_id["xiryu-check"]["language"], "system")
        self.assertTrue(re.search(by_id["xiryu-check"]["files"], "specs/policy.xry"))
        self.assertFalse(re.search(by_id["xiryu-check"]["files"], "README.md"))
        # Filenames are appended after the entry; it must end option parsing so a staged file
        # named like a flag (`--help=x.xry`) is checked instead of short-circuiting with exit 0.
        self.assertTrue(by_id["xiryu-check"]["entry"].split()[-1] == "--", by_id["xiryu-check"]["entry"])

    @requires_cadical
    def test_flag_shaped_filename_cannot_bypass_the_hook(self) -> None:
        entry = ["xiryu", "check", "--"]
        if not HOOKS_YAML.read_text(encoding="utf-8").count("entry: " + " ".join(entry) + "\n"):
            self.fail("hook entry is not `xiryu check --`")
        violating = "mode bmc\nsteps 2\nvar a\ninit not a\naction go: true => next.a\nforbid a\n"
        verified = "mode bmc\nsteps 2\nvar a\ninit not a\naction stay: true => next.a == a\nforbid a\n"
        xiryu = _native("xiryu")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "--help=bad.xry").write_text(violating, encoding="utf-8")
            (root / "-v.xry").write_text(violating, encoding="utf-8")
            (root / "ok.xry").write_text(verified, encoding="utf-8")
            for files, want in ((["--help=bad.xry"], 1), (["ok.xry", "-v.xry"], 1), (["ok.xry"], 0)):
                with self.subTest(files=files):
                    p = subprocess.run([str(xiryu), *entry[1:], *files], cwd=root, capture_output=True, text=True, timeout=120)
                    self.assertEqual(p.returncode, want, p.stdout + p.stderr)
                    self.assertNotIn("usage:", p.stdout)


if __name__ == "__main__":
    unittest.main()
