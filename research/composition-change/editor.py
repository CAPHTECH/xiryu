"""Independent editorial driver for the fixed Plan. See README.md."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "examples/conformance/payment"))
from stdio_driver import serve


class Editor:
    def __init__(self, reopen_live=False):
        self.reopen_live = reopen_live
        self.reset()

    def reset(self):
        self.approved = False
        self.online = False

    def step(self, action):
        if action == "draft_approve" and not self.approved:
            self.approved = True
        elif action == "draft_reopen" and self.approved and (not self.online or self.reopen_live):
            self.approved = False
        elif action == "site_publish" and self.approved and not self.online:
            self.online = True
        elif action == "site_withdraw" and self.online:
            self.online = False
        else:
            return "rejected", None
        return "applied", None

    def snapshot(self):
        return {
            "draft_state": "approved" if self.approved else "editing",
            "site_state": "online" if self.online else "offline",
        }


if __name__ == "__main__":
    service = Editor("--reopen-live" in sys.argv)
    serve(service.reset, service.step, service.snapshot)
