"""Offline selection of held-out revisions. Keep output away from searchers."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "blind-interactions"))
from run import extract, run

HEAD = "576e37e49254234dd1b088cdc100e39de0b5707e"
FOLDER = "networkx/algorithms/shortest_paths/"


def select(repo):
    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True)

    def pytest(rev, side, file, test, full=False):
        with TemporaryDirectory() as root:
            extract(repo, side, "networkx", root)
            extract(repo, rev, file, root)
            return run(root, ["-m", "pytest", "-q", "--tb=no" if full else "--tb=short", test],
                       timeout=25 if full else 15)

    selected = []
    pool = git("log", "--since=2019-01-01", "--no-merges", "--regexp-ignore-case",
               r"--grep=fix\|bug\|incorrect\|wrong", "--format=%H", HEAD, "--", FOLDER)
    for rev in pool.split():
        parent = rev + "^"
        files = git("diff", "--name-only", parent, rev).splitlines()
        if not any(FOLDER + x + ".py" in files for x in ("generic", "weighted", "unweighted", "astar")):
            continue
        for file in files:
            if not file.startswith(FOLDER + "tests/test") or not file.endswith(".py"):
                continue
            result = pytest(rev, parent, file, file, full=True)
            if result["exit"] != 1:
                continue
            failures = re.findall(r"^FAILED (\S+::\S+)", result["log"], re.M)
            if not failures:
                continue
            test = failures[0]
            if (pytest(rev, parent, file, test)["exit"] == 1
                    and pytest(rev, rev, file, test)["exit"] == 0):
                selected.append(dict(parent=git("rev-parse", parent).strip(), fix=rev, test=test))
                break
        if len(selected) == 5:
            break
    return selected


if __name__ == "__main__":
    selection = select(Path(sys.argv[1]).resolve())
    data = (json.dumps(selection, indent=2) + "\n").encode()
    Path(sys.argv[2]).write_bytes(data)
    print(len(selection), hashlib.sha256(data).hexdigest())
