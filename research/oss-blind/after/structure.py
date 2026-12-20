"""Post-disclosure comparison. Keep the recorded blind results unchanged."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from run import CLI, checkout

PYTHON = os.environ["BLIND_PYTHON"]
ORIGINAL = HERE.parent/"sorted"


def compare(root, fixture, operation, action):
    shutil.copy(fixture/"driver.py", root)
    selector = f"SortedList.{operation}={action}" if fixture == HERE else f"SortedList.{operation}"
    inputs = [fixture/"model.dsl", fixture/"obs.toml"]
    result = subprocess.run([CLI, "test", "source", "--domain", "protocol", "--structure",
                             "--driver", root/"driver.py", "--source", root/"sortedcontainers/sortedlist.py",
                             "--probe-python", PYTHON, "--watch-sequence", "data",
                             "--operation", selector, *inputs], capture_output=True, timeout=90)
    if result.returncode != 3:
        raise ValueError(result.stderr.decode())
    report = json.loads(result.stdout)
    op = report["operations"][0]
    probe = report["probe"]
    plan = probe["plan"]
    if fixture == HERE:
        # Isolate this regression so the other historical bug cannot mask it.
        plan["cases"] = [c for c in plan["cases"] if [s["action"] for s in c["steps"]] == ["seed", action]]
        if len(plan["cases"]) != 1 or op["dispatch"] != "observed":
            raise ValueError("missing reviewed operation")
    path = root/"plan.json"
    path.write_text(json.dumps(plan))
    cmd = shlex.join([PYTHON, "-B", str(root/"driver.py")])
    p = subprocess.run([CLI, "conformance", "--domain", "protocol", *inputs,
                        "--plan", path, "--check-properties", "--cmd", cmd, "--json"],
                       capture_output=True, timeout=30)
    doc = json.loads(p.stdout)
    reason = (doc.get("violation") or {}).get("reason_code")
    return (op.get("dispatch", "missing_action"), len(probe["differences"]), len(plan["cases"]),
            p.returncode, doc["status"], reason)


with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    shutil.copy(ORIGINAL/"stdio_driver.py", root)
    for index, operation, action in [(5, "__setitem__", "insert_range"), (6, "extend", "extend_empty")]:
        pair = (ORIGINAL/"pairs").read_text().splitlines()[index-1].split()
        for side, rev in zip(("parent", "fixed"), reversed(pair)):
            checkout(sys.argv[1], rev, "sortedcontainers", root)
            for fixture in (ORIGINAL, HERE):
                row = compare(root, fixture, operation, action)
                print(operation, side, fixture.name, *row)
                expected = (0, "CONFORMS", None)
                if side == "parent" and fixture == HERE:
                    expected = (1, "CONFORMANCE_VIOLATED", "ENABLED_REJECTED")
                if row[-3:] != expected:
                    raise SystemExit("unexpected replay verdict")
