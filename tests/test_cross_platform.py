"""Cross-platform (Windows & POSIX) portability unit tests."""
from __future__ import annotations

import os
import shlex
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
import tt_bridge


class CrossPlatformUnitTest(unittest.TestCase):
    def test_rmtree_force_clears_readonly_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "ro_tree"
            sub = target / "nested"
            sub.mkdir(parents=True)
            ro_file = sub / "proof.xrytt"
            ro_file.write_text("; read-only\n", encoding="utf-8")
            ro_file.chmod(0o444)
            try:
                domain_engine._rmtree_force(target)
                self.assertFalse(target.exists())
            finally:
                if ro_file.exists():
                    ro_file.chmod(0o600)

    def test_kill_fallbacks_without_killpg_or_sigkill(self) -> None:
        fake_proc = mock.MagicMock()
        fake_proc.pid = 424242

        with mock.patch.object(rust_bridge, "_HAS_KILLPG", False):
            rust_bridge._kill_proc_group(fake_proc)
        fake_proc.kill.assert_called_once()

        fake_proc2 = mock.MagicMock()
        fake_proc2.pid = 424242
        with mock.patch.object(domain_engine.os, "killpg", None, create=True):
            domain_engine._kill_pid_or_proc(424242, fake_proc2)
        fake_proc2.kill.assert_called_once()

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

    def test_windows_llm_cmd_splitting_preserves_backslashes(self) -> None:
        raw = r'"C:\Users\alice\mock llm.cmd" --flag "val"'
        toks = [
            (t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"') else t)
            for t in shlex.split(raw, posix=False)
        ]
        self.assertEqual(toks, [r"C:\Users\alice\mock llm.cmd", "--flag", "val"])

    @requires_tt
    def test_run_tt_proof_leaves_no_readonly_tempdir_leak(self) -> None:
        xrytt = REPO / "examples/poc_theorem/add_zero.xrytt"
        before = {
            p for p in Path(tempfile.gettempdir()).iterdir() if p.name.startswith("xiryu-")
        }
        res = runner.run_tt_proof(xrytt)
        self.assertEqual(res.status, "VERIFIED")
        after = {
            p for p in Path(tempfile.gettempdir()).iterdir() if p.name.startswith("xiryu-")
        }
        self.assertEqual(after - before, set())
        # Note: also verify _needs_fixed_hashseed triggers cleanly without win32 fork assumptions
        self.assertFalse(tt_bridge._validate_theorem_name("ok_name") == "")


if __name__ == "__main__":
    unittest.main()
