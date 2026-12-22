"""Replay frozen probes and upstream tests from two trusted local clones."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time

HERE = Path(__file__).resolve().parent
TARGETS = {"cache": "diskcache", "retry": "tenacity"}
ARMS = ("base", "extra", "pairs")


def read(path):
    return json.loads(path.read_text())


def run(root, command, payload=None, timeout=45):
    start = time.perf_counter()
    try:
        proc = subprocess.run([sys.executable, "-B", *command], cwd=root,
                              env=dict(os.environ, PYTHONPATH=str(root), TMPDIR=str(root),
                                       PYTEST_DISABLE_PLUGIN_AUTOLOAD="1"),
                              capture_output=True, text=True, timeout=timeout,
                              input=json.dumps(payload))
    except subprocess.TimeoutExpired:
        return {"exit": "timeout", "seconds": timeout}
    result = {"exit": proc.returncode, "seconds": round(time.perf_counter() - start, 3)}
    if payload is not None and not proc.returncode:
        rows = json.loads(proc.stdout)
        if len(rows) != len(payload):
            raise ValueError("incomplete probe")
        result["rows"] = rows
    else:
        result["log"] = (proc.stdout + proc.stderr).replace(str(root), "<tmp>")[-1200:]
    return result


def extract(repo, rev, path, root):
    data = subprocess.check_output(["git", "-C", repo, "archive", rev, path])
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(root, filter="data")


def evaluate(args):
    clones, target, pair = args
    module = TARGETS[target]
    repo = clones / (module + ".git")
    head = subprocess.check_output(["git", "-C", repo, "rev-parse", pair["fix"] + "^"],
                                   text=True).strip()
    if head != pair["parent"]:
        raise ValueError("parent mismatch")
    base = HERE / target
    plan = read(base / "plan.json")
    test = pair["test"]
    path = test.split("::")[0]
    record = {}
    for side in ("parent", "fix"):
        record[side] = {}
        for arm in ("U", "R", *ARMS):
            results = record[side][arm] = []
            for _ in range(2):
                with tempfile.TemporaryDirectory() as root:
                    extract(repo, pair[side], module, root)
                    if arm in ARMS:
                        result = run(root, [base / "probe.py"], plan[arm])
                    else:
                        extract(repo, pair["parent" if arm == "U" else "fix"], path, root)
                        node = path if arm == "U" else test
                        command = ["-m", "pytest", "-q", "--tb=short", node]
                        if path == "tests/test_core.py":
                            command = [HERE / "legacy.py", node]
                        result = run(root, command, timeout=6 if node.endswith("::test_peek") else 60)
                    results.append(result)
    return pair["fix"], record


if __name__ == "__main__":
    clones = Path(sys.argv[1]).resolve()
    jobs = [(clones, t, pair) for t in TARGETS for pair in read(HERE / t / "selected.json")]
    with ThreadPoolExecutor(max_workers=5) as executor:
        print(json.dumps(dict(executor.map(evaluate, jobs)), indent=2))
