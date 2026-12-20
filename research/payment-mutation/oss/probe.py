"""Run fixed independent arms in isolated copies. Use only on the reviewed upstream versions."""
import concurrent.futures as futures
import json
import os
from pathlib import Path
import re
import signal
import shutil
import subprocess as sp
import sys
import tempfile
import time

from cohort import projects,sha,amend,build

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[2]
WORK=Path(sys.argv[1]).resolve()
OUT=Path(sys.argv[2]).resolve()
OUT.mkdir(parents=True,exist_ok=False)
spec=json.loads((HERE/"cohort.json").read_bytes())
assert spec==build(WORK)
def execute(key,e):
    folder,target=projects[key][:2]
    phase=e["id"]
    log=OUT/phase
    log.mkdir()
    with tempfile.TemporaryDirectory(prefix="xr2-") as tmp:
        cwd=Path(tmp)/"source"
        shutil.copytree(WORK/folder,cwd,ignore=shutil.ignore_patterns("__pycache__",".pytest_cache"))
        src=cwd/target
        orig=src.read_text()
        if "op" in e: src.write_text(amend(orig,e))
        digest=sha(src.read_bytes())
        assert digest==e.get("sha",spec[key]["source"])
        proxy=Path(tmp)/'observer'
        shutil.copy(HERE.parent/'poc/proxy.py',proxy)
        proxy.chmod(0o755)
        results=[]
        for arm in ["U","E","R","D"]:
            path=log/arm
            path.mkdir()
            trace=path/"hits"
            raw=path/"cli.json"
            env=dict(os.environ,STUDY_PROJECT=key,PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",PYTHONDONTWRITEBYTECODE="1",
                     PYTHONPATH=os.pathsep.join(map(str,[cwd,cwd/"src",ROOT/"sdk/python",HERE])),
                     XIRYU_BIN=str(proxy),REAL_CLI=str(ROOT/"xiryu-forge-rs/target/release/xiryu"),
                     RAW=str(raw),XR_TARGET=str(src),XR_TRACE=str(trace),XR_LINE=str(e.get("line",0)))
            cmd=[sys.executable,"-B","-m","pytest","-c","/dev/null","-p","no:cacheprovider","-q","--tb=short"]
            if arm=="U": cmd+=["tests"]
            else: cmd+=[str(HERE/"trial.py")+"::test_"+dict(E="examples",R="direct",D="dsfl")[arm]]
            start=time.monotonic()
            with (path/"log").open("wb") as f:
                p=sp.Popen(cmd,cwd=cwd,env=env,stdout=f,stderr=sp.STDOUT,start_new_session=True)
                try: code=p.wait(timeout=25 if arm=="U" else 10)
                except sp.TimeoutExpired:
                    os.killpg(p.pid,signal.SIGKILL)
                    p.wait()
                    code=-1
            elapsed=round(time.monotonic()-start,3)
            report=json.loads(raw.read_bytes()) if raw.exists() and raw.stat().st_size else {}
            v=report.get("violation") or {}
            ep=v.get("episode")
            out=(path/"log").read_text(errors="replace")
            evidence=trace.read_text() if trace.exists() else ""
            valid=digest in evidence
            reached="hit " in evidence
            if code==-1: label="timeout"
            elif not valid or "skipped" in out or code not in (0,1): label="error"
            elif arm=="D":
                label={(1,"CONFORMANCE_VIOLATED"):"killed",(0,"CONFORMS"):"pass"}.get((code,report.get("status")),"error")
            elif code==0: label="pass"
            elif re.search(r"^E\s+(?:assert |AssertionError)",out,re.M): label="killed"
            else: label="error"
            result=dict(project=key,id=phase,arm=arm,outcome=label,exit=code,loaded=valid,hit=reached,
                        wall=elapsed,status=report.get("status"),reason=v.get("reason_code"),
                        case=report["plan"]["results"][ep]["id"] if ep is not None else None,step=v.get("step"))
            results.append(result)
            (log/"result.json").write_text(json.dumps(results,indent=2))
        src.write_text(orig)
        assert sha(src.read_bytes())==spec[key]["source"]
        return results

def check(stage):
    for key in projects:
        results=execute(key,dict(id=key[0]+stage))
        print(stage,key,results,flush=True)
        assert all(r["outcome"]=="pass" for r in results)

check("base")
if len(sys.argv)>3 and sys.argv[3]=="baseline":sys.exit(0)
jobs=[(k,e) for k in projects for e in spec[k]["edits"]]
with futures.ThreadPoolExecutor(max_workers=8) as pool:
    tasks=[pool.submit(execute,k,e) for k,e in jobs]
    for i,t in enumerate(futures.as_completed(tasks)):
        t.result()
        print(i+1,"of",len(tasks),flush=True)
check("restore")
