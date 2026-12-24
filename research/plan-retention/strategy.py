"""Compare the two selection strategies of `test plan guide` on the frozen SortedSet plans."""

from concurrent.futures import ThreadPoolExecutor
import itertools
import json
from pathlib import Path
import random
import shutil
import subprocess
import tempfile

from score import git, ops, plan, replay, spec, x

FIXES = {
    "union": "94b7d8f6e1e3514db0a315e840677c1d99f0bf98",
    "reverse": "01242ace85227018708c6d81f742d330a74fc244",
}
STRATEGIES = ("actions", "adequacy")
pairs = ["".join(p) for p in itertools.product(ops, repeat=2)]


def prepare(seed, turns):
    """The retained plan of this seed, and a passing report of the development version."""
    before, after = [plan(seed + str(i), rows) for i, rows in enumerate(turns)]
    base, report = Path(seed + "-base.json"), Path(seed + "-report.json")
    cmd = [x, "test", "plan", "compare", "--domain", "protocol", before, after]
    p = subprocess.run([*cmd, *spec, "--retain", base], capture_output=True, check=False)
    assert p.returncode in (0, 3), p.stderr
    cases = json.loads(base.read_text())["cases"]
    letters = {v: k for k, v in ops.items()}
    rows = ["".join(letters[s["action"]] for s in case["steps"]) for case in cases]
    cmd = [x, "conformance", "--domain", "protocol", *spec, "--plan", base]
    cmd += ["--cmd", "python3 -B driver.py", "--check-properties", "--json"]
    report.write_bytes(subprocess.check_output(cmd))
    return base, report, rows


def choose(strategy, base, report, pool, limit, out):
    cmd = [x, "test", "plan", "guide", "--domain", "protocol", "--strategy", strategy]
    cmd += ["--max-steps", str(limit), "--report", report, "--probes", pool, "--out", out]
    p = subprocess.run([*cmd, base, *spec], capture_output=True, check=False)
    assert p.returncode in (0, 3), p.stderr
    info = json.loads(p.stdout)
    cases = {c["id"]: c for c in json.loads(pool.read_text())["cases"]}
    letters = {v: k for k, v in ops.items()}
    return [
        "".join(letters[s["action"]] for s in cases[i]["steps"])
        for i in info["selected"]
    ]


def candidates(name, rows):
    path = plan(name, rows)
    doc = json.loads(path.read_text())
    for case in doc["cases"]:
        case["id"] = "extra/" + case["id"]
    path.write_text(json.dumps(doc))
    return path


def detections(rows):
    """Replay each row alone, so that a failure of one row cannot hide another."""
    plans = {row: plan("single-" + row, [row]) for row in rows}
    outcome = {}
    with tempfile.TemporaryDirectory() as temp, ThreadPoolExecutor(8) as threads:
        for name, fix in FIXES.items():
            for side, rev in (("before", fix + "^"), ("after", fix)):
                folder = Path(temp, name, side)
                folder.mkdir(parents=True)
                source = git("archive", rev, "sortedcontainers")
                subprocess.run(["tar", "xf", "-"], input=source, cwd=folder, check=True)
                for file in ("driver.py", "stdio_driver.py"):
                    shutil.copy(file, folder)
                for _ in range(2):
                    got = threads.map(lambda r: replay(plans[r], folder), rows)
                    for row, result in zip(rows, got):
                        first = outcome.setdefault((name, side, row), result)
                        assert first == result, (name, side, row)
    return {
        name: [
            row
            for row in rows
            if outcome[name, "before", row] != "pass"
            and outcome[name, "after", row] == "pass"
        ]
        for name in FIXES
    }


def main():
    proposals = json.loads(Path("proposals.json").read_text())
    bases, jobs = {}, []
    for sample in map(json.loads, Path("frozen.jsonl").read_text().splitlines()):
        seed = str(sample["seed"])
        base, report, rows = prepare(seed, sample["turns"])
        steps = sum(map(len, rows))
        bases[seed] = rows
        pools = [
            ("saved/" + arm, 0, candidates(f"{seed}-{arm}-pool", saved), (2,))
            for arm, saved in proposals[seed].items()
        ]
        for order in range(20):
            shuffled = random.Random(order).sample(pairs, len(pairs))
            pool = candidates(f"{seed}-pairs-{order}", shuffled)
            pools.append(("pairs", order, pool, (2, 4, 6, 8)))
        for name, order, pool, extras in pools:
            for extra, strategy in itertools.product(extras, STRATEGIES):
                out = Path(f"out-{len(jobs)}.json")
                args = (strategy, base, report, pool, steps + extra, out)
                jobs.append(((seed, name, extra, strategy, order), args))
    with ThreadPoolExecutor(8) as threads:
        chosen = list(threads.map(lambda job: choose(*job[1]), jobs))
    rows = {r for picked in [*chosen, *bases.values()] for r in picked}
    found = detections(sorted(rows | set(pairs)))
    groups = {}
    for (key, _), picked in zip(jobs, chosen):
        groups.setdefault(key[:4], []).append(picked)
    results = []
    for (seed, pool, extra, strategy), runs in groups.items():
        used = set("".join(bases[seed]))
        results.append(
            {
                "seed": int(seed),
                "pool": pool,
                "extra_limit": extra,
                "strategy": strategy,
                "runs": len(runs),
                "steps": sorted({sum(map(len, r)) for r in runs}),
                "new_actions": sorted({len(set("".join(r)) - used) for r in runs}),
                "detected": {
                    name: sum(any(row in hits for row in r) for r in runs)
                    for name, hits in found.items()
                },
                "selected": runs,
            }
        )
    base_hits = {
        seed: {name: [r for r in rows if r in hits] for name, hits in found.items()}
        for seed, rows in bases.items()
    }
    doc = {"detecting_pairs": found, "base": base_hits, "results": results}
    Path("strategy-results.json").write_text(json.dumps(doc) + "\n")
    for r in results:
        print({k: v for k, v in r.items() if k != "selected"})
    print(base_hits, found)


if __name__ == "__main__":
    main()
