"""Exercise two documented exit-3 outcomes with the real check command."""
import json
from pathlib import Path
import shlex
import subprocess
import sys

from check import CLI, HERE, PAYMENT, ROOT, invoke
from events import Events
from selfcheck import audit_trial, require

STUDY = HERE / "verdict"
FLOW = ROOT / "selftest/verdict"


def observe(folder, collapse):
    sys.path.insert(0, str(PAYMENT))
    from stdio_driver import serve

    events = Events()
    state = {}

    def project(status, code):
        state.update(state=status.lower().replace(" ", "_"))
        for i, word in enumerate(("one", "two", "three", "four", "five"), 1):
            state["exit_" + word] = code == i

    def step(action):
        spec = FLOW / {"empty": "empty.xry", "cti": "cti.xry"}[action]
        mode, = [line.split()[1] for line in spec.read_text().splitlines() if line.startswith("mode ")]
        events.step(action, dict(api="xiryu.check", facts=dict(fixture=spec.name, mode=mode)))
        proc = subprocess.run([CLI, "check", "--json", spec], capture_output=True, timeout=25)
        (folder / (action + ".json")).write_bytes(proc.stdout)
        doc = json.loads(proc.stdout)
        result, = doc["results"]
        require(doc["schema"] == "xiryu-check/v1" and
                doc["exit_code"] == result["exit_code"] == proc.returncode, "inconsistent check report")
        require(Path(result["spec"]) == spec and result["mode"] == mode, "unexpected check input")
        # Deliberately faulty consumer in the control only. Keep raw evidence intact.
        project("VACUOUS" if collapse and proc.returncode == 3 else result["status"], proc.returncode)
        return "applied", None

    def reset():
        project("ready", 0)
        events.reset()

    serve(reset, step, state.copy)


def run(folder):
    folder.mkdir()
    for source in (STUDY, FLOW):
        check, = invoke(0, "check", "--domain", "workflow", source / "requirements.dsl")["results"]
        require(check["status"] == "VERIFIED", check)
    for name, source, plan in (("baseline", STUDY, "plan.json"), ("model", FLOW, "plan.json"),
                               ("full", FLOW, "full.json"), ("collapse", FLOW, "full.json")):
        trial = folder / name
        cmd = shlex.join([sys.executable, "-B", str(Path(__file__).resolve()), "observe",
                          str(trial), "collapse" if name == "collapse" else "normal"])
        audit_trial(trial, source / "requirements.dsl", STUDY / "observation.toml",
                    STUDY / plan, STUDY / "inventory.json", cmd)


if __name__ == "__main__":
    if len(sys.argv) == 2:
        run(Path(sys.argv[1]).resolve())
    elif len(sys.argv) == 4 and sys.argv[1] == "observe" and sys.argv[3] in ("normal", "collapse"):
        observe(Path(sys.argv[2]), sys.argv[3] == "collapse")
    else:
        raise SystemExit("usage: verdict_check.py NEW_DIRECTORY")
