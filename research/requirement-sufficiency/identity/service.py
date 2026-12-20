"""In-memory dispatch log. Mutations change the service, never the projection."""
from pathlib import Path
import sys


class Dispatch:
    def __init__(self, policy):
        self.policy = policy
        self.log = []

    def notify(self, key):
        if self.policy == "always":
            send = True
        elif self.policy == "global":
            send = not self.log
        elif self.policy == "last_only":
            send = self.log[-1:] != [key]
        elif self.policy == "swap":
            key = {"a": "b", "b": "a"}[key]
            send = key not in self.log
        elif self.policy == "correct":
            send = key not in self.log
        else:
            raise ValueError(self.policy)
        if send:
            self.log.append(key)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]/"examples/conformance/payment"))
    from stdio_driver import serve

    def reset():
        global service, state
        service = Dispatch(sys.argv[1])
        state = "ready"

    def step(action):
        global state
        if state == "ready" and action in ("notify_a", "notify_b"):
            service.notify(action[-1])
        elif state == "ready" and action == "close" and service.log:
            state = "done"
        elif not (action == "stay" and state == "done"):
            return "rejected", None
        return "applied", None

    def snapshot():
        if sys.argv[2] == "total":
            return dict(state=state, total=len(service.log))
        return dict(state=state, total=len(service.log),
                    sent_a=service.log.count("a"), sent_b=service.log.count("b"))

    serve(reset, step, snapshot)
