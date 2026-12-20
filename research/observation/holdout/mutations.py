"""Exhaustive first-order edits, selected from production statements only."""
import ast
import hashlib


def sha(content):
    return hashlib.sha256(content.encode()).hexdigest()


def replacements(n):
    if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call):
        yield "omit", "pass"
        yield "repeat", ast.unparse(n) + "; " + ast.unparse(n)
    if isinstance(n, ast.Name) and n.id == "order" and isinstance(n.ctx, ast.Load):
        yield "increment", "(order + 1)"
        yield "zero", "0"
    if isinstance(n, ast.Constant) and n.value == "submitted":
        yield "event", '"cancelled"'
    if isinstance(n, ast.Constant) and isinstance(n.value, bool):
        yield "invert", str(not n.value)
    if isinstance(n, ast.Return):
        if isinstance(n.value, ast.Tuple):
            if ast.unparse(n.value.elts[1]) != "None":
                yield "no_receipt", "return " + ast.unparse(n.value.elts[0]) + ", None"
        else:
            yield "no_receipt", "return None"
    if isinstance(n, ast.If):
        yield "negate", "not (" + ast.unparse(n.test) + ")"


def edits(source):
    fn, = [n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "submit"]
    seen = {sha(source)}
    for node in sorted(ast.walk(fn), key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0))):
        for op, new in replacements(node):
            target = node.test if op == "negate" else node
            assert target.lineno == target.end_lineno and source.isascii()
            lines = source.splitlines(keepends=True)
            line = lines[target.lineno-1]
            old = line[target.col_offset:target.end_col_offset]
            lines[target.lineno-1] = line[:target.col_offset] + new + line[target.end_col_offset:]
            changed = "".join(lines)
            if sha(changed) not in seen:
                seen.add(sha(changed))
                yield dict(line=target.lineno, column=target.col_offset, op=op, old=old,
                           new=new, sha=sha(changed)), changed
