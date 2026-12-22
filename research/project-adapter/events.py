"""Example project-side JSONL writer. The recorder accepts any language."""
import json
import os
from pathlib import Path


class Events:
    def __init__(self):
        self.path = Path(os.environ["XIRYU_AUDIT_EVENTS"])
        with self.path.open("x", encoding="utf8") as stream:
            print(json.dumps({"run_id": os.environ["XIRYU_AUDIT_RUN_ID"]}), file=stream)

    def emit(self, **event):
        with self.path.open("a", encoding="utf8") as stream:
            print(json.dumps(event), file=stream)

    def reset(self):
        self.emit(op="reset")

    def step(self, action, *calls):
        self.emit(op="step", action=action, calls=calls)
