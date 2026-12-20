"""Disposable service with explicit virtual clock and commit hooks."""
import json


class Service:
    def __init__(self, path, fault=None):
        self.path, self.fault = path, fault
        self.now = 0
        self.attempts = 0
        self.injected = []
        self.reload()

    def reload(self):
        self.ledger = json.loads(self.path.read_bytes()) if self.path.exists() else []
        if self.fault == "lost":
            self.ledger = []

    def deliver(self, key, interrupt=None):
        self.attempts += 1
        if self.now > 10 or self.now == 10 and self.fault != "late":
            return "expired"
        if key in self.ledger and self.fault != "duplicate":
            return "duplicate"
        if interrupt == "before":
            self.injected.append(interrupt)
            return "interrupted"
        self.ledger.append(key)
        self.path.write_text(json.dumps(self.ledger))
        if interrupt == "after":
            self.injected.append(interrupt)
            return "interrupted"
        return "committed"
