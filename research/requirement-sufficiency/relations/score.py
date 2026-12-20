"""Use trusted snapshots in an isolated environment. Never load a compiled extension."""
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

BASE = "47ac8a18ccfee3578c0a92a2651325fc9dd3ae72"
END = "0a1770c7e69845c8ef2000b3707cd7f1917a6944"
FILES = ("multidict/_multidict_py.py","multidict/_multidict_base.py")
TESTS = ("tests/test_multidict.py","tests/test_mutable_multidict.py","tests/test_update.py")


def execute(folder, *args):
    env = dict(os.environ, PYTHONPATH=str(folder), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
               MULTIDICT_NO_EXTENSIONS="1", PYTHONHASHSEED="7")
    p = subprocess.run([sys.executable,"-B",*args],cwd=folder,env=env,timeout=60,
                       capture_output=True,text=True)
    if args[0] == "-m":
        counts = {label:int(n) for n,label in re.findall(
            r"(\d+) (passed|skipped|failed|errors?|xfailed|xpassed|deselected)",p.stdout.strip().splitlines()[-1])}
        issues = re.findall(r"^(?:FAILED|ERROR) (\S+)",p.stdout,re.M)
        if not counts.get("passed") or p.returncode not in (0,1) or bool(issues)!=bool(p.returncode):
            raise ValueError(p.stdout[-800:]+p.stderr[-300:])
        return dict(counts=counts,issues=sorted(issues))
    if p.returncode:
        raise ValueError(p.stderr[-600:])
    return json.loads(p.stdout)


def replay(job):
    repo,rev,parent = job
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        unpack(repo,rev,folder,"multidict")
        unpack(repo,parent,folder,"tests")
        options = ["--no-c-extensions"] if "--c-extensions" in (folder/"tests/conftest.py").read_text() else []
        def once():
            return (execute(folder,str(HERE/"trial.py")),
                    execute(folder,"-m","pytest","-q","--disable-warnings",*options,*TESTS))
        result = once()
        if result != once():
            raise ValueError("unstable "+rev)
        return result


def experiment(repo):
    for line in (HERE/"freeze.sha256").read_text().splitlines():
        digest, name = line.split()
        if sha256((HERE/name).read_bytes()).hexdigest() != digest:
            raise ValueError(name)
    revs = git(repo,"rev-list","--reverse","--first-parent",BASE+".."+END,"--",*FILES).decode().splitlines()
    parents = [git(repo,"rev-parse",rev+"^1").decode().strip() for rev in revs]
    jobs = [(repo,BASE,BASE)]
    for p,r in zip(parents,revs):
        jobs.extend([(repo,p,p),(repo,r,p)])
    trials, units, ids = [], [], []
    with ThreadPoolExecutor(4) as pool:
        for trial,unit in pool.map(replay,jobs):
            if trial not in trials:
                trials.append(trial)
            if unit not in units:
                units.append(unit)
            ids.append([trials.index(trial),units.index(unit)])
    changes = [[p,r,*ids[1+i*2:3+i*2]] for i,(p,r) in enumerate(zip(parents,revs))]
    return dict(trials=trials, units=units, baseline=ids[0], changes=changes)


if __name__ == "__main__":
    print(json.dumps(experiment(sys.argv[1]),indent=2))
