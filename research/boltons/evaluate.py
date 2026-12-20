"""Offline reproduction. Run only in a disposable environment with trusted revisions."""
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

here = Path(__file__).resolve().parent
root = here.parents[1]
sys.path.insert(0, str(root/"scripts"))
from paired_evidence import compare

cli = root/"xiryu-forge-rs/target/release/xiryu"
period = "add51b1d8326f6e46fca9e3abee269bf4ba6817d..d31d821d56c8f7756af9c30a864077f2e5855321"


def git(*args):
    return subprocess.check_output(["git", "-C", sys.argv[1], *args])


def once(rev, module, method):
    with tempfile.TemporaryDirectory() as td:
        folder = Path(td)
        subprocess.run(["tar", "xf", "-"], input=git("archive", rev, "boltons"), cwd=folder, check=True)
        if method in ("unit", "confirm"):
            ref = rev.rstrip("^") if method == "confirm" else rev.rstrip("^")+"^"
            subprocess.run(["tar", "xf", "-"], input=git("archive", ref, "tests"), cwd=folder, check=True)
            cmd = [sys.executable, "-B", "-m", "pytest", "-q", "--tb=short", f"tests/test_{module}.py"]
        else:
            shutil.copy(here/"oracle.py", folder)
            shutil.copy(root/"examples/conformance/payment/stdio_driver.py", folder)
            driver = shlex.join([sys.executable, "-B", str(folder/"oracle.py"), module, method])
            cmd = [cli, "conformance", "--domain", "protocol", here/"model.dsl", here/"obs.toml",
                   "--check-properties", "--plan", here/"plan.json", "--cmd", driver, "--json"]
        try:
            p = subprocess.run(cmd, cwd=folder, capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            return "timeout"
        if method in ("unit", "confirm"):
            if any(k in p.stdout for k in (" skipped", " xfailed", " ERROR ")):
                return "incomplete"
            if p.returncode == 0 and " passed" in p.stdout:
                return "pass"
            if p.returncode == 1 and ("E   assert " in p.stdout or "E   AssertionError" in p.stdout):
                return "fail"
            return "error"
        doc = json.loads(p.stdout or "{}")
        if p.returncode == 0 and doc.get("status") == "CONFORMS":
            return "pass"
        if p.returncode == 1 and (doc.get("violation") or {}).get("reason_code") == "EFFECT_MISMATCH":
            return "fail"
        return "error"


def run():
    for line in (here/"freeze.sha256").read_text().splitlines():
        expected, path = line.split()
        if hashlib.sha256((root/path).read_bytes()).hexdigest() != expected:
            raise ValueError(path)
    rows = {}
    for module in ("iterutils", "listutils", "setutils"):
        path = f"boltons/{module}.py"
        for rev in git("rev-list", "--no-merges", period, "--", path).decode().splitlines():
            if rev in rows:
                continue
            if f"tests/test_{module}.py" not in git("diff", "--name-only", rev+"^", rev).decode().splitlines():
                continue
            row = rows[rev] = dict(id=rev, module=module, runs={})
            for method in ("confirm", "unit", "basic", "guided"):
                a, b = row["runs"][method] = [[once(r, module, method) for _ in range(2)]
                                             for r in (rev+"^", rev)]
                row[method] = a[0] == "fail" if a in (["fail"]*2, ["pass"]*2) and b == ["pass"]*2 else None
                if method == "confirm" and row[method] is not True:
                    break
    data = list(rows.values())
    print(json.dumps(dict(rows=data, scores=compare(data, ["unit", "basic", "guided"])), indent=2))


if __name__ == "__main__":
    run()
