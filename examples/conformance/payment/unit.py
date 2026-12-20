"""Small ordinary test adapter for the mutation comparison example."""
import json
import sys

from payment import payment

reset, step, snapshot = payment()
reset()
for action in ("submit_payment", "dispatch_async_checks", "retry_gateway_timeout"):
    if step(action)[0] != "applied":
        print(json.dumps(dict(status="failed", test=action)))
        sys.exit(1)
if snapshot()["auth_retries"] != 1:
    print(json.dumps(dict(status="failed", test="first retry increments")))
    sys.exit(1)
print(json.dumps(dict(status="pass")))
