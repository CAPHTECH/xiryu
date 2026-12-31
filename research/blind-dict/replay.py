"""Replay a frozen requirement against both members of each historical pair."""
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
CLI = HERE.parents[1] / "xiryu-forge-rs/target/release/xiryu"


def generate(pair):
    result = subprocess.check_output([
        CLI, "test", "plan", "generate", "--compose", HERE / "model.json",
        "--against", HERE / "old.json", "--observe", "seed", "--observe", "edit",
        "--refusals", "--cover-differences", "--out", pair])
    suite = json.loads(result)
    cases = suite["cases"]
    assert suite["difference_count"] == 24 and len(cases) == 12
    assert all(len(c["actions"]) == 2 and c["actions"][0] == ["seed.fill"] for c in cases)
    assert {c["actions"][1][0] for c in cases} == set(json.loads(
        (HERE / "model.json").read_text())["guards"])
    return pair / "model"


def replay(plan, dest, output):
    command = shlex.join([sys.executable, "-B", str(HERE / "driver.py"), str(dest)])
    p = subprocess.run([CLI, "conformance", "--domain", "protocol", plan / "model.dsl",
                        plan / "obs.toml", "--plan", plan / "plan.json",
                        "--continue-on-violation", "--cmd", command, "--json-out", output],
                       stdout=subprocess.PIPE, timeout=60)
    if p.returncode not in (0, 1):
        raise RuntimeError(p.stdout)
    report = json.loads(output.read_text())
    assert report["status"] == ("CONFORMS", "CONFORMANCE_VIOLATED")[p.returncode]
    rows = report["plan"]["results"]
    assert len(rows) == 12
    bad = {}
    for row in rows:
        if row["status"] != "PASS":
            assert row["status"] == "CONFORMANCE_VIOLATED"
            assert row["reason"] == "ENABLED_REJECTED"
            bad[row["id"]] = row["failure_action"]
        else:
            assert len(row["observations"]) == 3
    assert bool(bad) == bool(p.returncode)
    return {"status": report["status"], "failed": bad}


def main(repo, work):
    plan = generate(work / "pair")
    pairs = (HERE / "pairs").read_text().splitlines()
    assert len(pairs) == 5
    for line in pairs:
        fix, parent = line.split()
        assert subprocess.check_output(["git", "-C", repo, "rev-parse", fix + "^"],
                                       text=True).strip() == parent
        for rev in (parent, fix):
            dest = work / rev
            dest.mkdir()
            archive = subprocess.check_output(["git", "-C", repo, "archive", rev, "sortedcontainers"])
            subprocess.run(["tar", "-xf", "-", "-C", dest], input=archive, check=True)
            runs = [replay(plan, dest, work / f"{rev}-{i}.json") for i in range(2)]
            assert runs[0] == runs[1]
            print(json.dumps({"revision": rev, **runs[0]}), flush=True)


if __name__ == "__main__":
    if not __debug__ or sys.version_info[:2] != (3, 9):
        sys.exit("Use Python 3.9 with assertions enabled")
    with tempfile.TemporaryDirectory() as tmp:
        main(sys.argv[1], Path(tmp))
