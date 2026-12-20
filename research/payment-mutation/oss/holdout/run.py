import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from prepare import cohort, here

root = here.parents[3]
work, out = [Path(s).resolve() for s in sys.argv[1:3]]
out.mkdir(exist_ok=False)
groups = json.loads((here/"edits.json").read_bytes())
arms = {"tinydb":"UBSFR","cachetools":"UBHR"}


def trial(key, edit):
    name, file, _ = cohort.projects[key]
    folder = out/edit["id"]
    folder.mkdir()
    with tempfile.TemporaryDirectory() as temp:
        cwd = Path(temp)/"srcroot"
        shutil.copytree(work/name,cwd,ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
        target = cwd/file
        original = target.read_text()
        assert cohort.sha(target.read_bytes())==groups[key]["source"]
        if "op" in edit:
            target.write_text(cohort.amend(original,edit))
        digest = cohort.sha(target.read_bytes())
        assert digest==edit.get("sha",groups[key]["source"])
        proxy = Path(temp)/"observer"
        shutil.copy(here.parents[1]/"poc/proxy.py",proxy)
        proxy.chmod(0o755)
        try:
            for arm in arms[key]:
                p = folder/arm
                p.mkdir()
                env = dict(os.environ,ARM=arm,STUDY_PROJECT=key,PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
                    PYTHONDONTWRITEBYTECODE="1",PYTHONHASHSEED="1",
                    PYTHONPATH=os.pathsep.join(map(str,[cwd,cwd/"src",root/"sdk/python",here.parent])),
                    XR_TARGET=str(target),XR_LINE=str(edit.get("line",0)),XR_TRACE=str(p/"hits"),
                    REAL_CLI=str(root/"xiryu-forge-rs/target/release/xiryu"),XIRYU_BIN=str(proxy),RAW=str(p/"cli.json"))
                test = "tests" if arm=="U" else str(here/"checks.py")+"::test_"+("direct" if arm=="R" else "dsfl")
                if arm=="B" and key=="tinydb":
                    test = str(here.parent/"trial.py")+"::test_dsfl"
                cmd = [sys.executable,"-B","-m","pytest","-c","/dev/null","-p","no:cacheprovider","-q","--tb=short",test]
                start = time.monotonic()
                with (p/"log").open("wb") as f:
                    proc = subprocess.Popen(cmd,env=env,cwd=cwd,stdout=f,stderr=subprocess.STDOUT,start_new_session=True)
                    try:
                        rc = proc.wait(timeout=25 if arm=="U" else 10)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid,signal.SIGKILL)
                        proc.wait()
                        rc = -1
                (p/"run.json").write_text(json.dumps(dict(rc=rc,seconds=round(time.monotonic()-start,3))))
                if "op" not in edit:
                    assert rc==0, p
        finally:
            target.write_text(original)
            assert cohort.sha(target.read_bytes())==groups[key]["source"]
            (folder/"restored").write_text(cohort.sha(target.read_bytes()))


for key in groups:
    trial(key,dict(id=key+"-base"))
if len(sys.argv)==3:
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        jobs = [pool.submit(trial,k,e) for k in groups for e in groups[k]["edits"]]
        for i, job in enumerate(concurrent.futures.as_completed(jobs)):
            job.result()
            print(i+1,flush=True)
    for key in groups:
        trial(key,dict(id=key+"-restore"))
