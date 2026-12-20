"""Run in a disposable directory with frozen inputs and a trusted cachetools checkout."""

import hashlib
import itertools
import json
import random
import shutil
import sys
import tempfile
from pathlib import Path

from common import base, fix, ops, repo, run, x

sys.path.insert(0, str(x.parents[3] / "research/oss-blind"))
from run import UNIT, checkout, invoke

unit = UNIT.replace('discover("tests",', 'discover("tests", pattern="test_tlru.py",')
raw = Path("frozen.jsonl").read_bytes()
frozen = [json.loads(line) for line in raw.splitlines()]
seeds = [7, 19, 31]
assert [(r["seed"], r["arm"]) for r in frozen] == list(
    itertools.product(seeds, "ABCDE")
)
for record in frozen:
    assert len(record["turns"]) == 2
    for turn in record["turns"]:
        assert len(turn["rows"]) == 2 and all(len(row) == 5 for row in turn["rows"])
plans = {
    f"{r['arm']}{r['seed']}-{i}": t["rows"]
    for r in frozen
    for i, t in enumerate(r["turns"])
}
for seed in seeds:
    rng = random.Random(seed)
    plans[f"random{seed}"] = ["".join(rng.choices(list(ops), k=5)) for _ in range(2)]
plans["pairs"] = ["".join(p) for p in itertools.product(ops, repeat=2)]
report = {"sha256": hashlib.sha256(raw).hexdigest(), "plans": plans, "versions": {}}


def replay(folder, rows):
    data = run(rows, folder)
    if data["status"] == "CONFORMS" and data["exit_code"] == 0:
        return "pass"
    v = data.get("violation") or {}
    if (
        data["status"] == "CONFORMANCE_VIOLATED"
        and data["exit_code"] == 1
        and v.get("episode") is not None
        and v.get("reason_code") not in (None, "IMPLEMENTATION_ERROR")
    ):
        return [v["reason_code"], v["episode"], v["step"]]
    raise ValueError(data["status"], v)


for version in (base, fix):
    with tempfile.TemporaryDirectory() as work:
        path = Path(work)
        checkout(repo, version, "src", path)
        for name in ("driver.py", "stdio_driver.py"):
            shutil.copy(name, path)
        result = report["versions"][version] = {}
        for tests in (base, fix):
            checkout(repo, tests, "tests", path)
            result[tests] = []
            for _ in range(2):
                info, log = invoke(["python3", "-B", "-c", unit], path, unit=True)
                assert info["status"] in ("pass", "failure") and not info["errors"], (
                    log[-400:]
                )
                assert not info["skipped"] and info["n"] == (
                    27 if tests == base else 28
                )
                expected = (
                    [
                        "tests.test_tlru.TLRUCacheTest.test_overwrite_existing_with_expired"
                    ]
                    if version == base and tests == fix
                    else []
                )
                assert info["failed"] == expected
                result[tests].append(info)
        for name, rows in plans.items():
            pair = [replay(path, rows) for _ in range(2)]
            assert pair[0] == pair[1]
            assert pair[0] == "pass" or (
                version == base and pair[0][0] == "EFFECT_MISMATCH"
            )
            result[name] = pair[0]
        print(version, flush=True)
Path("results.json").write_text(json.dumps(report, indent=2) + "\n")

for arm in "ABCDE":
    group = [r for r in frozen if r["arm"] == arm]
    counts = [
        sum(report["versions"][base][f"{arm}{seed}-{i}"] != "pass" for seed in seeds)
        for i in (0, 1)
    ]
    tokens = sum(t["usage"]["total_tokens"] for r in group for t in r["turns"])
    seconds = sum(
        sum(t["seconds"] for t in r["turns"]) + r.get("feedback_seconds", 0)
        for r in group
    )
    print(arm, *counts, round(tokens / len(group)), round(seconds / len(group), 2))
