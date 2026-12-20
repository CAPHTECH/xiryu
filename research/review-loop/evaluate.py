"""Open frozen SortedList inputs once. Run from the xiryu checkout."""
import concurrent.futures
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FIX = HERE.parent/"oss-blind/sorted"
sys.path[:0] = [str(FIX), str(ROOT/"scripts")]
from replay import checkout, invoke, CLI, TEST
from source_review.feedback import combined
import implementation_mutations as edits

START = "71480ca0dfe30ddf165cb2a9a225ffe9b9744d7a"
END = "a1f52d6713dd2c2713a881d4f4d86ed68ff71cab"
SOURCE = "sortedcontainers/sortedlist.py"
PYTHON = os.environ["BLIND_PYTHON"]
# Keep exception reports for adjudication but count only assertion failures.
UNIT = TEST.replace('report.when == "call" else self.errors',
                    'report.when == "call" and "AssertionError" in str(report.longrepr) else self.errors')
METHODS = ("unit", "baseline", "mechanical", "semantic")


def read(path):
    return json.loads(path.read_bytes())


def stable(runs):
    a, b = runs
    if any(r.get("errors") or r.get("skipped") for r in runs):
        return "error"
    keys = ("status", "reason", "episode", "step", "failed", "n")
    return a["status"] if all(a.get(k) == b.get(k) for k in keys) else "unstable"


def execute(repo, out, arms, task):
    key, rev, parent, fixed, edit = task
    rows = {}
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        checkout(repo, rev, "sortedcontainers", root)
        for name in ("driver.py", "stdio_driver.py"):
            shutil.copy(FIX/name, root)
        if edit:
            src = root/SOURCE
            data, i = src.read_bytes(), edit["offset"]
            src.write_bytes(data[:i] + edit["after"].encode() + data[i+len(edit["before"].encode()):])
            if edits.sha(src.read_bytes()) != edit["sha256"]:
                raise ValueError("mutation mismatch")

        def run(label, command, unit=False):
            runs = []
            for n in range(2):
                row, log = invoke(command, root, unit)
                (out/f"{key}-{label}-{n}.log").write_text(log)
                runs.append(row)
            rows[label] = dict(status=stable(runs), runs=runs)

        for label, version in (("unit", parent), ("regression", fixed)):
            if version:
                checkout(repo, version, "tests", root)
                run(label, [PYTHON, "-I", "-B", "-c", UNIT], True)
        for name, (folder, plan, cmd) in arms.items():
            driver = shlex.split(cmd)
            driver[-1] = str(root/"driver.py")
            run(name, [CLI, "conformance", "--domain", "protocol", folder/"model.dsl", folder/"obs.toml",
                       "--plan", plan, "--cmd", shlex.join(driver), "--check-properties", "--json"])
    print(key, *(r["status"] for r in rows.values()), flush=True)
    return key, rows


def score(pairs, raw):
    detected = {k: [] for k in METHODS}
    excluded, valid = [], []
    for key, control in pairs.items():
        if any(raw[control][m]["status"] != "pass" or raw[key][m]["status"] not in ("pass", "failure")
               for m in METHODS):
            excluded.append(key)
            continue
        valid.append(key)
        for m in METHODS:
            if raw[key][m]["status"] == "failure":
                detected[m].append(key)
    unit, ai = set(detected["unit"]), set(detected["semantic"])
    detected["combined"] = sorted(unit | ai)
    return dict(valid=valid, excluded=excluded, detected=detected,
                scores={k: len(v)/len(valid) if valid else None for k, v in detected.items()},
                additional=sorted(ai-unit), lost_vs_initial=sorted(set(detected["baseline"])-ai),
                lost_vs_mechanical=sorted(set(detected["mechanical"])-ai),
                elapsed_ms={m: sum(r["ms"] for k in valid for r in raw[k][m]["runs"]) for m in METHODS})


def main(repo, out):
    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()

    out.mkdir()
    dev, review = out/"dev", out/"review"
    dev.mkdir()
    checkout(repo, START, "sortedcontainers", dev)
    for name in ("driver.py", "stdio_driver.py"):
        shutil.copy(FIX/name, dev)
    proc = subprocess.run([CLI, "test", "source", "--domain", "protocol", "--structure", "--probe-python",
                           PYTHON, "--watch-sequence", "data", "--driver", dev/"driver.py", "--source", dev/SOURCE,
                           "--req", FIX/"required.txt", "--candidate", HERE/"semantic", "--propose", review,
                           FIX/"model.dsl", FIX/"obs.toml"])
    if proc.returncode != 3:
        raise ValueError("development review failed")
    doc = read(review/"report.json")
    machine = next(r for r in doc["candidates"] if r["kind"] == "parity")
    if any(row["status"] != "review" for row in (machine, doc["alternative"])):
        raise ValueError("frozen arm unavailable")
    folder = review/machine["directory"]
    plan = combined(folder, read(folder/"plan.json"), read(review/"probes.json"), read(review/"sample/plan.json"))
    arms = {"baseline": (FIX, review/"combined.json", doc["baseline"]["command"]),
            "mechanical": (folder, plan, machine["command"]),
            "semantic": (review/"alternative", review/"alternative/combined.json", doc["alternative"]["command"])}
    tasks = [("original", START, START, None, None)]
    mutants = {}
    for function in ("_delete", "_expand", "update"):
        for row in edits.manifest(dev/SOURCE, function, 8)[0]:
            key = function + "-" + row["id"]
            mutants[key] = row
            tasks.append((key, START, START, None, row))
    known = dict(line.split() for line in (FIX/"pairs").read_text().splitlines())
    fresh = {}
    for fixed in sorted(git("log", "--no-merges", "--format=%H", START+".."+END, "--", SOURCE).split()):
        if fixed not in known and git("diff", "--name-only", fixed+"^", fixed, "--", "tests/test_coverage_sortedlist.py"):
            fresh[fixed] = git("rev-parse", fixed+"^")
    for fixed, parent in {**fresh, **known}.items():
        tasks.extend([(fixed, parent, parent, fixed, None), (fixed+"-fixed", fixed, parent, fixed, None)])
    raw = {}
    with concurrent.futures.ThreadPoolExecutor(5) as pool:
        for key, rows in pool.map(lambda t: execute(repo, out, arms, t), tasks):
            raw[key] = rows
            (out/"raw.json").write_text(json.dumps(raw, indent=2))
    results = dict(mutations=score(dict.fromkeys(mutants, "original"), raw), edits=mutants)
    for label, cohort in (("fresh", fresh), ("known", known)):
        candidates = {k: k+"-fixed" for k in cohort if raw[k]["regression"]["status"] == "failure"
                      and raw[k+"-fixed"]["regression"]["status"] == "pass"}
        results[label] = dict(pairs=cohort, pending_adjudication=score(candidates, raw))
    results["control_failures"] = {k: [m for m in METHODS if v[m]["status"] == "failure"]
                                   for k, v in raw.items() if k.endswith("-fixed") or k == "original"}
    (out/"results.json").write_text(json.dumps(results, indent=2)+"\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
