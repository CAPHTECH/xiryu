"""Issue #137 P2b: no dead Python module. The native `xiryu` binary runs a command through Python only by
re-running it as `python3 xiryu-forge/delegate.py <argv>` (the delegated rows of the README cli-coverage table;
tests/test_cli_coverage.py checks that xiryu-forge/delegate.py hosts exactly those commands). So every `xiryu-forge/*.py` must be
in the import closure of xiryu-forge/delegate.py: a module nothing imports any more is dead and fails this test.

The closure is static: every `import` / `from ... import` in xiryu-forge/delegate.py and in the modules it reaches, including the
lazy imports inside functions. It is over-approximate (an import in a dead branch still counts); the command-level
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


def _all_imports(path: Path) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            out.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.add(node.module.split(".")[0])
    return out


def _imports(path: Path, modules: set[str]) -> set[str]:
    return _all_imports(path) & modules


def closure(forge: Path, entry: Path) -> tuple[set[str], set[str]]:
    """(modules reached from `entry`, all modules of `forge`)."""
    modules = {p.stem for p in forge.glob("*.py") if p != entry}
    seen: set[str] = set()
    todo = [entry]
    while todo:
        for m in _imports(todo.pop(), modules) - seen:
            seen.add(m)
            todo.append(forge / f"{m}.py")
    return seen, modules


def unresolved(forge: Path, entry: Path) -> list[str]:
    """Names imported by xiryu-forge/delegate.py or a module it reaches that are neither a forge module nor in the stdlib."""
    seen, modules = closure(forge, entry)
    names: set[str] = set()
    for path in [entry, *(forge / f"{m}.py" for m in seen)]:
        names |= _all_imports(path)
    return sorted(names - modules - set(sys.stdlib_module_names) - {"__future__"})


def unreached(forge: Path, entry: Path) -> list[str]:
    seen, modules = closure(forge, entry)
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


if __name__ == "__main__":
    unittest.main()
