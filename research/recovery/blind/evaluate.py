"""Run the pre-registered probes on fresh, pinned snapshots."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
CLI = HERE.parents[2]/"xiryu-forge-rs/target/release/xiryu"


def load_key(path):
    key = path.read_text(encoding="utf8").encode()
    if hashlib.sha256(key).hexdigest() != (HERE/"key.sha256").read_text().strip():
        raise ValueError("candidate list changed")
    return json.loads(key)


def execute(work, *cmd):
    start = time.monotonic()
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
               PYTHONPATH=str(work/"src"), LC_ALL="C", TZ="UTC")
    try:
        p = subprocess.run(cmd, cwd=work, timeout=60, capture_output=True, text=True, env=env)
    except subprocess.TimeoutExpired:
        return {"exit": None, "ms": 60000, "detail": "timeout"}
    return {"exit": p.returncode, "ms": round((time.monotonic()-start)*1000),
            "detail": (p.stdout+p.stderr).strip()}


def configure(work):
    # Packaging normally generates these two version declarations.
    (work/"src/humanize/_version.py").write_text('__version__ = "0"\n')
    meta = work/"src/humanize-0.dist-info"
    meta.mkdir()
    (meta/"METADATA").write_text("Name: humanize\nVersion: 0\n")


def probe(work, call):
    (work/"call.json").write_text(json.dumps(call))
    response = work/"response.json"
    response.unlink(missing_ok=True)
    r = execute(work, CLI, "conformance", "--domain", "protocol", HERE/"matching.dsl",
                HERE/"obs.toml", "--plan", HERE/"plan.json", "--cmd",
                shlex.join([sys.executable, "-B", str(HERE/"driver.py")]))
    if response.exists():
        r.update(json.loads(response.read_text()))
    if r["exit"] in (0, 1):
        assert response.exists() and ("CONFORMS" if not r["exit"] else "CONFORMANCE_VIOLATED") in r["detail"], r
        del r["detail"]
    return r


def trial(source, tests, i, frozen=None):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        shutil.copytree(source/"src", work/"src")
        configure(work)
        out = {}
        for group, test in tests.items():
            shutil.copyfile(test, work/"test_number.py")
            r = execute(work, sys.executable, "-B", "-m", "pytest", "-q", "--tb=short",
                        "--disable-warnings", "test_number.py")
            lines = r["detail"].splitlines()
            # Preserve every failure ID even when there are ten or more failures.
            r["detail"] = [line for line in lines if line.startswith("FAILED ")] + lines[-1:]
            out[group] = r
        for panel in ["code", "guide"]:
            calls = json.loads((HERE/f"{panel}{i}.json").read_text())
            assert len(calls) == 12
            out[panel] = [probe(work, call) for call in calls]
            if frozen:
                out[panel+"0"] = [probe(work, dict(call, expected=parent["value"]))
                                  if "value" in parent else {"exit": None, "detail": "no parent value"}
                                  for call, parent in zip(calls, frozen[panel], strict=True)]
        return out


def freeze(panels):
    result = []
    for i, _ in enumerate(load_key(panels/"key.json")["pairs"]):
        parent = panels / "runtime" / str(i)
        tests = {"U": parent/"tests/test_number.py"}
        result.append(trial(parent, tests, i))
    return result


if __name__ == "__main__":
    print(json.dumps(freeze(Path(sys.argv[1])), ensure_ascii=False, indent=2))
