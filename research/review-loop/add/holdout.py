"""Secondary cohort fixed after the add pilot. Do not pool the two cohorts."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import subprocess
import sys

from extension import SOURCE, START, main as review
from evaluate import edits

FUNCTIONS = ("bisect_left", "bisect_right", "count", "index", "__getitem__")


def main(repo, base):
    base.mkdir()

    data = subprocess.check_output(["git", "-C", repo, "show", START+":"+SOURCE])

    def replay(name):
        if not any(edits.edits(data, ".py", name)):
            print(name, "no supported mutation sites")
            return {}
        out = base/name
        review(repo, out, name)
        mutations = json.loads((out/"report.json").read_bytes())["mutations"]
        return {r["sha256"]: dict(function=name, line=r["line"],
                                  outcomes={k: r.get(k, {}).get("outcome") for k in mutations["detected"]})
                for r in mutations["variants"]}

    results = {}
    with ThreadPoolExecutor(3) as pool:
        for rows in pool.map(replay, FUNCTIONS):
            results.update(rows)
    (base/"outcomes.json").write_text(json.dumps(results, indent=2)+"\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
