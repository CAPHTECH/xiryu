"""Exercise reach diagnostics on service calls and controlled omissions."""
import json
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RESEARCH = ROOT / "research/reach"
sys.path[:0] = [str(HERE.parent), str(RESEARCH)]
from model import replay, state
from deliver import trace
from feedback import assess


def check():
    goal = json.loads((RESEARCH / "expiry.json").read_text())
    incomplete = trace(10)
    del incomplete[0]["before"]["now"]
    unseen = trace(10)
    del unseen[0]["after"]["ledger"]
    partial = trace(10, "late")
    del partial[0]["after"]["ledger"]
    cases = dict(short_run=[], wrong_time=trace(9), no_clock=incomplete,
                 failed_run=[dict(error="driver unavailable")], no_result=unseen,
                 late=trace(10, "late"), partial=partial, expired=trace(10))
    cli = ROOT / "xiryu-forge-rs/target/release/xiryu"
    for action in (["check"], ["capability", *[s for key in cases for s in ("--capability", key)]]):
        subprocess.run([cli, *action, "--domain", "workflow", HERE / "requirements.dsl"],
                       capture_output=True, check=True, timeout=45)
    start = state("ready", reached=False, missing=False, conflict=False)
    summary = {}
    for action, events in cases.items():
        result = assess(goal, events)
        status = summary[action] = result["status"]
        observed = state("matched" if status == "MATCH" else status.lower(),
                         reached=result["matched"] == len(goal["steps"]),
                         missing=bool(result.get("missing")), conflict=bool(result.get("differences")))
        replay("reach", start, [(action, observed)])
    return summary


if __name__ == "__main__":
    print(json.dumps(check()))
