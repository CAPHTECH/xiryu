"""Run every frozen suite against every implementation. evaluate.py CONFIG OUT

CONFIG: {"python", "xiryu", "suites": {"D1": {"A": DIR, "B": DIR}, ...}, "implementations": {"A": {"name": PATH}, ...}}
Each suite directory is copied, SERVICE_DIR holds the implementation as service.py, and check.sh PART decides.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

LIMIT = 120


def run(suite, part, implementation, python, xiryu):
    """Exit status of one part in fresh copies: an int, or "timeout"."""
    with TemporaryDirectory() as temp:
        folder, service = Path(temp, "suite"), Path(temp, "service")
        shutil.copytree(suite, folder, ignore=shutil.ignore_patterns("__pycache__", ".hypothesis", ".pytest_cache"))
        service.mkdir()
        shutil.copy(implementation, service / "service.py")
        env = dict(PATH=os.environ["PATH"], HOME=temp, LANG="C.UTF-8", SERVICE_DIR=str(service), PYTHON=python,
                   XIRYU=xiryu, PYTHONDONTWRITEBYTECODE="1", PYTHONHASHSEED="0")
        started = time.monotonic()
        proc = subprocess.Popen(["sh", "check.sh", part], cwd=folder, env=env, start_new_session=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            out, _ = proc.communicate(timeout=LIMIT)
            status = proc.returncode
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            out, _ = proc.communicate()
            status = "timeout"
        return status, round(time.monotonic() - started, 2), out.decode("utf8", "replace")[-1500:]


def main(config, out):
    config = json.loads(Path(config).read_bytes())
    jobs = [(who, target, part, name, path, repeat)
            for who, folders in config["suites"].items() for target, folder in folders.items()
            for part in (("dsfl", "unit") if who[0] == "D" else ("unit",))
            for name, path in config["implementations"][target].items() for repeat in range(2)]

    def one(job):
        who, target, part, name, path, _ = job
        return run(config["suites"][who][target], part, path, config["python"], config["xiryu"])
    with ThreadPoolExecutor(int(os.environ.get("JOBS", 10))) as pool:
        results = list(pool.map(one, jobs))
    rows = {}
    for (who, target, part, name, _, repeat), (status, seconds, text) in zip(jobs, results):
        row = rows.setdefault(f"{who}/{target}/{part}/{name}", dict(status=[], seconds=[], tail=""))
        row["status"].append(status)
        row["seconds"].append(seconds)
        if status != 0:
            row["tail"] = text
    Path(out).write_text(json.dumps(rows, indent=1) + "\n", encoding="utf8")
    print(len(rows), "cells", len(jobs), "runs")


if __name__ == "__main__":
    main(*sys.argv[1:])
