"""Post-hoc replay of only the surviving capacity fault in fresh copies."""
import run
from run import root, sdk, here, out, tsbin, proxy
import os, shutil, tempfile, json
from pathlib import Path

d = here/"depth"
for lang in ("ts","rs"):
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp)
        target = run.project(lang,cwd)
        orig = target.read_text()
        if lang=="rs":
            shutil.copy(d/"driver.rs",cwd/"src/bin/driver.rs")
            check = cwd/"tests/sdk.rs"
            check.write_text(check.read_text().replace('"order","reuse","duplicates","purge"','"third"'))
        else:
            shutil.copy(d/"driver.cjs",cwd/"driver.cjs")
        for name in ["base","cap_two","restore"]:
            folder = out/lang/name
            folder.mkdir(parents=True)
            change = run.edits[0][1 if lang=="ts" else 2]
            assert run.edits[0][0]=="cap_two"
            if name!="cap_two":
                change = (change[0],change[1],change[1])
            code, tag = run.instrument(orig,lang,change)
            target.write_text(code)
            env = dict(os.environ,ROOT=str(root),BRIDGE=str(sdk/"bridge.py"),XIRYU_BIN=str(proxy),
                REAL_CLI=str(root/"xiryu-forge-rs/target/release/xiryu"),CARGO_INCREMENTAL="0",
                CARGO_TARGET_DIR=str(cwd/"target"),PYTHONDONTWRITEBYTECODE="1",NO_COLOR="1",
                SUITE=str(d/"suite.json"),HITS=str(folder/"hits"),RAW=str(folder/"cli.json"))
            if lang=="ts":
                build = [tsbin/"tsc","--target","ES2022","--module","commonjs","--skipLibCheck",
                         "--types","node","--outDir","out","src/lib/Queue.ts"]
                assert run.execute(build,cwd,env,folder/"build")["code"]==0
                cmd = [tsbin/"vitest","run","sdk.test.ts","--no-cache"]
            else:
                cmd = ["cargo","test","--offline","-q","--test","sdk"]
            result = run.execute(cmd,cwd,env,folder/"log")
            doc = json.loads((folder/"cli.json").read_text())
            hits = (folder/"hits").read_text().splitlines()
            assert len(hits)==3 and all(line.split()[0]==tag for line in hits)
            if name=="cap_two":
                assert result["code"]!=0 and doc["status"]=="CONFORMANCE_VIOLATED"
                assert doc["violation"]["step"]==3 and doc["violation"]["reason_code"]=="EFFECT_MISMATCH"
            else:
                assert result["code"]==0 and doc["status"]=="CONFORMS"
            print(lang,name,doc["status"],flush=True)
            (folder/"result.json").write_text(json.dumps(result))
        target.write_text(orig)
