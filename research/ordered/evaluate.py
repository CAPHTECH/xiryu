"""Offline temporal evaluation on trusted history in a disposable environment."""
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

period = "7e273d4b9fcb99f974f5b570a73904bcaaba4da1..9dfc91c27c0c56df2536036bec4a5b3f717ef2ba"
methods = ["unit", "control", "guided", "mixed"]
plans = json.loads((here/"plans.json").read_bytes())


def git(*args):
    return subprocess.check_output(["git", "-C", sys.argv[1], *args])


def tests(path):
    return path.endswith(".py") and (path.startswith("test") or "/test" in path)


def source(path):
    return path == "ordered_set.py" or path.startswith(("ordered_set/", "src/ordered_set/"))


def extract(folder, rev, match):
    paths = [p for p in git("ls-tree", "-r", "--name-only", rev).decode().splitlines() if match(p)]
    if not paths:
        raise ValueError(f"no input files at {rev}")
    subprocess.run(["tar", "xf", "-"], input=git("archive", rev, "--", *paths), cwd=folder, check=True)
    return paths


def plan(method):
    cases = []
    for i in range(24):
        arm = ("control" if i % 2 else "guided") if method == "mixed" else method
        steps = [dict(action=a) for a in plans[arm][i].split()]
        cases.append(dict(id=f"pbt/{i}/0", purpose="strict_probe", steps=steps))
    return dict(plans["header"], cases=cases)


def once(rev, method):
    with tempfile.TemporaryDirectory() as td:
        folder = Path(td)
        extract(folder, rev, source)
        if (folder/"src").exists():
            folder = folder/"src"
        if method in ("unit", "confirm"):
            ref = rev.rstrip("^") + ("^" if method == "unit" else "")
            files = extract(folder, ref, tests)
            cmd = [sys.executable, "-B", "-m", "pytest", "-o", "addopts=", "-q", "--tb=short", *files]
        else:
            shutil.copy(here/"driver.py", folder)
            (folder/"rule.json").write_text("{}")
            (folder/"plan.json").write_text(json.dumps(plan(method)))
            driver = shlex.join([sys.executable, "-B", str(root/"scripts/source_review/witness.py"),
                                 str(folder/"rule.json"), str(folder/"driver.py")])
            cmd = [root/"xiryu-forge-rs/target/release/xiryu", "conformance", "--domain", "protocol",
                   here/"model.dsl", here/"obs.toml", "--plan", "plan.json", "--cmd", driver, "--json"]
        try:
            p = subprocess.run(cmd, cwd=folder, text=True, capture_output=True, timeout=30)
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
        report = json.loads(p.stdout or "{}")
        if p.returncode == 0 and report.get("status") == "CONFORMS":
            return "pass"
        v = report.get("violation") or {}
        if p.returncode == 1 and v.get("reason_code") == "EFFECT_MISMATCH":
            return f"fail/{v['episode']}/{v['step']}"
        return "error"


def main():
    for line in (here/"freeze.sha256").read_text().splitlines():
        expected, path = line.split()
        if hashlib.sha256((root/path).read_bytes()).hexdigest() != expected:
            raise ValueError(path)
    rows = []
    for rev in git("rev-list", "--no-merges", period).decode().splitlines():
        paths = git("diff", "--name-only", rev+"^", rev).decode().splitlines()
        if not any(map(source, paths)) or not any(map(tests, paths)):
            continue
        row = dict(id=rev, runs={})
        rows.append(row)
        for method in ["confirm", *methods]:
            old, new = row["runs"][method] = [[once(r, method) for _ in range(2)] for r in (rev+"^", rev)]
            ok = old[0] == old[1] and (old[0] == "pass" or old[0].startswith("fail")) and new == ["pass"]*2
            row[method] = old[0] != "pass" if ok else None
            if method == "confirm" and row[method] is not True:
                break
        print(rev, row["confirm"], file=sys.stderr, flush=True)
    print(json.dumps(dict(rows=rows, scores=compare(rows, methods)), indent=2))


if __name__ == "__main__":
    main()
