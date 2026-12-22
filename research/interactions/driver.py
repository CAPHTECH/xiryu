"""Use the selected revision's payment service. Record what actually ran."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path("examples/conformance/payment").resolve()))
from payment import payment
from stdio_driver import serve

log, policy = sys.argv[1:]
episode = 0


def event(line):
    with open(log, "a") as out:
        print(line, file=out)


def reset():
    global episode, step, snapshot
    episode += 1
    event("reset")
    reject = policy == "reject" or (policy == "first" and episode == 1)
    start, step, snapshot = payment(2, reject)
    start()


def apply(action):
    result = step(action)
    event(action + "/" + result[0])
    return result


serve(reset, apply, lambda: snapshot())
