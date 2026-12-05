"""Every verdict is about exactly the bytes that were checked.

- prove/check/meta read the input once (pipes such as /dev/stdin work);
- meta verifies and mutates the same snapshot;
- the kernel reads the compiled CNF bytes from stdin (`xiryu-kernel - <proof>`), never a file
  that the solver (or anything else) could rewrite.
"""
import contextlib
import io
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import CLI, FIXTURES, REPO, cadical_path, requires_cadical, requires_kernel, requires_tt, result_line

VIOLATING = "mode bmc\nsteps 1\nvar a\ninit a\nforbid a\n"
VERIFIED = "mode bmc\nsteps 2\nvar a\nvar b\ninit not a\ninit not b\ntrans next.a -> a\ntrans next.b -> a\nforbid b\n"


def pipe_cli(*args: str, data: bytes, env: dict | None = None) -> subprocess.CompletedProcess:
    """Run `cat <tmpfile> | xiryu.py <args>` so the input really is a pipe."""
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "input"
        src.write_bytes(data)
        with open(src, "rb") as fh:
            cat = subprocess.Popen(["cat"], stdin=fh, stdout=subprocess.PIPE)
            proc = subprocess.run(
                [sys.executable, str(CLI), *args],
                cwd=REPO, stdin=cat.stdout, capture_output=True, text=True, timeout=120,
                env=env if env is not None else os.environ.copy(),
            )
            cat.stdout.close()
            cat.wait()
    return proc


@requires_tt
class ProvePipeTest(unittest.TestCase):
    def test_false_equation_via_pipe_is_rejected(self):
        proc = pipe_cli("prove", "/dev/stdin", data=(FIXTURES / "tt_false_equation.xrytt").read_bytes())
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "REJECTED")
        self.assertIn("REJECTED [one_plus_zero_is_zero]: Type mismatch", proc.stdout)
        self.assertNotIn("ALL THEOREMS QED", proc.stdout)

    def test_true_equation_via_pipe_is_verified(self):
        proc = pipe_cli("prove", "/dev/stdin", data=(FIXTURES / "tt_true_equation.xrytt").read_bytes())
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "VERIFIED")
        self.assertIn("QED [one_plus_zero_is_one]", proc.stdout)

    def test_non_utf8_proof_is_error(self):
        proc = pipe_cli("prove", "/dev/stdin", data=b"(def a \xff)\n")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertTrue(proc.stderr.startswith("[xiryu] ERROR: cannot read /dev/stdin: not UTF-8"), proc.stderr)


@requires_cadical
@requires_kernel
class CheckMetaPipeTest(unittest.TestCase):
    def test_check_via_pipe(self):
        proc = pipe_cli("check", "/dev/stdin", data=VIOLATING.encode())
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout), "VIOLATION")

    def test_meta_via_pipe(self):
        proc = pipe_cli("meta", "/dev/stdin", data=VERIFIED.encode())
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("[meta] Base spec: VERIFIED", proc.stdout)
        self.assertEqual(proc.stdout.count("[meta] PASS (caught):"), 2, proc.stdout)


@requires_cadical
@requires_kernel
class MetaSingleSnapshotTest(unittest.TestCase):
    def test_successive_reads_differ(self):
        """First read: a violating spec; any later read: a verified one. meta must judge the
        first snapshot (base VIOLATION -> fail) and must not read the file again."""
        import mutator

        reads = []

        def fake_read_bytes(self):
            reads.append(str(self))
            return (VIOLATING if len(reads) == 1 else VERIFIED).encode()

        def fake_read_text(self, *a, **k):
            return fake_read_bytes(self).decode()

        out = io.StringIO()
        with mock.patch.object(Path, "read_bytes", fake_read_bytes), \
             mock.patch.object(Path, "read_text", fake_read_text), \
             contextlib.redirect_stdout(out):
            ok = mutator.run_meta_verification(Path("/nonexistent/spec.xry"))
        self.assertFalse(ok, out.getvalue())
        self.assertIn("[meta] Base spec: VIOLATION", out.getvalue())
        self.assertEqual(reads, ["/nonexistent/spec.xry"])


def make_solver(tmp: Path, body: str) -> str:
    """Wrapper around the real CaDiCaL: `body` runs after the real solver with
    `cnf`, `drat`, `rc` bound (Python)."""
    script = tmp / "solver.py"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, subprocess, sys\n"
        "cnf, drat = sys.argv[-2], sys.argv[-1]\n"
        f"res = subprocess.run([{cadical_path()!r}] + sys.argv[1:], capture_output=True, text=True)\n"
        "rc = res.returncode\n"
        "sys.stdout.write(res.stdout)\n"
        + body +
        "sys.exit(rc)\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


# Replace the formula by a trivially UNSAT one and emit a valid proof for *that* formula.
SWAP_OWN_INPUT = (
    "open(cnf, 'w').write('p cnf 1 2\\n1 0\\n-1 0\\n')\n"
    "open(drat, 'w').write('0\\n')\n"
    "rc = 20\n"
)
SWAP_ALL_CNFS = SWAP_OWN_INPUT + (
    # the runner's own private temp dir (nearest `xiryu-*` ancestor), never a shared directory
    "root = os.path.dirname(os.path.abspath(cnf))\n"
    "while root != '/' and not os.path.basename(root).startswith('xiryu-'):\n"
    "    root = os.path.dirname(root)\n"
    "n = 0\n"
    "for d, _, fs in (os.walk(root) if root != '/' else ()):\n"
    "    for f in fs:\n"
    "        if f.endswith('.cnf'):\n"
    "            p = os.path.join(d, f)\n"
    "            os.chmod(p, 0o644)\n"
    "            open(p, 'w').write('p cnf 1 2\\n1 0\\n-1 0\\n')\n"
    "            n += 1\n"
    "open(os.environ['XIRYU_TEST_LOG'], 'a').write(f'{n}\\n')\n"
)


@requires_cadical
@requires_kernel
class KernelInputSnapshotTest(unittest.TestCase):
    def run_check(self, body, text=VIOLATING):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["XIRYU_CADICAL"] = make_solver(Path(tmp), body)
            env["XIRYU_TEST_LOG"] = self.log = str(Path(tmp) / "rewrites")
            spec = Path(tmp) / "s.xry"
            spec.write_text(text)
            proc = subprocess.run([sys.executable, str(CLI), "check", str(spec)], cwd=REPO, env=env,
                                  capture_output=True, text=True, timeout=120)
            self.rewrites = Path(self.log).read_text().split() if Path(self.log).exists() else []
            return proc

    def test_solver_rewriting_its_input_cannot_certify(self):
        # The kernel must check the compiled CNF, not the solver's (rewritten) working file.
        proc = self.run_check(SWAP_OWN_INPUT)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("VERIFIED", proc.stdout)
        self.assertEqual(result_line(proc.stdout), "REJECTED", proc.stdout + proc.stderr)
        self.assertEqual(proc.returncode, 4)

    def test_rewriting_every_cnf_file_cannot_certify(self):
        # Even rewriting every .cnf file in the runner's temp dir cannot change what the kernel
        # checks: it reads the compiled bytes from stdin, so the bogus proof is refused.
        proc = self.run_check(SWAP_ALL_CNFS)
        self.assertTrue(self.rewrites and all(int(n) >= 1 for n in self.rewrites), self.rewrites)
        self.assertNotIn("VERIFIED", proc.stdout)
        self.assertEqual(result_line(proc.stdout), "REJECTED", proc.stdout + proc.stderr)
        self.assertEqual(proc.returncode, 4)


@requires_cadical
@requires_kernel
class KernelReadsCompiledBytesTest(unittest.TestCase):
    """R2 (round 2, #4): the kernel is given the retained compiled bytes on stdin, not a path."""

    def test_kernel_gets_compiled_cnf_on_stdin(self):
        import bmc_compiler
        import runner

        spec = bmc_compiler.parse_spec(VERIFIED)
        compiled = next(c for name, c in bmc_compiler.iter_phases(spec))
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "kernel_log"
            wrapper = Path(tmp) / "kernel.py"
            wrapper.write_text(
                f"#!{sys.executable}\n"
                "import subprocess, sys\n"
                "data = sys.stdin.buffer.read()\n"
                f"open({str(log)!r}, 'wb').write(repr(sys.argv[1:]).encode() + b'\\n' + data)\n"
                f"sys.exit(subprocess.run([{str(runner.KERNEL_BIN)!r}] + sys.argv[1:], input=data).returncode)\n",
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
            with mock.patch.object(runner, "KERNEL_BIN", wrapper), \
                    contextlib.redirect_stdout(io.StringIO()):
                status, *_ = runner._solve_and_certify(compiled)
            self.assertEqual(status, "UNSAT")
            argv_line, _, stdin_bytes = log.read_bytes().partition(b"\n")
            argv = eval(argv_line.decode())
            self.assertEqual(argv[0], "-", argv)
            self.assertEqual(len(argv), 2, argv)
            self.assertEqual(stdin_bytes, runner._dimacs(compiled))

if __name__ == "__main__":
    unittest.main()
