"""Error contract: every tool spawn / IO / decode / protocol failure is one line
`[xiryu] ERROR: <msg>` on stderr with exit 2 (never a traceback, never a verdict), and a
kernel that dies abnormally is an ERROR, not a REJECTED certificate or proof."""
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

from helpers import (CLI, EXAMPLES, REPO, cadical_path, speaks_protocol, requires_cadical, requires_kernel, requires_tt,
                     result_line, run_xiryu)

SPEC = str(EXAMPLES / "poc_approval/approval.xry")
VIOLATING = "mode bmc\nsteps 1\nvar a\ninit a\nforbid a\n"
REQ = str(EXAMPLES / "poc_approval/requirements.md")


def script(tmp: Path, name: str, body: str) -> str:
    p = tmp / name
    p.write_bytes(body.encode() if isinstance(body, str) else body)
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return str(p)


def run(args, env=None, cwd=REPO):
    return subprocess.run([sys.executable, str(CLI), *args], cwd=cwd, capture_output=True, text=True,
                          timeout=120, env=env if env is not None else os.environ.copy())


def run_native(args, env=None, cwd=REPO):
    """The native `xiryu` binary, for the commands it runs itself (meta, forge, prove; Issue #137 P2b removed them
    from xiryu-forge/delegate.py). The same error contract holds there: one `[xiryu] ERROR:` line, exit 2."""
    return run_xiryu(*map(str, args), env=env, cwd=cwd)


class ErrorAssertions(unittest.TestCase):
    def assert_error(self, proc, fragment=""):
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        lines = proc.stderr.strip().splitlines()
        self.assertEqual(len(lines), 1, proc.stderr)
        self.assertTrue(lines[0].startswith("[xiryu] ERROR: "), lines[0])
        self.assertIn(fragment, lines[0])
        self.assertIsNone(result_line(proc.stdout))
        self.assertIsNone(result_line(proc.stdout, "[xiryu-tt] Result: "))


class SolverSpawnAndProtocolTest(ErrorAssertions):
    def with_solver(self, body, args=("check", SPEC), runner=run):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["XIRYU_CADICAL"] = script(Path(tmp), "cadical", body)
            return runner(args, env)

    def test_missing_interpreter(self):
        # executable bit set, but the interpreter does not exist: spawn fails with OSError
        self.assert_error(self.with_solver("#!/nonexistent/interpreter\n"), "cannot run CaDiCaL")

    def test_missing_interpreter_meta(self):
        self.assert_error(self.with_solver("#!/nonexistent/interpreter\n", ("meta", SPEC), run_native), "cannot run CaDiCaL")

    def test_malformed_model_token(self):
        self.assert_error(self.with_solver("#!/bin/sh\necho 's SATISFIABLE'\necho 'v 1 x 0'\nexit 10\n"),
                          "model")

    def test_undecodable_output(self):
        self.assert_error(self.with_solver(b"#!/bin/sh\nprintf 's SATISFIABLE\\nv \\377 0\\n'\nexit 10\n"),
                          "CaDiCaL")

    def test_solver_killed_by_signal(self):
        self.assert_error(self.with_solver("#!/bin/sh\nkill -9 $$\n"), "CaDiCaL")

    @requires_cadical
    @requires_kernel
    def test_unsat_without_proof_file(self):
        # claims UNSAT but writes no DRAT file: protocol failure, not a kernel verdict
        self.assert_error(self.with_solver("#!/bin/sh\necho 's UNSATISFIABLE'\nexit 20\n"), "proof")


class RelativeSolverPathTest(unittest.TestCase):
    @requires_cadical
    @requires_kernel
    def test_relative_xiryu_cadical_is_resolved(self):
        """A bare relative XIRYU_CADICAL is checked relative to cwd; the same file must be
        run (not a PATH lookup of the same name)."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "cwd").mkdir()
            (tmp / "bin").mkdir()
            marker = tmp / "used"
            script(tmp / "cwd", "mysolver",
                   f"#!/bin/sh\ntouch '{marker}'\nexec '{cadical_path()}' \"$@\"\n")
            # a different executable with the same name on PATH that must not be used
            script(tmp / "bin", "mysolver", "#!/bin/sh\necho 'c wrong solver' >&2\nexit 1\n")
            env = os.environ.copy()
            env["XIRYU_CADICAL"] = "mysolver"
            env["PATH"] = f"{tmp / 'bin'}{os.pathsep}{env.get('PATH', '')}"
            proc = run(["check", SPEC], env, cwd=tmp / "cwd")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(result_line(proc.stdout), "VERIFIED")
            self.assertTrue(marker.exists())

    def test_find_cadical_returns_absolute_path(self):
        import runner

        with tempfile.TemporaryDirectory() as tmp:
            script(Path(tmp), "mysolver", "#!/bin/sh\nexit 1\n")
            old = os.getcwd()
            os.chdir(tmp)
            try:
                with mock.patch.dict(os.environ, {"XIRYU_CADICAL": "mysolver"}):
                    found = runner.find_cadical()
            finally:
                os.chdir(old)
            self.assertEqual(found, str(Path(tmp).resolve() / "mysolver"))


class KernelAbnormalExitTest(ErrorAssertions):
    """Drive the CLI in-process with a fake kernel binary."""

    def run_main(self, argv, kernel_body, attr="KERNEL_BIN"):
        import importlib.util
        import runner

        spec = importlib.util.spec_from_file_location("xiryu_cli", CLI)
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(script(Path(tmp), "fake-kernel", speaks_protocol(kernel_body, attr)))
            with mock.patch.object(runner, attr, fake), \
                 mock.patch.object(sys, "argv", ["xiryu", *argv]), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as cm:
                    cli.main()
        return subprocess.CompletedProcess(argv, cm.exception.code, out.getvalue(), err.getvalue())

    @requires_cadical
    def test_drat_kernel_killed_by_signal(self):
        self.assert_error(self.run_main(["check", SPEC], "#!/bin/sh\nkill -9 $$\n"), "xiryu-kernel")

    @requires_cadical
    def test_drat_kernel_panic_exit(self):
        self.assert_error(self.run_main(["check", SPEC], "#!/bin/sh\necho 'panicked' >&2\nexit 101\n"),
                          "xiryu-kernel")

    @requires_cadical
    def test_drat_kernel_missing_interpreter(self):
        self.assert_error(self.run_main(["check", SPEC], "#!/nonexistent/interpreter\n"), "xiryu-kernel")

    def run_native_tt(self, argv, tt_body):
        """`prove` is native only (Issue #137 P2b): the fake xiryu-tt goes in through `XIRYU_TT`."""
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["XIRYU_TT"] = script(Path(tmp), "fake-tt", speaks_protocol(tt_body, "TT_BIN"))
            return run_native(argv, env)

    def test_tt_killed_by_signal(self):
        proof = str(EXAMPLES / "poc_theorem/add_zero.xrytt")
        self.assert_error(self.run_native_tt(["prove", proof], "#!/bin/sh\nkill -9 $$\n"), "xiryu-tt")

    def test_tt_io_error_exit(self):
        proof = str(EXAMPLES / "poc_theorem/add_zero.xrytt")
        self.assert_error(self.run_native_tt(["prove", proof], "#!/bin/sh\necho 'io' >&2\nexit 2\n"),
                          "xiryu-tt")

    def test_tt_internal_error_exit_2_is_error_not_rejected(self):
        # xiryu-tt's fresh-name counter overflow (an internal limit, not a wrong proof) exits 2
        proof = str(EXAMPLES / "poc_theorem/add_zero.xrytt")
        msg = "ERROR: internal error: fresh-name counter overflow (no verdict)"
        self.assert_error(self.run_native_tt(["prove", proof], f"#!/bin/sh\necho '{msg}' >&2\nexit 2\n"),
                          f"xiryu-tt stopped without a verdict (exit 2): {msg}")

    def test_tt_undecodable_output(self):
        proof = str(EXAMPLES / "poc_theorem/add_zero.xrytt")
        self.assert_error(self.run_native_tt(["prove", proof], b"#!/bin/sh\nprintf 'QED \\377\\n'\nexit 0\n"),
                          "xiryu-tt")

    def test_tt_rejection_is_still_rejected(self):
        proof = str(EXAMPLES / "poc_theorem/add_zero.xrytt")
        proc = self.run_native_tt(["prove", proof], "#!/bin/sh\necho 'REJECTED [x]: no' >&2\nexit 1\n")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout, "[xiryu-tt] Result: "), "REJECTED")


class TempIoErrorTest(ErrorAssertions):
    """Temporary-file IO failures (e.g. a full disk) are ERRORs, not tracebacks."""

    def run_main(self, argv):
        import importlib.util
        import runner

        spec = importlib.util.spec_from_file_location("xiryu_cli", CLI)
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        out, err = io.StringIO(), io.StringIO()
        full = OSError(28, "No space left on device")
        with mock.patch.object(runner.tempfile, "gettempdir", side_effect=full), \
             mock.patch.object(sys, "argv", ["xiryu", *argv]), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                cli.main()
        return subprocess.CompletedProcess(argv, cm.exception.code, out.getvalue(), err.getvalue())

    @requires_cadical
    def test_check(self):
        self.assert_error(self.run_main(["check", SPEC]), "No space left on device")

    @requires_tt
    def test_prove(self):
        # Native `prove` (Issue #137 P2b): a temporary directory that cannot be created is an ERROR, not a verdict.
        env = os.environ.copy()
        for var in ("TMPDIR", "TMP", "TEMP"):
            env[var] = str(REPO / "no-such-dir" / "tmp")
        self.assert_error(run_native(["prove", str(EXAMPLES / "poc_theorem/add_zero.xrytt")], env),
                          "temporary file error")


def make_llm(tmp: Path, body: str) -> str:
    out = tmp / "llm_out.txt"
    out.write_text(body)
    return script(tmp, "llm.sh", f"#!/bin/sh\ncat >/dev/null\ncat '{out}'\n")


GOOD = "mode bmc\nsteps 1\nvar a\ninit not a\ntrans next.a -> a\nforbid a\n"


class ForgeErrorTest(ErrorAssertions):
    """`forge` is native only (Issue #137 P2b)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_missing_requirements(self):
        proc = run_native(["forge", str(self.tmp / "nope.md"), "-o", str(self.tmp / "o.xry"),
                    "--llm-cmd", make_llm(self.tmp, GOOD)])
        self.assert_error(proc, "cannot read")

    def test_unwritable_output(self):
        # The native `forge` creates a missing parent directory (xiryu.py did not), so the parent here is a file.
        (self.tmp / "a-file").write_text("x")
        proc = run_native(["forge", REQ, "-o", str(self.tmp / "a-file" / "o.xry"),
                           "--llm-cmd", make_llm(self.tmp, GOOD)])
        self.assert_error(proc, "cannot write")

    def test_empty_llm_cmd(self):
        for cmd in ("", "   "):
            with self.subTest(cmd=cmd):
                self.assert_error(run_native(["forge", REQ, "-o", str(self.tmp / "o.xry"), "--llm-cmd", cmd]),
                                  "--llm-cmd")
        self.assertFalse((self.tmp / "o.xry").exists())

    def test_unparsable_llm_cmd(self):
        self.assert_error(run_native(["forge", REQ, "-o", str(self.tmp / "o.xry"), "--llm-cmd", "'unterminated"]),
                          "--llm-cmd")

    def test_llm_not_found(self):
        self.assert_error(run_native(["forge", REQ, "-o", str(self.tmp / "o.xry"), "--llm-cmd", str(self.tmp / "nope")]),
                          "LLM command not found")

    def test_llm_undecodable_output(self):
        llm = script(self.tmp, "llm.sh", b"#!/bin/sh\ncat >/dev/null\nprintf 'var \\377\\n'\n")
        self.assert_error(run_native(["forge", REQ, "-o", str(self.tmp / "o.xry"), "--llm-cmd", llm]), "LLM")

    def test_solver_failure_is_not_invalid_spec(self):
        # A solver protocol failure while checking a *valid* generated spec is an ERROR,
        # not "Generated .xry is invalid".
        env = os.environ.copy()
        env["XIRYU_CADICAL"] = script(self.tmp, "cadical", "#!/bin/sh\necho 's SATISFIABLE'\necho 'v 1 x 0'\nexit 10\n")
        proc = run_native(["forge", REQ, "-o", str(self.tmp / "o.xry"), "--llm-cmd", make_llm(self.tmp, GOOD)], env)
        self.assert_error(proc, "model")
        self.assertNotIn("Generated .xry is invalid", proc.stdout)


def _load_cli():
    import importlib.util

    spec = importlib.util.spec_from_file_location("xiryu_cli_error_contract", CLI)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    return cli


def _run_main(cli, argv, *patches):
    """`cli.main()` in this process with `argv`; returns (exit code, stdout, stderr). Fails if main() returns."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(mock.patch.object(sys, "argv", ["xiryu", *argv]))
        stack.enter_context(contextlib.redirect_stdout(out))
        stack.enter_context(contextlib.redirect_stderr(err))
        try:
            cli.main()
        except SystemExit as e:
            return e.code, out.getvalue(), err.getvalue()
    raise AssertionError(f"main() returned without exiting (exit 0) for {argv}: {out.getvalue()}{err.getvalue()}")


class InterleavedDomainSpecsTest(unittest.TestCase):
    def test_flags_between_specs_keep_order(self):
        cli = _load_cli()
        for cmd in (["domain", "verify", "approval_flow"], ["check", "--domain", "approval_flow"]):
            with self.subTest(cmd=cmd):
                dispatch = mock.Mock(side_effect=SystemExit(0))
                code, out, err = _run_main(cli, [*cmd, "a", "--verbose", "b", "--auto-steps", "c"],
                                           mock.patch.object(cli, "_dispatch", dispatch))
                self.assertEqual((code, out, err), (0, "", ""))
                args = dispatch.call_args.args[0]
                self.assertEqual(args.specs, list(map(Path, "abc")))
                self.assertTrue(args.verbose)
                self.assertEqual(args.auto_steps, 32)


class DispatchFailClosedTest(unittest.TestCase):
    """Issue #64: a command that argparse accepts but `_dispatch` has no branch for is an ERROR (exit 2), not exit 0."""

    def test_every_subcommand_has_a_dispatch_branch(self):
        import ast
        import re

        tree = ast.parse(CLI.read_text(encoding="utf-8"))
        [fn] = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_dispatch"]
        handled: dict[str, set[str]] = {"cmd": set(), "trace_cmd": set(), "domain_cmd": set()}
        for node in ast.walk(fn):
            if (isinstance(node, ast.Compare) and isinstance(node.left, ast.Attribute)
                    and isinstance(node.left.value, ast.Name) and node.left.value.id == "args"
                    and node.left.attr in handled and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq)
                    and isinstance(node.comparators[0], ast.Constant)):
                handled[node.left.attr].add(node.comparators[0].value)

        def choices(*argv):
            p = run([*argv, "--help"])
            self.assertEqual(p.returncode, 0, p.stderr)
            m = re.search(r"\{([a-z,\-]+)\}", p.stdout)
            self.assertIsNotNone(m, p.stdout)
            return set(m.group(1).split(","))

        self.assertEqual(handled["cmd"], choices())
        self.assertEqual(handled["trace_cmd"], choices("trace"))
        self.assertEqual(handled["domain_cmd"], choices("domain"))

    def test_unhandled_command_is_an_error(self):
        import argparse

        cli = _load_cli()
        for ns, shown in ((argparse.Namespace(cmd="bogus"), "'bogus'"),
                          (argparse.Namespace(cmd="trace", trace_cmd="bogus"), "'trace bogus'"),
                          (argparse.Namespace(cmd="domain", domain_cmd="bogus"), "'domain bogus'")):
            with self.subTest(ns=ns):
                code, out, err = _run_main(cli, ["check", "x.xry"],
                                           mock.patch.object(argparse.ArgumentParser, "parse_known_args", return_value=(ns, [])))
                self.assertEqual((code, out), (2, ""), err)
                self.assertEqual(err, f"[xiryu] ERROR: internal error: no handler for command {shown}; no verdict\n")


class TraceUnexpectedExceptionTest(unittest.TestCase):
    """Issue #67: an unexpected exception in serial `trace refine` or `trace attest` is an ERROR (exit 2, no
    verdict), not a traceback whose exit 1 reads as REFINEMENT_VIOLATED. (`trace check` is native since Issue #137
    P4b: `test_native_trace_check_resource_limit_exits_2` below.)"""

    TR = EXAMPLES / "trace_refine"
    SA = EXAMPLES / "source_attest"

    def cases(self):
        import source_attest
        import trace_refine

        return (
            ("trace refine", ["trace", "refine", str(self.TR / "approval.xry"), str(self.TR / "obs.toml"),
                              str(self.TR / "good.json")], mock.patch.object(trace_refine, "check_traces")),
            ("trace attest", ["trace", "attest", str(self.SA / "order.xry"), str(self.SA / "obs.toml"),
                              str(self.SA / "trace.json"), "--lcov", str(self.SA / "mock.lcov")],
             mock.patch.object(source_attest, "attest")),
        )

    def test_unexpected_exception_exits_2(self):
        cli = _load_cli()
        for name, argv, patch in self.cases():
            for exc, label in ((KeyError("boom"), "internal error (KeyError)"),
                               (RecursionError("deep"), "resource limit (RecursionError)")):
                with self.subTest(command=name, exc=type(exc).__name__):
                    patch.kwargs["side_effect"] = exc
                    code, out, err = _run_main(cli, argv, patch)
                    self.assertEqual((code, out), (2, ""), err)
                    self.assertNotIn("Traceback", err)
                    self.assertEqual(len(err.splitlines()), 1, err)
                    self.assertTrue(err.startswith(f"[xiryu] ERROR: {name}: {label}"), err)
                    self.assertIn("no verdict", err)

    def test_native_trace_check_resource_limit_exits_2(self):
        """The native `trace check` (Issue #137 P4b) in the reduced form of the cases above: no function can be
        patched in the binary, so the memory cap (`XIRYU_MAX_MEMORY_MB`, Issue #136) stands in for MemoryError.
        The run is one `[xiryu] ERROR ...; no verdict` line, exit 2, nothing on stdout."""
        from native_cli import native_xiryu

        with tempfile.TemporaryDirectory() as td:
            spec = Path(td) / "s.xry"
            spec.write_text("mode bmc\nsteps 1\nvar x\ninit not x\ntrans not next.x\nforbid x\n", encoding="utf-8")
            trace = Path(td) / "t.json"
            steps = ", ".join('{"state": {"x": false}}' for _ in range(50_000))
            trace.write_text('{"steps": [' + steps + "]}", encoding="utf-8")
            env = {**os.environ, "XIRYU_MAX_MEMORY_MB": "1"}
            for argv in (["trace", "check", str(spec), str(trace)], ["trace", "check", "--json", str(spec), str(trace)]):
                with self.subTest(argv=argv[:3]):
                    p = subprocess.run([str(native_xiryu()), *argv], capture_output=True, text=True, encoding="utf-8",
                                       env=env, timeout=120)
                    self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
                    self.assertEqual(p.stderr, "[xiryu] ERROR: memory limit of 1 MiB exceeded; no verdict\n")
            # Without the cap the same run has a verdict (the cap, not the input, stopped it).
            p = subprocess.run([str(native_xiryu()), "trace", "check", str(spec), str(trace)], capture_output=True,
                               text=True, encoding="utf-8", timeout=120)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("[trace] Result: CONFORMS", p.stdout)

    def test_reported_errors_pass_through(self):
        import runner

        cli = _load_cli()
        for name, argv, patch in self.cases():
            with self.subTest(command=name):
                patch.kwargs["side_effect"] = runner.XiryuError("plain error")
                code, out, err = _run_main(cli, argv, patch)
                self.assertEqual((code, out, err), (2, "", "[xiryu] ERROR: plain error\n"))


if __name__ == "__main__":
    unittest.main()


class FailClosedCrashTest(ErrorAssertions):
    """Issue #137: exit 1 comes only from a VIOLATION. Any exception on the xiryu-forge/delegate.py paths (MemoryError /
    RecursionError of #136, an internal error, a failure before dispatch or at import time) is one
    `[xiryu] ERROR ...; no verdict` line and exit 2, and an aborted run leaves no verdict on stdout, even
    when it fails after the verdict line was printed. Errors are raised through patched functions inside the
    real command, so the tests run the same on every OS (no RLIMIT)."""

    DRIVER = (
        "import runpy, sys\n"
        "sys.path[:0] = [{forge!r}, {repo!r}]\n"
        "from unittest import mock\n"
        "import importlib\n"
        "{pre}\n"
        "def boom(*a, **k):\n"
        "    raise {exc}('injected')\n"
        "with mock.patch.object(importlib.import_module({module!r}), {attr!r}, boom):\n"
        "    sys.argv = ['xiryu-forge/delegate.py', *{argv!r}]\n"
        "    runpy.run_path({cli!r}, run_name='__main__')\n"
    )

    def run_with(self, module: str, attr: str, exc: str, argv: list[str], pre: str = "",
                 env: dict | None = None) -> subprocess.CompletedProcess:
        code = self.DRIVER.format(forge=str(REPO / "xiryu-forge"), repo=str(REPO), module=module, attr=attr,
                                  exc=exc, argv=argv, cli=str(CLI), pre=pre)
        return subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=120,
                              env=env)

    def assert_aborted(self, p: subprocess.CompletedProcess, exc: str) -> None:
        self.assert_error(p, exc)
        self.assertIn("no verdict", p.stderr)
        # Progress before the verdict (a `=== spec ===` header) may stay; no verdict line and no report may.
        self.assertNotIn("Result:", p.stdout)
        self.assertNotIn("Summary:", p.stdout)
        self.assertNotIn("{", p.stdout)
        self.assertEqual([ln for ln in p.stdout.splitlines() if not ln.startswith("=== ")], [], p.stdout)

    def test_exceptions_in_commands_exit_2(self):
        with tempfile.TemporaryDirectory() as td:
            spec = Path(td) / "s.xry"
            spec.write_text(VIOLATING, encoding="utf-8")
            trace = Path(td) / "t.json"
            trace.write_text('{"steps": []}', encoding="utf-8")
            cases = (
                ("runner", "verify_text", ["check", "--json", str(spec)]),
                ("runner", "verify_text", ["check", "--json-out", str(Path(td) / "o.json"), str(spec)]),
                ("runner", "verify_text", ["check", str(spec)]),
            )
            for module, attr, argv in cases:
                for exc in ("MemoryError", "RecursionError", "ValueError", "KeyError"):
                    with self.subTest(argv=argv[:2], exc=exc):
                        p = self.run_with(module, attr, exc, argv)
                        self.assert_error(p, exc)
                        self.assertIn("no verdict", p.stderr)

    def test_failure_after_the_verdict_line_leaves_no_verdict(self):
        # The verdict is printed (human: `[xiryu] Result: VIOLATION`; JSON: the report), then formatting the
        # counterexample or serializing the report fails.
        with tempfile.TemporaryDirectory() as td:
            spec = Path(td) / "s.xry"
            spec.write_text(VIOLATING, encoding="utf-8")
            cases = (
                ("agent_output", "format_trace", ["check", str(spec)]),
                ("agent_output", "format_trace", ["check", "--full-trace", str(spec), str(spec)]),
                ("agent_output", "scope_line", ["check", str(spec)]),
                ("agent_output", "dumps_compact", ["check", "--json", str(spec)]),
                ("agent_output", "dumps_compact", ["check", "--json-out", str(Path(td) / "o.json"), str(spec)]),
            )
            for module, attr, argv in cases:
                for exc in ("MemoryError", "ValueError"):
                    with self.subTest(argv=argv[:3], attr=attr, exc=exc):
                        self.assert_aborted(self.run_with(module, attr, exc, argv), exc)
            # A trace that cannot be diff-compressed (DiffError) after the verdict line: one ERROR line, exit 2,
            # and the verdict is dropped too.
            for argv in (["check", str(spec)], ["check", "--json-out", str(Path(td) / "o.json"), str(spec)]):
                with self.subTest(argv=argv[:2], exc="DiffError"):
                    p = self.run_with("agent_output", "format_trace", "DiffError", argv,
                                      pre="from agent_output import DiffError")
                    self.assert_error(p, "injected")
                    self.assertEqual(p.stdout, "")
            # Unpatched, the same runs do print their verdict (so the checks above are not vacuous).
            p = run(["check", str(spec)])
            self.assertEqual((p.returncode, result_line(p.stdout)), (1, "VIOLATION"), p.stdout + p.stderr)

    def test_multi_spec_trace_format_failure_prints_no_verdict_for_that_spec(self):
        # Codex review of a0d6749: `check a b` printed `[xiryu] Result: VIOLATION` and then, when the trace could
        # not be formatted, `[xiryu] ERROR` for the same spec. Every spec's result is formatted before it is
        # printed: a failed spec has its ERROR line only, and the run goes on with the next spec.
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.xry"
            bad.write_text(VIOLATING, encoding="utf-8")
            good = Path(td) / "good.xry"
            good.write_text("mode bmc\nsteps 1\nvar x\ninit not x\ntrans not next.x\nforbid x\n", encoding="utf-8")
            # `--json-out` builds the JSON record (which replays the trace) first: there the failure aborts the run
            # (exit 2, no verdict at all), as for one spec.
            jargv = ["check", "--json-out", str(Path(td) / "o.json"), str(bad), str(good), str(bad)]
            p = self.run_with("agent_output", "format_trace", "DiffError", jargv, pre="from agent_output import DiffError")
            self.assert_aborted(p, "DiffError: injected")
            for argv in (["check", str(bad), str(good), str(bad)],):
                with self.subTest(argv=argv[:2]):
                    p = self.run_with("agent_output", "format_trace", "DiffError", argv,
                                      pre="from agent_output import DiffError")
                    self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                    self.assertNotIn("Traceback", p.stderr)
                    out = p.stdout.splitlines()
                    blocks: dict[int, list[str]] = {}
                    for ln in out:
                        if ln.startswith("=== "):
                            blocks[len(blocks)] = []
                        elif not ln.startswith("[xiryu] Summary:"):
                            blocks[len(blocks) - 1].append(ln)
                    self.assertEqual(len(blocks), 3, p.stdout)
                    for i in (0, 2):  # the violating spec: its ERROR line, and no verdict line at all
                        self.assertEqual(blocks[i], ["[xiryu] ERROR: injected"], p.stdout)
                    self.assertEqual(blocks[1][0], "[xiryu] Result: VERIFIED", p.stdout)  # the next spec still runs
                    summary = [ln for ln in out if ln.startswith("[xiryu] Summary:")]
                    self.assertEqual([ln.split(":", 2)[1].strip() for ln in summary],
                                     ["exit 2 ERROR", "exit 0 VERIFIED", "exit 2 ERROR"], p.stdout)
                    self.assertEqual(sum("[xiryu] Result:" in ln for ln in out), 1, p.stdout)
        # Without the stdout gate (which also drops what a failed spec held): the result printers themselves
        # print nothing when the trace cannot be formatted.
        sys.path.insert(0, str(REPO / "xiryu-forge"))
        try:
            import agent_output
            import runner
        finally:
            sys.path.remove(str(REPO / "xiryu-forge"))

        def boom(*_a, **_k):
            raise agent_output.DiffError("injected")

        res = runner.VerifyResult(status="VIOLATION", trace=[{"a": True}], steps=1)
        out = io.StringIO()
        with mock.patch.object(agent_output, "format_trace", boom), contextlib.redirect_stdout(out):
            with self.assertRaisesRegex(runner.XiryuError, "injected"):
                runner.print_check_result(res)
        self.assertEqual(out.getvalue(), "")

    def test_failure_before_dispatch_and_at_import_time(self):
        # Before `_dispatch`: argument parsing raises.
        p = self.run_with("argparse", "ArgumentParser", "ValueError", ["check", SPEC])
        self.assert_aborted(p, "ValueError")
        # At import time (a broken or missing module): the excepthook backstop.
        p = self.run_with("json", "dumps", "ValueError", ["check", SPEC], pre="sys.modules['declarative_domain'] = None")
        self.assert_aborted(p, "ModuleNotFoundError: import of declarative_domain halted")

    def test_import_time_exception_whose_str_raises_exits_2(self):
        # Codex review of a0d6749: the excepthook formatted `str(exc)` before its `try/finally`; an exception whose
        # `__str__` raises made Python report "Error in sys.excepthook" and exit 1. Formatting is now guarded.
        pre = ("class Unprintable(Exception):\n"
               "    def __str__(self):\n"
               "        raise RuntimeError('no str')\n"
               "class _Finder:\n"
               "    def find_spec(self, name, path=None, target=None):\n"
               "        if name == 'declarative_domain':\n"
               "            raise Unprintable()\n"
               "        return None\n"
               "sys.meta_path.insert(0, _Finder())\n"
               "sys.modules.pop('declarative_domain', None)")
        p = self.run_with("json", "dumps", "ValueError", ["check", SPEC], pre=pre)
        self.assert_error(p, "Unprintable")
        self.assertIn("could not be formatted", p.stderr)
        self.assertNotIn("sys.excepthook", p.stderr)
        # A `__str__` that raises inside a command (caught by `main()`, not the hook) is exit 2 as well.
        pre2 = ("import runner\n"
                "class Unprintable(Exception):\n"
                "    def __str__(self):\n"
                "        raise RuntimeError('no str')\n")
        p = self.run_with("runner", "verify_text", "Unprintable", ["check", SPEC], pre=pre2)
        self.assert_error(p, "Unprintable")

    def test_unusable_tool_paths_and_temporary_directory(self):
        # `~nouser/...` cannot be expanded: RuntimeError from expanduser used to escape as a traceback, exit 1.
        # It is a configuration error that names the variable (never a path relative to the working directory).
        for var in ("XIRYU_FORGE", "XIRYU_KERNEL"):
            fragment = f"{var}='~xiryu_nonexistent_user_137/bin': cannot expand its `~user` prefix"
            with self.subTest(var=var):
                p = run(["check", SPEC], env=dict(os.environ, **{var: "~xiryu_nonexistent_user_137/bin"}))
                self.assert_error(p, fragment)
        # The same for the DSFL gate cache directory (it was used as given: `~user/c` became `./~user/c`).
        sys.path.insert(0, str(REPO / "xiryu-forge"))
        try:
            import domain_engine
            from runner import XiryuError
        finally:
            sys.path.remove(str(REPO / "xiryu-forge"))
        with mock.patch.dict(os.environ, {"XIRYU_CACHE_DIR": "~xiryu_nonexistent_user_137/c"}):
            with self.assertRaisesRegex(XiryuError, r"XIRYU_CACHE_DIR='~xiryu_nonexistent_user_137/c': cannot expand"):
                domain_engine._resolve_gate_cache_dir()
        with mock.patch.dict(os.environ, {"XIRYU_CACHE_DIR": "~/c"}):
            self.assertEqual(domain_engine._resolve_gate_cache_dir(), Path.home() / "c")
        # No usable temporary directory (`tempfile.gettempdir()` raises FileNotFoundError).
        p = self.run_with("tempfile", "gettempdir", "FileNotFoundError", ["check", SPEC])
        self.assert_error(p, "temporary file error")


class VerdictLineFamiliesTest(unittest.TestCase):
    """The stdout gate of xiryu-forge/delegate.py holds output from the first verdict line on (Issue #137). One line of each
    family of verdict lines the Python commands print must start holding; progress lines must not."""

    VERDICTS = (
        # meta / prove (`QED`, `VERIFIED`, `REJECTED` detail lines) / refine (`REFINES`) / structure / the declarative
        # gate are native only (Issue #137 P2b/P2c) and print nothing through xiryu-forge/delegate.py, so their families are gone from the gate.
        "[xiryu] Result: VIOLATION", "[xiryu] Summary: exit 1 VIOLATION: a.xry", "[xiryu-tt] Result: VERIFIED",
        "[trace] Result: CONFORMS",
        "[conformance] Result: CONFORMS", "[guard] Result: PASS",
        "[domain] Gate PASSED: approval_flow", "[domain] FAIL [tv] (d): r",
        '{"schema":"xiryu-check/v1"}',
        # Codex review of a0d6749: the domain case verdicts were not held.
        "[domain] Case MATCH: x seed=1 index=0 oracle=VERIFIED pipeline=VERIFIED",
        "[domain] Case MISMATCH: x seed=1 index=0 oracle=VERIFIED pipeline=VIOLATION",
        "[domain] CASE MISMATCH seed=1 index=0: ORACLE ERROR: boom", "[domain]   FAIL: example e: expected VERIFIED",
        # A non-Result line of a composed report (`structure` left xiryu.py in Issue #137 P2c).
        "[conformance] Roles: u; undriven: -",
    )
    PROGRESS = ("=== a.xry ===", "[domain] Examples: valid=3", "[domain] Checking declarative DSFL 'wf' (wf.toml)...",
                "[meta] Reachability: all 2 action(s)", "[meta] Domain: wf (wf.toml)", "[forge] Wrote: f.xry",
                "  [fault] F1: DETECTED", "[xiryu] steps=3")

    @staticmethod
    def load_cli():
        import importlib.util

        spec = importlib.util.spec_from_file_location("xiryu_cli_for_gate_test", CLI)
        mod = importlib.util.module_from_spec(spec)
        hook = sys.excepthook
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.excepthook = hook  # loading xiryu-forge/delegate.py installs its fail-closed hook; keep the test runner's
        return mod

    def test_every_tagged_line_literal_is_classified(self):
        """Every `[tag] ...` string literal in xiryu-forge/delegate.py and xiryu-forge/*.py is exactly one of: a verdict line
        (matched by the gate, or the start of one of the listed verdict examples, `f"[domain] Case {tag}: ..."`),
        a non-verdict (`NON_VERDICT_PREFIXES`), or a computed-text line counted in `DYNAMIC_LINE_SITES`. A new
        verdict line must therefore be added to `VERDICT_LINES` (or classified) before this test passes."""
        import ast
        import re

        mod = self.load_cli()
        examples = [e for _p, e, _w in mod.VERDICT_LINES]
        files = [CLI, *sorted((REPO / "xiryu-forge").glob("*.py"))]
        dynamic: dict[str, int] = {}
        unclassified, ambiguous = [], []
        # Bracketed text that never starts an output line: `[key]` of a map and `[map] ` inside messages, the
        # `[a-z]` character classes of regular expressions.
        fragments = ("[key]`", "[map] ", "[a-z]")
        for f in files:
            tree = ast.parse(f.read_text(encoding="utf-8"))
            parts = {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
            for node in ast.walk(tree):
                if id(node) in parts:  # a piece of an f-string: the f-string itself is read below
                    continue
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    head, computed = node.value, False
                elif isinstance(node, ast.JoinedStr):
                    head, computed = "", False
                    for v in node.values:
                        if isinstance(v, ast.Constant):
                            head += v.value
                        else:
                            computed = True
                            break
                else:
                    continue
                if "\n" in head:  # the first line is all literal text (a TOML template's `[domain]` section)
                    head, computed = head.split("\n")[0], False
                m = re.match(r"\[[a-z][a-z-]*\]", head)
                if m is None or (head == m.group(0) and not computed) or head.startswith(fragments):
                    continue  # not a tagged line (`[domain]` alone is a TOML section of a template)
                if computed and not head[m.end():].strip():
                    dynamic[f.name] = dynamic.get(f.name, 0) + 1
                    continue
                verdict = bool(mod._VERDICT_LINE.match(head)) or (
                    computed and any(e.startswith(head) for e in examples))
                non_verdict = head.startswith(mod.NON_VERDICT_PREFIXES)
                if verdict == non_verdict:
                    (ambiguous if verdict else unclassified).append(f"{f.name}:{node.lineno}: {head!r}")
        self.assertEqual(unclassified, [], "tagged lines that are neither a verdict nor a listed non-verdict")
        self.assertEqual(ambiguous, [], "tagged lines classified as both")
        self.assertEqual(dynamic, mod.DYNAMIC_LINE_SITES)
        # The scan does see the verdict emitters (it is not vacuous): one literal of each kind is found.
        for line in ("[xiryu] Result: ", "[domain] Case ", "[domain] CASE MISMATCH seed=", "[domain] Gate PASSED: "):
            self.assertTrue(any(line in f.read_text(encoding="utf-8") for f in files), line)
        for example in examples:
            self.assertTrue(mod._VERDICT_LINE.match(example), example)

    def test_multi_spec_output_is_held_per_spec(self):
        # Codex review of a0d6749: the gate held everything from the first verdict line to the end of the run, so
        # a long multi-spec run kept all of its output in memory. A spec boundary (`commit_unit`) writes the
        # previous spec's output; an abort still drops what the spec in progress held.
        mod = self.load_cli()
        out = io.StringIO()
        gate = mod._VerdictGate(out)
        gate.write("=== a ===\n[xiryu] Result: VIOLATION\nStep 0: a\n")
        self.assertEqual(out.getvalue(), "=== a ===\n")
        gate.commit_unit()
        self.assertEqual(out.getvalue(), "=== a ===\n[xiryu] Result: VIOLATION\nStep 0: a\n")
        self.assertIsNone(gate._held)  # nothing is held across the boundary
        gate.write("=== b ===\n[xiryu] Result: VIOLATION\nStep 0: b\n")
        gate.abort_unit()  # spec b failed while its trace was formatted
        gate.write("[xiryu] ERROR: x\n")
        self.assertEqual(out.getvalue(), "=== a ===\n[xiryu] Result: VIOLATION\nStep 0: a\n=== b ===\n[xiryu] ERROR: x\n")
        gate.write("[xiryu] Summary: exit 1 VIOLATION: a\n")
        gate.discard()  # an abort after the last spec: the summary goes, the finished specs stay
        self.assertNotIn("Summary", out.getvalue())
        # Through the CLI: in a 3-spec run, what is held when spec 3 starts is spec 3's output only.
        with tempfile.TemporaryDirectory() as td:
            spec = Path(td) / "s.xry"
            spec.write_text(VIOLATING, encoding="utf-8")
            probe = (
                "import runpy, sys\n"
                f"sys.path[:0] = [{str(REPO / 'xiryu-forge')!r}, {str(REPO)!r}]\n"
                "import runner\n"
                "real = runner.run_pipeline\n"
                "calls = []\n"
                "def probe(*a, **k):\n"
                "    calls.append(1)\n"
                "    if len(calls) == 3:\n"
                "        held = getattr(sys.stdout, '_held', 'none')\n"
                "        sys.stderr.write(f'HELD={held!r}\\n')\n"
                "    return real(*a, **k)\n"
                "runner.run_pipeline = probe\n"
                f"sys.argv = ['xiryu-forge/delegate.py', 'check', {str(spec)!r}, {str(spec)!r}, {str(spec)!r}]\n"
                f"runpy.run_path({str(CLI)!r}, run_name='__main__')\n"
            )
            p = subprocess.run([sys.executable, "-c", probe], cwd=REPO, capture_output=True, text=True, timeout=120)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("HELD=None", p.stderr)
            self.assertEqual(p.stdout.count("[xiryu] Result: VIOLATION"), 3, p.stdout)

    def test_chunked_json_is_held_until_commit(self):
        mod = self.load_cli()
        chunks = ['{"cases":[', '"操作"' + ' ' * 65536, ']}\n']
        out = io.StringIO()
        gate = mod._VerdictGate(out)
        for commit in (False, True):
            for chunk in chunks:
                gate.write(chunk)
                self.assertEqual(out.getvalue(), "")
            if commit:
                gate.release()
            else:
                gate.discard()
                self.assertEqual(out.getvalue(), "")
        self.assertEqual(out.getvalue(), "".join(chunks))

    def test_families(self):
        mod = self.load_cli()
        for line in self.VERDICTS:
            with self.subTest(line=line):
                self.assertTrue(mod._VERDICT_LINE.match(line))
                out = io.StringIO()
                gate = mod._VerdictGate(out)
                gate.write("=== progress ===\n")
                gate.write(line + "\n")
                gate.write("Step 0: a\n")
                self.assertEqual(out.getvalue(), "=== progress ===\n")  # the verdict is held ...
                gate.discard()
                self.assertEqual(out.getvalue(), "=== progress ===\n")  # ... and dropped on an abort
        for line in self.PROGRESS:
            with self.subTest(line=line):
                self.assertIsNone(mod._VERDICT_LINE.match(line))
        out = io.StringIO()
        gate = mod._VerdictGate(out)
        gate.write("[xiryu] Res")
        gate.write("ult: VIOLATION\nStep 0: a\n[xiryu] Scope: x")
        gate.release()
        self.assertEqual(out.getvalue(), "[xiryu] Result: VIOLATION\nStep 0: a\n[xiryu] Scope: x")


class MandatoryForgeTest(ErrorAssertions):
    """Issue #137: the Rust forge is mandatory. A missing `xiryu-forge` is `[xiryu] ERROR` and exit 2 (one line,
    no verdict), never a pure-Python fallback, on the plain and the delegated (`--json`) paths."""

    def test_missing_forge_is_an_error(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "no-such-xiryu-forge"
            env = dict(os.environ, XIRYU_FORGE=str(missing))
            for argv in (["check", SPEC], ["check", "--json-out", str(Path(td) / "o.json"), SPEC]):
                with self.subTest(argv=argv[:2]):
                    p = run(argv, env=env)
                    self.assert_error(p, "XIRYU_FORGE points to missing or non-executable binary")
                    self.assertNotIn("[xiryu] Result:", p.stdout)
            trace = EXAMPLES / "trace_refine"
            attest = EXAMPLES / "source_attest"
            for argv in (
                ["trace", "refine", trace / "approval.xry", trace / "obs.toml", trace / "good.json"],
                ["trace", "attest", attest / "order.xry", attest / "obs.toml", attest / "trace.json",
                 "--src-root", attest, "--lcov", attest / "real.lcov"],
                ["conformance", EXAMPLES / "conformance/booking.xry", "--export-contracts", "-"],
            ):
                with self.subTest(argv=argv[:2]):
                    p = run(argv, env=env)
                    self.assert_error(p, "XIRYU_FORGE points to missing or non-executable binary")
                    self.assertEqual(p.stdout, "")
            # The Python DSFL gate preflights the forge like the kernel: without it every case's pipeline would
            # answer ERROR, which the gate scores as a verdict mismatch (`[domain] FAIL`, exit 1).
            p = run(["domain", "check", "approval_flow"], env=env)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertNotIn("[domain] FAIL", p.stdout)
            self.assertIn("XIRYU_FORGE points to missing or non-executable binary", p.stderr)
