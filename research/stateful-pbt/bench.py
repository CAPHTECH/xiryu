"""Linux, run from a built checkout. Measure the full native command, including artifacts."""
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import tempfile
import sys
import time

CLI = "xiryu-forge-rs/target/release/xiryu"
PAY = "python3 -B examples/conformance/payment/payment.py"
CASES = [(100, 42, 1), (10, 7, 2), (100, 7, 2), (1000, 7, 2)]


def measure(folder, episodes, seed, limit):
    cmd = [CLI, "conformance", "--domain", "workflow", "examples/api/payment_v2_design.dsl",
           "examples/api/payment_diff_obs.toml", "--cmd", f"{PAY} {limit}", "--episodes", str(episodes),
           "--depth", "12", "--seed", str(seed), "--pbt", str(folder), "--json"]
    with tempfile.TemporaryFile() as output:
        start = time.perf_counter()
        with subprocess.Popen(cmd, stdout=output) as child:
            _, status, usage = os.wait4(child.pid, 0)
            child.returncode = os.waitstatus_to_exitcode(status)
        elapsed = time.perf_counter() - start
        assert child.returncode == (1 if limit == 1 else 0), child.returncode
        output.seek(0)
        report = json.load(output)
    assert report == json.loads((folder / "report.json").read_bytes())
    report["pbt"].pop("directory")
    artifacts = {p.name: json.loads(p.read_bytes()) for p in folder.iterdir() if p.name != "report.json"}
    artifacts["report.json"] = report
    digest = hashlib.sha256(json.dumps(artifacts, sort_keys=True).encode()).hexdigest()
    return elapsed, usage.ru_maxrss, digest, report["stats"]["steps"]


def main():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        # Isolate report parsing so the next exec cannot inherit its RSS peak.
        def run(name, case):
            return json.loads(subprocess.check_output([sys.executable, "-B", __file__, str(root / name),
                                                       *map(str, case)]))

        run("warmup", CASES[1])
        for case in CASES:
            rows = [run(f"{case}-{i}", case) for i in range(5)]
            seconds, rss, digests, steps = zip(*rows)
            assert len(set(digests)) == 1
            print(json.dumps(dict(case=case, steps=steps[0], seconds=seconds, rss_kib=rss,
                                  median_s=statistics.median(seconds), median_kib=statistics.median(rss),
                                  sha256=digests[0])), flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        main()
    else:
        print(json.dumps(measure(Path(sys.argv[1]), *map(int, sys.argv[2:]))))
