"""A SAT answer is used only after the model is validated against the in-memory CNF.

Fake solvers wrap the real CaDiCaL and lie on one chosen call by printing an absent,
contradictory or clause-falsifying model with exit code 10. Each must be ERROR (exit 2)
for `check` (verification phase), for the vacuity (sanity) query and for `meta` (native `xiryu`; Issue #137 P2b
removed it from xiryu-forge/delegate.py).
"""
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import CLI, REPO, cadical_path, requires_cadical, requires_kernel, result_line
from native_cli import native_xiryu

LIES = {
    # no `v` lines at all
    "absent": "print('s SATISFIABLE')\n",
    # variable 1 both true and false
    "contradictory": "print('s SATISFIABLE')\nprint('v 1 -1 ' + ' '.join(str(-i) for i in range(2, nv + 1)) + ' 0')\n",
    # every variable false: falsifies `init a` and the positive "some forbid holds" clause
    "falsifying": "print('s SATISFIABLE')\nprint('v ' + ' '.join(str(-i) for i in range(1, nv + 1)) + ' 0')\n",
    # a model that leaves out the last variable
    "partial": "print('s SATISFIABLE')\nprint('v ' + ' '.join(str(-i) for i in range(1, nv)) + ' 0')\n",
    # out-of-range variable
    "out-of-range": "print('s SATISFIABLE')\nprint('v ' + ' '.join(str(-i) for i in range(1, nv + 2)) + ' 0')\n",
}


def make_lying_solver(tmp: Path, lie: str, lie_at: int, *, min_vars: int = 0) -> str:
    """Call number `lie_at` (1-based) prints the fabricated model and exits 10;
    every other call is answered by the real CaDiCaL.
    If `min_vars > 0`, only CNF queries with at least `min_vars` variables are counted.
    """
    counter = tmp / "calls"
    counter.write_text("0")
    script = tmp / "lying_solver.py"
    script.write_text(
        f"#!{sys.executable}\n"
        "import fcntl, subprocess, sys\n"
        "cnf = sys.argv[-2]\n"
        "nv = int(next(l for l in open(cnf) if l.startswith('p cnf')).split()[2])\n"
        f"if nv < {min_vars}:\n"
        f"    res = subprocess.run([{cadical_path()!r}] + sys.argv[1:], capture_output=True, text=True)\n"
        "    sys.stdout.write(res.stdout); sys.stderr.write(res.stderr); sys.exit(res.returncode)\n"
        f"with open({str(counter)!r}, 'r+') as f:\n"
        "    fcntl.flock(f, fcntl.LOCK_EX)\n"
        "    f.seek(0)\n"
        "    n = int(f.read().strip() or '0') + 1\n"
        "    f.seek(0)\n"
        "    f.truncate()\n"
        "    f.write(str(n))\n"
        "    f.flush()\n"
        f"if n != {lie_at}:\n"
        f"    res = subprocess.run([{cadical_path()!r}] + sys.argv[1:], capture_output=True, text=True)\n"
        "    sys.stdout.write(res.stdout); sys.stderr.write(res.stderr); sys.exit(res.returncode)\n"
        + LIES[lie] +
        "sys.exit(10)\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


def run_with_solver(cmd: str, text: str, lie: str, lie_at: int, *, min_vars: int = 0) -> subprocess.CompletedProcess:
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["XIRYU_CADICAL"] = make_lying_solver(Path(tmp), lie, lie_at, min_vars=min_vars)
        spec = Path(tmp) / "s.xry"
        spec.write_text(text)
        # `meta` is native only (Issue #137 P2b); `check` stays on xiryu-forge/delegate.py, its delegated host.
        exe = [str(native_xiryu())] if cmd == "meta" else [sys.executable, str(CLI)]
        return subprocess.run([*exe, cmd, str(spec)], cwd=REPO, env=env,
                              capture_output=True, text=True, timeout=120)


# `init a` holds; depth 0 of `forbid not a` is UNSAT. Call 1 = sanity (honest), call 2 = depth 0.
CHECK_SPEC = "mode bmc\nsteps 0\nvar a\ninit a\nforbid not a\n"
# Contradictory init/rule: an honest sanity query is UNSAT (VACUOUS). Call 1 = sanity.
VACUOUS_SPEC = "mode bmc\nsteps 1\nvar a\ninit a\nrule not a\nforbid a\n"
# Base VERIFIED in 4 calls (sanity + depths 0..2). The first mutant (rule deleted) is
# genuinely VERIFIED; its call 6 (depth 0) lies, which an unvalidated SAT turns into PASS.
META_SPEC = """mode bmc
steps 2
var a
var b
init not a
init not b
rule not (a and b)
trans next.a -> a
trans next.b -> a
forbid b
"""

@requires_cadical
@requires_kernel
class InvalidModelTest(unittest.TestCase):
    def assert_error(self, proc):
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        lines = proc.stderr.strip().splitlines()
        self.assertEqual(len(lines), 1, proc.stderr)
        self.assertTrue(lines[0].startswith("[xiryu] ERROR: "), lines[0])
        self.assertIn("model", lines[0])
        self.assertIsNone(result_line(proc.stdout))
        self.assertNotIn("PASS", proc.stdout)

    def test_controls_with_honest_solver(self):
        proc = run_with_solver("check", CHECK_SPEC, "absent", lie_at=0)
        self.assertEqual((result_line(proc.stdout), proc.returncode), ("VERIFIED", 0), proc.stdout + proc.stderr)
        proc = run_with_solver("check", VACUOUS_SPEC, "absent", lie_at=0)
        self.assertEqual((result_line(proc.stdout), proc.returncode), ("VACUOUS", 3), proc.stdout + proc.stderr)
        proc = run_with_solver("meta", META_SPEC, "absent", lie_at=0)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("[meta] WARN (redundant or weak check -> VERIFIED): 's.xry:7: rule not (a and b)'", proc.stdout)

    def test_check_phase(self):
        for lie in LIES:
            with self.subTest(lie=lie):
                self.assert_error(run_with_solver("check", CHECK_SPEC, lie, lie_at=2))

    def test_sanity_query(self):
        for lie in LIES:
            with self.subTest(lie=lie):
                self.assert_error(run_with_solver("check", VACUOUS_SPEC, lie, lie_at=1))

    def test_meta_mutant(self):
        # Base spec makes 3 depth queries with nv >= 3 (depths 0..2); call 4 with nv >= 3 is
        # guaranteed to be a mutant depth query rather than a nv == 2 mutant sanity query whose
        # clauses (-1, -2) are genuinely satisfied by all-false, even under parallel scheduling.
        for lie in LIES:
            with self.subTest(lie=lie):
                self.assert_error(run_with_solver("meta", META_SPEC, lie, lie_at=4, min_vars=3))


class ModelParserTest(unittest.TestCase):
    """Unit level: the model checker against a hand-made CNF."""

    def setUp(self):
        import bmc_compiler as bc

        spec = bc.parse_spec("var a\nvar b\ninit a\nrule a -> b\nforbid b\n")
        self.cnf = bc.CompiledCNF(0, spec.decls, spec.atoms, 2, [[1], [-1, 2]])

    def parse(self, out):
        import runner

        return runner._validated_model(out, self.cnf)

    def test_valid_model(self):
        model = self.parse("s SATISFIABLE\nv 1 2 0\n")
        self.assertEqual(model, {1: True, 2: True})

    def test_invalid_models(self):
        import runner

        for out in (
            "s SATISFIABLE\n",  # absent
            "s SATISFIABLE\nv 1 0\n",  # partial
            "s SATISFIABLE\nv 1 -1 2 0\n",  # contradictory
            "s SATISFIABLE\nv 1 1 2 0\n",  # repeated
            "s SATISFIABLE\nv 1 2 3 0\n",  # out of range
            "s SATISFIABLE\nv 1 -2 0\n",  # falsifies a -> b
            "s SATISFIABLE\nv 1 x 2 0\n",  # malformed token
            "v 1 2 0\n",  # no status line
            "s UNSATISFIABLE\nv 1 2 0\n",
            "s SATISFIABLE\nv 1 2\n",  # unterminated
            "s SATISFIABLE\nv 1 0\nv 2 0\n",  # literals after the terminating 0
        ):
            with self.subTest(out=out):
                with self.assertRaises(runner.SolverError):
                    self.parse(out)


if __name__ == "__main__":
    unittest.main()
