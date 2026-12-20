"""Disposable loopback test API with virtual time and manually delivered events."""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, **result):
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())

    def do_GET(self):
        state = self.server.orders[self.path]
        self.reply(200, **state)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        orders = self.server.orders
        if self.path == "/fixtures":
            key = str(len(orders) + 1)
            orders["/fixtures/" + key] = dict(phase="idle", elapsed=0, charges=0)
            return self.reply(201, id=key, isolated=True)
        path, action = self.path.rsplit("/", 1)
        order = orders[path]
        self.server.events.append((path, action))
        if action == "orders" and order["phase"] == "idle":
            if body.get("actor") != "buyer":
                return self.reply(403)
            amount = body["amount"]
            if type(amount) is not int or not 1 <= amount <= 100:
                return self.reply(409)
            order["phase"] = "waiting"
            return self.reply(202, id="order-" + path.split("/")[-1])
        if action == "tick" and order["phase"] == "waiting" and order["elapsed"] < 3:
            if body.get("target") != "order-" + path.split("/")[-1]:
                return self.reply(409)
            order["elapsed"] += 1
        elif action == "webhook" and order["phase"] == "waiting":
            order.update(phase="settled", charges=1)
        else:
            if self.server.double_charge and action == "webhook" and order["phase"] == "settled":
                order["charges"] += 1
            return self.reply(409)
        self.reply(200)

    def log_message(self, *args):
        pass


def server(double_charge=False):
    api = HTTPServer(("127.0.0.1", 0), Handler)
    api.orders = {}
    api.events = []
    api.double_charge = double_charge
    return api


if __name__ == "__main__":
    with server() as api:
        print(api.server_port, flush=True)
        api.serve_forever()
