"""Feedback for one proposer. Lockstep cases go through xiryu conformance, one Plan per case.

run_cases.py LIBRARY SOURCE_PATH PROJECT_DIR OUT.json
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
CLI = HERE.parents[1] / "xiryu-forge-rs/target/release/xiryu"


def replay(library, source, project):
    proc = subprocess.run([sys.executable, "-B", HERE / "replay.py", library, project], capture_output=True, text=True,
                          env=dict(os.environ, PYTHONPATH=str(source), TZ="UTC"), timeout=120)
    if proc.returncode:
        return dict(error=proc.stderr[-800:])
    return json.loads(proc.stdout)


def conformance(library, source, project, name, steps):
    with TemporaryDirectory() as temp:
        plan = Path(temp, "plan.json")
        plan.write_text(json.dumps({"schema": "xiryu-test-plan/v1", "domain": "workflow", "cases": [
            {"id": name, "purpose": "required_path", "steps": [{"action": "call"}] * steps}]}))
        cmd = shlex.join([sys.executable, "-B", str(HERE / "driver.py"), library, str(project), name])
        proc = subprocess.run([CLI, "conformance", "--domain", "workflow", HERE / "agree.dsl", HERE / "agree.toml",
                               "--plan", plan, "--cmd", cmd, "--json"], capture_output=True, text=True, timeout=60,
                              env=dict(os.environ, PYTHONPATH=str(source), TZ="UTC"))
        report = json.loads(proc.stdout)
        violation = report.get("violation") or {}
        return dict(status=report["status"], exit=proc.returncode, at=violation.get("step"))


def lengths(project):
    code = "import sys,json;sys.path[:0]=sys.argv[1:];import cases;print(json.dumps({c.id:len(c.steps) for c in cases.CASES}))"
    return json.loads(subprocess.check_output([sys.executable, "-B", "-c", code, HERE, project]))


def run(library, source, project):
    rows = replay(library, source, project)
    if "error" not in rows and not Path(project, "test_cases.py").exists():
        steps = {k: n for k, n in lengths(project).items() if "invalid" not in rows[k]}
        with ThreadPoolExecutor(8) as pool:
            checks = dict(zip(steps, pool.map(lambda n: conformance(library, source, project, n, steps[n]), steps)))
        for name, check in checks.items():
            rows[name]["conformance"] = check
            if check["at"] != rows[name]["at"]:
                raise ValueError((name, "conformance and direct replay disagree", check, rows[name]))
    return rows


if __name__ == "__main__":
    library, source, project, out = sys.argv[1:]
    result = run(library, Path(source).resolve(), Path(project).resolve())
    Path(out).write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n")
    print({k: v if k == "error" else v.get("invalid") or v["at"] for k, v in result.items()})
