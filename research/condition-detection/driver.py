"""xiryu-stdio/v1 driver for one case. Usage: driver.py CASES CASE_ID [FACTS_MODULE]

PYTHONPATH selects the TOML Kit revision. An optional project-written facts module
classifies each call from its arguments and the document text just before the call.
"""
import copy
import importlib.util
import json
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "project-adapter"), str(HERE.parents[1] / "examples/conformance/payment")]
from engine import KINDS, Session, guarded
from events import Events
from stdio_driver import serve


def main():
    cases, name, *extra = sys.argv[1:]
    steps = next(c for c in json.loads(Path(cases).read_bytes()) if c["id"] == name)["steps"]
    classify = lambda step, before: {}
    if extra:
        spec = importlib.util.spec_from_file_location("project_facts", extra[0])
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        classify = module.facts
    events = Events() if "XIRYU_AUDIT_EVENTS" in os.environ else None
    now = {}

    def reset():
        now.update(session=Session(), at=0, found={})
        if events:
            events.reset()

    def step(action):
        spec = steps[now["at"]]
        now["at"] += 1
        if spec["op"] != action:
            raise ValueError("Plan and case differ")
        if events:
            facts = classify(copy.deepcopy(spec), now["session"].text)
            events.step(action, dict(api="tomlkit." + action, facts=facts))
        now["found"] = guarded(now["session"], spec)
        return "applied", "; ".join(f"{k}: {v}" for k, v in now["found"].items())[:1500] or None

    def snapshot():
        return {"state": "diverged" if now["found"] else "agrees", **{k + "_diff": k in now["found"] for k in KINDS}}

    serve(reset, step, snapshot)


if __name__ == "__main__":
    main()
