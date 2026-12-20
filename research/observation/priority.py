"""Replay the archived outbox and SQLite cohorts with the current ranking CLI."""
from pathlib import Path
import json
import shlex
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE/"holdout"))
from study import ROOT, EX, PY, check_copy, edits

old = json.loads((HERE/"holdout/results.json").read_bytes())["storage"]
source = (HERE/"holdout/storage.py").read_text()
assert __debug__
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    pbt = json.loads((HERE/"holdout/cases.json").read_bytes())["pbt"]
    (root/"plan.json").write_text(json.dumps(pbt))
    driver = shlex.join(PY+[str(EX/"service.py")])
    args = PY+[ROOT/"scripts/dsfl_rank.py", "--source", EX/"service.py", "--domain", "protocol",
               "--req", EX/"required.txt", "--cmd", driver, "--pbt-plan", root/"plan.json",
               "--out", root/"rank", EX/"model.dsl", EX/"obs.toml"]
    for name, mode in dict(saved="unsaved", message="missing_message", receipt="missing_receipt",
                           both="both", retry="lost_on_retry").items():
        args.extend(["--variant", name, driver+" "+mode])
    # Verify the alternate implementation on the fixed cases before using its mutations.
    original, clean = check_copy(root, "clean", source)
    assert old["clean"] == clean
    for index, (edit, content) in enumerate(edits(source), 1):
        key = "s"+str(index).zfill(2)
        row = old["variants"][key]
        assert edit == row["edit"]
        if "exclude" in row:
            continue
        cmd, info = check_copy(root, key, content)
        assert info["raw"] == row["raw"]
        args.extend(["--holdout", key, cmd])
    run = subprocess.run(args, capture_output=True, text=True, timeout=180)
    assert run.returncode == 3, run.stderr
    report = json.loads(run.stdout)
    held = report["holdout"]
    assert held["comparable"] == 8 and not held["excluded"]
    assert report["ranking"] == json.loads((EX/"ranking.json").read_bytes())["ranking"]
    for group, obs in [("baseline", EX/"obs.toml")] + [
            (c["directory"], root/"rank"/"holdout"/c["projection"]) for c in held["candidates"].values()]:
        for stage in ("requirements", "pbt"):
            plan = root/"rank"/"holdout"/group/(stage+".json")
            subprocess.run([ROOT/"xiryu-forge-rs/target/release/xiryu", "conformance", "--domain",
                            "protocol", EX/"model.dsl", obs, "--plan", plan, "--cmd", original],
                           check=True, capture_output=True, timeout=30)
    for field, code in [("queued", "Q"), ("receipt", "R")]:
        selected = next(r for r in held["ranking"] if r["field"] == field)
        expected = sorted(name for name, row in old["variants"].items() if "exclude" not in row
                          and row["B"]["outcome"] == "survived" and row[code]["outcome"] == "detected")
        assert selected["detected"] == expected
    print(json.dumps(report, indent=2))
