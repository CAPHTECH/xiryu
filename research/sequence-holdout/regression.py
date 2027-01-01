"""M30 regression only. Use trusted SortedSet archives and a trusted checkout."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from evaluate import HERE, MODEL, ROOT, extract, trial

sys.path.insert(0, str(ROOT / "scripts"))
from source_review.api_candidates import select_checks


def assignments(directory):
    proc = subprocess.run([ROOT / "xiryu-forge-rs/target/release/xiryu", "test", "source",
                           "--api-coverage", "--select-checks", "--domain", "protocol",
                           "--source", directory / "sortedcontainers/sortedset.py",
                           MODEL / "model.dsl", MODEL / "obs.toml"], cwd=ROOT, stdout=subprocess.PIPE)
    if proc.returncode != 3:
        raise ValueError(f"unexpected exit {proc.returncode}")
    report = json.loads(proc.stdout)
    selection = report["test_candidates"]["selection"]
    if report["result"] != "COVERAGE_INSUFFICIENT" or selection != select_checks(report["operations"]):
        raise ValueError("unexpected report or untrusted snippet")
    checks = {case["kind"]: case["python"] for case in selection["selected"]
              if case["symbol"] == "SortedSet.__setitem__"}
    if set(checks) != {"sequence", "rejected_slice"}:
        raise ValueError("missing assignment checks")
    return checks


def main(repo, python):
    revisions = {"1c6a43a5": "02aa96a2", "8100a8f5": "5deba07f"}
    pairs = [line.split() for line in (HERE / "pairs").read_text().splitlines()]
    chosen = [(fix, parent) for fix, parent in pairs if fix[:8] in revisions]
    if sorted((f[:8], p[:8]) for f, p in chosen) != sorted(revisions.items()):
        raise SystemExit("expected both M29 regression pairs exactly once")
    for fix, parent in chosen:
        for revision in (parent, fix):
            with tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                extract(repo, revision, directory)
                if revision == parent:
                    checks = assignments(directory)
                for kind, code in checks.items():
                    result = trial(python, directory, "SortedSet", code)
                    print(revision[:8], kind, result)
                    if kind == "sequence":
                        failed = "AssertionError('membership or iteration disagrees with replacement')"
                        expected = "pass" if revision.startswith("1c6a43a5") else failed
                    else:
                        expected = "AssertionError('unexpected membership')" if revision.startswith("5deba07f") else "pass"
                    if result != expected:
                        raise SystemExit(f"expected {expected}")


if __name__ == "__main__":
    main(sys.argv[1], str(Path(sys.argv[2]).absolute()))
