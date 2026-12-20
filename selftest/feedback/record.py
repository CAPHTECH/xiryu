"""One independent request log per process, including rejected actions and resets."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "examples/conformance/payment"))
from payment import payment
from stdio_driver import serve

folder, role = Path(sys.argv[1]), sys.argv[2]
number = len(list(folder.glob("call-*.jsonl")))
# The second invocation of the unstable reference rejects the reduced case.
limit = 1 if role == "target" or (role == "unstable" and number > 1) else 2
reset, step, snapshot = payment(limit)
with (folder / f"call-{number}.jsonl").open("x") as log:
    def record(event):
        print(json.dumps(event), file=log, flush=True)

    def start():
        reset()
        record("reset")

    def apply(action):
        outcome, detail = step(action)
        record([action, outcome])
        return outcome, detail

    record(role)
    serve(start, apply, snapshot)
