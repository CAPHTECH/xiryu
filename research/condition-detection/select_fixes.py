"""Mechanically list later fixes whose regression tests already fail on the base snapshot.

Writes the sealed candidate list to a file and prints only counts and its SHA-256.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

HEAD = "refs/tags/0.15.3"


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], text=True)


def extract(repo, rev, folder, root):
    data = subprocess.check_output(["git", "-C", repo, "archive", rev, folder])
    subprocess.run(["tar", "-x", "-C", root], input=data, check=True)


def failures(repo, source, tests, files):
    """Run test files from one revision against the package of another revision."""
    with TemporaryDirectory() as root:
        extract(repo, source, "tomlkit", root)
        extract(repo, tests, "tests", root)
        proc = subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "--tb=no", "-p", "no:cacheprovider",
                               "--timeout", "5", "--rootdir", root, *files], cwd=root, capture_output=True, text=True, timeout=120)
        return proc.returncode, set(re.findall(r"^(?:FAILED|ERROR) (\S+)", proc.stdout, re.M))


def examine(repo, base, rev):
    parent = git(repo, "rev-parse", rev + "^").strip()
    changed = git(repo, "diff", "--name-only", "--diff-filter=AM", parent, rev).splitlines()
    files = [f for f in changed if re.fullmatch(r"tests/test_\w+\.py", f)]
    if not files or not any(re.fullmatch(r"tomlkit/\w+\.py", f) for f in changed):
        return "no_regression_test", None
    fixed_exit, fixed = failures(repo, rev, rev, files)
    parent_exit, before = failures(repo, parent, rev, files)
    if fixed_exit not in (0, 1) or parent_exit not in (0, 1):
        return "not_collected", None
    tests = before - fixed
    if not tests:
        return "not_reproduced", None
    base_exit, old = failures(repo, base, rev, files)
    latent = sorted(tests & old) if base_exit in (0, 1) else []
    if not latent:
        return "not_latent_in_base", None
    return "candidate", dict(fix=rev, parent=parent, tests=latent)


def select(repo, base):
    revs = git(repo, "log", "--no-merges", "--reverse", "--format=%H", f"{base}..{HEAD}", "--", "tomlkit").split()
    with ThreadPoolExecutor(7) as pool:
        rows = list(pool.map(lambda rev: examine(repo, base, rev), revs))
    counts = {}
    for status, _ in rows:
        counts[status] = counts.get(status, 0) + 1
    return counts, [row for _, row in rows if row]


if __name__ == "__main__":
    counts, rows = select(sys.argv[1], sys.argv[2])
    data = (json.dumps(dict(base=git(sys.argv[1], "rev-parse", sys.argv[2] + "^{commit}").strip(),
                            head=git(sys.argv[1], "rev-parse", HEAD + "^{commit}").strip(),
                            counts=counts, candidates=rows), indent=2) + "\n").encode()
    Path(sys.argv[3]).write_bytes(data)
    print(sys.argv[2], counts, hashlib.sha256(data).hexdigest())
