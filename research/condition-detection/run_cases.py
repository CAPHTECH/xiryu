"""Run cases one Plan at a time through dsfl_record and, with an inventory, dsfl_audit.

run_cases.py TARGET_TREE CASES OUT_DIR [--project DIR]
DIR holds a project-written inventory.json and facts.py. Prints and stores feedback.json.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MODEL = ["--domain", "workflow"]
SPEC = [HERE / "agree.dsl", HERE / "agree.toml"]
NEUTRAL = {"schema": "xiryu-api-inventory/draft-2", "target": "tomlkit",
           "scope": {"include": ["tomlkit"], "exclude": [], "unresolved": []},
           "apis": [{"id": "tomlkit.parse", "origin": "public API", "review": "included",
                     "modes": [{"id": "any", "when": {}, "actions": ["parse"]}]}]}


def tool(script, *args, env=None):
    return subprocess.run([sys.executable, "-B", ROOT / "scripts" / script, *map(str, args)], cwd=ROOT,
                          env=env, capture_output=True, text=True, timeout=120)


def one(case, target, cases, out, project):
    folder = out / case["id"]
    folder.mkdir()
    plan = folder / "plan.json"
    plan.write_text(json.dumps({"schema": "xiryu-test-plan/v1", "domain": "workflow", "cases": [
        {"id": case["id"], "purpose": "required_path", "steps": [{"action": s["op"]} for s in case["steps"]]}]}))
    inventory = project / "inventory.json" if project else out / "neutral.json"
    args = [sys.executable, "-B", HERE / "driver.py", cases, case["id"], *([project / "facts.py"] if project else [])]
    run = folder / f"{out.name}-{case['id']}"
    env = dict(os.environ, PYTHONPATH=str(target))
    proc = tool("dsfl_record.py", *MODEL, inventory, *SPEC, "--plan", plan, "--run", run,
                "--cmd", shlex.join(map(str, args)), env=env)
    row = dict(id=case["id"], exit=proc.returncode)
    if proc.returncode not in (0, 1):
        return dict(row, status="INVALID", error=(proc.stderr or proc.stdout)[-600:]), []
    report = json.loads((run / "report.json").read_bytes())
    row["status"] = report["status"]
    if report["violation"]:
        last = report["violation"]
        row.update(step=last["step"], reason=last["reason_code"],
                   kinds=sorted(k[:-5] for k, v in last["observed"].items() if k.endswith("_diff") and v))
    if not project:
        return row, []
    proc = tool("dsfl_audit.py", *MODEL, inventory, *SPEC, "--plan", plan, "--run", run, "--json")
    if proc.returncode:
        return dict(row, audit_error=proc.stderr[-600:]), []
    audit = json.loads(proc.stdout)
    (run / "audit.json").write_text(proc.stdout)
    return row, [dict(case=case["id"], hold=audit["hold"], **{k: r[k] for k in ("api", "mode", "status", "evidence")})
                 for r in audit["results"]]


def explain(rows, target, cases):
    """Attach messages from a separate direct run, which must agree with conformance."""
    proc = subprocess.run([sys.executable, "-B", HERE / "direct.py", cases], capture_output=True, text=True,
                          env=dict(os.environ, PYTHONPATH=str(target)), check=True, timeout=300)
    direct = json.loads(proc.stdout)
    for row in rows:
        other = direct[row["id"]]
        if "invalid" in other:
            row["error"] = other["invalid"]
        elif row["status"] == "INVALID" or row.get("step") != other["step"] or row.get("kinds", []) != other["kinds"]:
            row["disagreement"] = other
        elif other["kinds"]:
            row["detail"] = {k: v[:700] for k, v in other["detail"].items()}


RANK = ("reached", "unknown", "different", "skipped", "held", "absent", "unmapped", "unresolved", "candidate", "excluded")


def combine(rows):
    """Best status per condition over the case runs, keeping the cases that reached it."""
    table = {}
    for row in rows:
        entry = table.setdefault((row["api"], row["mode"]), dict(status="excluded", cases=[], seen=[]))
        entry["status"] = min(entry["status"], row["status"], key=RANK.index)
        for e in row["evidence"]:
            if e["event"] == "full_call":
                entry["cases"].append(f'{row["case"]}#{e["step"]}')
            elif e.get("observed") and e["observed"] not in entry["seen"]:
                entry["seen"].append(e["observed"])
    return [dict(api=a, mode=m, status=e["status"], cases=e["cases"],
                 **({} if e["cases"] else {"observed_instead": e["seen"][:3]})) for (a, m), e in table.items()]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument("cases", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--project", type=Path)
    parser.add_argument("--jobs", type=int, default=12)
    args = parser.parse_args()
    out, cases = args.out.resolve(), args.cases.resolve()
    project = args.project.resolve() if args.project else None
    out.mkdir(parents=True)
    (out / "neutral.json").write_text(json.dumps(NEUTRAL))
    with ThreadPoolExecutor(args.jobs) as pool:
        done = list(pool.map(lambda c: one(c, args.target.resolve(), cases, out, project),
                             json.loads(cases.read_bytes())))
    feedback = dict(results=[row for row, _ in done])
    explain(feedback["results"], args.target.resolve(), cases)
    if project:
        conditions = combine([r for _, rows in done for r in rows])
        feedback["conditions"] = dict(total=len(conditions), reached=sum(c["status"] == "reached" for c in conditions),
                                      results=conditions)
    (out / "feedback.json").write_text(json.dumps(feedback, indent=1, ensure_ascii=False) + "\n")
    counts = {}
    for row in feedback["results"]:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    print(counts, {k: feedback["conditions"][k] for k in ("total", "reached")} if project else "")


if __name__ == "__main__":
    main()
