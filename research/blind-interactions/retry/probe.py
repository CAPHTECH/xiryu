"""Observe explicit and automatic retries at the deadline with a virtual clock."""
import json
import sys
from unittest.mock import patch

import tenacity as t


def probe(path):
    trigger, configure, variant, time_step = path
    if configure != "configure":
        raise ValueError(path)
    explicit = trigger == "force"
    expired = time_step == "elapse"
    fallback = variant.endswith("_return")
    linear = variant.startswith("linear")
    error = t.TryAgain if explicit else ValueError
    events = []
    attempts = 0
    clock = 0

    def operation():
        nonlocal attempts, clock
        attempts += 1
        events.append(["call", attempts])
        if attempts == 2 and expired:
            clock += 2
        if attempts <= 2:
            raise error("again")
        return "ok"

    def sleep(seconds):
        nonlocal clock
        events.append(["sleep", float(seconds)])
        clock += seconds

    def recover(state):
        events.append(["fallback", state.attempt_number])
        return False

    with patch("time.monotonic", lambda: clock):
        retry = t.Retrying(
            sleep=sleep, retry=t.retry_if_exception_type(ValueError),
            stop=t.stop_after_delay(3) | t.stop_after_attempt(4),
            wait=t.wait_incrementing(start=1, increment=1) if linear else t.wait_fixed(1),
            before_sleep=lambda state: events.append(["before_sleep", state.attempt_number]),
            retry_error_callback=recover if fallback else None, reraise=True,
        )
        try:
            result = retry(operation)
        except (ValueError, t.TryAgain, t.RetryError) as e:
            result = type(e).__name__
    expected = [["call", 1], ["before_sleep", 1], ["sleep", 1], ["call", 2]]
    if not expired:
        expected.extend([["before_sleep", 2], ["sleep", 2 if linear else 1], ["call", 3]])
        want = "ok"
    elif fallback:
        expected.append(["fallback", 2])
        want = False
    else:
        want = error.__name__
    failures = []
    if events != expected:
        failures.append("events")
    if type(result) is not type(want) or result != want:
        failures.append("result")
    return {"failures": failures, "trace": {"events": events, "result": result}}


if __name__ == "__main__":
    print(json.dumps([probe(path) for path in json.load(sys.stdin)]))
