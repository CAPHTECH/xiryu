"""Known failures only. Never combine these observations with the frozen experiment."""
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

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    shutil.copy(HERE/"driver.py", root)
    shutil.copy(HERE.parent/"sorted/stdio_driver.py", root)
    for index, label in [(5, "insert"), (6, "extend")]:
        pair = (HERE.parent/"sorted/pairs").read_text().splitlines()[index-1].split()
        req = next(line for line in (HERE/"required.txt").read_text().splitlines()
                   if line.startswith(f"must_enable {label}:"))
        (root/"req.txt").write_text(req + "\n")
        plan = root/f"{label}.json"
        plan.write_bytes(subprocess.check_output([CLI, "test", "plan", "generate", "--domain", "protocol", "--req", root/"req.txt",
                        HERE/"model.dsl", HERE/"obs.toml"]))
        for side, rev in zip(("parent", "fixed"), reversed(pair)):
            checkout(sys.argv[1], rev, "sortedcontainers", root)
            for _ in range(2):
                proc = subprocess.run([CLI, "conformance", "--domain", "protocol",
                                       HERE/"model.dsl", HERE/"obs.toml", "--plan", plan,
                                       "--cmd", shlex.join([os.environ["BLIND_PYTHON"], "-B", str(root/"driver.py")]),
                                       "--check-properties", "--json"], capture_output=True, timeout=30)
                doc = json.loads(proc.stdout)
                reason = (doc.get("violation") or {}).get("reason_code")
                print(label, side, proc.returncode, doc["status"], reason)
                if side == "parent":
                    if proc.returncode != 1 or doc["status"] != "CONFORMANCE_VIOLATED" or reason != "ENABLED_REJECTED":
                        raise SystemExit("unexpected parent result")
                elif proc.returncode or doc["status"] != "CONFORMS":
                    raise SystemExit("unexpected fixed result")
