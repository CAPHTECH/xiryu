"""List every non-merge change to each target class. Never print subjects or diffs."""
import ast
import functools
from pathlib import Path
import subprocess
import sys

TARGETS = {
    "persistent": ("d05ddb50bbf28cd83ed7e3ad07d19767cf4db6b4", "src/persistent/list.py", "PersistentList"),
    "psygnal": ("b5f2ea1157f08d9787b373d7f86572cd369b7fef",
                "src/psygnal/containers/_evented_list.py", "EventedList"),
    "sqlalchemy": ("7506cc9dbb8f66045659b11c3458d6e2085e96a9", "lib/sqlalchemy/ext/mutable.py", "MutableList"),
    "traits": ("0b5798c47fa493dc3fa1d05cd27415b72e2c42f5", "traits/trait_list_object.py", "TraitList"),
}


def git(repo, *args):
    result = subprocess.run(["git", "-C", repo, *args], text=True, capture_output=True)
    return result.stdout if result.returncode == 0 else None


@functools.cache
def class_source(repo, revision, path, name):
    """Return the class text, or None if the file, its Python 3 syntax or the class is missing."""
    source = git(repo, "show", f"{revision}:{path}")
    try:
        body = ast.parse(source).body if source else []
    except SyntaxError:
        return None
    for node in body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            return ast.get_source_segment(source, node)
    return None


def main(repos):
    for project, (end, path, name) in TARGETS.items():
        repo = str(Path(repos) / project)
        lines = git(repo, "log", "--no-merges", "--format=%H %P", end, "--", path)
        for line in sorted(lines.splitlines()):
            fix, *parents = line.split()
            if len(parents) != 1:
                continue
            before, after = (class_source(repo, rev, path, name) for rev in (parents[0], fix))
            if before and after and before != after:
                print(project, fix, parents[0])


if __name__ == "__main__":
    main(*sys.argv[1:])
