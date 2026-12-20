"""Python parser. No optional dependencies."""
import ast

from . import MUTATORS, Operation, Source

FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)


def body_nodes(fn):
    """Do not attribute a nested function's returns or writes to its parent."""
    stack = list(reversed(fn.body))
    while stack:
        node = stack.pop()
        if isinstance(node, (*FUNCTION, ast.ClassDef, ast.Lambda)):
            continue
        yield node
        stack.extend(reversed(list(ast.iter_child_nodes(node))))


def name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = name(node.value)
        return parent + "." + node.attr if parent else None
    return None


def functions(tree):
    for node in tree.body:
        if isinstance(node, FUNCTION):
            yield node.name, node
        elif isinstance(node, ast.ClassDef):
            for fn in node.body:
                if isinstance(fn, FUNCTION):
                    yield node.name + "." + fn.name, fn


def driver_links(tree):
    """Shallow links from direct call assignments in step to named snapshot fields."""
    assignments, fields = {}, {}
    for symbol, fn in functions(tree):
        if symbol == "step":
            for n in body_nodes(fn):
                if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call):
                    for target in n.targets:
                        if name(target):
                            assignments.setdefault(name(n.value.func), set()).add(name(target))
        if symbol == "snapshot":
            for n in body_nodes(fn):
                if not isinstance(n, ast.Return):
                    continue
                v = n.value
                if isinstance(v, ast.Call) and name(v.func) == "dict":
                    pairs = [(kw.arg, kw.value) for kw in v.keywords if kw.arg]
                elif isinstance(v, ast.Dict):
                    pairs = [(k.value, x) for k, x in zip(v.keys, v.values)
                             if isinstance(k, ast.Constant) and isinstance(k.value, str)]
                else:
                    continue
                for key, expr in pairs:
                    for part in ast.walk(expr):
                        if name(part):
                            fields.setdefault(("", name(part)), set()).add(key)
    return assignments, fields


def signals(fn):
    globals_ = {k for n in body_nodes(fn) if isinstance(n, ast.Global) for k in n.names}
    for n in body_nodes(fn):
        if isinstance(n, ast.Name) and n.id in globals_ and isinstance(n.ctx, (ast.Store, ast.Del)):
            yield "write", n.id, n.lineno
        if isinstance(n, ast.Return) and n.value is not None:
            if not (isinstance(n.value, ast.Constant) and n.value.value is None):
                yield "return", name(n.value), n.lineno
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in MUTATORS:
            if receiver := name(n.func.value):
                yield "call", receiver, n.lineno
        elif isinstance(n, (ast.Attribute, ast.Subscript)) and isinstance(n.ctx, (ast.Store, ast.Del)):
            if target := name(n.value if isinstance(n, ast.Subscript) else n):
                yield "write", target, n.lineno


def parse(text):
    tree = ast.parse(text)
    assignments, fields = driver_links(tree)
    operations = {}
    for symbol, fn in functions(tree):
        if symbol in operations:
            raise ValueError(f"duplicate Python operation {symbol}")
        operations[symbol] = Operation(fn.name, fn.lineno, list(signals(fn)))
    return Source(operations, assignments, fields)
