"""Run from a fresh development directory prepared as in README.md."""

import itertools
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile

from common import git, x

python = os.environ["PY39"]
ops = dict(
    zip(
        "ABCDEFGH",
        "add_0 add_1 discard_0 discard_1 union_0 union_1 reverse clear".split(),
    )
)
spec = ["model.dsl", "obs.toml"]
plans = {}


def plan(name, rows):
    doc = json.loads(Path("source.json").read_text())["probe"]["plan"]
    doc["cases"] = [
        dict(
            id=f"row/{i}",
            purpose="strict_probe",
            steps=[{"action": ops[c]} for c in row],
        )
        for i, row in enumerate(rows)
    ]
    path = Path(name + ".json")
    path.write_text(json.dumps(doc))
    return path


def replay(path, folder):
    cmd = shlex.join([python, "-B", str(folder / "driver.py")])
    proc = subprocess.run(
        [
            x,
            "conformance",
            "--domain",
            "protocol",
            *spec,
            "--plan",
            path,
            "--cmd",
            cmd,
            "--check-properties",
            "--json",
        ],
        capture_output=True,
        timeout=30,
    )
    if not proc.stdout:
        raise ValueError(proc.stderr[-1000:])
    result = json.loads(proc.stdout)
    if result["status"] == "CONFORMS" and proc.returncode == 0:
        return "pass"
    v = result.get("violation") or {}
    if (
        result["status"] == "CONFORMANCE_VIOLATED"
        and proc.returncode == 1
        and v.get("reason_code") not in (None, "IMPLEMENTATION_ERROR")
    ):
        return [v["reason_code"], v["episode"], v["step"]]
    raise ValueError(result.get("status"), v, proc.stderr[-300:])


if __name__ == "__main__":
    report = {"comparisons": {}, "versions": {}}
    for line in Path("frozen.jsonl").read_text().splitlines():
        data = json.loads(line)
        seed = str(data["seed"])
        old, new = [plan(seed + str(i), rows) for i, rows in enumerate(data["turns"])]
        merged = Path(seed + "-retained.json")
        p = subprocess.run(
            [
                x,
                "test",
                "plan",
                "compare",
                "--domain",
                "protocol",
                old,
                new,
                *spec,
                "--retain",
                merged,
            ],
            stdout=subprocess.PIPE,
        )
        assert p.returncode in (0, 3)
        report["comparisons"][seed] = json.loads(p.stdout)
        plans.update(
            {
                seed + "-initial": old,
                seed + "-revised": new,
                seed + "-fixed-budget": old if p.returncode else new,
                seed + "-retained": merged,
            }
        )
    plans["pairs"] = plan("pairs", list(itertools.product(ops, repeat=2)))
    for fix in (
        "94b7d8f6e1e3514db0a315e840677c1d99f0bf98",
        "01242ace85227018708c6d81f742d330a74fc244",
    ):
        for revision in (fix + "^", fix):
            with tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                subprocess.run(
                    ["tar", "xf", "-"],
                    input=git("archive", revision, "sortedcontainers"),
                    cwd=folder,
                    check=True,
                )
                for name in ("driver.py", "stdio_driver.py"):
                    (folder / name).write_bytes(Path(name).read_bytes())
                results = report["versions"][revision] = {}
                for label, path in plans.items():
                    first = replay(path, folder)
                    assert first == replay(path, folder)
                    results[label] = first
                print(
                    revision,
                    [k for k, v in results.items() if v != "pass"],
                    results["pairs"],
                    flush=True,
                )
    Path("results.json").write_text(json.dumps(report, indent=2) + "\n")
