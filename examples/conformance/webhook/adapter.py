"""Local fixture adapter. No retries, redirects or ambient credentials."""
import http.client
import json
import sys
from pathlib import Path
from urllib.parse import quote


class Binding:
    def __init__(self, config):
        self.config = config
        self.values = {}

    def request(self, op):
        if set(op) - {"method", "path", "body", "save", "env"}:
            raise ValueError("unsupported binding field")
        path = op["path"].format_map({k: quote(v, safe="") for k, v in self.values.items()})
        body = {}
        for key, value in op.get("body", {}).items():
            if isinstance(value, dict):
                kind = value["type"]
                value = self.values[value["ref"]]
                if kind != "id":
                    raise ValueError("expected id reference")
            if type(value) not in (int, str, bool):
                raise ValueError(f"unsupported input for {key}")
            body[key] = value
        return op["method"], path, body

    def capture(self, op, data):
        for key, field in op.get("save", {}).items():
            value = data[field]
            if not isinstance(value, str) or not value:
                raise ValueError(f"expected a string ID for {field}")
            self.values[key] = value


class Adapter:
    def __init__(self, port, config):
        self.port = port
        self.binding = Binding(config)

    def call(self, op, *, allow_rejection=False):
        method, path, body = self.binding.request(op)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request(method, path, json.dumps(body) if body else None, {"Content-Type": "application/json"})
            response = conn.getresponse()
            if allow_rejection and response.status in (403, 409):
                return "rejected", None
            if response.status not in (200, 201, 202):
                raise ValueError(f"fixture HTTP {response.status}")
            data = json.loads(response.read())
            self.binding.capture(op, data)
            return "applied", data
        finally:
            conn.close()

    def handle(self, request):
        config = self.binding.config
        op = request["op"]
        if op == "handshake":
            env = [k for k, v in config["actions"].items() if v.get("env")]
            return {"protocol": "xiryu-stdio/v1", "parallel": False, "env": env}
        reply = {}
        if op == "reset":
            self.binding.values.clear()
            _, data = self.call(config["reset"])
            if data.get("isolated") is not True:
                raise ValueError("fixture did not confirm isolation")
        elif op == "step":
            reply["outcome"], _ = self.call(config["actions"][request["action"]], allow_rejection=True)
        else:
            raise ValueError("unsupported request")
        _, reply["state"] = self.call(config["snapshot"])
        return reply


if __name__ == "__main__":
    adapter = Adapter(int(sys.argv[1]), json.loads(Path(sys.argv[2]).read_bytes()))
    for line in sys.stdin:
        print(json.dumps(adapter.handle(json.loads(line))), flush=True)
