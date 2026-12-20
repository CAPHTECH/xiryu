"""Post-hoc controls. Use the two TinyDB source trees in a scratch directory."""
from pathlib import Path
import json, os, shutil, subprocess, sys, tempfile
from cohort import projects, amend, sha

here = Path(__file__).resolve().parent
root = here.parents[2]
work, out = [Path(s).resolve() for s in sys.argv[1:]]
out.mkdir(parents=True, exist_ok=False)
src, path, _ = projects["tinydb"]
old = "msiemens-tinydb-ad63e2e"
spec = json.loads((here/"cohort.json").read_bytes())["tinydb"]
for name in ["base", "t19", "t22", "t31", "restore", "fixed", "old", "fixed_again"]:
    history = name in ["fixed", "old", "fixed_again"]
    model = "history" if history else "ids"
    folder = out/name
    folder.mkdir()
    with tempfile.TemporaryDirectory() as temp:
        cwd = Path(temp)/"source"
        shutil.copytree(work/(old if name=="old" else src), cwd, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
        target = cwd/("tinydb/utils.py" if history else path)
        original = target.read_text()
        line = 0
        if name.startswith("t"):
            edit = next(e for e in spec["edits"] if e["id"]==name)
            target.write_text(amend(original, edit))
            line = edit["line"]
            assert sha(target.read_bytes()) == edit["sha"]
        proxy = Path(temp)/"proxy"
        shutil.copy(here.parent/"poc/proxy.py",proxy)
        proxy.chmod(0o755)
        env = dict(os.environ, MODEL=model, STUDY_PROJECT="tinydb", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
                   PYTHONPATH=os.pathsep.join(map(str,[cwd,root/"sdk/python",here])),
                   XIRYU_BIN=str(proxy), REAL_CLI=str(root/"xiryu-forge-rs/target/release/xiryu"),
                   XR_TARGET=str(target), XR_LINE=str(line))
        def run(arm,*args):
            env.update(RAW=str(folder/(arm+".json")), XR_TRACE=str(folder/(arm+".hits")))
            with (folder/arm).open("wb") as log:
                code = subprocess.call([sys.executable,"-B","-m","pytest","-c","/dev/null","-p","no:cacheprovider",
                                        "-q","--tb=short",*args],env=env,cwd=cwd,stdout=log,stderr=subprocess.STDOUT,timeout=30)
            print(name,arm,code,(folder/arm).read_text().splitlines()[-1],flush=True)
            assert sha(target.read_bytes()) in (folder/(arm+".hits")).read_text()
        suite = str(here/"followup/checks.py")
        run("D",suite+"::test_dsfl")
        if history:
            run("CRUD", str(here/"trial.py")+"::test_dsfl")
            shutil.copy(work/src/"tests/test_utils.py",cwd/"tests/test_utils.py")
            run("regression","tests/test_utils.py::test_lru_cache_set_update")
        else:
            run("direct",suite+"::test_update",suite+"::test_remove")
        target.write_text(original)
        assert target.read_text()==original
