"""Serial xiryu-stdio/v1 adapter for synchronous Python services."""
import json
import sys


def serve(reset, step, snapshot):
    for line in sys.stdin:
        request = json.loads(line)
        match request["op"]:
            case "handshake":
                reply = {"protocol": "xiryu-stdio/v1", "env": [], "parallel": False}
            case "reset":
                reset()
                reply = {"state": snapshot()}
            case "step":
                outcome, detail = step(request["action"])
                reply = {"outcome": outcome, "state": snapshot()}
                if detail is not None:
                    reply["detail"] = detail
            case _:
                raise ValueError("unsupported request")
        print(json.dumps(reply), flush=True)
