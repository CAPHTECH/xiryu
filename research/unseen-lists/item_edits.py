"""Replay suggested item edits on both sides of the M39 changes. Not scored in M39."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from measure import HERE, TARGETS, checkout, comparison_report, run

# Changes whose outcome differs between the sides. ba0e5081 introduced the
# defect that a93d1835 fixed.
EXPECTED = {
    ("219fd592", "__delitem__", "check", "after"),
    ("a93d1835", "__setitem__", "check_slices", "after"),
    ("b0c013d0", "__setitem__", "check_slices", "after"),
    ("ba0e5081", "__setitem__", "check_slices", "parent"),
}


def replay(repos, pythons, pair):
    project, fix, parent = pair
    _, path, name = TARGETS[project]
    python = pythons[fix]
    rows = []
    with TemporaryDirectory() as tmp:
        sides = Path(tmp) / "parent", Path(tmp) / "after"
        for revision, folder in zip((parent, fix), sides):
            checkout(f"{repos}/{project}", project, revision, python, folder)
        for case in comparison_report(sides[0] / path)["test_candidates"]["list_item_edits"]:
            owner, _, method = case["symbol"].rpartition(".")
            if owner == name:
                for check in ("check", "check_slices"):
                    rows.append((project, fix[:8], method, check, *(
                        run(python, folder, project, case["python"], f"{check}(make)") for folder in sides)))
    return rows


def main(repos, python311, python39):
    repos = str(Path(repos).resolve())
    paths = {"3.11": str(Path(python311).absolute()), "3.9": str(Path(python39).absolute())}
    pythons = {row["fix"]: paths[row["python"]] for row in map(json.loads, (HERE / "results.jsonl").open())}
    pairs = [line.split() for line in (HERE / "changes.pairs").read_text().splitlines()]
    with ThreadPoolExecutor(8) as pool:
        rows = [row for rows in pool.map(lambda pair: replay(repos, pythons, pair), pairs) for row in rows]
    changed = set()
    for project, fix, method, check, before, after in rows:
        if (before == "pass") != (after == "pass"):
            passing = "parent" if before == "pass" else "after"
            changed.add((fix, method, check, passing))
            print(project, fix, method, check, "only", passing, "passes:", after if before == "pass" else before)
    same = sum(before == after != "pass" for *_, before, after in rows)
    print(f"{len(rows)} comparisons, {same} with the same failure on both sides")
    passed = sum(before == after == "pass" for *_, before, after in rows)
    if changed != EXPECTED or (len(rows), same, passed) != (148, 16, 128):
        raise SystemExit("unexpected outcomes")


if __name__ == "__main__":
    main(*sys.argv[1:])
