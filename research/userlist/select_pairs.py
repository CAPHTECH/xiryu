import ast
import functools
import subprocess
import sys

START = "06c0dca5a65b7bd8741e3806b1f7a1bcb48e1348"
END = "ebf955df7a89ed0c7968f79faec1de49f61ed7cb"
PATH = "Lib/collections/__init__.py"


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], text=True)


@functools.cache
def userlist(repo, revision):
    source = git(repo, "show", f"{revision}:{PATH}")
    cls, = [node for node in ast.parse(source).body
            if isinstance(node, ast.ClassDef) and node.name == "UserList"]
    return ast.get_source_segment(source, cls) + "\n"


def main(repo):
    changes = git(repo, "log", "--no-merges", "--format=%H %P", "--ancestry-path",
                  f"{START}..{END}", "--", PATH)
    for pair in sorted(changes.splitlines()):
        child, parent = pair.split()
        if userlist(repo, child) != userlist(repo, parent):
            print(pair)


if __name__ == "__main__":
    main(*sys.argv[1:])
