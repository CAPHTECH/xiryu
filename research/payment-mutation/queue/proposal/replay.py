"""Run a separate, post-hoc D suite in the previous research harness."""
from pathlib import Path
import json
import sys
import concurrent.futures

here = Path(__file__).resolve().parent
sys.path.insert(0, str(here.parent))
import run
import tempfile
import os

project = run.project
def configure(lang, cwd, ids):
    target = project(lang, cwd)
    if lang=="ts":
        driver = cwd/"driver.cjs"
        state = driver.read_text().replace("pair:n===2","pair:n===2, triple:n===3")
    else:
        driver = cwd/"src/bin/driver.rs"
        state = driver.read_text().replace('"pair":n==2','"pair":n==2,"triple":n==3')
        test = cwd/"tests/sdk.rs"
        test.write_text(test.read_text().replace('["order","reuse","duplicates","purge"]',json.dumps(ids)))
    assert "triple" in state and "n>2" in state
    driver.write_text(state.replace("n>2","n>3"))
    return target


def run_suite(lang):
    for variant, suite, n in [("full","suite.json",29), ("only","only-suite.json",24)]:
        plan = json.loads((here/suite).read_text())["plan"]
        ids = [c["id"] for c in json.loads((here/plan).read_bytes())["cases"]]
        assert len(ids)==n
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            target = configure(lang,cwd,ids)
            original = target.read_text()
            index = 1 if lang=="ts" else 2
            ctrl = run.edits[0][index]
            ctrl = ctrl[0], ctrl[1], ctrl[1]
            subset = run.edits if variant=="full" else run.edits[:1]
            for name, change in [("base",ctrl),*((e[0],e[index]) for e in subset),("restore",ctrl)]:
                folder = run.out/variant/lang/name
                folder.mkdir(parents=True)
                code, tag = run.instrument(original,lang,change)
                target.write_text(code)
                env = dict(os.environ, ROOT=str(run.root), BRIDGE=str(run.sdk/"bridge.py"),
                    XIRYU_BIN=str(run.proxy), REAL_CLI=str(run.root/"xiryu-forge-rs/target/release/xiryu"),
                    ARM="D", SUITE=str(here/suite), RAW=str(folder/"cli.json"), HITS=str(folder/"hits"),
                    NO_COLOR="1", CARGO_INCREMENTAL="0", CARGO_TARGET_DIR=str(cwd/"target"),
                    PYTHONDONTWRITEBYTECODE="1")
                if lang=="ts":
                    build = [run.tsbin/"tsc","--target","ES2022","--module","commonjs","--skipLibCheck",
                             "--types","node","--outDir","out","src/lib/Queue.ts"]
                    assert run.execute(build,cwd,env,folder/"build")["code"]==0
                    cmd = [run.tsbin/"vitest","run","sdk.test.ts","--no-cache"]
                else:
                    cmd = ["cargo","test","--offline","-q","--test","sdk"]
                result = run.execute(cmd,cwd,env,folder/"log")
                (folder/"result.json").write_text(json.dumps(dict(**result,sha=tag)))
                target.write_text(original)
                print(variant,lang,name,flush=True)


with concurrent.futures.ThreadPoolExecutor(2) as pool:
    list(pool.map(run_suite,["ts","rs"]))
