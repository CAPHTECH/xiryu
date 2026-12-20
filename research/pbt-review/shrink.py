"""Reproduce a long, noisy failure with fresh payment processes on each trial."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(os.environ.get("XIRYU_HOME", ".")) / "xiryu-forge"))
import conformance
import test_plan

spec = Path("examples/api/payment_v2_design.dsl")
obs = Path("examples/api/payment_diff_obs.toml")
cmd = [sys.executable, "-B", "examples/conformance/payment/payment.py"]
actions = ["submit_payment", "dispatch_async_checks"] + ["pass_fraud_check"] * 32 + ["retry_gateway_timeout"] * 2
steps = [{"action": a} for a in actions]
with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "plan.json"
    cache = {}

    def run(sequence, limit):
        case = dict(id="long", purpose="strict_probe", steps=sequence)
        path.write_text(json.dumps(dict(schema=test_plan.SCHEMA, domain="workflow", cases=[case], check_properties=True)))
        return conformance.drive(spec.read_text(), obs.read_text(), [*cmd, str(limit)], domain="workflow",
                                 plan_path=str(path), _replay_cache=cache)

    assert run(steps, 2)["status"] == "CONFORMS"
    failure = test_plan.failure_key(run(steps, 1))

    def matches(sequence):
        report = run(sequence, 1)
        return (report["status"] == "CONFORMANCE_VIOLATED" and report["violation"]["step"] == len(sequence)
                and test_plan.failure_key(report) == failure)

    for _ in range(3):
        start = time.perf_counter()
        reduced, calls, reason = test_plan.reduce_steps(steps, 30, matches)
        elapsed = time.perf_counter() - start
        assert run(reduced, 2)["status"] == "CONFORMS" and matches(reduced)
        print(json.dumps(dict(original=len(steps), steps=len(reduced), runs=calls, stop=reason, seconds=elapsed)))
