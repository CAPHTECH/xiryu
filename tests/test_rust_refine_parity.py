"""Exercise the refinement CLI corpus against the standalone Rust command.

Keep this outside test_refine.py: the Phase 3 benchmark times that file alone
with the pure Python and accelerated backends of the Python entry point.
"""
import subprocess
import unittest
from unittest.mock import patch

import test_refine as cases
from test_cli_coverage import find_native_xiryu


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

    def test_exit_code_and_stdout(self):
        binary = find_native_xiryu()
        python_cli = cases._run_refine
        observed = set()

        def compare(args):
            py = python_cli(args)
            native = subprocess.run([binary, "refine", *args], cwd=cases.ROOT, text=True,
                                    encoding="utf-8", capture_output=True, timeout=180)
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
