"""Pure Python API inventory and evidence classification for #527."""
import ast


_PROTOCOLS = {
    "__getitem__", "__setitem__", "__delitem__", "__missing__", "__contains__",
    "__len__", "__length_hint__", "__iter__", "__next__", "__reversed__",
    "__aiter__", "__anext__", "__call__", "__bool__", "__index__", "__hash__",
    "__lt__", "__le__", "__eq__", "__ne__", "__gt__", "__ge__",
    "__neg__", "__pos__", "__abs__", "__invert__", "__divmod__", "__rdivmod__",
} | {
    f"__{prefix}{operator}__"
    for prefix in ("", "r", "i")
    for operator in ("add", "sub", "mul", "matmul", "truediv", "floordiv",
                     "mod", "pow", "lshift", "rshift", "and", "xor", "or")
}


_BUILTINS = {"dict": dict, "list": list, "set": set}


def _public_method(name):
    return not name.startswith("_") or name in _PROTOCOLS


def _definitions(body):
    """Expand conditional branches without descending into nested scopes."""
    for node in body:
        if isinstance(node, ast.If):
            yield from _definitions(node.body)
            yield from _definitions(node.orelse)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield node


def inventory(text):
    """Map symbols to first lines including decorators, or [] for builtin candidates."""
    symbols = {}

    def record(name, node):
        first = node.decorator_list[0] if node.decorator_list else node
        symbols.setdefault(name, []).append(first.lineno)

    for node in _definitions(ast.parse(text).body):
        if node.name.startswith("_"):
            continue
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                if isinstance(base, ast.Name) and base.id in _BUILTINS:
                    for name, member in vars(_BUILTINS[base.id]).items():
                        if _public_method(name) and callable(member):
                            symbols.setdefault(f"{node.name}.{name}", [])
            for method in _definitions(node.body):
                if isinstance(method, ast.ClassDef):
                    continue
                if _public_method(method.name):
                    record(f"{node.name}.{method.name}", method)
        elif node.name not in {"step", "reset", "snapshot"}:
            record(node.name, node)
    if not symbols:
        raise ValueError("no public Python operations found")
    return {name: sorted(symbols[name]) for name in sorted(symbols)}


def bind(symbols, roles, overrides):
    """Map each symbol to (action or None, 'explicit' | 'name' | 'none')."""
    explicit = {}
    for override in overrides or ():
        symbol, separator, action = override.partition("=")
        if not separator or "=" in action:
            raise ValueError(f"expected SYMBOL=ACTION, got {override!r}")
        if symbol not in symbols:
            raise ValueError(f"unknown API symbol {symbol!r}")
        if action not in roles:
            raise ValueError(f"unknown action {action!r}")
        if symbol in explicit:
            raise ValueError(f"duplicate API binding for {symbol!r}")
        explicit[symbol] = action

    bindings = {}
    for symbol in sorted(symbols):
        name = symbol.rsplit(".", 1)[-1]
        if symbol in explicit:
            bindings[symbol] = (explicit[symbol], "explicit")
        elif name in roles:
            bindings[symbol] = (name, "name")
        else:
            bindings[symbol] = (None, "none")
    return bindings


def summarize(symbols, bindings, traces):
    """Return counts and per-operation evidence. None means no probe."""
    via = {symbol: set() for symbol in symbols}
    outcomes = {symbol: set() for symbol in symbols}
    for trace in traces or ():
        for step in trace:
            for symbol in step.get("calls", {}):
                if symbol not in symbols:
                    continue
                action = step["action"]
                via[symbol].add(action)
                if action == bindings[symbol][0]:
                    outcomes[symbol].add(step["outcome"])

    counts = dict.fromkeys(("OBSERVED", "REJECTED_ONLY", "UNEXERCISED",
                            "UNMODELED", "NOT_MEASURED"), 0)
    operations = []
    for symbol in sorted(symbols):
        action, binding = bindings[symbol]
        lines = symbols[symbol]
        if action is None:
            status = "UNMODELED"
        elif traces is None or not lines:
            status = "NOT_MEASURED"
        elif "applied" in outcomes[symbol]:
            status = "OBSERVED"
        elif "rejected" in outcomes[symbol]:
            status = "REJECTED_ONLY"
        else:
            status = "UNEXERCISED"
        counts[status] += 1
        operations.append({
            "symbol": symbol, "lines": lines, "binding": binding,
            "origin": "source" if lines else "builtin_candidate",
            "action": action, "status": status, "observed_via": sorted(via[symbol]),
        })
    return {"counts": counts, "operations": operations}
