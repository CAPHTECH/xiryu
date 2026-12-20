"""Materialize only Python source from a trusted checkout without checking out changes."""
from pathlib import Path
import subprocess
import sys


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo)


def unpack(repo, rev, folder, tree="src/blinker"):
    for name in git(repo, "ls-tree", "-r", "--name-only", rev, tree).decode().splitlines():
        if name.endswith(".py"):
            path = Path(folder)/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(git(repo, "show", rev+":"+name))


if __name__ == "__main__":
    unpack(*sys.argv[1:])
