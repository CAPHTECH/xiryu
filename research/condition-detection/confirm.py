"""Replay every credited case through xiryu conformance twice on the parent and twice on the fix.

confirm.py REPO GRID NAME=CASES...   Prints one line per outcome class.
"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from run_cases import NEUTRAL, one
from select_fixes import extract


def main():
    repo, grid, *sets = sys.argv[1:]
    grid = json.loads(Path(grid).read_bytes())
    with TemporaryDirectory() as temp:
        temp, jobs = Path(temp), []
        for entry in sets:
            name, path = entry.split("=", 1)
            for case in json.loads(Path(path).read_bytes()):
                for fix in grid["cases"][f"{name}/{case['id']}"]["fixed_by"]:
                    parent = grid["revisions"][grid["revisions"].index(fix) - 1]
                    jobs += [(name, path, case, rev, side, k) for rev, side in ((parent, "parent"), (fix, "fix")) for k in (1, 2)]
        for rev in {j[3] for j in jobs}:
            (temp / rev).mkdir()
            extract(repo, rev, "tomlkit", temp / rev)

        def go(job):
            name, path, case, rev, side, k = job
            out = temp / f"{name}-{case['id']}-{side}-{k}"
            out.mkdir()
            (out / "neutral.json").write_text(json.dumps(NEUTRAL))
            row, _ = one(case, temp / rev, Path(path).resolve(), out, None)
            return side, row["status"], row.get("reason"), row["exit"]
        with ThreadPoolExecutor(20) as pool:
            for key, count in sorted(Counter(pool.map(go, jobs)).items(), key=str):
                print(count, *key)


if __name__ == "__main__":
    main()
