"""Check both historical pairs and print elapsed milliseconds by process."""
import json
from pathlib import Path
import shlex
import statistics
import subprocess
import sys
import tempfile
import time

from contract import check

HERE = Path(__file__).resolve().parent
CLI = HERE.parents[1] / "xiryu-forge-rs/target/release/xiryu"
PAIRS = """501d4a91def6fa3a715c712fc3eb700a44144b2b bc44999b262b61e9c4c1ce825b25589fbd5f1464
53ab610cc4615888f3fcf2fa1d5d340440247a2a f6a359773de48e5adbe0e1946355d38f43c59c32""".splitlines()


def timed(args, code, row, key):
    start = time.perf_counter()
    p = subprocess.run(args, capture_output=True, text=True, timeout=30)
    row[key] = round((time.perf_counter() - start) * 1000, 3)
    if p.returncode != code:
        raise RuntimeError(args, p.returncode, p.stdout, p.stderr)
    return p.stdout


def trial(kind, work, trial_dir):
    row = {}
    pair = trial_dir / "pair"
    generated = timed([CLI, "test", "plan", "generate", "--compose", HERE / "model.json",
                       "--against", HERE / "old.json", "--observe", "seed", "--observe", "edit",
                       "--refusals", "--cover-differences", "--out", pair], 0, row, "generate")
    cases = json.loads(generated)["cases"]
    assert [c["actions"] for c in cases] == [[["seed.fill"], ["edit.apply"]]]
    for version in ("parent", "fix"):
        driver = [sys.executable, "-B", str(HERE / "driver.py"), str(work / version), kind]
        failure = version == "parent"
        direct = timed(driver + ["direct"], int(failure), row, "direct_" + version)
        error = "ValueError" if kind == "slice" else "IndexError"
        assert direct.strip() == (error if failure else "PASS")
        for side in (("old", "model") if failure else ("model",)):
            plan = pair / side
            code = int(side == "model" and failure)
            timed([CLI, "conformance", "--domain", "protocol", plan / "model.dsl",
                   plan / "obs.toml", "--plan", plan / "plan.json", "--continue-on-violation",
                   "--cmd", shlex.join(driver + ["serve"]), "--json-out",
                   trial_dir / (side + version)], code, row, side + "_" + version)
        result = timed([CLI, "test", "plan", "summarize", pair, trial_dir / "oldparent",
                        trial_dir / ("model" + version)], int(failure), row, "summary_" + version)
        check(json.loads(result), failure)
        row["paired_" + version] = sum(row[k] for k in
            ("generate", "old_parent", "model_" + version, "summary_" + version))
    row["direct_pair"] = row["direct_parent"] + row["direct_fix"]
    return row


def measure(repo, kind, pair, work):
    fix, parent = pair.split()
    for name, rev in (("parent", parent), ("fix", fix)):
        dest = work / name
        dest.mkdir()
        archive = subprocess.check_output(["git", "-C", repo, "archive", rev, "sortedcontainers"])
        subprocess.run(["tar", "-xf", "-", "-C", dest], input=archive, check=True)
    samples = []
    for i in range(5):
        run = work / str(i)
        run.mkdir()
        samples.append(trial(kind, work, run))
    medians = {key: round(statistics.median(r[key] for r in samples), 3) for key in samples[0]}
    return {"median_ms": medians, "samples_ms": samples}


if __name__ == "__main__":
    if not __debug__ or sys.version_info[:2] != (3, 9):
        sys.exit("Use Python 3.9 with assertions enabled")
    for kind, pair in zip(("slice", "extend"), PAIRS):
        with tempfile.TemporaryDirectory() as tmp:
            print(kind, json.dumps(measure(sys.argv[1], kind, pair, Path(tmp))))
