"""Single skipped-decision fixture. See test_adoption.py for the protocol."""
from evidence import decide
from stdio_driver import serve


class Decision:
    def reset(self):
        api = dict(id="a", origin="o", review="included")
        site = ("later", 1, "act")
        self.row = decide(
            api, dict(id="m", when={}, actions=["act"]), {"act"}, [site],
            {("first", 1, "act"): "applied"}, {}, None,
        )
        self.index = 0
        self.state = "review"

    def step(self, action):
        trace = self.row["trace"]
        if self.index >= len(trace) or trace[self.index] != action:
            return "rejected", "unexpected trace event"
        self.state = {
            "include_mode": "mapping",
            "bind_action": "planning",
            "plan_action": "execution",
            "all_unrun": self.row["status"],
        }[action]
        self.index += 1
        return "applied", None

    def snapshot(self):
        return {"state": self.state}


if __name__ == "__main__":
    decision = Decision()
    serve(decision.reset, decision.step, decision.snapshot)
