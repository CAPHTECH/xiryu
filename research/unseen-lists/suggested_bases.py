"""Recount suggestions on the M39 parents and replay the copy fix. Not scored in M39."""
from collections import Counter
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from measure import CHECKS, HERE, TARGETS, checkout, run, suggestions
from select_pairs import git


def main(repos, python):
    repos = Path(repos).resolve()
    python = str(Path(python).absolute())
    before = Counter()
    for row in map(json.loads, (HERE / "results.jsonl").open()):
        before[row["project"]] += row["suggested"]
    after, total = Counter(), Counter()
    with TemporaryDirectory() as tmp:
        source = Path(tmp) / "source.py"
        for line in (HERE / "changes.pairs").read_text().splitlines():
            project, fix, parent = line.split()
            _, path, name = TARGETS[project]
            source.write_text(git(repos / project, "show", f"{parent}:{path}"))
            found = suggestions(source, name)
            after[project] += len(found)
            total[project] += len(CHECKS)
            if fix.startswith("cfd3e5bc"):
                pair, code = (parent, fix), found["shallow_copy"]
        for project in TARGETS:
            print(f"{project} {before[project]} -> {after[project]} of {total[project]}")
        mismatch = "original after appending to the copy: size or iteration differs from list"
        for revision, expected in zip(pair, (repr(AssertionError(mismatch)), "pass")):
            folder = Path(tmp) / revision
            checkout(str(repos / "psygnal"), "psygnal", revision, python, folder)
            outcome = run(python, folder, "psygnal", code, CHECKS["shallow_copy"][2])
            print("psygnal", revision[:8], outcome)
            if outcome != expected:
                raise SystemExit(f"expected {expected}")
    if after != Counter(persistent=22, psygnal=165, sqlalchemy=110, traits=110):
        raise SystemExit("unexpected suggestion counts")


if __name__ == "__main__":
    main(*sys.argv[1:])
