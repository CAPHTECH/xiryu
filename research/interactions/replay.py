"""Run generated probes on a built checkout. --before requires a separate built pre-fix tree."""
import argparse
import json
from pathlib import Path
import runpy
import shlex
import subprocess
import sys
import tempfile
import os

from search import ROOT, HERE, search, interpretations


def trial(root, path, policy, cases, *, raw=False):
    api = root/"examples/api"
    # Keep the runner and its delegated implementation on the same revision.
    environment = dict(os.environ, XIRYU_HOME=str(root), PYTHONDONTWRITEBYTECODE="1")
    for name in ("XIRYU_KERNEL", "XIRYU_FORGE", "PYTHONPATH"):
        environment.pop(name, None)
    env = path[-1]
    source = (api/"payment_v2_design.dsl").read_text()
    marker = "transition " + env + ":"
    assert source.count(marker) == 1
    plan = dict(schema="xiryu-test-plan/v1", domain="workflow",
                cases=[dict(id=name, purpose=purpose, steps=[dict(action=a) for a in actions])
                       for name, purpose, actions in cases])
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        spec, inputs, log = tmp/"env.dsl", tmp/"plan.json", tmp/"events"
        spec.write_text(source.replace(marker, "#: x.conformance.role: env\n" + marker))
        inputs.write_text(json.dumps(plan))
        cmd = shlex.join([sys.executable, "-B", str(HERE/"driver.py"), str(log), policy])
        proc = subprocess.run([root/"xiryu-forge-rs/target/release/xiryu", "conformance",
                               "--domain", "workflow", spec, api/"payment_diff_obs.toml",
                               "--plan", inputs, "--cmd", cmd, "--check-properties", "--json"],
                              cwd=root, env=environment, capture_output=True, text=True, timeout=40)
        if proc.returncode not in (0, 1, 3):
            raise RuntimeError(proc.stderr)
        report = json.loads(proc.stdout)
        assert report["exit_code"] == proc.returncode
        rows = report["plan"]["results"]
        ids = [case["id"] for case in plan["cases"]]
        assert [r["id"] for r in rows] == ids
        if raw:
            return report
        normalize = runpy.run_path(str(root/"sdk/bridge.py"))["normalize"]
        try:
            sdk = normalize(ids, proc.returncode, report, [])
        except ValueError as exc:
            if str(exc) != "missing case failure":
                raise
            sdk = str(exc)
        else:
            assert sdk["status"] == report["status"]
            assert [sdk["cases"][i]["status"] for i in ids] == [r["status"] for r in rows]
            sdk = {i: sdk["cases"][i]["message"] for i in ids}
        return dict(status=report["status"], exit=proc.returncode,
                    reason=(report["violation"] or {}).get("reason_code"),
                    rows={r["id"]: [r["status"], r.get("reason")] for r in rows},
                    sdk=sdk, events=log.read_text().splitlines())


def replay(root, path, before=False):
    prefix, retry, env = path[:-2], path[-2], path[-1]
    mixed = ("mixed", "probe", path)
    single = ("retry", "probe", path[:-1])
    other = ("env", "probe", prefix + (env,))
    witness = ("witness", "witness", path[:-1])
    reverse = ("reverse", "probe", prefix + (env, retry))
    probes = dict(mixed=("reject", [mixed]), reverse=("reject", [reverse]),
                  env=("reject", [other]), retry=("reject", [single]),
                  accepted=("accept", [mixed]), resolved=("first", [mixed, single]),
                  unrelated=("reject", [witness, mixed, other]), normal=("accept", [single]))
    rows = {name: trial(root, path, *args) for name, args in probes.items()}
    violation = ["CONFORMANCE_VIOLATED", "NEVER_APPLIED"]
    undriven = ["INCOMPLETE", "UNDRIVEN_ENV"]
    passed = ["PASS", None]
    rejected = undriven if before else violation
    expected = dict(mixed=[rejected], reverse=[undriven], env=[undriven], retry=[violation],
                    accepted=[undriven], resolved=[undriven, passed],
                    unrelated=[["INCOMPLETE", "PATH_NOT_REACHED"], rejected, undriven], normal=[passed])
    for name, row in rows.items():
        assert list(row["rows"].values()) == expected[name], row
        top = violation if name in ("mixed", "retry", "unrelated") else passed if name == "normal" else undriven
        assert [row["status"], row["reason"]] == (["CONFORMS", None] if top == passed else top), row
        assert row["exit"] == {"CONFORMS": 0, "INCOMPLETE": 3, "CONFORMANCE_VIOLATED": 1}[row["status"]]
        assert (row["sdk"] == "missing case failure") == (before and name in ("mixed", "unrelated")), row
        policy, cases = probes[name]
        events = []
        for pos, (_, _, actions) in enumerate(cases):
            events.append("reset")
            for action in actions:
                if action == env:
                    break
                reject = action == retry and (policy == "reject" or (policy == "first" and pos == 0))
                events.append(action + ("/rejected" if reject else "/applied"))
        assert events == row["events"], row
    return rows


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("run without -O")
    parser = argparse.ArgumentParser()
    parser.add_argument("--before", type=Path)
    parser.add_argument("--after", type=Path, default=ROOT)
    args = parser.parse_args()
    found = search()
    path = found["shortest"]
    result = dict(search=found, interpretations=interpretations(path))
    result["review"] = dict(
        sources=["payment.xry / retry_gateway_timeout", "environment.xry / pass_fraud_check",
                 "sdk/bridge.py / normalize"],
        scope=["run", "case"], branch="report",
        options=["INCOMPLETE / UNDRIVEN_ENV", "CONFORMANCE_VIOLATED / NEVER_APPLIED"],
        question="Which case should carry the run failure if the probe later stops? "
                 "What if another case applies the same action?",
        decision="For this fixture only, replay the attribution rule adopted in #326.")
    if args.before:
        result["before"] = replay(args.before.resolve(), path, before=True)
    result["after"] = replay(args.after.resolve(), path)
    print(json.dumps(result, indent=2))
