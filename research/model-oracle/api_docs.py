"""Write public signatures and docstrings without implementations. api_docs.py PACKAGE_DIR OUT_DIR"""
import ast
from pathlib import Path
import sys

package, out = map(Path, sys.argv[1:])
out.mkdir(parents=True, exist_ok=True)
for path in sorted(package.glob("*.py")):
    parts = []
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.FunctionDef) and not node.name.startswith("_") and not any(
                "overload" in ast.unparse(d) for d in node.decorator_list):
            doc = ast.get_docstring(node)
            if doc:
                returns = f" -> {ast.unparse(node.returns)}" if node.returns else ""
                parts.append(f"## {node.name}({ast.unparse(node.args)}){returns}\n\n{doc}\n")
    if parts:
        (out / (path.stem + ".md")).write_text(f"# pydash.{path.stem}\n\n" + "\n".join(parts))
        print(path.stem, len(parts))
