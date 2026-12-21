"""Run a selected SDK's real framework and replay its observations against the SDK workflow."""
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from model import ROOT, replay, state

sys.path.insert(0, str(ROOT.parent / "sdk"))
import verify


def snapshot(name, calls):
    return dict(state(name), cnt_calls=calls)


def collect(runner):
    directory, cmd = verify.RUNNERS[runner]
    with tempfile.TemporaryDirectory() as tmp:
        env = verify.scenario(Path(tmp), "normal")
        # Dynamic factories and subtests may only enumerate cases during execution.
        command = {
            "pytest": [*cmd, "--collect-only"],
            "rust": [*cmd, "--", "--list"],
            "vitest": [cmd[0], "list", "payment.vitest.test.mjs"],
        }.get(runner, [sys.executable, str(verify.HERE / "bridge.py"), "list", env["XIRYU_SUITE"]])
        out = subprocess.check_output(command, cwd=verify.HERE / directory, env=env, text=True, timeout=150)
        if any(key not in out for key in ("second_retry", "reject_third_retry")):
            raise AssertionError(out)
        return (Path(tmp) / "calls").read_text().count("start")


def check(runner):
    collected = snapshot("collected", collect(runner))
    for name in verify.CASES:
        code, calls, output = verify.check(runner, name)
        result = "failed" if code else "passed"
        skipped = "NOT_RUN" in output or (runner == "kotlin" and "<skipped" in output)
        if skipped and "ENABLED_REJECTED" in output:
            result = "stopped"
        if "COVERAGE_INSUFFICIENT" in output:
            result = "uncovered"
        if "UNDRIVEN_ENV" in output:
            result = "incomplete"
        if "UNMAPPED_FIELD" in output:
            result = "invalid"
        events = [("collect", collected), (name, snapshot(result, calls))]
        # Both case reports share the observed total. We cannot timestamp individual reads.
        if result in ("passed", "stopped"):
            events.append(("read_next" if result == "passed" else "read_stopped", snapshot(result, calls)))
        replay("sdk", snapshot("idle", 0), events)
    # A filter affects reporting only. verify.check still requires both raw rows and nine steps.
    if runner in ("pytest", "vitest", "jest", "go", "rust"):
        verify.check(runner, "normal", selected=True)


if __name__ == "__main__":
    check(sys.argv[1])
