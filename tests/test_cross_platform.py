"""Cross-platform (Windows & POSIX) portability unit tests."""
from __future__ import annotations

import ast
import os
import re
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

from helpers import REPO, requires_tt, run_xiryu

import domain_engine
import runner
import rust_bridge


class CrossPlatformUnitTest(unittest.TestCase):
    def test_rmtree_force_clears_readonly_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent_dir = Path(tmp) / "parent_outer"
            parent_dir.mkdir()
            if sys.platform != "win32":
                parent_dir.chmod(0o755)
                domain_engine._rmtree_force(parent_dir / "does_not_exist")
                self.assertEqual(stat.S_IMODE(parent_dir.stat().st_mode), 0o755)

            target = parent_dir / "ro_tree"
            sub = target / "nested"
            sub.mkdir(parents=True)
            ro_file = sub / "proof.xrytt"
            ro_file.write_text("; read-only\n", encoding="utf-8")
            ro_file.chmod(0o444)
            sub.chmod(0o555)
            try:
                domain_engine._rmtree_force(target)
                self.assertFalse(target.exists())
                if sys.platform != "win32":
                    self.assertEqual(stat.S_IMODE(parent_dir.stat().st_mode), 0o755)
            finally:
                if sub.exists():
                    sub.chmod(0o700)
                if ro_file.exists():
                    ro_file.chmod(0o600)

    def test_kill_fallbacks_without_killpg_or_sigkill(self) -> None:
        fake_proc = mock.MagicMock()
        fake_proc.pid = 424242

        with mock.patch.object(rust_bridge, "_HAS_KILLPG", False):
            with mock.patch.object(rust_bridge.sys, "platform", "linux"):
                rust_bridge._kill_proc_group(fake_proc)
        fake_proc.kill.assert_called_once()

        fake_proc2 = mock.MagicMock()
        fake_proc2.pid = 424242
        with mock.patch.object(domain_engine.os, "killpg", None, create=True):
            with mock.patch.object(domain_engine.sys, "platform", "linux"):
                domain_engine._kill_pid_or_proc(424242, fake_proc2)
        fake_proc2.kill.assert_called_once()

        # Windows path must invoke `<SystemRoot>\System32\taskkill.exe /F /T /PID <pid>`
        fake_win_proc = mock.MagicMock()
        fake_win_proc.pid = 778899
        with mock.patch.dict(os.environ, {"SystemRoot": r"C:\Windows"}, clear=False):
            with mock.patch.object(rust_bridge, "_HAS_KILLPG", False):
                with mock.patch.object(rust_bridge.sys, "platform", "win32"):
                    with mock.patch.object(rust_bridge.subprocess, "run") as m_run:
                        rust_bridge._kill_proc_group(fake_win_proc)
        m_run.assert_called_once()
        self.assertEqual(
            m_run.call_args[0][0],
            [r"C:\Windows\System32\taskkill.exe", "/F", "/T", "/PID", "778899"],
        )

        # Untrusted relative SystemRoot must fall back to C:\Windows\System32\taskkill.exe
        fake_win_proc_rel = mock.MagicMock()
        fake_win_proc_rel.pid = 112233
        with mock.patch.dict(os.environ, {"SystemRoot": "relative_dir", "WINDIR": "relative_dir"}, clear=False):
            with mock.patch.object(rust_bridge, "_HAS_KILLPG", False):
                with mock.patch.object(rust_bridge.sys, "platform", "win32"):
                    with mock.patch.object(rust_bridge.subprocess, "run") as m_run_rel:
                        rust_bridge._kill_proc_group(fake_win_proc_rel)
        m_run_rel.assert_called_once()
        self.assertEqual(
            m_run_rel.call_args[0][0],
            [r"C:\Windows\System32\taskkill.exe", "/F", "/T", "/PID", "112233"],
        )

        fake_win_proc2 = mock.MagicMock()
        fake_win_proc2.pid = 889900
        with mock.patch.dict(os.environ, {"SystemRoot": r"C:\Windows"}, clear=False):
            with mock.patch.object(domain_engine.os, "killpg", None, create=True):
                with mock.patch.object(domain_engine.sys, "platform", "win32"):
                    with mock.patch.object(domain_engine.subprocess, "run") as m_run2:
                        domain_engine._kill_pid_or_proc(889900, fake_win_proc2)
        m_run2.assert_called_once()
        self.assertEqual(
            m_run2.call_args[0][0],
            [r"C:\Windows\System32\taskkill.exe", "/F", "/T", "/PID", "889900"],
        )

    def test_gate_fingerprint_for_dyld_cache_and_disk_libraries(self) -> None:
        import ctypes

        def give_uuid(buf):
            buf[0] = version
            return True

        with tempfile.TemporaryDirectory() as td:
            binary = Path(td) / "gate-tool"
            binary.write_bytes(b"\xcf\xfa\xed\xfe")
            system_path = "/usr/lib/libXiryuTest.dylib"
            otool = mock.Mock(returncode=0, stdout=f"tool:\n  {system_path} (compatibility version 1.0.0)\n")
            dyld = mock.Mock()
            dyld._dyld_shared_cache_contains_path.return_value = True
            dyld._dyld_get_shared_cache_uuid.side_effect = give_uuid

            def fingerprint():
                return domain_engine._compute_gate_fingerprint("sample", {}, 75, 25, 1, str(binary), str(binary))

            with mock.patch.object(sys, "platform", "darwin"), mock.patch.object(sys, "executable", str(binary)), \
                 mock.patch.object(rust_bridge, "active_forge_bin", return_value=None), \
                 mock.patch.object(os, "uname", return_value=mock.Mock(machine="arm64"), create=True), \
                 mock.patch.object(domain_engine.subprocess, "run", return_value=otool) as inspect, \
                 mock.patch.object(ctypes, "CDLL", return_value=dyld) as load:
                version = 1
                initial, why = fingerprint()
                self.assertIsNotNone(initial, why)
                self.assertEqual(inspect.call_args.args[0][:4], ["otool", "-arch", "arm64", "-L"])
                self.assertEqual(fingerprint(), (initial, ""))
                dyld._dyld_shared_cache_contains_path.assert_called_with(os.fsencode(system_path))
                version = 2
                changed, why = fingerprint()
                self.assertIsNotNone(changed, why)
                self.assertNotEqual(initial, changed)
                version = 0
                self.assertIsNone(fingerprint()[0])
                version = 1
                dyld._dyld_shared_cache_contains_path.return_value = False
                self.assertIsNone(fingerprint()[0])
                load.return_value = object()  # APIs unavailable
                self.assertIsNone(fingerprint()[0])
                otool.stdout = "tool:\n"
                self.assertIsNone(fingerprint()[0])
                otool.stdout = "tool:\n  @rpath/unresolved.dylib (compatibility version 1.0.0)\n"
                self.assertIsNone(fingerprint()[0])
                if os.name == "posix":
                    lib = Path(td) / "on disk.dylib"
                    otool.stdout = "tool:\n  @executable_path/on disk.dylib (compatibility version 1.0.0)\n"
                    lib.write_bytes(b"before")
                    before, why = fingerprint()
                    self.assertIsNotNone(before, why)
                    lib.write_bytes(b"after")
                    after, why = fingerprint()
                    self.assertIsNotNone(after, why)
                    self.assertNotEqual(before, after)

    def test_windows_exe_resolution_and_fail_closed_shared_libs(self) -> None:
        with mock.patch.object(runner, "_EXE", ".exe"):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("XIRYU_KERNEL", None)
                ker = runner._resolve_default_kernel("XIRYU_KERNEL", "xiryu-kernel")
                self.assertEqual(ker.name, "xiryu-kernel.exe")

        with mock.patch.object(rust_bridge, "_EXE", ".exe"):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("XIRYU_FORGE", None)
                fb = rust_bridge.resolve_forge_bin()
                self.assertEqual(fb.name, "xiryu-forge.exe")

        with mock.patch.object(domain_engine.sys, "platform", "linux"):
            with mock.patch.object(domain_engine.os, "sep", "/"):
                self.assertFalse(domain_engine._path_under_prefixes("/usr/lib/python/x.py", ("/",)))
                self.assertTrue(domain_engine._path_under_prefixes("/usr/lib/python/x.py", ("/usr/lib",)))

        with mock.patch.object(domain_engine.sys, "platform", "win32"):
            libs, why = domain_engine._resolve_shared_libs([Path(sys.executable)])
            self.assertIsNone(libs)
            self.assertIn("not supported on platform 'win32'", why)

            with mock.patch.object(domain_engine.os, "sep", "\\"):
                with mock.patch.object(domain_engine.os.path, "normcase", side_effect=lambda p: p.lower()):
                    self.assertTrue(
                        domain_engine._path_under_prefixes(
                            r"C:\Python312\Lib\json\__init__.py",
                            (r"c:\python312\lib",),
                        )
                    )

    @requires_tt
    def test_prove_leaves_no_readonly_tempdir_leak(self) -> None:
        # `prove` is native only (Issue #137 P2b; was `runner.run_tt_proof`): its temporary files go too.
        xrytt = REPO / "examples/poc_theorem/add_zero.xrytt"
        with tempfile.TemporaryDirectory() as iso_tmp:
            env = {**os.environ, "TMPDIR": iso_tmp, "TMP": iso_tmp, "TEMP": iso_tmp}
            proc = run_xiryu("prove", str(xrytt), env=env)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("[xiryu-tt] Result: VERIFIED", proc.stdout)
            self.assertEqual(list(Path(iso_tmp).iterdir()), [])

    def test_approval_flow_accepts_crlf_and_rejects_bare_cr(self) -> None:
        approval_dir = REPO / "domains" / "approval_flow"
        trans_mod = domain_engine._load_module(approval_dir / "translator.py", "_test_aflow_trans")
        ref_mod = domain_engine._load_module(approval_dir / "reference.py", "_test_aflow_ref")
        lf_text = (approval_dir / "examples" / "safe_workflow.aflow").read_text(encoding="utf-8").replace("\r\n", "\n")
        crlf_text = lf_text.replace("\n", "\r\n")

        self.assertEqual(trans_mod.translate(crlf_text), trans_mod.translate(lf_text))
        self.assertEqual(ref_mod.evaluate(crlf_text), ref_mod.evaluate(lf_text))
        self.assertEqual(ref_mod.semantics(crlf_text), ref_mod.semantics(lf_text))

        for bad in (lf_text + "\r", lf_text.replace("\n", "\r", 1), lf_text.replace("\n", "\r\r\n", 1)):
            with self.assertRaises(ValueError):
                trans_mod.translate(bad)
            with self.assertRaises(ValueError):
                ref_mod.evaluate(bad)
            with self.assertRaises(ValueError):
                ref_mod.semantics(bad)

        faults_mod = domain_engine._load_module(approval_dir / "faults.py", "_test_aflow_faults")
        trans_crlf = (approval_dir / "translator.py").read_text(encoding="utf-8").replace("\r\n", "\n").replace("\n", "\r\n")
        trans_norm = trans_crlf.replace("\r\n", "\n")
        for fname, (_desc, injector) in faults_mod.FAULTS.items():
            if callable(injector):
                continue
            buf = trans_norm
            for old, new in injector:
                self.assertEqual(buf.count(old), 1, f"{fname}: {old!r}")
                buf = buf.replace(old, new, 1)


class CheckoutTest(unittest.TestCase):
    """What only the QA run on Windows would show otherwise."""

    def test_hashed_inputs_have_the_same_bytes_on_every_system(self) -> None:
        used = {p.relative_to(REPO).as_posix() for p in (REPO / "xiryu-forge/declarative_templates").glob("*.toml")}
        for cases in ("test_plan", "test_review"):
            text = (REPO / f"tests/golden/{cases}.cases.json").read_text(encoding="utf-8")
            used |= {f for f in re.findall(r"\{REPO\}/([^\"\s]+)", text) if (REPO / f).is_file()}
        self.assertGreater(len(used), 10)
        shown = subprocess.run(["git", "check-attr", "eol", "--", *sorted(used)], cwd=REPO, capture_output=True, text=True, check=True)
        self.assertEqual([line for line in shown.stdout.splitlines() if not line.endswith(": eol: lf")], [])

    def test_tests_named_in_workflows_exist(self) -> None:
        for workflow in sorted((REPO / ".github/workflows").glob("*.yml")):
            for module, name in re.findall(r"\b(test_\w+)\.([A-Z]\w+)", workflow.read_text(encoding="utf-8")):
                with self.subTest(workflow=workflow.name, test=f"{module}.{name}"):
                    tree = ast.parse((REPO / f"tests/{module}.py").read_text(encoding="utf-8"))
                    self.assertIn(name, {n.name for n in tree.body if isinstance(n, ast.ClassDef)})


if __name__ == "__main__":
    unittest.main()
