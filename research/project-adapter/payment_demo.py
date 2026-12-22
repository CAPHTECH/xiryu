"""Project-side example. Record the real payment callback in a fresh trial."""
import json
from pathlib import Path
import shlex
import subprocess
import sys

from check import HERE, PAYMENT, ROOT
from events import Events


def driver():
    sys.path.insert(0, str(PAYMENT))
    from payment import payment
    from stdio_driver import serve

    reset, step, snapshot = payment(1)
    events = Events()

    def start():
        reset()
        events.reset()

    def record(action):
        prior = ("zero", "one", "two")[snapshot()["auth_retries"]]
        events.step(action, dict(api="payment.step", facts=dict(operation=action, prior=prior)))
        return step(action)

    serve(start, record, snapshot)


def run(folder):
    cmd = shlex.join([sys.executable, "-B", str(Path(__file__).resolve()), "--driver"])
    proc = subprocess.run([sys.executable, "-B", ROOT / "scripts/dsfl_record.py", HERE / "payment.json",
                           "--domain", "workflow", "examples/api/payment_v2_design.dsl",
                           "examples/api/payment_diff_obs.toml", "--cmd", cmd, "--plan", PAYMENT / "plan.json",
                           "--run", folder], cwd=ROOT, capture_output=True, timeout=60)
    if proc.returncode != 1:
        raise ValueError((proc.returncode, proc.stderr))
    report = json.loads((folder / "report.json").read_bytes())
    if report["exit_code"] != 1 or report["violation"]["reason_code"] != "ENABLED_REJECTED":
        raise ValueError(report)
    calls = json.loads((folder / "calls.json").read_bytes())["calls"]
    print(report["status"], report["violation"]["reason_code"], len(calls), "calls")


if __name__ == "__main__":
    if sys.argv[1:] == ["--driver"]:
        driver()
    elif len(sys.argv) == 2:
        run(Path(sys.argv[1]).resolve())
    else:
        raise SystemExit("usage: payment_demo.py NEW_DIRECTORY | --driver")
