"""Optional per-reset aliases for trusted drivers. Concrete IDs never leave the driver.

`xiryu test plan guide --bindings` checks the saved document.
"""


class Bindings:
    def __init__(self, digest):
        self.document = dict(schema="xiryu-bindings/v1", plan_sha256=digest, cases=[])
        self.values = {}

    def reset(self, case):
        self.values.clear()
        self.events = []
        self.document["cases"].append(dict(id=case, events=self.events))

    def create(self, step, alias, value):
        if type(value) not in (str, int) or alias in self.values or value in self.values.values():
            raise ValueError("ambiguous binding")
        self.values[alias] = value
        self.events.append(dict(step=step, create=alias))

    def use(self, step, alias, value):
        actual = next((k for k, v in self.values.items() if type(value) is type(v) and v == value), None)
        self.events.append(dict(step=step, use=alias, actual=actual))
