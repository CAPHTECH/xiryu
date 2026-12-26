#!/usr/bin/env python3
"""Minimal xiryu-stdio/v1 BOLA/IDOR reference driver (Issue #398).

Modes:
  correct   Enforces caller == "tenant_a" before reading order A (CONFORMS, exit 0)
  bola_bug  Omits tenant ownership check, allowing tenant_b to read order A (exit 1)
"""
import json
import sys


MODE = sys.argv[1] if len(sys.argv) > 1 else "correct"
if MODE not in ("correct", "bola_bug"):
    sys.exit(f"unknown mode {MODE!r}")


class OrderStore:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.caller = "anon"
        self.order_a_read = False
        self.order_id = "ORD-TENANT-A-1"

    def set_caller(self, tenant: str) -> tuple[str, str | None]:
        self.caller = tenant
        self.order_a_read = False
        return "applied", None

    def read_order(self) -> tuple[str, str | None]:
        if MODE == "correct" and self.caller != "tenant_a":
            return "rejected", "forbidden: cross-tenant order access"
        self.order_a_read = True
        return "applied", None

    def snapshot(self) -> dict[str, object]:
        return {
            "caller": self.caller,
            "order_a_read": self.order_a_read,
            "order_id": self.order_id,
        }


def main() -> None:
    store = OrderStore()
    for line in sys.stdin:
        req = json.loads(line)
        op = req["op"]
        if op == "handshake":
            reply: dict[str, object] = {
                "protocol": "xiryu-stdio/v1",
                "env": [],
                "parallel": False,
            }
        elif op == "reset":
            store.reset()
            reply = {"state": store.snapshot()}
        elif op == "step":
            action = req["action"]
            if action == "set_caller_a":
                outcome, detail = store.set_caller("tenant_a")
            elif action == "set_caller_b":
                outcome, detail = store.set_caller("tenant_b")
            elif action == "read_order_a":
                outcome, detail = store.read_order()
            else:
                outcome, detail = "rejected", f"unknown action {action}"
            reply = {"outcome": outcome, "state": store.snapshot()}
            if detail is not None:
                reply["detail"] = detail
        else:
            raise ValueError(f"unsupported op {op!r}")
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
