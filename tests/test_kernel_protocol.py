"""Round 3 (R3-1): the runner never interprets a verdict from a kernel binary that does not
speak the current protocol.

Both kernels answer `--protocol` with one exact line and exit 0 (`xiryu-kernel protocol 2`,
`xiryu-tt protocol 2`). The runner asks each binary once per run, before it interprets any
certificate or proof. Anything else (an old binary, which prints its usage for a single
argument and exits 2; a different version; extra output) is
`[xiryu] ERROR: kernel binary is stale or incompatible; ...` with exit 2.

The regression scenario: after a source upgrade without `cargo build`, the previous kernel
(path-only: `xiryu-kernel <formula.cnf> <proof.drat>`) is given `- <proof>` and opens a file
named `-` in the working directory instead of reading the compiled CNF from stdin. If that
file is an UNSAT CNF with an empty clause, any parseable proof is accepted for it, so a
genuine violation with a spurious solver UNSAT would come out VERIFIED.
"""
import contextlib
import io
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import CLI, REPO, EXAMPLES, KERNEL_BIN, TT_BIN, cadical_path, requires_cadical, requires_kernel, requires_tt, result_line, run_xiryu

STALE = "[xiryu] ERROR: kernel binary is stale or incompatible; run cd xiryu-kernel && cargo build"

# `var a / init a / forbid a` at depth 0 is a genuine violation (Step 0: a).
VIOLATION_AT_0 = "mode bmc\nsteps 0\nvar a\ninit a\nforbid a\n"
VERIFIED_SPEC = "mode bmc\nsteps 2\nvar a\nvar b\ninit not a\ninit not b\ntrans next.a -> a\ntrans next.b -> a\nforbid b\n"
VACUOUS_SPEC = "mode bmc\nsteps 1\nvar a\ninit a\nrule not a\nforbid a\n"
GOOD_FORGE_SPEC = "mode bmc\nsteps 1\nvar a\ninit not a\ntrans next.a -> a\nforbid a\n"

# The pre-stdin kernel, emulated exactly at its interface: exactly two arguments, the first
# is always a CNF *path* (so `-` is a file in the working directory); anything else prints
# the usage line and exits 2.
LEGACY_KERNEL = (
    "#!/bin/sh\n"
    "if [ $# -ne 2 ]; then echo 'Usage: xiryu-kernel <formula.cnf> <proof.drat>' >&2; exit 2; fi\n"
    f"exec '{KERNEL_BIN}' - \"$2\" < \"$1\"\n"
)
# The path-only xiryu-tt, likewise: its single argument is always a proof path.
LEGACY_TT = (
    "#!/bin/sh\n"
    "if [ $# -ne 1 ]; then echo 'Usage: xiryu-tt <proof.xrytt>' >&2; exit 2; fi\n"
    f"exec '{TT_BIN}' /dev/stdin < \"$1\"\n"
)
# An UNSAT CNF containing the empty clause: every parseable proof "refutes" it.
EMPTY_CLAUSE_CNF = "p cnf 0 1\n0\n"


def write_exe(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def spurious_unsat_solver(tmp: Path) -> str:
    """CaDiCaL for the first call (the sanity check: SAT with a real model); every later call
    answers UNSAT with the proof `0` without solving anything."""
    return str(write_exe(tmp / "solver.py", (
        f"#!{sys.executable}\n"
        "import os, subprocess, sys\n"
        f"seen = {str(tmp / 'solver-calls')!r}\n"
        "first = not os.path.exists(seen)\n"
        "open(seen, 'a').write('x')\n"
        "if first:\n"
        f"    r = subprocess.run([{cadical_path()!r}] + sys.argv[1:], capture_output=True, text=True)\n"
        "    sys.stdout.write(r.stdout)\n"
        "    sys.exit(r.returncode)\n"
        "open(sys.argv[-1], 'w').write('0\\n')\n"
        "sys.exit(20)\n"
    )))


class ProtocolHarness(unittest.TestCase):
    def run_main(self, argv, cwd: Path, kernel=None, tt=None, solver=None):
        """Drive xiryu.main() in-process from `cwd` with the given kernel / tt / solver."""
        import importlib.util
        import runner

        spec = importlib.util.spec_from_file_location("xiryu_cli", CLI)
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        out, err = io.StringIO(), io.StringIO()
        env = {"XIRYU_CADICAL": solver} if solver else {}
        old = os.getcwd()
        os.chdir(cwd)
        try:
            with mock.patch.object(runner, "KERNEL_BIN", kernel or KERNEL_BIN), \
                 mock.patch.object(runner, "TT_BIN", tt or TT_BIN), \
                 mock.patch.dict(os.environ, env), \
                 mock.patch.object(sys, "argv", ["xiryu", *argv]), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as cm:
                    cli.main()
        finally:
            os.chdir(old)
        return cm.exception.code, out.getvalue(), err.getvalue()

    def run_native(self, argv, cwd: Path, kernel=None, tt=None, solver=None):
        """The same for the native `xiryu` (meta / forge / prove are native only, Issue #137 P2b): the kernels and
        the solver go in through XIRYU_KERNEL / XIRYU_TT / XIRYU_CADICAL."""
        env = {**os.environ, "XIRYU_KERNEL": str(kernel or KERNEL_BIN), "XIRYU_TT": str(tt or TT_BIN)}
        if solver:
            env["XIRYU_CADICAL"] = solver
        p = run_xiryu(*argv, env=env, cwd=cwd)
        return p.returncode, p.stdout, p.stderr

    def assert_stale(self, code, out, err):
        self.assertEqual(code, 2, out + err)
        self.assertNotIn("VERIFIED", out)
        self.assertIsNone(result_line(out), out)
        lines = err.strip().splitlines()
        self.assertEqual(len(lines), 1, err)
        self.assertTrue(lines[0].startswith(STALE), lines[0])


@requires_cadical
@requires_kernel
class StaleDratKernelTest(ProtocolHarness):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.legacy = write_exe(self.tmp / "legacy-kernel", LEGACY_KERNEL)

    def tearDown(self):
        self._tmp.cleanup()

    def spec(self, text: str) -> str:
        p = self.tmp / "spec.xry"
        p.write_text(text)
        return str(p)

    def test_legacy_kernel_with_dash_file_cannot_certify_a_violation(self):
        (self.work / "-").write_text(EMPTY_CLAUSE_CNF)
        solver = spurious_unsat_solver(self.tmp)
        code, out, err = self.run_main(["check", self.spec(VIOLATION_AT_0)], self.work, kernel=self.legacy,
                                       solver=solver)
        self.assert_stale(code, out, err)

    def test_control_current_kernel_rejects_the_spurious_unsat(self):
        # Same solver fixture, current kernel: the bogus proof is refused (REJECTED 4), so the
        # case above is a genuine violation that only the stale binary could have certified.
        (self.work / "-").write_text(EMPTY_CLAUSE_CNF)
        solver = spurious_unsat_solver(self.tmp)
        code, out, err = self.run_main(["check", self.spec(VIOLATION_AT_0)], self.work, solver=solver)
        self.assertEqual(code, 4, out + err)
        self.assertEqual(result_line(out), "REJECTED")

    def test_legacy_kernel_without_dash_file_is_error_not_rejected(self):
        code, out, err = self.run_main(["check", self.spec(VERIFIED_SPEC)], self.work, kernel=self.legacy)
        self.assert_stale(code, out, err)

    def test_vacuity_certificate_goes_through_the_handshake(self):
        (self.work / "-").write_text(EMPTY_CLAUSE_CNF)
        code, out, err = self.run_main(["check", self.spec(VACUOUS_SPEC)], self.work, kernel=self.legacy)
        self.assert_stale(code, out, err)
        self.assertNotIn("VACUOUS", out)

    def test_meta_with_legacy_kernel(self):
        (self.work / "-").write_text(EMPTY_CLAUSE_CNF)
        code, out, err = self.run_native(["meta", self.spec(VERIFIED_SPEC)], self.work, kernel=self.legacy)
        self.assert_stale(code, out, err)

    def test_forge_with_legacy_kernel(self):
        (self.work / "-").write_text(EMPTY_CLAUSE_CNF)
        llm = write_exe(self.tmp / "llm.sh", f"#!/bin/sh\ncat > /dev/null\nprintf '%s' '{GOOD_FORGE_SPEC}'\n")
        code, out, err = self.run_native(
            ["forge", str(EXAMPLES / "poc_approval/requirements.md"), "-o", str(self.tmp / "g.xry"),
             "--llm-cmd", str(llm)],
            self.work, kernel=self.legacy)
        self.assert_stale(code, out, err)

    def test_wrong_or_noisy_protocol_answers_are_stale(self):
        for name, answer in [
            ("old-version", "echo 'xiryu-kernel protocol 1'"),
            ("newer-version", "echo 'xiryu-kernel protocol 3'"),
            ("other-tool", "echo 'xiryu-tt protocol 2'"),
            ("old-tt-in-kernel-slot", "echo 'xiryu-tt protocol 1'"),
            ("extra-line", "echo 'xiryu-kernel protocol 2'; echo extra"),
            ("no-newline", "printf 'xiryu-kernel protocol 2'"),
            ("nonzero-exit", "echo 'xiryu-kernel protocol 2'; exit 1"),
        ]:
            with self.subTest(name):
                fake = write_exe(self.tmp / f"k-{name}", (
                    "#!/bin/sh\n"
                    f"if [ \"$1\" = --protocol ]; then {answer}; exit 0; fi\n"
                    f"exec '{KERNEL_BIN}' \"$@\"\n"
                ))
                code, out, err = self.run_main(["check", self.spec(VERIFIED_SPEC)], self.work, kernel=fake)
                self.assert_stale(code, out, err)

    def test_handshake_once_per_run_before_any_certificate(self):
        log = self.tmp / "argv.log"
        wrapper = write_exe(self.tmp / "logging-kernel", (
            "#!/bin/sh\n"
            f"echo \"$1\" >> '{log}'\n"
            f"exec '{KERNEL_BIN}' \"$@\"\n"
        ))
        code, out, err = self.run_main(["check", self.spec(VERIFIED_SPEC)], self.work, kernel=wrapper)
        self.assertEqual(code, 0, out + err)
        calls = log.read_text().split()
        self.assertEqual(calls[0], "--protocol", calls)
        self.assertEqual(calls.count("--protocol"), 1, calls)
        self.assertGreaterEqual(calls.count("-"), 3, calls)  # base cases 0..2 were certified


@requires_tt
class StaleTtTest(ProtocolHarness):
    def test_legacy_tt_is_stale_even_if_a_proof_named_protocol_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            legacy = write_exe(tmp / "legacy-tt", LEGACY_TT)
            work = tmp / "work"
            work.mkdir()
            proof = EXAMPLES / "poc_theorem/add_zero.xrytt"
            # the old binary would open `--protocol` as a proof and print QED lines
            (work / "--protocol").write_bytes(proof.read_bytes())
            code, out, err = self.run_native(["prove", str(proof)], work, tt=legacy)
            self.assert_stale(code, out, err)
            (work / "--protocol").unlink()
            code, out, err = self.run_native(["prove", str(proof)], work, tt=legacy)
            self.assert_stale(code, out, err)


@unittest.skipIf(os.name == "nt", "POSIX shell kernel stubs")
class StaleMessageParityTest(unittest.TestCase):
    """Issue #75: the native binary words a stale kernel like xiryu-forge/delegate.py (`gave exit 0 and '...'`), not with Rust
    Debug text (`gave exit Some(0)`), for both `xiryu-kernel` (`check`) and `xiryu-tt` (`prove`). `prove` is native
    only since Issue #137 P2b, so its message is checked against the expected text alone."""

    def test_native_and_python_messages_match(self):
        import subprocess

        native = next((p for p in (REPO / "xiryu-forge-rs" / "target" / sub / "xiryu" for sub in ("release", "debug"))
                       if p.is_file() and os.access(p, os.X_OK)), None)
        if native is None:
            self.fail("native xiryu binary not built (Issue #137: the Rust implementation is required)")
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            spec = tmp / "s.xry"
            spec.write_text(VERIFIED_SPEC, encoding="utf-8")
            cases = [
                ("XIRYU_KERNEL", "xiryu-kernel", ["check", str(spec)]),
                ("XIRYU_TT", "xiryu-tt", ["prove", str(EXAMPLES / "poc_theorem/add_zero.xrytt")]),
            ]
            for var, tool, argv in cases:
                stub = write_exe(tmp / f"old-{tool}", f"#!/bin/sh\necho '{tool} protocol 1'\nexit 0\n")
                alias = tmp / f"linked-{tool}"
                alias.symlink_to(stub.name)
                for path in (stub, alias):
                    env = {**os.environ, var: str(path)}
                    runs = {
                        name: subprocess.run([*exe, *argv], capture_output=True, text=True, encoding="utf-8", env=env,
                                             timeout=120)
                        for name, exe in (("python", [sys.executable, str(CLI)]), ("native", [str(native)]))
                        if name == "native" or argv[0] != "prove"
                    }
                    with self.subTest(tool=tool, path=path):
                        want = (f"{STALE} ({stub.resolve()}: `--protocol` gave exit 0 and '{tool} protocol 1', "
                                f"expected '{tool} protocol 2')\n")
                        self.assertIn("native", runs)
                        for name, r in runs.items():
                            self.assertEqual((name, r.returncode, r.stdout, r.stderr), (name, 2, "", want))


class RealKernelsAnswerTest(unittest.TestCase):
    @requires_kernel
    def test_kernel_protocol_line(self):
        import subprocess

        r = subprocess.run([str(KERNEL_BIN), "--protocol"], capture_output=True, stdin=subprocess.DEVNULL)
        self.assertEqual((r.returncode, r.stdout), (0, b"xiryu-kernel protocol 2\n"), r.stderr)

    @requires_tt
    def test_tt_protocol_line(self):
        import subprocess

        r = subprocess.run([str(TT_BIN), "--protocol"], capture_output=True, stdin=subprocess.DEVNULL)
        self.assertEqual((r.returncode, r.stdout), (0, b"xiryu-tt protocol 2\n"), r.stderr)


if __name__ == "__main__":
    unittest.main()
