"""Ordinary test of packaging and the first attempt."""
import json
import sys

from delivery import reset, step, s

reset()
step("pack")
step("try_delivery")
if not s["packed"] or s["attempts"] != 1:
    print(json.dumps({"status": "failed", "test": "first attempt"}))
    sys.exit(1)
print(json.dumps({"status": "pass"}))
