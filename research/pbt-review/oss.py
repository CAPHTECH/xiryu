"""Repeat selected external application checks using the frozen source cohorts."""
from pathlib import Path
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
OSS = ROOT / "research/payment-mutation/oss"
sys.path.insert(0, str(OSS))
from cohort import projects, sha, amend

cohort = json.loads((OSS / "cohort.json").read_bytes())
for name, subset in [("tinydb", ("t19", "t22", "t31")), ("cachetools", ("c23", "c24", "c30"))]:
    directory, path, _ = projects[name]
    package = Path(sys.argv[1]).resolve() / directory
    source = (package / path).read_text()
    assert sha(source.encode()) == cohort[name]["source"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        sub = Path(path).parent
        clean = root / "original"
        shutil.copytree(package / sub, clean/name, ignore=shutil.ignore_patterns("__pycache__"))
        for edit in cohort[name]["edits"]:
            if edit["id"] not in subset:
                continue
            variant = root / edit["id"]
            shutil.copytree(clean, variant)
            changed = amend(source, edit)
            assert sha(changed.encode()) == edit["sha"]
            (variant/name/Path(path).name).write_text(changed)

            def command(folder):
                script = folder / "driver.py"
                script.write_text(f"""import sys, os
sys.path.insert(0, {str(ROOT / 'sdk/python')!r})
os.environ['STUDY_PROJECT'] = {name!r}
""" + (OSS/"subject.py").read_text())
                return shlex.join([sys.executable, "-B", str(script)])

            p = subprocess.run([ROOT/"xiryu-forge-rs/target/release/xiryu", "conformance",
                                "--domain", "protocol", OSS/name/"model.dsl", OSS/name/"obs.toml",
                                "--cmd", command(variant), "--reference-cmd", command(clean),
                                "--pbt", root/("test-"+edit["id"]), "--pbt-strategy", "coverage",
                                "--episodes", "20", "--depth", "12", "--seed", "53",
                                "--shrink-budget", "0", "--json"], capture_output=True, text=True, timeout=60)
            if p.returncode not in (0, 1):
                raise RuntimeError(p.stderr)
            doc = json.loads(p.stdout)
            print(json.dumps(dict(project=name, id=edit["id"], sha=edit["sha"],
                                  status=doc["pbt"]["mutation"]["status"], steps=doc["stats"]["steps"],
                                  plan=doc["plan"]["sha256"], reason=(doc["violation"] or {}).get("reason_code"))))
