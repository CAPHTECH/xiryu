"""Post-disclosure sensitivity check. Change only one statement inside SortedList.pop."""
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

FIXTURE = HERE.parent/"sorted"
REF = "71480ca0dfe30ddf165cb2a9a225ffe9b9744d7a"


def compare(folder, row, driver, expected):
    spec = folder if "field" in row else FIXTURE
    cmd = shlex.split(row["command"])
    cmd[-1] = str(driver)
    for _ in range(2):
        p = subprocess.run([CLI, "conformance", "--domain", "protocol", spec/"model.dsl",
                            spec/"obs.toml", "--cmd", shlex.join(cmd), "--plan", folder/"probes.json",
                            "--check-properties", "--json"], capture_output=True, timeout=60)
        doc = json.loads(p.stdout)
        reason = (doc.get("violation") or {}).get("reason_code")
        actual = (p.returncode, doc["status"], reason)
        print(driver.parent.name, folder.name, *actual)
        if actual != expected:
            raise SystemExit("unexpected outcome")


def main(repo, out):
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)/"original"
        base.mkdir()
        checkout(repo, REF, "sortedcontainers", base)
        for name in ("driver.py", "stdio_driver.py"):
            shutil.copy(FIXTURE/name, base)
        source = Path("sortedcontainers/sortedlist.py")
        p = subprocess.run([CLI, "test", "source", "--domain", "protocol", "--structure",
                            "--probe-python", os.environ["BLIND_PYTHON"], "--watch-sequence", "data",
                            "--driver", base/"driver.py", "--source", base/source, "--propose", out,
                            "--req", FIXTURE/"required.txt", FIXTURE/"model.dsl", FIXTURE/"obs.toml"],
                           capture_output=True, timeout=120)
        if p.returncode != 3:
            raise SystemExit(p.stderr.decode())
        report = json.loads((out/"report.json").read_bytes())
        parity, = [r for r in report["candidates"] if r.get("kind") == "parity"]
        print("review", len(report["candidates"]), "drafts", len(report["drafts"]))
        mutant = Path(tmp)/"omission"
        shutil.copytree(base, mutant)
        data = (mutant/source).read_bytes()
        old = b"        self._delete(pos, idx)\n\n        return val"
        if data.count(old) != 1:
            raise ValueError("expected a single deletion in pop")
        (mutant/source).write_bytes(data.replace(old, b"        return val"))
        ok = (0, "CONFORMS", None)
        for app in (base, mutant, base):
            compare(out, report["baseline"], app/"driver.py", ok)
            compare(out/parity["directory"], parity, app/"driver.py",
                    (1, "CONFORMANCE_VIOLATED", "EFFECT_MISMATCH") if app == mutant else ok)


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]))
