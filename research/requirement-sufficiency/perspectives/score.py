"""Replay frozen candidates on trusted historical sources in temporary directories."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from review import BASE, END, HERE
from snapshot import git, unpack


def execute(folder, args):
    env = dict(os.environ, PYTHONPATH=str(folder/"src"), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    proc = subprocess.run([sys.executable, "-B", *args], cwd=folder, env=env, text=True,
                          timeout=30, capture_output=True)
    if args[0] == "-m":
        if proc.returncode not in (0, 1) or not re.search(r"\d+ passed", proc.stdout):
            raise ValueError(proc.stdout[-800:] + proc.stderr[-300:])
        issues = re.findall(r"^(?:FAILED|ERROR) (\S+)", proc.stdout, re.M)
        if bool(issues) != bool(proc.returncode):
            raise ValueError(proc.stdout[-600:])
        return {"counts": {k: int(v) for v,k in re.findall(r"(\d+) (passed|failed|skipped|errors?|xfailed|xpassed)",
                                           proc.stdout.strip().splitlines()[-1])}, "issues": sorted(issues)}
    if proc.returncode:
        raise ValueError(proc.stderr[-500:])
    return json.loads(proc.stdout)


def score(pair):
    rev, parent = pair
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        unpack(repo, rev, folder)
        unpack(repo, parent, folder, "tests")

        (folder/"pyproject.toml").write_bytes(git(repo, "show", parent+":pyproject.toml"))

        def once():
            if "--followup" in sys.argv:
                return execute(folder, [str(HERE/"followup.py")])
            unit = execute(folder, ["-m","pytest","-p","pytest_asyncio.plugin","-q",
                                    "-o","asyncio_default_fixture_loop_scope=function","--disable-warnings","tests/test_signals.py"])
            return dict(unit=unit, cases=execute(folder, [str(HERE/"trial.py")]))
        result = once()
        if result != once():
            raise ValueError(f"inconsistent {rev} {parent}")
        return result


if __name__ == "__main__":
    repo = Path(sys.argv[1]).resolve()
    for row in (HERE/"freeze.sha256").read_text().splitlines():
        digest, name = row.split()
        if sha256((HERE/name).read_bytes()).hexdigest() != digest:
            raise ValueError(name)
    revs = git(repo, "rev-list", "--first-parent", "--reverse", BASE+".."+END, "--",
               "src/blinker").decode().splitlines()
    parents = [git(repo, "rev-parse", rev+"^1").decode().strip() for rev in revs]
    pairs = [(BASE,BASE)] + [pair for p,r in zip(parents,revs) for pair in [(p,p),(r,p)]]
    with ThreadPoolExecutor(4) as pool:
        outcomes = list(pool.map(score, pairs))
    unique = []
    ids = []
    for row in outcomes:
        if row not in unique:
            unique.append(row)
        ids.append(unique.index(row))
    changes = [[p,r,*ids[1+2*i:3+2*i]] for i,(p,r) in enumerate(zip(parents,revs))]
    print(json.dumps(dict(baseline=ids[0], outcomes=unique, changes=changes), indent=2))
