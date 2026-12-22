"""Measure the outer payment self-test against real nested conformance calls."""
import json
from pathlib import Path
import shlex
import subprocess
import sys

from check import CLI, HERE, ROOT, invoke
from events import Events

sys.path.insert(0, str(ROOT / "scripts"))
from api_audit.evidence import require

FLOW = ROOT / "selftest/conformance"
OLD = HERE / "baseline"
INVENTORY = HERE / "selfcheck.json"


def observe(folder, swap):
    sys.path.insert(0, str(FLOW))
    import driver

    events = Events()

    def capture(action, argv):
        # Change the service before execution. Never edit an observed verdict.
        command = shlex.split(argv[-1])
        if swap and action == "run_one_retry":
            command[-3] = "record_reset"
            argv[-1] = shlex.join(command)
        facts = dict(driver=command[-3], limit=command[-2])
        events.step(action, dict(api="xiryu.conformance", facts=facts))
        return driver.run_cli(action, argv)

    driver.observe(CLI, folder, capture, events.reset)


def trial(folder, model, plan, swap=False):
    cmd = shlex.join([sys.executable, "-B", str(Path(__file__).resolve()), "observe",
                      str(folder), "swap" if swap else "default"])
    audit_trial(folder, model / "requirements.dsl", model / "observation.toml",
                plan / "plan.json", INVENTORY, cmd)


def audit_trial(folder, spec, obs, plan, inventory, cmd):
    args = [inventory, "--domain", "workflow", spec, obs, "--plan", plan, "--run", folder]
    p = subprocess.run([sys.executable, "-B", ROOT / "scripts/dsfl_record.py", *args,
                        "--cmd", cmd, "--timeout", "40", "--check-properties"], cwd=ROOT, capture_output=True, timeout=90)
    require(p.returncode in (0, 1), (p.returncode, p.stderr, p.stdout[-500:]))
    report = json.loads((folder / "report.json").read_bytes())
    require(report["exit_code"] == p.returncode, "outer exit disagrees with JSON")
    raw = subprocess.check_output([sys.executable, "-B", ROOT / "scripts/dsfl_audit.py", *args,
                                   "--json"], cwd=ROOT, timeout=60)
    (folder / "audit.json").write_bytes(raw)
    rows = json.loads(raw)["results"]
    reason = (report["violation"] or {}).get("reason_code")
    print(folder.name, report["status"], p.returncode, reason or "-", *(r["status"] for r in rows))


def run(folder):
    folder.mkdir()
    for source in (OLD, FLOW):
        check, = invoke(0, "check", "--domain", "workflow", source / "requirements.dsl")["results"]
        require(check["status"] == "VERIFIED", check)
    trial(folder / "baseline", OLD, OLD)
    trial(folder / "model", FLOW, OLD)
    trial(folder / "full", FLOW, FLOW)
    trial(folder / "old_swap", OLD, OLD, True)
    trial(folder / "new_swap", FLOW, OLD, True)


if __name__ == "__main__":
    if len(sys.argv) == 2:
        run(Path(sys.argv[1]).resolve())
    elif len(sys.argv) == 4 and sys.argv[1] == "observe":
        observe(Path(sys.argv[2]), sys.argv[3] == "swap")
    else:
        raise SystemExit("usage: selfcheck.py NEW_DIRECTORY")
