"""Run the frozen probes against trusted local histories. No network."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from infer import infer, measure

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "blind-interactions"))
from run import extract, read, run


def sample(repo, pair, rev):
    with TemporaryDirectory() as folder:
        extract(repo, rev, pair["package"], folder)
        probe = HERE / "trees" / (pair["package"] + "_probe.py")
        observations = run(folder, [probe], list(range(8)))
    with TemporaryDirectory() as folder:
        extract(repo, rev, pair["package"], folder)
        extract(repo, pair["fix"], "tests", folder)
        regression = run(folder, ["-m", "pytest", "-q", "--tb=short", pair["test"]])
    return observations, regression


def evaluate(repo, pair):
    parent = subprocess.check_output(["git", "-C", repo, "rev-parse", pair["fix"] + "^"], text=True)
    if parent.strip() != pair["parent"]:
        raise ValueError("parent mismatch")
    result, snapshots = {}, []
    for side in ("parent", "fix"):
        probes, tests = zip(*(sample(repo, pair, pair[side]) for _ in range(2)))
        if any(p["exit"] for p in probes) or probes[0]["rows"] != probes[1]["rows"]:
            raise ValueError("unavailable or unstable probes")
        cases = probes[0]["rows"]
        if not isinstance(cases, list) or len(cases) != 8:
            raise ValueError(cases)
        rows = [row for case in cases for row in case["rows"]]
        snapshots.append(rows)
        result[side] = dict(tests=tests, base=[case["base"] for case in cases],
                            samples=len(rows), probe_seconds=sum(p["seconds"] for p in probes))
    before, after = snapshots
    if not before or [r["path"] for r in before] != [r["path"] for r in after]:
        raise ValueError("incomparable observation sites")
    result["same_observations"] = before == after
    start = perf_counter()
    chosen = infer(before)
    result["infer_seconds"] = perf_counter() - start
    start = perf_counter()
    result["candidates"] = [dict(relation=h, reason=reason, parent=measure(before, h),
                                 fix=measure(after, h)) for h, reason in chosen.items()]
    result["compare_seconds"] = perf_counter() - start
    return result


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve()
    results = {}
    for library in ("anytree", "treelib"):
        repo = root / (library + ".git")
        pairs = read(HERE / "trees" / (library + ".json"))
        for pair in pairs:
            if subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor",
                               pair["fix"], pairs[0]["parent"]]).returncode != 1:
                raise ValueError("development source may contain the fix")
            results[pair["fix"]] = evaluate(repo, pair)
    print(json.dumps(results, ensure_ascii=False))
