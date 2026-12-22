"""Deliberately small settings store that writes TOML by hand. The default writer has an escaping defect."""


class Settings:
    def __init__(self, fixed=False):
        self.values, self.fixed = {}, fixed

    def put(self, key, value):
        self.values[key] = value

    def drop(self, key):
        del self.values[key]

    def text(self):
        def quote(value):
            if self.fixed:
                value = value.replace("\\", "\\\\")
            return '"' + value.replace('"', '\\"') + '"'
        return "".join(f"{key} = {quote(value)}\n" for key, value in self.values.items())
