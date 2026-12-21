"""In-memory conversion service. The caller controls completion order."""
class Editor:
    def __init__(self):
        self.version = 0
        self.requests = []
        self.active = None
        self.display = None
        self.events = []

    def start(self):
        self.active = len(self.requests)
        self.requests.append(self.version)
        return True

    def update(self):
        if self.active is None or self.version:
            return False
        self.version += 1
        return True

    def cancel(self):
        if self.active is None:
            return False
        self.active = None
        return True

    def finish(self, token, text):
        if token != self.active or self.requests[token] != self.version:
            return False
        self.active = None
        self.events.append(("write", text))
        self.display = text
        self.events.append(("display", text))
        return True
