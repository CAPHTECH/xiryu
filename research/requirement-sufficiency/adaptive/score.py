"""Use trusted historical checkouts in an isolated environment."""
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
sys.path.insert(0,str(HERE.parent/"perspectives"))
from snapshot import git, unpack

BASE = "1f4b78c19c257125ec12d849309394a0ae8dff50"
END = "9e87e7dd526980588f78728a2dae9a73348cfd69"
LISTENER = "98c58a4b7dee768a1d1def4a21adf52d8dbace81"


def execute(folder, *args):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(folder/"src"),str(folder)]),
               PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PATH=str(Path(sys.executable).parent)+":"+os.environ["PATH"])
    p = subprocess.run([sys.executable,"-B",*args], cwd=folder, env=env, text=True,
                       timeout=30, capture_output=True)
    if args[0] == "-m":
        renamed = re.search(r"ImportError: cannot import name '(\w+)' from 'cacheout'",p.stdout)
        if p.returncode == 2 and renamed:
            return {"collection_error":renamed[1]}
        passed = re.search(r"(\d+) passed", p.stdout)
        failed = re.findall(r"^FAILED (\S+)", p.stdout, re.M)
        if (not passed or p.returncode not in (0,1) or bool(p.returncode) != bool(failed)
                or re.search(r"\d+ (skipped|errors?|xfailed|xpassed)",p.stdout)):
            raise ValueError(p.stdout[-850:] + p.stderr[-250:])
        return dict(passed=int(passed[1]),failed=failed)
    if p.returncode:
        raise ValueError(p.stderr[-500:])
    return json.loads(p.stdout)


def score(job):
    repo,rev,parent = job
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        domain = "cache" if parent else "listener"
        if parent:
            for tree in ("src/cacheout","cacheout"):
                unpack(repo,rev,folder,tree)
            unpack(repo,parent,folder,"tests")
        else:
            unpack(repo,rev,folder,"src/pymitter")

        def once():
            record = execute(folder,str(HERE/"trial.py"),domain)
            if parent:
                record["unit"] = execute(folder,"-m","pytest","-p","pytest_asyncio.plugin","--asyncio-mode=auto","-q",
                                         "-o","asyncio_default_fixture_loop_scope=function",
                                         "--disable-warnings","tests/test_cache.py")
            return record

        record = once()
        if record != once():
            raise ValueError("inconsistent "+rev)
        return record


def experiment(repo, listener):
    for line in (HERE/"freeze.sha256").read_text().splitlines():
        digest, path = line.split()
        if sha256((HERE/path).read_bytes()).hexdigest() != digest:
            raise ValueError(path)
    revs = git(repo,"rev-list","--reverse","--first-parent",BASE+".."+END,
               "--","src/cacheout/cache.py","cacheout/cache.py").decode().splitlines()
    parents = [git(repo,"rev-parse",r+"^1").decode().strip() for r in revs]
    jobs = [(repo,BASE,BASE)]
    for p,r in zip(parents,revs):
        jobs.extend([(repo,p,p),(repo,r,p)])
    with ThreadPoolExecutor(4) as pool:
        records = list(pool.map(score, jobs))
    trials = []
    unique, ids = [], []
    for record in records:
        unit = record.pop("unit")
        if record not in trials:
            trials.append(record)
        record = dict(unit=unit,trial=trials.index(record))
        if record not in unique:
            unique.append(record)
        ids.append(unique.index(record))
    return dict(trials=trials,listener=score((listener,LISTENER,None)), baseline=ids[0],outcomes=unique,
                changes=[[p,r,*ids[1+2*i:3+2*i]] for i,(p,r) in enumerate(zip(parents,revs))])


if __name__ == "__main__":
    print(json.dumps(experiment(*sys.argv[1:]),indent=2))
