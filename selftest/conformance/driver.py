"""Outer CLI -> this driver -> inner CLI -> recorded payment service."""
import json
from pathlib import Path
import shlex
import subprocess
import sys

PAYMENT = Path("examples/conformance/payment")
sys.path.insert(0, str(PAYMENT.resolve()))
from payment import payment
from stdio_driver import serve


def record(limit, log):
    reset, step, snapshot = payment(limit)

    def event(name):
        with log.open("a", encoding="utf8") as f:
            print(name, file=f)

    def start():
        event("reset")
        reset()

    def apply(action):
        event(action)
        return step(action)

    serve(start, apply, snapshot)


def observe(cli, directory):
    state = {}

    def reset():
        state.update(state="ready", first_passed=False, second_ran=False,
                     second_passed=False, second_reset=False, four_steps=False, nine_steps=False,
                     eight_applied=False, three_applied=False, one_rejected=False)

    def step(action):
        limit = {"run_normal": "2", "run_one_retry": "1"}[action]
        log = directory / (action + ".log")
        cmd = shlex.join([sys.executable, "-B", __file__, "record", limit, str(log)])
        p = subprocess.run([cli, "conformance", "--domain", "workflow",
                            "examples/api/payment_v2_design.dsl", "examples/api/payment_diff_obs.toml",
                            "--plan", PAYMENT / "plan.json", "--check-properties", "--json",
                            "--cmd", cmd], stdout=subprocess.PIPE, timeout=25)
        report = json.loads(p.stdout)
        (directory / (action + ".json")).write_bytes(p.stdout)
        if report["exit_code"] != p.returncode:
            raise ValueError("JSON and process disagree")
        first, second = report["plan"]["results"]
        events = log.read_text().splitlines()
        count = len(events) - events.count("reset")
        state.update(state=report["status"].removeprefix("CONFORMANCE_").lower(),
                     first_passed=first["status"] == "PASS", second_ran=second["status"] != "NOT_RUN",
                     second_passed=second["status"] == "PASS", second_reset=events.count("reset") == 2,
                     four_steps=count == 4, nine_steps=count == 9,
                     eight_applied=report["stats"]["applied"] == 8,
                     three_applied=report["stats"]["applied"] == 3,
                     one_rejected=report["stats"]["rejected"] == 1)
        return "applied", None

    serve(reset, step, state.copy)


if __name__ == "__main__":
    mode, arg, directory = sys.argv[1:]
    if mode == "record":
        record(int(arg), Path(directory))
    elif mode == "observe":
        observe(arg, Path(directory))
    else:
        raise ValueError(mode)
