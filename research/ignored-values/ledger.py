"""The payment example with a ledger that the model does not have. ledger.py [double]: a repeated webhook after two retries is booked twice."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "examples/conformance/payment"))
from payment import payment  # noqa: E402
from stdio_driver import serve  # noqa: E402

pay_reset, pay_step, pay_state = payment()
ledger = 0


def reset():
    global ledger
    pay_reset()
    ledger = 0


def step(action):
    global ledger
    before = pay_state()
    outcome, detail = pay_step(action)
    fault = sys.argv[1:] == ["double"] and before["auth_retries"] == 2
    if action == "receive_auth_webhook" and outcome == "applied" and (fault or not before["gateway_authed"]):
        ledger += 100
    return outcome, detail


if __name__ == "__main__":
    serve(reset, step, lambda: pay_state() | {"ledger": ledger})
