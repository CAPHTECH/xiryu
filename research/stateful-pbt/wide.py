"""Supplementary model test using the existing conformance wide-write fixture."""
import json
import os
from pathlib import Path
import statistics
import sys
import time

root = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(Path(os.environ.get("XIRYU_HOME", root)) / "xiryu-forge"), str(root / "tests")]
import conformance  # Load the selected driver before test_conformance sets up its paths.
from test_conformance import CliArgumentTest

fixture = CliArgumentTest()
seconds = []
for i in range(6):
    start = time.perf_counter()
    report = fixture._wide_drive(12, episodes=10, depth=4, seed=7)
    elapsed = time.perf_counter() - start
    assert report["status"] == "CONFORMS"
    if i:
        seconds.append(elapsed)
print(json.dumps(dict(seconds=seconds, median_s=statistics.median(seconds), stats=report["stats"],
                      actions=report["coverage"]["actions"])))
