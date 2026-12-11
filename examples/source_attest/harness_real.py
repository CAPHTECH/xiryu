"""E2E harness that drives the production OrderService and prints the trace (`trace.json`)."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.orders import OrderService  # noqa: E402

svc = OrderService()
steps = [{"state": svc.create("ORD-1", "alice")}]
steps.append({"action": "submit", "state": svc.submit("ORD-1")})
steps.append({"action": "approve", "state": svc.approve("ORD-1", "bob")})
steps.append({"action": "pay", "state": svc.pay("ORD-1")})
print(json.dumps({"steps": steps}, indent=1))
