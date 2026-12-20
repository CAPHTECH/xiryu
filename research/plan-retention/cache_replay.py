"""Replay the previous study's regression in a fresh ai-blind/prepare.sh directory."""

import json
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from common import base, fix, git, ops, x

trial = next(
    row
    for row in map(json.loads, Path("frozen.jsonl").read_text().splitlines())
    if row["arm"] == "E" and row["seed"] == 19
)
spec = ["model.dsl", "obs.toml"]
for name, turn in zip(["first", "next"], trial["turns"]):
    doc = json.loads(Path("source.json").read_text())["probe"]["plan"]
    doc["cases"] = [
        dict(
            id=f"row/{n}",
            purpose="strict_probe",
            steps=[{"action": ops[c]} for c in row],
        )
        for n, row in enumerate(turn["rows"])
    ]
    Path(name + ".json").write_text(json.dumps(doc))
cmd = [
    x,
    "test",
    "plan",
    "compare",
    "--domain",
    "protocol",
    "first.json",
    "next.json",
    *spec,
    "--retain",
    "merged.json",
]
p = subprocess.run(cmd, capture_output=True)
assert p.returncode == 3 and json.loads(p.stdout)["retained_cases"] == 4
for rev in (base, fix):
    with TemporaryDirectory() as tmp:
        subprocess.run(
            ["tar", "xf", "-"], cwd=tmp, input=git("archive", rev, "src"), check=True
        )
        for file in ("driver.py", "stdio_driver.py"):
            shutil.copy(file, tmp)
        for name in ("first", "next", "merged"):
            for _ in range(2):
                proc = subprocess.run(
                    [
                        x,
                        "conformance",
                        "--domain",
                        "protocol",
                        *spec,
                        "--plan",
                        name + ".json",
                        "--cmd",
                        f"python3 -B {tmp}/driver.py",
                        "--check-properties",
                        "--json",
                    ],
                    stdout=subprocess.PIPE,
                    timeout=30,
                )
                result = json.loads(proc.stdout)
                if rev == base and name != "next":
                    assert (
                        proc.returncode == 1
                        and result["violation"]["reason_code"] == "EFFECT_MISMATCH"
                    )
                else:
                    assert proc.returncode == 0 and result["status"] == "CONFORMS"
            print(rev[:7], name, result["status"])
