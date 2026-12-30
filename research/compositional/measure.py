"""M1. Run each Rust conformance case in a separate Linux process."""
import json
from pathlib import Path
import re
import statistics
import subprocess
import sys

CRATE = Path(__file__).resolve().parents[2] / "xiryu-forge-rs"
GROUP = "compose::contracts::independent::"


def trial(binary, method, count):
    case = f"{GROUP}scale::{method}{count}"
    output = subprocess.check_output([binary, "--exact", case, "--nocapture"], text=True)
    sample = re.search(rf"{method} n={count} work=(\d+) ns=(\d+)", output)
    peak = re.search(r"VmHWM:\s+(\d+) kB", output)
    if not peak or not sample or "1 passed" not in output:
        raise RuntimeError(f"{case}: {output}")
    return int(sample[1]), int(sample[2]), int(peak[1])


def main():
    if sys.platform != "linux":
        raise SystemExit("Linux required for peak RSS in KiB")
    build = subprocess.check_output(
        ["cargo", "test", "--release", "--lib", "-p", "xiryu-forge-rs",
         "--locked", "--no-run", "--message-format=json"], cwd=CRATE, text=True)
    binary, = (line["executable"] for line in map(json.loads, build.splitlines())
               if line.get("executable") and line["target"]["name"] == "xiryu_forge_rs")
    # Check the unmeasured negative controls and the default tuple cutoff too.
    subprocess.run([binary, GROUP, "--skip", "scale::graph", "--skip", "scale::local",
                    "--test-threads=1"], check=True)
    for count in (2, 4, 6):
        for method in ("graph", "local"):
            rows = [trial(binary, method, count) for _ in range(3)]
            work, ns, peak = map(statistics.median, zip(*rows))
            print(f"{method} n={count} work={work} median_us={ns/1000:.2f} peak_KiB={peak} raw={rows}")


if __name__ == "__main__":
    main()
