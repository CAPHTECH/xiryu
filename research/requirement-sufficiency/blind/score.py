"""Run in an isolated environment. Executes historical sources and parent tests."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

here = Path(__file__).resolve().parent
repo = Path(sys.argv[1]).resolve()
base = "8995d9c37c7bab9204d279682073ba86144ffed9"
end = "f970687f48f807dd5974f59c4d76abed2bd1e7bd"
for line in (here/"freeze.sha256").read_text().splitlines():
    digest, filename = line.split()
    if hashlib.sha256((here/filename).read_bytes()).hexdigest() != digest:
        raise ValueError(filename)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=repo)


def execute(folder, *args):
    proc = subprocess.run([sys.executable, "-B", *args], cwd=folder, timeout=30,
                          text=True, capture_output=True)
    if args[0] == "-m":
        match = re.search(r"Ran (\d+) tests?", proc.stderr)
        if not match or proc.returncode not in (0, 1):
            raise ValueError(proc.stderr[-500:])
        errors = re.findall(r"^ERROR: (\S+)", proc.stderr, re.M)
        failed = re.findall(r"^FAIL: (\S+)", proc.stderr, re.M)
        if bool(failed or errors) != bool(proc.returncode) or "skipped=" in proc.stderr:
            raise ValueError(proc.stderr[-500:])
        return dict(count=int(match[1]), failures=failed, errors=errors)
    if proc.returncode:
        raise ValueError(proc.stderr[-500:])
    return json.loads(proc.stdout)


def score(pair):
    rev, tests = pair
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for tree, path in [(rev, "transitions"), (tests, "tests")]:
            files = git("ls-tree", "-r", "--name-only", tree, path).decode().splitlines()
            for filename in files:
                if not filename.endswith(".py"):
                    continue
                if path == "tests" and filename not in ("tests/__init__.py", "tests/test_core.py", "tests/utils.py"):
                    continue
                dest = folder/filename
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(git("show", tree + ":" + filename))

        def once():
            if "--posthoc" in sys.argv:
                return execute(folder, str(here/"posthoc.py"))
            return dict(U=execute(folder, "-m", "unittest", "tests.test_core"),
                        **execute(folder, str(here/"trial.py")))
        result = once()
        if result != once():
            raise ValueError("inconsistent " + rev)
        return result


revs = git("rev-list", "--reverse", "--first-parent", base+".."+end,
           "--", "transitions/core.py").decode().splitlines()
parents = [git("rev-parse", rev+"^1").decode().strip() for rev in revs]
pairs = [(base, base)] + [pair for p,r in zip(parents,revs) for pair in [(p,p),(r,p)]]
with ThreadPoolExecutor(4) as pool:
    records = list(pool.map(score, pairs))
# Compact repeated outcomes without dropping existing or reverse differences.
unique = []
indices = []
for row in records:
    if row not in unique:
        unique.append(row)
    indices.append(unique.index(row))
print(json.dumps(dict(outcomes=unique, baseline=indices[0], changes=[
    [p,r,*indices[1+i*2:3+i*2]] for i,(p,r) in enumerate(zip(parents,revs))
]), indent=2))
