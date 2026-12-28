"""The default suite checks SDK contracts without installing any language SDK."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helpers import REPO, requires_cadical, requires_kernel
from native_cli import native_xiryu

SDK = REPO / "sdk"
sys.path.insert(0, str(SDK))
import bridge

CONFIG = SDK / "contracts/payment.json"
PAYMENT = REPO / "examples/conformance/payment/payment.py"


class BridgeContract(unittest.TestCase):
    def test_collection_and_ids(self):
        p = subprocess.run([sys.executable, "-B", SDK / "bridge.py", "list", CONFIG],
                           env=dict(os.environ, XIRYU_BIN="must-not-be-started"), capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout), ["second_retry", "reject_third_retry"])
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "suite.json"
            config = json.loads(CONFIG.read_bytes())
            config["plan"] = "cases.json"
            for ids in [[], ["dup", "dup"], [""], ["xiryu:action-coverage"]]:
                config["require_action_coverage"] = True
                path.write_text(json.dumps(config))
                (path.parent / "cases.json").write_text(json.dumps(dict(
                    schema="xiryu-test-plan/v1", domain="workflow", cases=[dict(id=i) for i in ids])))
                with self.assertRaises(ValueError):
                    bridge.load(path)
            path.write_text(json.dumps(dict(config, whole_plan=False)))
            with self.assertRaisesRegex(ValueError, "explicit whole_plan"):
                bridge.load(path)

    def test_conflicting_evidence_never_passes(self):
        ids = ["first", "second"]
        rows = [dict(id=i, status="PASS") for i in ids]
        base = dict(schema="xiryu-conformance/v1", status="CONFORMS", exit_code=0,
                    plan=dict(results=rows), violation=None)
        for fields in [dict(schema="xiryu-conformance/v999"), dict(exit_code=1),
                       dict(status="UNKNOWN"), dict(violation={"episode": 0})]:
            with self.assertRaises(ValueError):
                bridge.normalize(ids, 0, dict(base, **fields), [])
        for changed in [rows[:1], rows[::-1], rows[:1]*2,
                        [rows[0], dict(rows[1], status="NEW_STATUS")],
                        [rows[0], dict(rows[1], status="NOT_RUN")]]:
            with self.assertRaises(ValueError):
                bridge.normalize(ids, 0, dict(base, plan=dict(results=changed)), [])

    @requires_cadical
    @requires_kernel
    def test_plan_wide_acceptance_and_coverage(self):
        config, ids = bridge.load(CONFIG)
        # Both cases probe the same action. Only the second reaches a successful application.
        plan = json.loads(Path(config["plan"]).read_bytes())
        plan["cases"][0].update(purpose="probe", steps=plan["cases"][0]["steps"][:3])
        plan["cases"][1]["steps"] = plan["cases"][1]["steps"][:3]
        with tempfile.TemporaryDirectory(prefix="xiryu test ") as td:
            plan_path = Path(td) / "plan with spaces.json"
            plan_path.write_text(json.dumps(plan))
            driver = Path(td) / "driver with spaces.py"
            driver.write_text("""import sys
sys.path.insert(0, sys.argv[1])
from payment import payment
from stdio_driver import serve
reset, step, snapshot = payment()
episode = 0
def start():
    global episode
    episode += 1
    reset()
def request(name):
    if episode == 1 and name == 'retry_gateway_timeout':
        return 'rejected', None
    return step(name)
serve(start, request, snapshot)
""")
            target = [sys.executable, "-B", str(driver), str(PAYMENT.parent)]
            config["plan"] = str(plan_path)
            from unittest.mock import patch
            with patch.dict(os.environ, XIRYU_BIN=str(native_xiryu())):
                report = bridge.run(config, ids, target)
                self.assertEqual(report["status"], "CONFORMS")
                config["require_action_coverage"] = True
                report = bridge.run(config, ids, target)
                self.assertEqual([r["status"] for r in report["cases"].values()],
                                 ["PASS", "PASS", "COVERAGE_INSUFFICIENT"])
                plan["cases"].pop()
                plan_path.write_text(json.dumps(plan))
                report = bridge.run(config, ids[:1], target)
                self.assertIn("NEVER_APPLIED", report["cases"][ids[0]]["message"])

    @requires_cadical
    @requires_kernel
    def test_rejected_probe_before_undriven_step(self):
        from unittest.mock import patch
        config, ids = bridge.load(CONFIG)
        plan = json.loads(Path(config["plan"]).read_bytes())
        probe = plan["cases"][1]
        plan["cases"] = [probe]
        probe["steps"] = probe["steps"][:3] + [{"action": "pass_fraud_check"}]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XIRYU_BIN=str(native_xiryu())):
            spec = Path(config["spec"]).read_text().replace(
                "transition pass_fraud_check:", "#: x.conformance.role: env\ntransition pass_fraud_check:")
            config.update(spec=str(Path(tmp)/"env.dsl"), plan=str(Path(tmp)/"probe.json"))
            Path(config["spec"]).write_text(spec)
            Path(config["plan"]).write_text(json.dumps(plan))
            for args, status, reason in [(["1", "reject_all"], "CONFORMANCE_VIOLATED", "NEVER_APPLIED"),
                                         (["2"], "INCOMPLETE", "UNDRIVEN_ENV")]:
                report = bridge.run(config, ids[1:], [sys.executable, "-B", str(PAYMENT), *args])
                case = report["cases"][ids[1]]
                self.assertEqual((report["status"], case["status"]), (status, status))
                self.assertIn(reason, case["message"])

    def test_only_permitted_observations_are_displayed(self):
        row = dict(id="sample", status="CONFORMANCE_VIOLATED", reason="ENABLED_REJECTED")
        violation = dict(episode=0, reason_code=row["reason"], step=4,
                         log=[dict(action="retry", detail="secret")],
                         observed={"count": 1, "email": "secret"})
        report = dict(schema="xiryu-conformance/v1", exit_code=1, status=row["status"],
                      plan=dict(results=[row]), violation=violation, command=["secret"])
        output = bridge.normalize(["sample"], 1, report, ["count"])
        self.assertNotIn("secret", json.dumps(output))
        self.assertIn("step=4 retry count=1", output["cases"]["sample"]["message"])

    def test_sigterm_during_startup_terminates_child(self):
        import signal
        from unittest.mock import MagicMock, patch

        config, ids = bridge.load(CONFIG)
        prev = signal.getsignal(signal.SIGTERM)
        child = MagicMock()
        child.__enter__.return_value = child
        child.__exit__.return_value = False
        child.returncode = -signal.SIGTERM

        def fake_popen(*_args, **_kwargs):
            handler = signal.getsignal(signal.SIGTERM)
            self.assertIsNot(handler, prev)
            handler(signal.SIGTERM, None)
            return child

        with patch("bridge.subprocess.Popen", side_effect=fake_popen):
            with self.assertRaises(TimeoutError):
                bridge.run(config, ids, [sys.executable, "-B", str(PAYMENT)])
        child.terminate.assert_called_once()
        child.wait.assert_called_once_with(3)
        child.communicate.assert_not_called()
        self.assertIs(signal.getsignal(signal.SIGTERM), prev)

    def test_stop_reaps_after_kill_and_ignores_reentry(self):
        import signal
        from unittest.mock import MagicMock, call, patch

        config, ids = bridge.load(CONFIG)
        prev = signal.getsignal(signal.SIGTERM)
        child = MagicMock()
        child.__enter__.return_value = child
        child.__exit__.return_value = False
        child.wait.side_effect = [subprocess.TimeoutExpired("xiryu", 3), -signal.SIGKILL]
        observed_during_terminate = []
        captured_handler = []

        def reenter_on_terminate():
            observed_during_terminate.append(signal.getsignal(signal.SIGTERM))
            # Simulate direct reentry into stop() as well as checking SIG_IGN is installed.
            captured_handler[0](signal.SIGTERM, None)

        child.terminate.side_effect = reenter_on_terminate

        def fake_popen(*_args, **_kwargs):
            captured_handler.append(signal.getsignal(signal.SIGTERM))
            captured_handler[0](signal.SIGTERM, None)
            return child

        with patch("bridge.subprocess.Popen", side_effect=fake_popen):
            with self.assertRaises(TimeoutError):
                bridge.run(config, ids, [sys.executable, "-B", str(PAYMENT)])
        self.assertEqual(observed_during_terminate, [signal.SIG_IGN])
        child.terminate.assert_called_once()
        child.kill.assert_called_once()
        self.assertEqual(child.wait.call_args_list, [call(3), call(3)])
        self.assertIs(signal.getsignal(signal.SIGTERM), prev)

    def test_double_timeout_does_not_call_unbounded_wait(self):
        import signal
        import time
        from unittest.mock import MagicMock, patch

        config, ids = bridge.load(CONFIG)
        prev = signal.getsignal(signal.SIGTERM)
        wait_timeouts = []
        stdout = MagicMock()
        stderr = MagicMock()

        class FakeChild:
            __enter__ = subprocess.Popen.__enter__
            __exit__ = subprocess.Popen.__exit__

            def __init__(self):
                self.stdin = None
                self.stdout = stdout
                self.stderr = stderr
                self.returncode = None
                self.terminated = 0
                self.killed = 0

            def communicate(self, timeout=None):
                raise subprocess.TimeoutExpired("xiryu", timeout)

            def terminate(self):
                self.terminated += 1

            def kill(self):
                self.killed += 1

            def wait(self, timeout=None):
                wait_timeouts.append(timeout)
                if timeout is None:
                    raise AssertionError("unbounded wait() called")
                raise subprocess.TimeoutExpired("xiryu", timeout)

        child = FakeChild()
        start = time.monotonic()
        with patch("bridge.subprocess.Popen", return_value=child):
            with self.assertRaises(TimeoutError):
                bridge.run(config, ids, [sys.executable, "-B", str(PAYMENT)])
        self.assertLess(time.monotonic() - start, 2.0)
        self.assertEqual(child.terminated, 1)
        self.assertEqual(child.killed, 1)
        self.assertEqual(wait_timeouts, [3, 3])
        stdout.close.assert_called_once()
        stderr.close.assert_called_once()
        self.assertIs(signal.getsignal(signal.SIGTERM), prev)

    def test_unexpected_communicate_error_cleans_up_and_reraises(self):
        import signal
        from unittest.mock import MagicMock, patch

        config, ids = bridge.load(CONFIG)
        prev = signal.getsignal(signal.SIGTERM)
        child = MagicMock()
        child.stdout = MagicMock()
        child.stderr = MagicMock()
        err = OSError("boom")
        child.communicate.side_effect = err

        with patch("bridge.subprocess.Popen", return_value=child):
            with self.assertRaises(OSError) as ctx:
                bridge.run(config, ids, [sys.executable, "-B", str(PAYMENT)])
        self.assertIs(ctx.exception, err)
        child.terminate.assert_called_once()
        child.wait.assert_called_once_with(3)
        child.stdout.close.assert_called_once()
        child.stderr.close.assert_called_once()
        self.assertIs(signal.getsignal(signal.SIGTERM), prev)

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_sigterm_reentry_kills_and_reaps_child(self):
        """POSIX signal/reaping test; runs on Linux/macOS CI."""
        import signal
        import time

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pid_file = tmp / "child.pid"
            sig_log = tmp / "sig.log"
            stub_py = tmp / "stub.py"
            stub_py.write_text(
                "import os, pathlib, signal, sys, time\n"
                "pid_file = pathlib.Path(sys.argv[1])\n"
                "sig_log = pathlib.Path(sys.argv[2])\n"
                "def on_term(*_):\n"
                "    with sig_log.open('a') as f:\n"
                "        f.write('TERM\\n')\n"
                "        f.flush()\n"
                "signal.signal(signal.SIGTERM, on_term)\n"
                "tmp_pid = pid_file.with_suffix('.tmp')\n"
                "tmp_pid.write_text(str(os.getpid()))\n"
                "os.replace(tmp_pid, pid_file)\n"
                "deadline = time.monotonic() + 30\n"
                "while time.monotonic() < deadline:\n"
                "    time.sleep(0.05)\n"
            )
            wrapper = tmp / "fake_xiryu"
            wrapper.write_text(
                f"#!/bin/sh\nexec \"{sys.executable}\" -B \"{stub_py}\" \"{pid_file}\" \"{sig_log}\"\n"
            )
            wrapper.chmod(0o755)
            env = dict(os.environ, XIRYU_BIN=str(wrapper))
            child_pid = None
            proc = subprocess.Popen(
                [sys.executable, "-B", str(SDK / "bridge.py"), "run", str(CONFIG),
                 sys.executable, "-B", str(PAYMENT)],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                deadline = time.monotonic() + 3.0
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(pid_file.exists(), "stub child did not write PID file")
                child_pid = int(pid_file.read_text().strip())

                os.kill(proc.pid, signal.SIGTERM)
                deadline = time.monotonic() + 2.0
                while (not sig_log.exists() or not sig_log.read_text()) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(sig_log.exists() and sig_log.read_text(), "child did not receive SIGTERM")

                # Reentry: send a second SIGTERM while bridge is waiting on the stubborn child.
                os.kill(proc.pid, signal.SIGTERM)
                _, stderr = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 2, stderr)
                self.assertIn(b"runner timed out or was cancelled", stderr)
                self.assertEqual(sig_log.read_text().splitlines(), ["TERM"])
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
            finally:
                try:
                    if proc.poll() is None:
                        try:
                            proc.terminate()
                        except ProcessLookupError:
                            pass
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            try:
                                proc.kill()
                            except ProcessLookupError:
                                pass
                            try:
                                proc.wait(timeout=3)
                            except subprocess.TimeoutExpired:
                                pass
                finally:
                    for stream in (proc.stdout, proc.stderr):
                        if stream is not None:
                            try:
                                stream.close()
                            except OSError:
                                pass
                    if child_pid is None and pid_file.exists():
                        try:
                            child_pid = int(pid_file.read_text().strip())
                        except (OSError, ValueError):
                            pass
                    if child_pid is not None:
                        try:
                            os.kill(child_pid, 0)
                        except ProcessLookupError:
                            pass
                        else:
                            try:
                                os.kill(child_pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
