"""Run an explicit serial Plan driver and bind its JSONL events to a draft-2 recording."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from api_audit.evidence import fields, inventory, require, validate_calls
from dsfl_audit import attempts, load
from dsfl_plan import CLI, cf, load_model, runner, tp


def bind(events, run_id, report, plan):
    """Require a reset per executed case and one batch per attempted step."""
    executed = attempts(report, plan)
    lines = iter(events)
    require(next(lines, None) == {"run_id": run_id}, "wrong or missing run_id")
    calls = []
    for case, planned in zip(report["plan"]["results"], plan["cases"], strict=True):
        if case["status"] == "NOT_RUN":
            continue
        require(next(lines, None) == {"op": "reset"}, "missing reset")
        for index, step in enumerate(planned["steps"], 1):
            action = step["action"]
            if (case["id"], index, action) not in executed:
                break
            event = next(lines, None)
            fields(event, "op action calls")
            require(event["op"] == "step" and event["action"] == action and
                    isinstance(event["calls"], list), "wrong step or calls")
            for call in event["calls"]:
                fields(call, "api facts")
                calls.append(dict(case=case["id"], step=index, action=action, **call))
    end = object()
    require(next(lines, end) is end, "extra event")
    return calls


def record(args):
    doc, digest = load(args.inventory)
    inventory(doc)
    model, inputs = load_model(args)
    plan, plan_hash = tp.read(args.plan, args.domain, model.to_internal, inputs,
                              (cf.MAX_EPISODES, cf.MAX_DEPTH))
    folder = args.run.resolve()
    folder.mkdir()
    events = folder / "events.jsonl"
    env = dict(os.environ, XIRYU_AUDIT_RUN_ID=folder.name, XIRYU_AUDIT_EVENTS=str(events))
    cmd = [CLI, "conformance", "--domain", args.domain, args.spec, args.obs, "--plan", args.plan,
           "--cmd", args.cmd, "--timeout", str(args.timeout), "--json"]
    if args.check_properties:
        cmd.append("--check-properties")
    proc = subprocess.run(cmd, env=env, stdout=subprocess.PIPE)
    path = folder / "report.json"
    path.write_bytes(proc.stdout)
    report, report_hash = load(path)
    require(report["schema"] == "xiryu-conformance/v1" and report["exit_code"] == proc.returncode,
            "unexpected conformance report or exit")
    require(report["plan"]["sha256"] == plan_hash and report["plan"]["document"] == plan,
            "plan or inputs changed")
    if report["status"] == "INVALID_TRACE" and proc.returncode == 5:
        print("INVALID_TRACE, no call attribution", file=sys.stderr)
        return 5
    with events.open(encoding="utf8") as stream:
        rows = (cf.tr._loads_raw(line, str(events)) for line in stream)
        calls = bind(rows, folder.name, report, plan)
    result = dict(schema="xiryu-api-calls/draft-2", target=doc["target"], run_id=folder.name,
                  plan_sha256=plan_hash, inventory_sha256=digest, report_sha256=report_hash, calls=calls)
    validate_calls(result)
    (folder / "calls.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")
    print(report["status"], "exit", proc.returncode, len(calls), "calls")
    return proc.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("--domain", required=True)
    parser.add_argument("spec", type=Path)
    parser.add_argument("obs", type=Path)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--run", required=True, type=Path)
    parser.add_argument("--cmd", required=True)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--check-properties", action="store_true")
    args = parser.parse_args()
    try:
        return record(args)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError,
            runner.XiryuError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.exit(main())
