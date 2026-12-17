"""`forge` (native `xiryu`; Issue #137 P2b removed it from xiryu-forge/delegate.py) with a fake LLM command (a local script). Never calls a real LLM or the network."""
import os
import stat
import tempfile
import unittest
from pathlib import Path

from helpers import EXAMPLES, requires_cadical, requires_kernel, result_line, run_cli, run_xiryu

REQ = str(EXAMPLES / "poc_approval/requirements.md")

GOOD_SPEC = """mode bmc
steps 3
var submitted
var approved
var paid
init not submitted
init not approved
init not paid
trans next.approved -> submitted or approved
trans next.paid -> approved
trans approved -> next.approved
forbid paid and not approved
"""

# Missing `trans next.paid -> approved`: payment without approval is reachable.
BAD_SPEC = GOOD_SPEC.replace("trans next.paid -> approved\n", "")


def make_llm(tmp: Path, body: str, exit_code: int = 0) -> str:
    """Script that records its stdin (the prompt) and prints `body`."""
    out_file = tmp / "llm_output.txt"
    out_file.write_text(body)
    script = tmp / "fake_llm.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"cat > '{tmp}/prompt.txt'\n"
        f"cat '{out_file}'\n"
        "echo 'fake llm stderr' >&2\n"
        f"exit {exit_code}\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


class ForgeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.out = self.tmp / "generated.xry"

    def tearDown(self):
        self._tmp.cleanup()

    def forge(self, llm: str):
        return run_xiryu("forge", REQ, "-o", str(self.out), "--llm-cmd", llm)

    @requires_cadical
    @requires_kernel
    def test_success_path_strips_code_fences(self):
        llm = make_llm(self.tmp, "```xry\n" + GOOD_SPEC + "```\n")
        proc = self.forge(llm)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout), "VERIFIED")
        self.assertEqual(self.out.read_text(), GOOD_SPEC)
        prompt = (self.tmp / "prompt.txt").read_text()
        self.assertIn("# Requirements", prompt)
        self.assertIn((EXAMPLES / "poc_approval/requirements.md").read_text().strip(), prompt)

    @requires_cadical
    @requires_kernel
    def test_violating_spec_reports_trace(self):
        proc = self.forge(make_llm(self.tmp, BAD_SPEC))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout), "VIOLATION")
        self.assertIn("Counterexample Trace:", proc.stdout)

    @requires_cadical
    @requires_kernel
    def test_vacuous_generated_spec_is_not_verified(self):
        # forge uses the same status/exit-code contract as check
        proc = self.forge(make_llm(self.tmp, GOOD_SPEC + "rule submitted\n"))
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout), "VACUOUS")

    def test_garbage_output_is_clean_error(self):
        proc = self.forge(make_llm(self.tmp, "Sure! Here is your spec: approve everything.\n"))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("[forge] Generated .xry is invalid: line 1: Unsupported syntax", proc.stdout)
        self.assertIsNone(result_line(proc.stdout))

    def assert_one_line_error(self, proc, fragment):
        # Tool failures follow the CLI error contract: one `[xiryu] ERROR:` line, exit 2.
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        lines = proc.stderr.strip().splitlines()
        self.assertEqual(len(lines), 1, proc.stderr)
        self.assertTrue(lines[0].startswith("[xiryu] ERROR: "), lines[0])
        self.assertIn(fragment, lines[0])
        self.assertIsNone(result_line(proc.stdout))

    def test_llm_command_failure(self):
        proc = self.forge(make_llm(self.tmp, GOOD_SPEC, exit_code=3))
        self.assert_one_line_error(proc, "LLM command failed")
        self.assertIn("exited with code 3): fake llm stderr", proc.stderr)
        self.assertFalse(self.out.exists())

    def test_llm_command_not_found(self):
        proc = self.forge(str(self.tmp / "no-such-llm"))
        self.assert_one_line_error(proc, "LLM command not found")
        self.assertFalse(self.out.exists())

    # R4 (round 2, N3/N4): the -o file holds the UTF-8 bytes of exactly the verified text,
    # whatever the platform default encoding; LLM stdout and stderr are both decoded strictly.

    def raw_llm(self, stdout: bytes, stderr: bytes = b"") -> str:
        (self.tmp / "out.bin").write_bytes(stdout)
        (self.tmp / "err.bin").write_bytes(stderr)
        script = self.tmp / "raw_llm.sh"
        script.write_text(
            "#!/bin/sh\ncat > /dev/null\n"
            f"cat '{self.tmp}/out.bin'\ncat '{self.tmp}/err.bin' >&2\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        return str(script)

    @requires_cadical
    @requires_kernel
    def test_non_ascii_comment_round_trips_under_any_default_encoding(self):
        spec = GOOD_SPEC + "# café ✓ 犀龍\n"
        for label, extra in (("utf-8 default", {}), ("ascii default", ASCII_LOCALE)):
            with self.subTest(label):
                if self.out.exists():
                    self.out.unlink()
                env = {**os.environ, **extra}
                proc = run_xiryu("forge", REQ, "-o", str(self.out), "--llm-cmd",
                               self.raw_llm(spec.encode("utf-8")), env=env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(result_line(proc.stdout), "VERIFIED")
                self.assertEqual(self.out.read_bytes(), spec.encode("utf-8"))
                again = run_xiryu("check", str(self.out), env=env)
                self.assertEqual((again.returncode, result_line(again.stdout)), (0, "VERIFIED"),
                                 again.stdout + again.stderr)

    def test_non_utf8_llm_stdout_is_error(self):
        proc = self.forge(self.raw_llm(GOOD_SPEC.encode() + b"# caf\xe9\n"))
        self.assert_one_line_error(proc, "non-UTF-8")
        self.assertFalse(self.out.exists())

    def test_non_utf8_llm_stderr_is_error(self):
        proc = self.forge(self.raw_llm(GOOD_SPEC.encode(), b"warn \xff\n"))
        self.assert_one_line_error(proc, "non-UTF-8")
        self.assertFalse(self.out.exists())

    def test_utf8_llm_stderr_is_fine(self):
        # control for the test above: valid UTF-8 diagnostics do not affect the run
        proc = self.forge(self.raw_llm(b"not a spec\n", "警告\n".encode("utf-8")))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("[forge] Generated .xry is invalid", proc.stdout)


# A platform whose default (locale) encoding is ASCII, not UTF-8: C locale with UTF-8 mode
# and locale coercion disabled.
ASCII_LOCALE = {"LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0",
                "PYTHONIOENCODING": ""}


class NonUtf8DefaultEncodingTest(unittest.TestCase):
    """Non-ASCII text in messages never turns the one-line error contract into a traceback."""

    def test_spec_error_with_non_ascii_text_under_ascii_locale(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "s.xry"
            spec.write_bytes("mode bmc\nvar café\n".encode("utf-8"))
            proc = run_cli("check", str(spec), env={**os.environ, **ASCII_LOCALE})
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        lines = proc.stderr.strip().splitlines()
        self.assertEqual(len(lines), 1, proc.stderr)
        self.assertTrue(lines[0].startswith("[xiryu] SPEC ERROR: "), lines[0])

    def test_forge_invalid_non_ascii_spec_under_ascii_locale(self):
        # `[forge] Generated .xry is invalid: ...` goes to stdout and echoes the bad text
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t / "out.bin").write_bytes("mode bmc\nvar café\n".encode("utf-8"))
            script = t / "llm.sh"
            script.write_text(f"#!/bin/sh\ncat > /dev/null\ncat '{t}/out.bin'\n", encoding="utf-8")
            script.chmod(0o755)
            proc = run_xiryu("forge", REQ, "-o", str(t / "g.xry"), "--llm-cmd", str(script),
                           env={**os.environ, **ASCII_LOCALE})
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("[forge] Generated .xry is invalid: line 2: Invalid name", proc.stdout)

    def test_help_under_ascii_locale(self):
        proc = run_cli("--help", env={**os.environ, **ASCII_LOCALE})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("usage: xiryu", proc.stdout)

if __name__ == "__main__":
    unittest.main()
