"""Write single-site mutants of a module, sampled with a fixed seed. mutate.py SOURCE OUT_DIR COUNT SEED"""
import ast
import copy
import json
from pathlib import Path
import random
import sys

COMPARE = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
           ast.In: ast.NotIn, ast.NotIn: ast.In, ast.Is: ast.IsNot, ast.IsNot: ast.Is}
BINARY = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.FloorDiv, ast.FloorDiv: ast.Mult, ast.Mod: ast.FloorDiv}


def edits(node):
    """Yield (label, function that changes this node in place) for one node of the tree."""
    if isinstance(node, ast.Compare):
        for i, op in enumerate(node.ops):
            if type(op) in COMPARE:
                yield "compare", lambda n, i=i, new=COMPARE[type(op)]: n.ops.__setitem__(i, new())
    elif isinstance(node, (ast.BinOp, ast.AugAssign)) and type(node.op) in BINARY:
        yield "arithmetic", lambda n, new=BINARY[type(node.op)]: setattr(n, "op", new())
    elif isinstance(node, ast.BoolOp):
        yield "boolean", lambda n: setattr(n, "op", ast.Or() if isinstance(n.op, ast.And) else ast.And())
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        yield "boolean", lambda n: (setattr(n, "op", ast.Not()), setattr(n, "operand", ast.UnaryOp(ast.Not(), n.operand)))
    elif isinstance(node, ast.Constant) and type(node.value) is bool:
        yield "constant", lambda n: setattr(n, "value", not n.value)
    elif isinstance(node, ast.Constant) and type(node.value) is int:
        yield "constant", lambda n: setattr(n, "value", n.value + 1)
    for field in ("body", "orelse", "finalbody"):
        block = getattr(node, field, None)
        if isinstance(block, list) and not isinstance(node, (ast.Module, ast.ClassDef)):
            for i, stmt in enumerate(block):
                if isinstance(stmt, (ast.Assign, ast.AugAssign, ast.Raise, ast.Delete)) or (
                        isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
                    yield "remove", lambda n, f=field, i=i: getattr(n, f).__setitem__(i, ast.Pass())


def mutants(source):
    """Every single edit inside a function body, as (line, label, code)."""
    tree = ast.parse(source)
    inside = {id(n) for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) for n in ast.walk(f)}
    seen = {ast.unparse(tree)}
    for index, node in enumerate(ast.walk(tree)):
        if id(node) not in inside:
            continue
        for number, (label, _) in enumerate(edits(node)):
            changed = copy.deepcopy(tree)
            target = next(n for i, n in enumerate(ast.walk(changed)) if i == index)
            list(edits(target))[number][1](target)
            code = ast.unparse(ast.fix_missing_locations(changed))
            if code not in seen:
                seen.add(code)
                yield getattr(node, "lineno", 0), label, code + "\n"


def main(source, out, count, seed):
    found = list(mutants(Path(source).read_text(encoding="utf8")))
    chosen = sorted(random.Random(int(seed)).sample(range(len(found)), min(int(count), len(found))))
    out = Path(out)
    out.mkdir(parents=True)
    record = {}
    for i, index in enumerate(chosen, 1):
        line, label, code = found[index]
        (out / f"m{i:02d}.py").write_text(code, encoding="utf8")
        record[f"m{i:02d}"] = dict(line=line, kind=label)
    (out / "index.json").write_text(json.dumps(dict(population=len(found), mutants=record), indent=1) + "\n")
    print(len(found), "possible,", len(chosen), "written")


if __name__ == "__main__":
    main(*sys.argv[1:])
