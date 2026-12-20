"""Reproduce the frozen second-stage lookup comparison in temporary copies."""
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ADD = HERE.parent/"add"
sys.path.insert(0, str(HERE.parent))
from evaluate import CLI, FIX, PYTHON, SOURCE, START, UNIT, checkout, edits, invoke, read, stable


def run(repo, out):
    out.mkdir()
    review = out/"review"
    with tempfile.TemporaryDirectory() as temp:
        dev = Path(temp)
        for directory in ("sortedcontainers", "tests"):
            checkout(repo, START, directory, dev)
        for file in (FIX/"driver.py", FIX/"stdio_driver.py", ADD/"extended.py", HERE/"window.py"):
            shutil.copy(file, dev)
        req = dev/"required.txt"
        req.write_bytes((FIX/"required.txt").read_bytes()+(ADD/"required.txt").read_bytes())
        command = [CLI, "test", "source", "--domain", "protocol", "--structure", "--probe-python", PYTHON,
                   "--source", dev/SOURCE, "--operation", "SortedList.index", "--watch-sequence", "data",
                   "--driver", dev/"extended.py", "--candidate-driver", dev/"window.py", "--candidate", HERE,
                   "--req", req, "--propose", review, ADD/"model.dsl", ADD/"obs.toml"]
        if subprocess.run(command).returncode != 3:
            raise ValueError("baseline review failed")
        doc = read(review/"report.json")
        if doc["alternative"]["status"] != "review":
            raise ValueError("extension unavailable")
        edits_all, truncated = edits.manifest(dev/SOURCE, "index", 1000)
        if truncated:
            raise ValueError("incomplete manifest")
        seen = {row["line"] for row in edits_all[:8]}
        held = [r for r in edits_all[8:] if r["line"] not in seen]
        runs = {}
        for row in [None]+held:
            key = row["id"] if row else "original"
            record = runs[key] = {}
            for method in ("unit", "baseline", "alternative"):
                results = []
                for repeat in range(2):
                    with tempfile.TemporaryDirectory() as td:
                        root = Path(td)
                        shutil.copytree(dev, root, dirs_exist_ok=True)
                        if row:
                            src = root/SOURCE
                            data, pos = src.read_bytes(), row["offset"]
                            src.write_bytes(data[:pos]+row["after"].encode()+data[pos+len(row["before"].encode()):])
                            if edits.sha(src.read_bytes()) != row["sha256"]:
                                raise ValueError("unexpected edit")
                        if method == "unit":
                            cmd = [PYTHON, "-I", "-B", "-c", UNIT]
                        else:
                            folder = ADD if method == "baseline" else review/"alternative"
                            plan = review/"combined.json" if method == "baseline" else folder/"combined.json"
                            driver = shlex.split(doc[method]["command"])
                            driver[-1] = str(root/Path(driver[-1]).name)
                            cmd = [CLI, "conformance", "--domain", "protocol", folder/"model.dsl",
                                   folder/"obs.toml", "--plan", plan, "--cmd", shlex.join(driver),
                                   "--check-properties", "--json"]
                        result, log = invoke(cmd, root, method == "unit")
                        (out/f"{key}-{method}-{repeat}.log").write_text(log)
                        results.append(result)
                record[method] = stable(results)
                if not row and record[method] != "pass":
                    raise ValueError("control failed")
            print(key, record, flush=True)
    valid = {k for k, v in runs.items() if k != "original" and set(v.values()) <= {"pass", "failure"}}
    detections = {m: sorted(k for k in valid if runs[k][m] == "failure") for m in runs["original"]}
    unit, base, alt = (set(detections[m]) for m in ("unit", "baseline", "alternative"))
    summary = dict(held=held, outcomes=runs, comparable=sorted(valid), detected=detections,
                   additional_to_unit=sorted(alt-unit), added=sorted(alt-base), lost=sorted(base-alt))
    (out/"results.json").write_text(json.dumps(summary, indent=2)+"\n")


if __name__ == "__main__":
    run(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
