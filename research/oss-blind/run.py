"""Replay the precommitted cachetools cohort. Run from the checkout root."""
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CLI = ROOT / "xiryu-forge-rs/target/release/xiryu"
UNIT = """
import json, os, sys, unittest
sys.path.insert(0, os.path.abspath("src"))
import cachetools
assert os.path.realpath(cachetools.__file__) == os.path.abspath("src/cachetools/__init__.py")
suite = unittest.defaultTestLoader.discover("tests", top_level_dir=".")
result = unittest.TextTestRunner(verbosity=0).run(suite)
print(json.dumps(dict(n=result.testsRun, skipped=len(result.skipped),
    failed=[t.id() for t,_ in result.failures], errors=[t.id() for t,_ in result.errors],
    ok=result.wasSuccessful())))
"""


def checkout(repo, rev, name, dest):
    if (dest / name).exists():
        shutil.rmtree(dest / name)
    data = subprocess.check_output(["git", "-C", repo, "archive", rev, name])
    subprocess.run(["tar", "-xf", "-", "-C", dest], input=data, check=True)


def invoke(cmd, cwd, unit=False):
    start = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        return {"status": "timeout"}, "timeout"
    try:
        doc = json.loads(proc.stdout)
    except ValueError:
        doc = {}
    if unit:
        if proc.returncode or not doc.get("n"):
            result = {"status": "error"}
        else:
            status = "pass" if doc["ok"] else "failure" if doc["failed"] else "error"
            result = dict(doc, status=status)
    else:
        v = doc.get("violation") or {}
        if proc.returncode == 0 and doc.get("status") == "CONFORMS":
            result = {"status": "pass"}
        elif (proc.returncode == 1 and doc.get("status") == "CONFORMANCE_VIOLATED"
              and v.get("episode") is not None and v.get("reason_code") not in (None, "IMPLEMENTATION_ERROR")):
            result = dict(status="failure", reason=v["reason_code"], episode=v["episode"], step=v.get("step"))
        else:
            result = {"status": "error"}
    result["ms"] = round((time.monotonic() - start) * 1000)
    return result, (proc.stderr + proc.stdout).decode(errors="replace")


def evaluate(repo, out, index, pair):
    fixed, parent = pair
    results = {}
    for side, rev in (("parent", parent), ("fixed", fixed)):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            checkout(repo, rev, "src", dest)
            shutil.copy(HERE / "driver.py", dest)
            shutil.copy(ROOT / "examples/conformance/payment/stdio_driver.py", dest)
            record = results[side] = {}

            def repeated(label, cmd, unit=False):
                rows = record[label] = []
                for n in range(2):
                    row, log = invoke(cmd, dest, unit)
                    rows.append(row)
                    (out / f"{index}-{side}-{label}-{n}.log").write_text(log)

            for label, tests in (("old", parent), ("new", fixed)):
                checkout(repo, tests, "tests", dest)
                repeated(label, [sys.executable, "-I", "-B", "-c", UNIT], True)
            for kind in ("TTLCache", "TLRUCache"):
                if kind == "TLRUCache" and b"class TLRUCache(" not in (dest/"src/cachetools/__init__.py").read_bytes():
                    continue
                driver = shlex.join([sys.executable, "-B", str(dest / "driver.py"), kind])
                for name in ("fixed", "selected", "sample"):
                    obs = "selected.toml" if name == "selected" else "obs.toml"
                    repeated(f"{kind}-{name}", [CLI, "conformance", "--domain", "protocol",
                             HERE/"model.dsl", HERE/obs, "--plan", HERE/f"{name}.json",
                             "--check-properties", "--cmd", driver, "--timeout", "5", "--json"])
    return results


def main(repo, out):
    for line in (HERE/"frozen.sha256").read_text().splitlines():
        digest, path = line.split()
        if hashlib.sha256((ROOT/path).read_bytes()).hexdigest() != digest:
            raise ValueError(f"changed frozen input {path}")
    out.mkdir()
    results = {}
    for i, line in enumerate((HERE/"pairs").read_text().splitlines(), 1):
        pair = line.split()
        if subprocess.check_output(["git", "-C", repo, "rev-parse", pair[0]+"^"], text=True).strip() != pair[1]:
            raise ValueError("unexpected parent")
        results[pair[0]] = evaluate(repo, out, i, pair)
        (out/"raw.json").write_text(json.dumps(results, indent=2) + "\n")
        print(i, flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
