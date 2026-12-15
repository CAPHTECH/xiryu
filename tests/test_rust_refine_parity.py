"""Exercise the refinement CLI corpus against the standalone Rust command.

Keep this outside test_refine.py: the Phase 3 benchmark times that file alone
with the pure Python and accelerated backends of the Python entry point.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

import test_refine as cases
import runner
from helpers import make_python_exe
from test_cli_coverage import find_native_xiryu
from test_rust_xiryu_cli_parity import _run_raw


class NativeRefinementTest(unittest.TestCase):
    def test_options_and_help(self):
        binary = find_native_xiryu()
        files = [cases.EXAMPLE / f for f in ("design.xry", "requirements.xry", "map.txt")]
        for args in (["--he"], ["-hx"], ["--domain", "--help"], ["--max-states", "bad", "--help"],
                     ["--max-states", "0", "--max-states", "1_000", *files], ["--max-states", "1__0", *files]):
            with self.subTest(args=args):
                py = cases._run_refine(args)
                native = subprocess.run([binary, "refine", *args], cwd=cases.ROOT, text=True,
                                        encoding="utf-8", capture_output=True, timeout=180)
                self.assertEqual(native.returncode, py.returncode, native.stderr)
                self.assertEqual(native.stdout, py.stdout)

    def test_liveness_rejected_proof_has_no_verdict(self):
        req = "mode ltl_complete\nsteps 4\nvar done\ninit not done\neventually done\n"
        design = req + "action finish: not done => next.done\naction idle: done => next.done\n"
        # The identity map leaves the goal unchanged. Reject only the lasso CNF,
        # letting the real kernel certify every preceding refinement obligation.
        phase, cnf = next(cases.bc.iter_phases(cases.bc.parse_spec(design)))
        self.assertEqual(phase, "ltl_lasso")
        real = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            files = [root / name for name in ("design.xry", "requirements.xry", "map.txt")]
            for path, text in zip(files, (design, req, "done := done\n")):
                path.write_text(text, encoding="utf-8")
            kernel = make_python_exe(root, "reject_lasso", (
                "import subprocess\n"
                "data = sys.stdin.buffer.read() if '--protocol' not in sys.argv else b''\n"
                f"if data == {runner._dimacs(cnf)!r}:\n"
                "    print('bad proof', file=sys.stderr)\n"
                "    sys.exit(1)\n"
                f"sys.exit(subprocess.run([{real!r}, *sys.argv[1:]], input=data).returncode)\n"
            ))
            for cli in ([sys.executable, cases.ROOT / "xiryu.py"], [find_native_xiryu()]):
                with self.subTest(cli=cli):
                    p = subprocess.run([*cli, "refine", "--check-liveness", *files], cwd=cases.ROOT,
                                       env=dict(os.environ, XIRYU_KERNEL=str(kernel)), text=True,
                                       encoding="utf-8", capture_output=True, timeout=180)
                    self.assertEqual(p.returncode, 2, p)
                    self.assertEqual(p.stdout, "")
                    self.assertEqual(p.stderr, "[xiryu] ERROR: refine: Liveness: no certified verdict (REJECTED): bad proof\n")

    def test_exit_code_and_stdout(self):
        binary = find_native_xiryu()
        observed = set()

        def compare(args):
            # Both sides read byte for byte (no newline translation).
            py = _run_raw([sys.executable, str(cases.ROOT / "xiryu.py"), "refine", *map(str, args)],
                          stdin_text=None, cwd=cases.ROOT, env=dict(os.environ), timeout=180)
            native = _run_raw([str(binary), "refine", *map(str, args)], stdin_text=None, cwd=cases.ROOT,
                              env=dict(os.environ), timeout=180)
            self.assertEqual(native.returncode, py.returncode, (args, native.stderr, py.stderr))
            self.assertEqual(native.stdout, py.stdout, args)
            observed.add(py.returncode)
            return py

        with patch.object(cases, "_run_refine", compare):
            for cls in (cases.RefineCLI, cases.DeclarativeRefineTest, cases.Phase1DeadlockFreeTest,
                        cases.Phase2RankingTest, cases.Phase3LivenessTest):
                for test in unittest.defaultTestLoader.loadTestsFromTestCase(cls):
                    # The finite-state oracles exercise the Python API without invoking either CLI.
                    if "finite_state" in test.id() or "tarjan_fair_scc" in test.id():
                        continue
                    with self.subTest(case=test.id()):
                        test.debug()
        self.assertEqual(observed, {0, 1, 2})


class NativeRefineMapsTest(unittest.TestCase):
    """Issue #119 PR-B: refine with `.xry` maps gives the same exit code, stdout and stderr from the
    native binary as from xiryu.py, for every case of test_refine_maps."""

    def test_exit_code_stdout_and_stderr(self):
        import test_refine_maps as maps

        binary = find_native_xiryu()
        observed = set()

        def compare(args, env=None):
            # Both sides read byte for byte (no newline translation).
            run_env = {**os.environ, **(env or {})}
            py = _run_raw([sys.executable, str(maps.ROOT / "xiryu.py"), "refine", *map(str, args)],
                          stdin_text=None, cwd=maps.ROOT, env=run_env, timeout=300)
            native = _run_raw([str(binary), "refine", *map(str, args)], stdin_text=None, cwd=maps.ROOT,
                              env=run_env, timeout=300)
            self.assertEqual(native.returncode, py.returncode, (args, native.stderr, py.stderr))
            self.assertEqual(native.stdout, py.stdout, args)
            self.assertEqual(native.stderr, py.stderr, args)
            observed.add(py.returncode)
            return py

        with patch.object(maps, "_run_refine", compare):
            for cls in (maps.RefineMapsHoldTest, maps.RefineMapsViolationTest, maps.RefineMapsErrorTest,
                        maps.RefineNoMapRegressionTest, maps.RefineQuantifierTest):
                for test in unittest.defaultTestLoader.loadTestsFromTestCase(cls):
                    with self.subTest(case=test.id()):
                        test.debug()
        self.assertEqual(observed, {0, 1, 2})
