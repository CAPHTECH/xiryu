"""Selector only. Send one panel subdirectory at a time to a fresh reviewer."""
import json
from pathlib import Path
import re
import subprocess
import sys


def select(repo, root, revision):
    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args])

    candidates = []
    history = git("log", "--no-merges", "--format=%ct %H %P %s", revision)
    for line in history.decode().splitlines():
        stamp, sha, parent, *title = line.split()
        if not 1609459200 <= int(stamp) < 1767225600:
            continue
        if not re.search(r"\b(fix|fixes|fixed|bugfix)\b", " ".join(title), re.I):
            continue
        changed = git("diff", "--name-only", parent, sha).decode().splitlines()
        if (any(p.endswith("/number.py") for p in changed)
                and any("test" in p and p.endswith(".py") for p in changed)):
            candidates.append((-int(stamp), sha, parent))
    pairs = sorted(candidates)[:3]
    root.mkdir(parents=True)
    (root / "key.json").write_text(json.dumps(dict(head=git("rev-parse", revision).decode().strip(),
                                                   total=len(candidates), pairs=pairs), indent=2)+"\n")
    # Only these four files were authorized for prediction. Keep packaging
    # dependencies outside the directories passed to the reviewers.
    common = ("src/humanize/number.py", "tests/test_number.py")
    for i, (_, _, parent) in enumerate(pairs):
        for name in git("ls-tree", "-r", "--name-only", parent).decode().splitlines():
            if name in common:
                groups = ("code", "guide", "runtime")
            elif name in ("README.md", "docs/number.md"):
                groups = ("guide",)
            elif name.startswith("src/humanize/") and name.endswith(".py"):
                groups = ("runtime",)
            else:
                continue
            contents = git("show", f"{parent}:{name}")
            for group in groups:
                path = root / group / str(i) / name
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes(contents)
    print(len(pairs), "panels per condition")


if __name__ == "__main__":
    select(sys.argv[1], Path(sys.argv[2]), sys.argv[3])
