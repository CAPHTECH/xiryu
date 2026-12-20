"""Post-opening controls. Do not include in the frozen estimates."""
from pathlib import Path
import json
import shlex
import subprocess
import sys
import tempfile

from plan import HERE, run
from probe import CLI
from questions import questions
from score import BASE, END, TREES, unpack, execute


def replay(folder, actions):
    plan = folder/"plan.json"
    case = dict(id="depth", purpose="required_path", steps=[dict(action=a) for a in actions])
    plan.write_text(json.dumps(dict(schema="xiryu-test-plan/v1", domain="workflow", cases=[case])))
    cmd = shlex.join([sys.executable, "-B", str(HERE/"driver.py"), str(folder)])
    proc = subprocess.run([CLI,"conformance","--domain","workflow",HERE/"calls.dsl",HERE/"count.toml",
                           "--cmd",cmd,"--check-properties","--plan",plan,"--json"],
                          capture_output=True,timeout=30)
    if proc.returncode not in (0,1):
        raise ValueError(proc.stderr[:400])
    doc = json.loads(proc.stdout)
    status = doc["status"]
    if proc.returncode == 0 and status == "CONFORMS" and doc["stats"]["steps"] == len(actions):
        return dict(status=status,steps=len(actions))
    violation = doc.get("violation") or {}
    if proc.returncode == 1 and status == "CONFORMANCE_VIOLATED" and violation.get("reason_code") == "EFFECT_MISMATCH":
        return dict(status=status,step=violation["step"],observed=violation["observed"])
    raise ValueError(doc)


def experiment(repo):
    if run("check", HERE/"calls.dsl")["status"] != "VERIFIED":
        raise ValueError("invalid reference")
    history = json.loads((HERE/"results.json").read_bytes())
    planned = json.loads((HERE/"plan.json").read_bytes())
    suggestions = questions(planned, history["outcomes"][history["baseline"]]["deviations"])
    probe, = [q["next"] for q in suggestions if "next" in q]
    if (probe["expected_max"], probe["depth"]) != (2,2):
        raise ValueError("calls.dsl and driver.py require TTL 2 and two re-entries")
    refs = dict.fromkeys([BASE,*[ref for p,r,_,_ in history["changes"] for ref in (p,r)],END])
    matrices, ids, native = [], {}, {}
    for ref in refs:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for tree in TREES:
                unpack(repo,ref,folder,tree)

            def once():
                matrix = execute(folder,str(HERE/"reproduce.py"))
                traces = {}
                if ref in (BASE,END):
                    for name, steps in (("sequential",["single"]*3),("one",["nested"]),("two",["deeper"])):
                        traces[name] = replay(folder, steps)
                return matrix, traces

            matrix, traces = once()
            if (matrix, traces) != once():
                raise ValueError("inconsistent depth probe")
            if matrix not in matrices:
                matrices.append(matrix)
            ids[ref] = matrices.index(matrix)
            if traces:
                native[ref] = traces
    return dict(matrices=matrices, revisions=ids, conformance=native)


if __name__ == "__main__":
    print(json.dumps(experiment(sys.argv[1]), indent=2))
