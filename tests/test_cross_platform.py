"""Cross-platform (Windows & POSIX) portability unit tests."""
from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, requires_tt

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

    def test_llm_cmd_splitting_posix_unchanged_and_windows_preserves_backslashes(self) -> None:
        with mock.patch.object(runner.sys, "platform", "linux"):
            self.assertEqual(runner.split_llm_cmd("claude -p '\"hello\"'"), ["claude", "-p", '"hello"'])
            self.assertEqual(runner.split_llm_cmd("--sep \"''\""), ["--sep", "''"])

        with mock.patch.object(runner.sys, "platform", "win32"):
            raw = r'"C:\Users\alice\mock llm.cmd" --flag "say \"hi\""'
            self.assertEqual(
                runner.split_llm_cmd(raw),
                [r"C:\Users\alice\mock llm.cmd", "--flag", 'say "hi"'],
            )

    @requires_tt
    def test_run_tt_proof_leaves_no_readonly_tempdir_leak(self) -> None:
        xrytt = REPO / "examples/poc_theorem/add_zero.xrytt"
        with tempfile.TemporaryDirectory() as iso_tmp:
            with mock.patch.object(tempfile, "tempdir", iso_tmp):
                res = runner.run_tt_proof(xrytt)
                self.assertEqual(res.status, "VERIFIED")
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


if __name__ == "__main__":
    unittest.main()
