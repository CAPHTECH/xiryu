"""The refinement CLI corpus against the standalone native `xiryu refine` (Issue #137 Phase 1b).

Until Phase 1b this file compared the native binary with `xiryu.py refine` byte for byte; the byte-exact
outputs of those runs are golden corpus `messages`. Here every case of test_refine.py and
test_refine_maps.py runs against the native binary alone, with the expected values those tests write
down. Kept outside test_refine.py: the Phase 3 benchmark times that file alone.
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
from test_native_cli import _run_raw

# `xiryu refine ARGS` for option spellings: (exit code, first stdout line or "", stderr).
_HELP = "usage: xiryu refine [-h] [--domain DOMAIN_OR_TOML]"
_FILES = ("examples/refine/design.xry", "examples/refine/requirements.xry", "examples/refine/map.txt")
_OPTION_CASES = (
    (["--he"], (0, _HELP, "")),
    (["-hx"], (0, _HELP, "")),
    (["--domain", "--help"], (2, "", "[xiryu] ERROR: argument --domain: expected one argument\n")),
    (["--max-states", "bad", "--help"], (2, "", '[xiryu] ERROR: argument --max-states: invalid int value: "bad"\n')),
    (["--max-states", "0", "--max-states", "1_000", *_FILES], (0, "REFINES", "")),
    (["--max-states", "1__0", *_FILES], (2, "", '[xiryu] ERROR: argument --max-states: invalid int value: "1__0"\n')),
)


def _native(args, env=None, timeout=180):
    return _run_raw([str(find_native_xiryu()), "refine", *map(str, args)], stdin_text=None, cwd=cases.ROOT,
                    env={**os.environ, **(env or {})}, timeout=timeout)


class NativeRefinementTest(unittest.TestCase):
    def test_options_and_help(self):
        for args, want in _OPTION_CASES:
            with self.subTest(args=args):
                p = _native(args)
                first = p.stdout.splitlines()[0] if p.stdout else ""
                self.assertEqual((p.returncode, first, p.stderr), want, p.stdout)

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
            want = "[xiryu] ERROR: refine: Liveness: no certified verdict (REJECTED): bad proof\n"
            p = _native(["--check-liveness", *files], env={"XIRYU_KERNEL": str(kernel)})
            self.assertEqual((p.returncode, p.stdout, p.stderr), (2, "", want), p)
            # The same fail-closed contract for the Python entry point while it exists (refine.py handles a
            # rejected liveness proof on its own path).
            p = subprocess.run([sys.executable, str(cases.ROOT / "xiryu.py"), "refine", "--check-liveness", *files],
                               cwd=cases.ROOT, env=dict(os.environ, XIRYU_KERNEL=str(kernel)), text=True,
                               encoding="utf-8", capture_output=True, timeout=180)
            self.assertEqual((p.returncode, p.stdout, p.stderr), (2, "", want), p)

    def test_exit_code_and_stdout(self):
        """Every CLI case of test_refine.py, with its own expected values, on the native binary."""
        observed = set()

        def native(args):
            p = _native(args)
            observed.add(p.returncode)
            return p

        with patch.object(cases, "_run_refine", native):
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
    """Issue #119 PR-B: every case of test_refine_maps (refine with `.xry` maps), with its own expected
    values, on the native binary."""

    def test_exit_code_stdout_and_stderr(self):
        import test_refine_maps as maps

        observed = set()

        def native(args, env=None):
            p = _native(args, env=env, timeout=300)
            observed.add(p.returncode)
            return p

        with patch.object(maps, "_run_refine", native):
            for cls in (maps.RefineMapsHoldTest, maps.RefineMapsViolationTest, maps.RefineMapsErrorTest,
                        maps.RefineNoMapRegressionTest, maps.RefineQuantifierTest):
                for test in unittest.defaultTestLoader.loadTestsFromTestCase(cls):
                    with self.subTest(case=test.id()):
                        test.debug()
        self.assertEqual(observed, {0, 1, 2})


if __name__ == "__main__":
    unittest.main()
