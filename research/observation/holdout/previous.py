"""Observe the five existing modes without modifying their application code."""
from pathlib import Path
import json
import runpy
import sys

sample = Path(__file__).resolve().parents[1]/"outbox/service.py"
sys.path.insert(0, str(sample.parents[3]/"sdk/python"))
import xiryu_testing


def record(reset, step, snapshot):
    reset()
    for _ in range(2):
        outcome, _ = step("submit")
        state = snapshot.__globals__
        print(json.dumps([outcome, state["receipt"], state["orders"], state["outbox"]]))


xiryu_testing.serve = record
runpy.run_path(str(sample))
