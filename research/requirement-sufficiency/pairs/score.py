"""Run historical third-party code only in an isolated, trusted environment."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent/"perspectives"))
from snapshot import git, unpack

BASE = "0078dc71fafb4620a52d849acac01906f4d29518"
END = "8ab3b73ff27e1832e507db3a98548150e50c655d"


def execute(folder, *args):
    p = subprocess.run([sys.executable, "-B", *args], cwd=folder, timeout=30,
                       capture_output=True, text=True,
                       env=dict(os.environ, PYTHONPATH="", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1"))
    if args[0] == "-m":
        count = re.search(r"(\d+) passed", p.stdout)
        failed = re.findall(r"^FAILED (\S+)", p.stdout, re.M)
        if (not count or p.returncode not in (0, 1) or bool(failed) != bool(p.returncode)
                or re.search(r"\d+ (skipped|errors?|xfailed|xpassed)", p.stdout)):
            raise ValueError(p.stdout[-700:] + p.stderr[-300:])
        return dict(passed=int(count[1]), failed=failed)
    if p.returncode:
        raise ValueError(p.stderr[-700:])
    return json.loads(p.stdout)


def run(job):
    repo, library, revision, parent = job
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        if library == "pyee":
            unpack(repo, revision, folder, "pyee")
            unpack(repo, parent, folder, "tests")
        else:
            unpack(repo, revision, folder)

        def once():
            row = dict(cases=execute(folder, str(HERE/"trial.py"), library))
            if library == "pyee":
                row["unit"] = execute(folder, "-m", "pytest", "-q", "tests/test_sync.py")
            return row

        row = once()
        if row != once():
            raise ValueError("unstable results " + revision)
        return row


def experiment(pyee_repo, blinker_repo):
    for line in (HERE/"freeze.sha256").read_text().splitlines():
        digest, path = line.split()
        if sha256((HERE/path).read_bytes()).hexdigest() != digest:
            raise ValueError(path)
    revs = git(pyee_repo, "rev-list", "--first-parent", "--reverse", BASE+".."+END,
               "--", "pyee/base.py").decode().splitlines()
    parents = [git(pyee_repo, "rev-parse", rev+"^1").decode().strip() for rev in revs]
    jobs = [(pyee_repo,"pyee",BASE,BASE)]
    for p,r in zip(parents, revs):
        jobs.extend([(pyee_repo,"pyee",p,p), (pyee_repo,"pyee",r,p)])
    with ThreadPoolExecutor(4) as pool:
        rows = list(pool.map(run, jobs))
    unique, indexes = [], []
    for row in rows:
        if row not in unique:
            unique.append(row)
        indexes.append(unique.index(row))
    changes = [[p,r,*indexes[1+2*i:3+2*i]] for i,(p,r) in enumerate(zip(parents,revs))]
    known = {}
    for key in ("00e3d22^1", "00e3d22"):
        rev = git(blinker_repo, "rev-parse", key).decode().strip()
        known[rev] = run((blinker_repo,"blinker",rev,None))["cases"]
    return dict(blinker=known, baseline=indexes[0], changes=changes, outcomes=unique)


if __name__ == "__main__":
    print(json.dumps(experiment(*sys.argv[1:]), indent=2))
