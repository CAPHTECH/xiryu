from pathlib import Path
import hashlib, json, os, re, shutil, subprocess, sys, tempfile, time
from edits import edits

here = Path(__file__).resolve().parent
root = here.parents[2]
sdk = root/"sdk"
work, out = [Path(x).resolve() for x in sys.argv[1:3]]
out.mkdir()
src = work/"basarat-typescript-collections-309bb1b/src"
tsbin = sdk/"typescript/node_modules/.bin"
proxy = out/"observer"
shutil.copy(here.parent/"poc/proxy.py",proxy)
proxy.chmod(0o755)


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def instrument(orig, lang, change):
    method, old, new = change
    pattern = (r"^    "+method+r"\(" if lang=="ts" else r"^    pub fn "+method+r"\(")
    start = re.search(pattern,orig,re.M).start()
    enter = orig.index("{",start)+1
    end = orig.index("\n    }",enter)
    body = orig[enter:end]
    assert body.count(old)==1
    changed = orig[:enter]+body.replace(old,new)+orig[end:]
    tag = sha(changed)
    if lang=="ts":
        mark = f'\n        require("node:fs").appendFileSync(process.env.HITS!, "{tag} " + process.pid + "\\n");'
    else:
        mark = ('\n        { use std::io::Write; writeln!(std::fs::OpenOptions::new().create(true).append(true)'
                '.open(std::env::var("HITS").unwrap()).unwrap(), "'+tag+' {}", std::process::id()).unwrap(); }')
    return changed[:enter]+mark+changed[enter:],tag


def execute(cmd,cwd,env,log):
    start = time.monotonic()
    with log.open("wb") as f:
        p = subprocess.run(cmd,cwd=cwd,env=env,stdout=f,stderr=subprocess.STDOUT,timeout=60)
    return dict(code=p.returncode,seconds=round(time.monotonic()-start,3))


def project(lang, cwd):
    if lang=="ts":
        shutil.copytree(src/"lib",cwd/"src/lib")
        shutil.copy(src/"test/queueTest.ts",cwd/"upstream.test.ts")
        # Preserve relative imports and the complete test body.
        (cwd/"src/test").mkdir()
        (cwd/"upstream.test.ts").rename(cwd/"src/test/upstream.test.ts")
        (cwd/"node_modules").symlink_to(tsbin.parent)
        for f in ["direct.test.ts","sdk.test.ts","driver.cjs"]:
            shutil.copy(here/f,cwd/f)
        (cwd/"vitest.config.mjs").write_text('export default {cacheDir:".vite",test:{globals:true}}')
        return cwd/"src/lib/Queue.ts"
    for d in ["src/bin","tests"]:
        (cwd/d).mkdir(parents=True)
    (cwd/"Cargo.toml").write_text(f'''[package]
name="qtrial"
version="0.1.0"
edition="2021"
[dependencies]
serde_json="1"
xiryu-testing={{path="{sdk}/rust/xiryu-testing"}}
''')
    shutil.copy(sdk/"rust/Cargo.lock",cwd/"Cargo.lock")
    shutil.copy(work/"queue.rs",cwd/"src/lib.rs")
    shutil.copy(here/"driver.rs",cwd/"src/bin/driver.rs")
    for f in ["direct.rs","sdk.rs"]:
        shutil.copy(here/f,cwd/"tests"/f)
    return cwd/"src/lib.rs"


def run(lang):
    with tempfile.TemporaryDirectory() as temp:
        cwd = Path(temp)
        target = project(lang,cwd)
        orig = target.read_text()
        assert sha(orig)==dict(ts="d648a4f053e27f189b55a1ae92415dd7f389de868baedc128dc6817ffd4d6976",
                               rs="92c7ff688fef0580f2a701a468345fdf232f08967a646824f25328cf008e5241")[lang]
        ctrl = (("enqueue","return this.list.add(elem);","return this.list.add(elem);") if lang=="ts"
                else ("enqueue","self.elements.push_back(value)","self.elements.push_back(value)"))
        trials = [("base",ctrl)]
        if len(sys.argv)==3:
            trials.extend((e[0],e[1 if lang=="ts" else 2]) for e in edits)
            trials.append(("restore",ctrl))
        for name, change in trials:
            folder = out/lang/name
            folder.mkdir(parents=True)
            code,tag = instrument(orig,lang,change)
            target.write_text(code)
            env = dict(os.environ,ROOT=str(root),BRIDGE=str(sdk/"bridge.py"),XIRYU_BIN=str(proxy),
                REAL_CLI=str(root/"xiryu-forge-rs/target/release/xiryu"),CARGO_INCREMENTAL="0",
                CARGO_TARGET_DIR=str(cwd/"target"),PYTHONDONTWRITEBYTECODE="1",NO_COLOR="1")
            cargo = ["cargo","test","--offline","-q"]
            if lang=="ts":
                if (cwd/"out").exists():
                    shutil.rmtree(cwd/"out")
                build = [tsbin/"tsc","--target","ES2022","--module","commonjs","--skipLibCheck",
                         "--types","node","--outDir","out","src/lib/Queue.ts"]
            else:
                build = cargo+["--no-run"]
            results = dict(tag=tag,method=change[0],build=execute(build,cwd,env,folder/"build"))
            assert results["build"]["code"]==0, folder
            for arm in "URSD":
                p = folder/arm
                p.mkdir()
                env.update(ARM=arm,SUITE=str(here/(arm+"-suite.json")),HITS=str(p/"hits"),RAW=str(p/"cli.json"))
                if lang=="ts":
                    case = dict(U="upstream",R="direct").get(arm,"sdk")
                    cmd = [tsbin/"vitest","run",case+".test.ts","--no-cache"]
                else:
                    cmd = cargo+(["--lib"] if arm=="U" else ["--test","direct" if arm=="R" else "sdk"])
                results[arm] = execute(cmd,cwd,env,p/"log")
                assert (p/"hits").exists() and all(line.split()[0]==tag for line in (p/"hits").read_text().splitlines()),p
                if name in ("base","restore"):
                    assert results[arm]["code"]==0,p
            target.write_text(orig)
            assert target.read_text()==orig
            (folder/"result.json").write_text(json.dumps(results,indent=2))
            print(lang,name,flush=True)


if __name__=="__main__":
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        list(pool.map(run,["ts","rs"]))
