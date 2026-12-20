"""Run the frozen trial and the parent synchronous suite on each snapshot."""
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

BASE = "ddd1114149d2e47ad46f764d13429dfc2f478f3a"
END = "98c58a4b7dee768a1d1def4a21adf52d8dbace81"
TREES = ("pymitter.py", "pymitter", "src/pymitter.py", "src/pymitter")


def execute(folder, *args):
    p = subprocess.run([sys.executable, "-B", *args], cwd=folder, timeout=30,
                       capture_output=True, text=True, env=dict(os.environ,
                       PYTHONPATH=os.pathsep.join(map(str, [folder,folder/"src"]))))
    if args[0] == "-m":
        match = re.search(r"Ran (\d+) tests?", p.stderr)
        if not match or p.returncode != 0 or int(match[1]) == 0 or "skipped=" in p.stderr:
            raise ValueError(p.stderr[-700:])
        return int(match[1])
    if p.returncode != 0:
        raise ValueError(p.stderr[-700:])
    return json.loads(p.stdout)


def score(job):
    repo, revision, tests = job
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for tree in TREES:
            unpack(repo, revision, folder, tree)
        for tree in ("tests", "tests.py"):
            unpack(repo, tests, folder, tree)
        suite = "tests" if (folder/"tests.py").exists() else "tests.test_all"

        def once():
            return dict(unit=execute(folder,"-m","unittest",suite+".SyncTestCase"),
                        deviations=execute(folder,str(HERE/"trial.py")))
        result = once()
        if result != once():
            raise ValueError("unstable " + revision)
        return result


def experiment(repo):
    for line in (HERE/"freeze.sha256").read_text().splitlines():
        digest, filename = line.split()
        if sha256((HERE/filename).read_bytes()).hexdigest() != digest:
            raise ValueError(filename)
    revs = git(repo,"rev-list","--reverse","--first-parent",BASE+".."+END,"--",*TREES).decode().splitlines()
    parents = [git(repo,"rev-parse",r+"^1").decode().strip() for r in revs]
    jobs = [(repo,BASE,BASE)]
    for p,r in zip(parents,revs):
        jobs.extend([(repo,p,p),(repo,r,p)])
    with ThreadPoolExecutor(4) as pool:
        rows = list(pool.map(score, jobs))
    unique, ids = [], []
    for row in rows:
        if row not in unique:
            unique.append(row)
        ids.append(unique.index(row))
    return dict(baseline=ids[0], outcomes=unique,
                changes=[[p,r,*ids[1+2*i:3+2*i]] for i,(p,r) in enumerate(zip(parents,revs))])


if __name__ == "__main__":
    print(json.dumps(experiment(sys.argv[1]), indent=2))
