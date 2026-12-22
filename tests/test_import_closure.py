"""Issue #137 P2b: no dead Python module. The native `xiryu` binary runs a command through Python only by
re-running it as `python3 xiryu-forge/delegate.py <argv>` (the delegated rows of the README cli-coverage table;
tests/test_cli_coverage.py checks that xiryu-forge/delegate.py hosts exactly those commands). So every `xiryu-forge/*.py` must be
in the import closure of xiryu-forge/delegate.py: a module nothing imports any more is dead and fails this test.

The closure is static: every `import` / `from ... import` in xiryu-forge/delegate.py, in the tools of `xiryu test`
(scripts/dsfl_*.py) and in the modules they reach, including the lazy imports inside functions. It is over-approximate (an import in a dead branch still counts); the command-level
check is test_cli_coverage's. The other direction is checked too: every name the closure imports is a module of
xiryu-forge/ or of the standard library, so deleting a module that a lazy import still needs fails here, not only on
the code path that runs that import."""
from __future__ import annotations

import ast
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import REPO

FORGE = REPO / "xiryu-forge"
ENTRY = REPO / "xiryu-forge/delegate.py"
SCRIPTS = REPO / "scripts"  # `xiryu test <tool>` runs scripts/dsfl_<tool>.py with runpy
# What those tools take from elsewhere: sdk/bridge.py and an optional third-party parser.
ELSEWHERE = {"bridge", "tree_sitter_language_pack"}


def _all_imports(path: Path) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            out.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.add(node.module.split(".")[0])
    return out


def _scripts(scripts: Path) -> dict[str, list[Path]]:
    """The modules and packages of scripts/, each with its files."""
    out = {p.stem: [p] for p in [*scripts.glob("*/*.py"), *scripts.glob("*.py")]}
    out.update({p.parent.name: sorted(p.parent.glob("*.py")) for p in scripts.glob("*/*.py")})
    return out


def _walk(forge: Path, entry: Path, scripts: Path) -> tuple[set[str], set[str], set[str]]:
    """(modules of `forge` reached from `entry` or from a test tool, all modules of `forge`, every name imported)."""
    modules = {p.stem for p in forge.glob("*.py") if p != entry}
    local = _scripts(scripts)
    seen: set[str] = set()
    names: set[str] = set()
    todo = [entry, *scripts.glob("dsfl_*.py")]
    while todo:
        new = _all_imports(todo.pop())
        names |= new
        for m in new & (modules | set(local)) - seen:
            seen.add(m)
            todo += [forge / f"{m}.py"] if m in modules else local[m]
    return seen & modules, modules, names - set(local)


def closure(forge: Path, entry: Path, scripts: Path = SCRIPTS) -> tuple[set[str], set[str]]:
    seen, modules, _ = _walk(forge, entry, scripts)
    return seen, modules


def unresolved(forge: Path, entry: Path, scripts: Path = SCRIPTS) -> list[str]:
    """Names imported by xiryu-forge/delegate.py or a module it reaches that are neither a module of the checkout nor in
    the stdlib. This covers what the test tools import too."""
    _, modules, names = _walk(forge, entry, scripts)
    return sorted(names - modules - set(sys.stdlib_module_names) - {"__future__"} - ELSEWHERE)


def unreached(forge: Path, entry: Path, scripts: Path = SCRIPTS) -> list[str]:
    seen, modules = closure(forge, entry, scripts)
    return sorted(modules - seen)


class ImportClosureTest(unittest.TestCase):
    def test_every_forge_module_is_reached_from_xiryu_py(self):
        seen, modules = closure(FORGE, ENTRY)
        self.assertGreater(len(modules), 10)  # guards against an empty glob (wrong directory)
        self.assertEqual(sorted(modules - seen), [])
        self.assertEqual(unresolved(FORGE, ENTRY), [])

    def test_a_dead_module_is_caught(self):
        """Fault injection on a copy: a module nobody imports, and a module whose only importer was removed."""
        with tempfile.TemporaryDirectory() as td:
            forge = Path(td) / "xiryu-forge"
            shutil.copytree(FORGE, forge, ignore=shutil.ignore_patterns("__pycache__"))
            entry = Path(td) / "xiryu-forge/delegate.py"
            self.assertEqual(unreached(forge, entry), [])
            (forge / "orphan.py").write_text("import runner\n", encoding="utf-8")
            self.assertEqual(unreached(forge, entry), ["orphan"])
            (forge / "orphan.py").unlink()
            # `guard` is imported only by xiryu-forge/delegate.py (lazily, inside functions): drop those imports.
            text = entry.read_text(encoding="utf-8")
            self.assertIn("import guard", text)
            entry.write_text(text.replace("import guard", "import json as _guard_gone"), encoding="utf-8")
            self.assertIn("guard", unreached(forge, entry))
            # A deleted module that a reached module (`trace_check`) still imports.
            (forge / "annotation_reader.py").unlink()
            self.assertIn("annotation_reader", unresolved(forge, entry))
            # A module that only a test tool imports, then without that tool.
            (forge / "only_a_tool.py").write_text("", encoding="utf-8")
            scripts = Path(td) / "scripts"
            scripts.mkdir()
            tool = scripts / "dsfl_tool.py"
            tool.write_text("import only_a_tool\nimport gone\n", encoding="utf-8")
            self.assertNotIn("only_a_tool", unreached(forge, entry, scripts))
            self.assertIn("gone", unresolved(forge, entry, scripts))
            tool.unlink()
            self.assertIn("only_a_tool", unreached(forge, entry, scripts))


if __name__ == "__main__":
    unittest.main()
