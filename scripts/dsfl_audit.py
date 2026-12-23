"""Compare draft-2 files and replay the emitted decisions through native xiryu."""
import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

from api_audit.evidence import decide, inventory, require, validate_calls

from native import CLI, ROOT, Model, loads


MODELS = ROOT / "scripts/api_audit"


def invoke(*args):
    proc = subprocess.run([CLI, *args, "--json"], capture_output=True, timeout=45)
    require(proc.returncode == 0, (proc.returncode, proc.stderr[-500:], proc.stdout[-500:]))
    return json.loads(proc.stdout)


def load(path):
    data = path.read_bytes()
    return loads(data.decode("utf8"), path), sha256(data).hexdigest()


def sites(plan):
    return [(case["id"], i, step["action"]) for case in plan["cases"]
            for i, step in enumerate(case["steps"], 1)]


def attempts(report, plan):
    """Only recorded steps count, including a violating reply before observe()."""
    status = report["status"]
    codes = {"CONFORMS": 0, "CONFORMANCE_VIOLATED": 1, "INCOMPLETE": 3, "COVERAGE_INSUFFICIENT": 3}
    require(status in codes and report["exit_code"] == codes[status] and "pbt" not in report
            and report["settings"]["seed"] is None and report["stats"]["parallel"] == 0
            and report["implementation_exit_code"] == 0, "expected a completed serial Plan run")
    results = report["plan"]["results"]
    violation = report["violation"]
    if status == "CONFORMS":
        checked = report["settings"]["check_properties"]
        require(type(checked) is bool and (checked or not plan.get("check_properties")), "incompatible property settings")
        require(all(r["status"] == "PASS" for r in results), "report does not match the plan")
    require(bool(violation) == (status in ("CONFORMANCE_VIOLATED", "INCOMPLETE")),
            "contradictory violation")
    episode = violation["episode"] if violation else None
    if status == "CONFORMANCE_VIOLATED":
        require(any(r["status"] == status for r in results), "missing case failure")
    if episode is not None:
        require(type(episode) is int and 0 <= episode < len(results), "invalid violation episode")
    executed = {}
    episodes = 0
    for index, (case, result) in enumerate(zip(plan["cases"], results, strict=True)):
        steps = case["steps"]
        rows = result["observations"]
        require(result["id"] == case["id"] and result["purpose"] == case["purpose"]
                and result["planned"] == len(steps) and isinstance(rows, list), "case mismatch")
        if status == "CONFORMANCE_VIOLATED" and episode is not None and index > episode:
            require(result["status"] == "NOT_RUN", "case after terminating violation")
        if result["status"] == "NOT_RUN":
            require(not rows and episode != index, "unexpected NOT_RUN evidence")
            continue
        require(episodes == index and result["status"] in ("PASS", "INCOMPLETE", "CONFORMANCE_VIOLATED"),
                "invalid case order or status")
        episodes += 1
        if episode == index:
            log = violation["log"]
            require(result["status"] == status and result["reason"] == violation["reason_code"]
                    and violation["step"] == len(log) - 1 and len(rows) <= len(log)
                    and all({k: r[k] for k in ("op", "action", "outcome") if k in r} == entry
                            for r, entry in zip(rows, log)), "inconsistent violation log")
            rows = log
        require(rows and rows[0]["op"] == "reset" and len(rows) <= len(steps) + 1, "bad reset or length")
        if result["status"] == "PASS":
            require(len(rows) == len(steps) + 1, "truncated passing case")
        for i, row in enumerate(rows[1:], 1):
            require(row["op"] == "step" and row["action"] == steps[i-1]["action"]
                    and row["outcome"] in ("applied", "rejected", "error"), "invalid step")
            executed[case["id"], i, row["action"]] = row["outcome"]
    require(status != "CONFORMS" or "error" not in executed.values(), "error in a passing run")
    require(episodes == report["stats"]["episodes"] and len(executed) == report["stats"]["steps"],
            "unaccounted steps")
    return executed


def join(folder, plan, digest, target, inventory_hash):
    report, report_hash = load(folder / "report.json")
    require(isinstance(report, dict) and report.get("schema") == "xiryu-conformance/v1",
            "expected conformance/v1")
    original = dict(status=report["status"], exit_code=report["exit_code"])
    calls = defaultdict(list)
    path = folder / "calls.json"
    doc = None
    if path.exists():
        doc, _ = load(path)
        validate_calls(doc)
    recorded = report["plan"]
    if recorded["sha256"] != digest or recorded["document"] != plan:
        return original, None, {}, "plan or inputs"
    if report["status"] == "INVALID_TRACE":
        return original, None, {}, "invalid trace"
    executed = attempts(report, plan)
    if doc is not None:
        expected = dict(target=target, run_id=folder.resolve().name, plan_sha256=digest,
                        report_sha256=report_hash, inventory_sha256=inventory_hash)
        for key, value in expected.items():
            if doc[key] != value:
                return original, None, {}, key
        order = {site: i for i, site in enumerate(executed)}
        last = -1
        for call in doc["calls"]:
            site = (call["case"], call["step"], call["action"])
            if site not in order or order[site] < last:
                return original, None, {}, "wrong step or order"
            last = order[site]
            calls[(*site, call["api"])].append(call["facts"])
    return original, executed, calls, None


def argument_paths(calls, params):
    """Opt-in projection for parameters with a null default, as in arguments.dsl."""
    forms = {"omitted": "claim_omitted", "supplied": "claim_supplied", None: "form_unknown"}
    values = {"null": "claim_null", "value": "claim_value", None: "value_unknown"}
    kinds = {("omitted", "null"): "absent_arg", ("supplied", "null"): "explicit_null",
             ("supplied", "value"): "explicit_value", (None, "null"): "only_resolved_null",
             (None, None): "no_observation"}
    for site, batch in calls.items():
        for owner, param in params:
            if site[-1] != owner:
                continue
            for facts in batch:
                form = facts.get(param + "_form")
                value = facts.get(param + "_effective")
                require((form, value) in kinds, f"outside arguments.dsl: {owner} {param}")
                kind = kinds[form, value]
                yield (kind, forms[form])
                yield (kind, values[value])


def verify(model, traces):
    """Check distinct observed sequences including their final reported state."""
    if not traces:
        return 0
    checked, = invoke("check", "--domain", "workflow", MODELS / model)["results"]
    require(checked["status"] == "VERIFIED", "contract not verified")
    options = [s for events in traces for s in ("--capability", " -> ".join(events))]
    report = invoke("capability", "--domain", "workflow", MODELS / model, *options)
    for (events, expected), check in zip(traces.items(), report["checks"], strict=True):
        require(check["status"] == "SATISFIED" and check["spec"] == " -> ".join(events)
                and (expected is None or check["witness"][-1]["state"]["state"] == expected),
                "decision disagrees with " + model)
    return len(traces)


def audit(args):
    doc, inventory_hash = load(args.inventory)
    known = inventory(doc)
    for api, param in args.null_default:
        require(api in known and param.strip(), "unknown --null-default API or empty parameter")
    model = Model(args, args.plan)
    plan = planned = attempted = original = conflict = None
    calls = {}
    if args.plan:
        plan, digest = model.plan["document"], model.plan["sha256"]
        planned = sites(plan)
    if args.run:
        require(plan is not None, "--run needs --plan")
        original, attempted, calls, conflict = join(args.run, plan, digest, doc["target"], inventory_hash)
    rows = [decide(api, mode, model.roles.keys(), planned, attempted, calls, conflict)
            for api in doc["apis"] for mode in api["modes"] or [None]]
    paths = {}
    for row in rows:
        path = tuple(dict.fromkeys(row["trace"]))  # Repeated classifications are idempotent in evidence.dsl.
        require(paths.setdefault(path, row["status"]) == row["status"], "inconsistent decision")
    arg_paths = dict.fromkeys(argument_paths(calls, args.null_default))
    totals = dict(conditions=sum(r["mode"] is not None for r in rows),
                  bound=sum(r["mapping"] == "bound" for r in rows),
                  reached=sum(r["runtime"] == "reached" for r in rows))
    return dict(schema="xiryu-api-review/draft-2", target=doc["target"], scope=doc["scope"],
                conformance=original, hold=conflict, totals=totals, results=rows,
                unlisted=sorted({site[-1] for site in calls} - known),
                checked_paths=dict(evidence=verify("evidence.dsl", paths),
                                   arguments=verify("arguments.dsl", arg_paths)))


def main():
    sys.stdout.reconfigure(encoding="utf8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("--domain", required=True)
    parser.add_argument("spec", type=Path)
    parser.add_argument("obs", type=Path)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--run", type=Path)
    parser.add_argument("--null-default", nargs=2, metavar=("API", "PARAM"), action="append", default=[])
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        result = audit(args)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError,
            subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return
    totals = result["totals"]
    print(f'{totals["conditions"]} conditions, {totals["bound"]} bound, {totals["reached"]} reached')
    if result["conformance"]:
        print("conformance", result["conformance"]["status"], "exit", result["conformance"]["exit_code"])
    if result["hold"]:
        print("hold", result["hold"])
    for row in result["results"]:
        first = next((e for e in row["evidence"] if e["event"] == "full_call"), None)
        detail = f'{first["case"]} #{first["step"]} {first["outcome"]}' if first else row.get("reason", "")
        print(row["status"], row["api"], row["mode"] or "-", detail)
    for name in result["unlisted"]:
        print("unlisted", name)
    for name in result["scope"]["unresolved"]:
        print("scope unknown", name)


if __name__ == "__main__":
    main()
