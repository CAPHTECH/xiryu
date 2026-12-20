"""Search for a state divergence on c28. No mutation of the model or original Plan."""
from pathlib import Path
from itertools import product
import json, os, shutil, subprocess, sys, tempfile
from cohort import projects, amend, sha

here = Path(__file__).resolve().parent
root = here.parents[2]
d = here/"cachetools"
actions = [line.split()[1][:-1] for line in (d/"model.dsl").read_text().splitlines() if line.startswith("action ")]
if sys.argv[1] == "observe":
    from subject import Target
    for n in range(1, 5):
        for seq in product(actions, repeat=n):
            app = Target()
            try:
                for action in seq:
                    accepted = app.step(action)
                print(json.dumps([seq,accepted,app.snapshot()]))
            except Exception as exc:
                print(json.dumps([seq,None,type(exc).__name__]))
    sys.exit()

work, folder = [Path(x).resolve() for x in sys.argv[1:]]
folder.mkdir()
src, path, _ = projects["cachetools"]
edit = json.loads((here/"cohort.json").read_bytes())["cachetools"]["edits"][27]
assert edit["id"] == "c28"
with tempfile.TemporaryDirectory() as temp:
    cwd = Path(temp)/"source"
    shutil.copytree(work/src,cwd,ignore=shutil.ignore_patterns("__pycache__",".pytest_cache"))
    target = cwd/path
    original = target.read_text()
    mutated = amend(original,edit)
    assert sha(mutated.encode()) == edit["sha"]
    proxy = Path(temp)/"proxy"
    shutil.copy(here.parent/"poc/proxy.py",proxy)
    proxy.chmod(0o755)
    env = dict(os.environ,STUDY_PROJECT="cachetools",PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=os.pathsep.join(map(str,[cwd/"src",root/"sdk/python",here])),
               XIRYU_BIN=str(proxy),REAL_CLI=str(root/"xiryu-forge-rs/target/release/xiryu"),
               XR_TARGET=str(target),XR_LINE=str(edit["line"]))
    def invoke(name, args):
        env.update(RAW=str(folder/(name+".json")), XR_TRACE=str(folder/(name+".hits")))
        p = subprocess.run([sys.executable,"-B",*args],env=env,cwd=cwd,stdout=subprocess.PIPE,timeout=20)
        (folder/name).write_bytes(p.stdout)
        assert sha(target.read_bytes()) in (folder/(name+".hits")).read_text()
        return p
    def observe(name, code):
        target.write_text(code)
        p = invoke(name,[__file__,"observe"])
        p.check_returncode()
        return list(map(json.loads,p.stdout.splitlines()))
    a,b = observe("A",original),observe("B",mutated)
    assert len(a) == len(b) == sum(len(actions)**i for i in range(1,5))
    i = next(i for i,(x,y) in enumerate(zip(a,b)) if x!=y and None not in (x[1],y[1]))
    print(i+1,a[i],b[i],flush=True)
    req = folder/"req.txt"
    req.write_text("capability discovered: "+" -> ".join(a[i][0])+"\n")
    for f in ["model.dsl","obs.toml","suite.json"]:
        shutil.copy(d/f,folder/f)
    (folder/"plan.json").write_bytes(subprocess.check_output([sys.executable,"-B",root/"scripts/dsfl_plan.py",
        "generate","--domain","protocol","--req",req,d/"model.dsl",d/"obs.toml"]))
    test = folder/"test_found.py"
    test.write_text("import sys,os\nfrom pathlib import Path\nfrom xiryu_testing.plugin import plan_test\n"
                    "root=Path(os.environ['REPO'])\ntest_found=plan_test(root/'sdk/bridge.py',Path(__file__).with_name('suite.json'),"
                    "[sys.executable,'-B',root/'research/payment-mutation/oss/subject.py'])\n")
    env["REPO"] = str(root)
    for name,code in [("base",original),("c28",mutated),("restore",original)]:
        target.write_text(code)
        p = invoke(name,["-m","pytest","-c","/dev/null","-p","no:cacheprovider","-q",test])
        report = json.loads((folder/(name+".json")).read_bytes())
        print(name,p.returncode,report["status"],flush=True)
        if name=="c28":
            assert p.returncode==1 and report["status"]=="CONFORMANCE_VIOLATED"
            m = subprocess.run([sys.executable,"-B",root/"scripts/dsfl_plan.py","minimize",folder/"c28.json",
                d/"model.dsl",d/"obs.toml","--cmd",f"{sys.executable} -B {here}/subject.py"],env=env,
                capture_output=True,check=True)
            (folder/"min.json").write_bytes(m.stdout)
            (folder/"min.log").write_bytes(m.stderr)
        else:
            assert p.returncode==0 and report["status"]=="CONFORMS"
