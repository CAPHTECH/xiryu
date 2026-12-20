"""Run from the checkout with the parent of the archived TinyDB source as argument."""
from pathlib import Path
import json
import shlex
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OSS = ROOT/"research/payment-mutation/oss"
sys.path.insert(0, str(OSS))
from cohort import amend, projects, sha

cohort = json.loads((OSS/"cohort.json").read_bytes())["tinydb"]
directory, target, _ = projects["tinydb"]
package = Path(sys.argv[1]).resolve()/directory
source = (package/target).read_text()
assert __debug__ and sha(source.encode()) == cohort["source"]


def command(folder):
    return shlex.join([sys.executable, "-B", str(HERE/"driver.py"), str(folder)])


with tempfile.TemporaryDirectory() as tmp:
    work = Path(tmp)
    args = [sys.executable, "-B", ROOT/"scripts/dsfl_diagnose.py", "--domain", "protocol",
            "--cmd", command(package)]
    for edit in cohort["edits"]:
        name = edit["id"]
        if name not in ("t19", "t22", "t31"):
            continue
        path = work/name
        shutil.copytree(package/"tinydb", path/"tinydb", ignore=shutil.ignore_patterns("__pycache__"))
        changed = amend(source, edit)
        assert sha(changed.encode()) == edit["sha"]
        (path/target).write_text(changed)
        args.extend(["--variant", name, command(path)])

    for req in ("previous", "required"):
        dest = work/req
        for stage in ("suggest", "recheck"):
            obs = HERE/"obs.toml" if stage == "suggest" else HERE/"reviewed.toml"
            cmd = args + ["--req", HERE/(req+".txt"), "--out", dest if stage == "suggest" else work/(req+"-again"),
                          HERE/"model.dsl", obs]
            if stage == "suggest":
                cmd.append("--suggest-obs")
            p = subprocess.run(cmd, capture_output=True, timeout=90)
            if p.returncode not in (0, 3):
                raise RuntimeError(p.stderr or p.stdout[:500])
            report = json.loads(p.stdout)
            print(json.dumps(dict(requirements=req, stage=stage, report=report)))
            assert [v["name"] for v in report["variants"]] == ["t19", "t22", "t31"]
            expected = "OBSERVATION_GAP" if stage == "suggest" else "DETECTED"
            assert [v["finding"] for v in report["variants"]] == [expected, expected,
                    expected if req == "required" else "SURVIVED"]
            assert report["detected"] == (0 if stage == "suggest" else 2 + (req == "required"))

    # Keep the initial requirement fixed and let coverage search try drop_by_id.
    sample = work/"sample"
    generated = subprocess.run([ROOT/"xiryu-forge-rs/target/release/xiryu", "conformance",
                                "--domain", "protocol", HERE/"model.dsl", HERE/"obs.toml",
                                "--cmd", command(package), "--pbt", sample, "--pbt-strategy", "coverage",
                                "--episodes", "20", "--depth", "12", "--seed", "53", "--json"],
                               capture_output=True, timeout=60, check=True)
    clean = json.loads(generated.stdout)
    assert clean["status"] == "CONFORMS"
    p = subprocess.run(args + ["--req", HERE/"previous.txt", "--out", work/"pbt", "--suggest-obs",
                               "--pbt-plan", sample/"plan.json", HERE/"model.dsl", HERE/"obs.toml"],
                       capture_output=True, timeout=90)
    assert p.returncode == 3, p.stderr or p.stdout[:500]
    report = json.loads(p.stdout)
    print(json.dumps(dict(requirements="previous", stage="pbt", plan=clean["plan"]["sha256"],
                          steps=clean["stats"]["steps"], report=report)))
    assert report["detected"] == 0
    assert all(v["finding"] == "OBSERVATION_GAP" for v in report["variants"])
    deletion = report["variants"][2]["attempts"][-1]
    assert deletion["stage"] == "pbt_observation" and deletion["actions"][-1] == "drop_by_id"
    assert sha((package/target).read_bytes()) == cohort["source"]
