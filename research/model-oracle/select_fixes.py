"""List fixes whose changed tests fail on both the parent and the base snapshot. Prints counts only.

select_fixes.py REPO PACKAGE BASE_TAG OUT   (REPO is a bare clone, PACKAGE its source folder)
"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

TEST = re.compile(r"(^|/)test[^/]*\.py$")


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], text=True)


def extract(repo, rev, root, *paths):
    data = subprocess.run(["git", "-C", repo, "archive", rev, *paths], capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", root], input=data, check=True)


def failures(repo, package, source, tests, files):
    """Test files of one revision against the package of another."""
    with TemporaryDirectory() as root:
        extract(repo, source, root)
        folders = sorted({f.rsplit("/", 1)[0] if "/" in f else f for f in files})
        extract(repo, tests, root, *folders)
        home = Path(root, package).parent
        env = dict(os.environ, PYTHONPATH=str(home), PYTHONDONTWRITEBYTECODE="1", TZ="UTC")
        proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "--tb=no", "-p", "no:cacheprovider", "--timeout", "5",
                               "-o", "addopts=", "-o", "filterwarnings=", *files],
                              cwd=root, capture_output=True, text=True, timeout=240, env=env)
        return proc.returncode, set(re.findall(r"^(?:FAILED|ERROR) (\S+)", proc.stdout, re.M))


def examine(repo, package, base, rev):
    parent = git(repo, "rev-parse", rev + "^").strip()
    files = [f for f in git(repo, "diff", "--name-only", "--diff-filter=AM", parent, rev).splitlines() if TEST.search(f)]
    if not files:
        return "no_regression_test", None
    try:
        after, before = (failures(repo, package, r, rev, files) for r in (rev, parent))
        if after[0] not in (0, 1) or before[0] not in (0, 1):
            return "not_collected", None
        tests = before[1] - after[1]
        if not tests:
            return "not_reproduced", None
        old = failures(repo, package, base, rev, files)
    except (subprocess.SubprocessError, OSError):
        return "error", None
    latent = sorted(tests & old[1]) if old[0] in (0, 1) else []
    return ("candidate", dict(fix=rev, parent=parent, tests=latent)) if latent else ("not_latent_in_base", None)


def main():
    repo, package, base, out = sys.argv[1:]
    revs = git(repo, "log", "--no-merges", "--reverse", "--format=%H", f"{base}..HEAD", "--", package).split()
    with ThreadPoolExecutor(int(os.environ.get("JOBS", "28"))) as pool:
        rows = list(pool.map(lambda rev: examine(repo, package, base, rev), revs))
    data = (json.dumps(dict(package=package, base=git(repo, "rev-parse", base + "^{commit}").strip(),
                            head=git(repo, "rev-parse", "HEAD").strip(), counts=Counter(s for s, _ in rows),
                            candidates=[r for _, r in rows if r]), indent=1) + "\n").encode()
    Path(out).write_bytes(data)
    print(package, base, dict(Counter(s for s, _ in rows)), hashlib.sha256(data).hexdigest())


if __name__ == "__main__":
    main()
