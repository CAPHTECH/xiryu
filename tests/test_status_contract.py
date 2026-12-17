"""CLI status / exit-code contract (README "Results and exit codes").

check: VERIFIED 0, VIOLATION 1, SPEC ERROR / ERROR 2, INCONCLUSIVE / VACUOUS 3, REJECTED 4.
meta:  0 only if every mutant is a VIOLATION; INCONCLUSIVE/VACUOUS/... mutants are UNDECIDED.
"""
import contextlib
import io
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import CLI, KERNEL_BIN, requires_cadical, requires_kernel, result_line, run_cli, run_xiryu, speaks_protocol

CTI_TITLE = "Counterexample-to-Induction (CTI) Trace (Step 0 may be unreachable):"

# spec text -> fragment of the one-line SPEC ERROR message
SPEC_ERRORS = {
    "mode BMC\nvar a\nforbid a\n": "Unknown mode 'BMC'",
    "var a\nforbid b\n": "Undeclared variable 'b'",
    "var a\nfoo a\nforbid a\n": "Unsupported syntax: foo a",
    "": "needs at least one `forbid`",
    "steps x\nvar a\nforbid a\n": "`steps` needs a non-negative integer",
    # `steps -1` used to produce zero phases and print VERIFIED for a violated spec
    "steps -1\nvar a\ninit a\nforbid a\n": "`steps` needs a non-negative integer",
    "int c\nforbid c==0\n": "`int` needs the form",
    "enum s\nforbid s==a\n": "`enum` needs the form",
    "var a\nrule a -> next.a\nforbid a\n": "only allowed in `trans`",
    "mode ltl\nsteps 1\nvar a\nforbid a\n": "`forbid` is a safety property",
}

# k-induction: `armed` is unreachable but not inductive without the helper `forbid armed`.
CTI_SPEC = """mode induction
steps 1
var armed
var fired
init not armed
init not fired
trans next.armed -> armed
trans next.fired -> armed
forbid fired
"""

# Real violation at depth 2, but steps 0: base case passes, step fails -> INCONCLUSIVE, not VERIFIED.
DEEP_SPEC = """mode induction
steps 0
var a
var b
init not a
init not b
trans next.b -> a
forbid b
"""

VACUOUS_SPECS = {
    "bmc": "mode bmc\nsteps 1\nvar a\ninit a\nrule not a\nforbid a\n",
    "induction": "mode induction\nsteps 1\nvar a\nvar b\nrule a or b\nrule not a\nrule not b\nforbid a\n",
    "ltl": "mode ltl\nsteps 1\nvar a\ninit a\ninit not a\neventually a\n",
}

# All mutants of this steps-0 induction spec only break the inductive step: none is "caught".
META_UNDECIDED_SPEC = """mode induction
steps 0
var a
var b
init not a
init not b
trans next.a -> a
trans next.b -> a
forbid a
forbid b
"""


def write(tmp: str, text: str, name: str = "spec.xry") -> str:
    p = Path(tmp) / name
    p.write_text(text)
    return str(p)


class SpecErrorTest(unittest.TestCase):
    """Spec errors are detected before any solver call, so no tool is needed."""

    def assert_spec_error(self, proc, fragment):
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        lines = proc.stderr.strip().splitlines()
        self.assertEqual(len(lines), 1, proc.stderr)
        self.assertTrue(lines[0].startswith("[xiryu] SPEC ERROR: "), lines[0])
        self.assertIn(fragment, lines[0])
        self.assertIsNone(result_line(proc.stdout))

    def test_check_spec_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            for text, fragment in SPEC_ERRORS.items():
                with self.subTest(spec=text):
                    self.assert_spec_error(run_cli("check", write(tmp, text)), fragment)

    def test_meta_spec_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_xiryu("meta", write(tmp, "var a\nforbid b\n"))  # native only (Issue #137 P2b)
        self.assert_spec_error(proc, "Undeclared variable 'b'")
        self.assertNotIn("[meta]", proc.stdout)

    def test_unreadable_input_is_error_not_result(self):
        for cmd, name in (("check", "nope.xry"), ("meta", "nope.xry"), ("prove", "nope.xrytt")):
            with self.subTest(cmd=cmd):
                with tempfile.TemporaryDirectory() as tmp:
                    # meta / prove are native only (Issue #137 P2b); check stays on its delegated host xiryu-forge/delegate.py.
                    proc = (run_cli if cmd == "check" else run_xiryu)(cmd, str(Path(tmp) / name))
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                lines = proc.stderr.strip().splitlines()
                self.assertEqual(len(lines), 1, proc.stderr)
                self.assertTrue(lines[0].startswith("[xiryu] ERROR: cannot read "), lines[0])
                self.assertEqual(proc.stdout, "")


@requires_cadical
@requires_kernel
class CheckStatusTest(unittest.TestCase):
    def check(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            return run_cli("check", write(tmp, text))

    def test_vacuous_in_every_mode(self):
        for mode, text in VACUOUS_SPECS.items():
            with self.subTest(mode=mode):
                proc = self.check(text)
                self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
                self.assertEqual(result_line(proc.stdout), "VACUOUS")
                self.assertIn("[xiryu] Detail: init + rule constraints are contradictory", proc.stdout)
                self.assertIn("kernel-certified: VERIFIED (UNSAT)", proc.stdout)
                self.assertIn("VERIFIED would be meaningless", proc.stdout)

    def test_vacuous_control_without_contradiction(self):
        # same bmc spec without `rule not a`: a real violation at step 0
        proc = self.check(VACUOUS_SPECS["bmc"].replace("rule not a\n", ""))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout), "VIOLATION")

    def test_inductive_step_failure_is_inconclusive_with_cti(self):
        proc = self.check(CTI_SPEC)
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout), "INCONCLUSIVE")
        self.assertIn(CTI_TITLE, proc.stdout)
        self.assertNotIn("Counterexample Trace:", proc.stdout)
        steps = [l.strip() for l in proc.stdout.splitlines() if l.strip().startswith("Step ")]
        self.assertEqual(len(steps), 3)  # steps + 2 states
        self.assertIn("armed", steps[0].split(": ", 1)[1].split(", "))  # Step 0 violates init
        self.assertIn("counterexample to induction (CTI)", proc.stdout)
        self.assertIn("helper `forbid`", proc.stdout)
        self.assertIn("no violation within 1 steps from init", proc.stdout)

    def test_helper_forbid_turns_cti_into_proof(self):
        proc = self.check(CTI_SPEC + "forbid armed\n")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("[xiryu] Detail: INFINITE-STEP VERIFIED (k-Induction)", proc.stdout)

    def test_deeper_real_violation_is_inconclusive_not_verified(self):
        proc = self.check(DEEP_SPEC)
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout), "INCONCLUSIVE")
        # with enough steps the base case finds it
        proc = self.check(DEEP_SPEC.replace("steps 0", "steps 2"))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout), "VIOLATION")
        self.assertIn("Counterexample Trace:", proc.stdout)

    def test_induction_base_case_violation_stays_violation(self):
        proc = self.check(CTI_SPEC.replace("init not fired\n", ""))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout), "VIOLATION")
        self.assertIn("Counterexample Trace:", proc.stdout)
        self.assertNotIn("CTI", proc.stdout)

    def test_bounded_details(self):
        proc = self.check("mode bmc\nsteps 2\nvar a\ninit not a\ntrans next.a -> a\nforbid a\n")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("[xiryu] Detail: VERIFIED UP TO 2 STEPS (BMC)", proc.stdout)
        proc = self.check("mode ltl\nsteps 3\nvar a\ninit a\ntrans a -> next.a\neventually a\n")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("[xiryu] Detail: NO LASSO WITHIN 3 STEPS (bounded LTL)", proc.stdout)


@requires_cadical
class RejectedExitCodeTest(unittest.TestCase):
    """A kernel that refuses the certificate -> REJECTED, exit 4 (not 1 like VIOLATION)."""

    REJECT_ALL = "#!/bin/sh\necho 'REJECTED: fake' >&2\nexit 1\n"

    def run_main(self, spec_text, kernel_script=REJECT_ALL):
        import importlib.util
        import runner

        spec = importlib.util.spec_from_file_location("xiryu_cli", CLI)
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "fake-kernel"
            fake.write_text(speaks_protocol(kernel_script.replace("@TMP@", tmp)))
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            path = write(tmp, spec_text)
            with mock.patch.object(runner, "KERNEL_BIN", fake), \
                 mock.patch.object(sys, "argv", ["xiryu", "check", path]), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as cm:
                    cli.main()
        return cm.exception.code, out.getvalue(), err.getvalue()

    def test_rejected_verification_phase(self):
        code, out, err = self.run_main("mode bmc\nsteps 1\nvar a\ninit not a\ntrans next.a -> a\nforbid a\n")
        self.assertEqual(code, 4, out + err)
        self.assertEqual(result_line(out), "REJECTED")
        self.assertIn("[xiryu] Detail: REJECTED: fake", out)

    @requires_kernel
    def test_rejected_vacuity_certificate(self):
        # The VACUOUS claim is an UNSAT claim and goes through the kernel too. This fake
        # kernel rejects only the first certificate (the vacuity check) and delegates the
        # rest to the real kernel, so a runner that ignored that rejection would go on and
        # print VERIFIED for the contradictory spec.
        reject_first = (
            "#!/bin/sh\n"
            "if [ ! -e '@TMP@/seen' ]; then touch '@TMP@/seen'; echo 'REJECTED: fake' >&2; exit 1; fi\n"
            f"exec '{KERNEL_BIN}' \"$@\"\n"
        )
        code, out, err = self.run_main(VACUOUS_SPECS["bmc"], reject_first)
        self.assertEqual(code, 4, out + err)
        self.assertEqual(result_line(out), "REJECTED")
        self.assertIn("[xiryu] Detail: REJECTED: fake", out)
        self.assertNotIn("VACUOUS", out)


@requires_cadical
@requires_kernel
class MetaStatusTest(unittest.TestCase):
    def meta(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            return run_xiryu("meta", write(tmp, text))  # native only (Issue #137 P2b)

    def test_inconclusive_mutants_are_not_caught(self):
        proc = self.meta(META_UNDECIDED_SPEC)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(
            proc.stdout.strip().splitlines(),
            [
                "[meta] Base spec: VERIFIED",
                "[meta] UNDECIDED (mutant -> INCONCLUSIVE; not counted as caught): 'spec.xry:7: trans next.a -> a'",
                "[meta] UNDECIDED (mutant -> INCONCLUSIVE; not counted as caught): 'spec.xry:8: trans next.b -> a'",
            ],
        )

    def test_same_mutants_caught_with_enough_steps(self):
        proc = self.meta(META_UNDECIDED_SPEC.replace("steps 0", "steps 1"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.count("[meta] PASS (caught):"), 2)

    def test_base_must_be_verified(self):
        for text, status in ((CTI_SPEC, "INCONCLUSIVE"), (VACUOUS_SPECS["bmc"], "VACUOUS")):
            with self.subTest(status=status):
                proc = self.meta(text)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(f"[meta] Base spec: {status}", proc.stdout)
                self.assertIn("[meta] FAIL: Base spec must be VERIFIED", proc.stdout)
                self.assertNotIn("PASS", proc.stdout)


if __name__ == "__main__":
    unittest.main()
