"""Native `xiryu refine` option spellings and fail-closed liveness (Issue #137 Phase 1b).

Until Phase 1b this file compared the native binary with `xiryu-forge/delegate.py refine` byte for byte; the byte-exact
outputs of those runs are golden corpus `messages`. Since Phase 2b `refine` is native only, and
test_refine.py / test_refine_maps.py run every CLI case against the native binary themselves.
Kept outside test_refine.py: the Phase 3 benchmark times that file alone.
"""
import os
import tempfile
from pathlib import Path
import unittest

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
        lasso_sha256 = "49f9d1d67f0203cf11585d44302738240c6585a8d1db67c24cd5f1023fa5736a"  # design DIMACS
        real = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            files = [root / name for name in ("design.xry", "requirements.xry", "map.txt")]
            for path, text in zip(files, (design, req, "done := done\n")):
                path.write_text(text, encoding="utf-8")
            kernel = make_python_exe(root, "reject_lasso", (
                "import hashlib, subprocess\n"
                "data = sys.stdin.buffer.read() if '--protocol' not in sys.argv else b''\n"
                f"if hashlib.sha256(data).hexdigest() == {lasso_sha256!r}:\n"
                "    print('bad proof', file=sys.stderr)\n"
                "    sys.exit(1)\n"
                f"sys.exit(subprocess.run([{real!r}, *sys.argv[1:]], input=data).returncode)\n"
            ))
            want = "[xiryu] ERROR: refine: Liveness: no certified verdict (REJECTED): bad proof\n"
            p = _native(["--check-liveness", *files], env={"XIRYU_KERNEL": str(kernel)})
            self.assertEqual((p.returncode, p.stdout, p.stderr), (2, "", want), p)


if __name__ == "__main__":
    unittest.main()
