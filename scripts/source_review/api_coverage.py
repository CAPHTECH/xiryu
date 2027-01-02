"""Pure Python API inventory and evidence classification for #527."""
import ast
from collections import UserList
from collections.abc import MutableSequence, Sequence


_PROTOCOLS = {
    "__enter__", "__exit__", "__aenter__", "__aexit__", "__await__",
    "__get__", "__set__", "__delete__", "__set_name__",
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
_SEQUENCES = {"Sequence": (Sequence,), "MutableSequence": (Sequence, MutableSequence)}
# Bases followed only with include_inherited, by the module that provides them.
_PROVIDERS = {
    "collections": _SEQUENCES | {"UserList": (Sequence, MutableSequence, UserList)},
    "collections.abc": _SEQUENCES,
    "typing": _SEQUENCES | {"List": (list,)},
}
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


class _Inherited(list):
    """An empty line list that distinguishes inheritance from a direct builtin."""


def _public_method(name):
    return not name.startswith("_") or name in _PROTOCOLS


def _concrete_methods(cls):
    return {name for name, member in vars(cls).items()
            if _public_method(name) and callable(member)
            and not getattr(member, "__isabstractmethod__", False)}


def _definitions(scope):
    """Expand compound statements, stopping at each new lexical scope."""
    for node in ast.iter_child_nodes(scope):
        if isinstance(node, (*_FUNCTIONS, ast.ClassDef, ast.Assign, ast.AnnAssign, ast.Import, ast.ImportFrom)):
            yield node
        elif not isinstance(node, ast.expr):
            yield from _definitions(node)


def _imported_bases(node):
    """Yield (name in the source, methods) for known standard bases."""
    def methods(classes):
        # A usable class also implements the abstract methods, perhaps in another file.
        required = (getattr(cls, "__abstractmethods__", ()) for cls in classes)
        return set().union(*map(_concrete_methods, classes), *required)

    from_module = isinstance(node, ast.ImportFrom)
    if from_module and node.level:
        return
    for item in node.names:
        imported = f"{node.module}.{item.name}" if from_module else item.name
        bound = item.asname or item.name
        if not from_module and not item.asname:
            imported = bound = item.name.partition(".")[0]  # import a.b binds a
        for module, provided in _PROVIDERS.items():
            for name, classes in provided.items():
                target = f"{module}.{name}"
                if target == imported or target.startswith(imported + "."):
                    yield bound + target[len(imported):], methods(classes)


def _method_name(node):
    for decorator in node.decorator_list:
        if isinstance(decorator, ast.Attribute) and decorator.attr in {"setter", "deleter"}:
            return f"{node.name}[{decorator.attr}]"
    return node.name


def _assignment_suffixes(value, known):
    if isinstance(value, ast.Name):
        return known.get(value.id, ())
    if isinstance(value, ast.Lambda):
        return ("",)
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "property":
        accessors = {"fget": "", "fset": "[setter]", "fdel": "[deleter]"}
        args = dict(zip(accessors, value.args))
        args.update((kw.arg, kw.value) for kw in value.keywords)
        return tuple(suffix for key, suffix in accessors.items()
                     if key in args and not (isinstance(args[key], ast.Constant) and args[key].value is None))
    return ()


def inventory(text, *, driver=True, include_inherited=False):
    """Map symbols to first lines, [] for base candidates, None for aliases."""
    symbols = {}
    aliases = set()
    bases = {}

    def collect(scope, prefix=""):
        def public(name):
            if prefix:
                return _public_method(name)
            return not name.startswith("_") and not (driver and name in {"step", "reset", "snapshot"})

        known = {}
        methods = set()
        for node in _definitions(scope):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if include_inherited and not prefix:
                    bases.update(_imported_bases(node))
            elif isinstance(node, ast.ClassDef):
                if prefix or (node.name.startswith("_") and not include_inherited):
                    continue
                owner = f"{node.name}."
                declared, surface = collect(node, owner)
                for base in node.bases:
                    if isinstance(base, ast.Subscript):
                        base = base.value
                    name = ast.unparse(base)
                    if name in bases:
                        candidates = bases[name]
                    elif name in _BUILTINS:
                        candidates = _concrete_methods(_BUILTINS[name])
                    else:
                        continue
                    for method in candidates:
                        if include_inherited and method.partition("[")[0] in declared:
                            continue
                        surface.add(method)
                        symbols.setdefault(owner + method, _Inherited() if name in bases else [])
                if include_inherited:
                    bases[node.name] = surface
            elif isinstance(node, _FUNCTIONS):
                known[node.name] = ("",)
                if public(node.name):
                    name = _method_name(node) if prefix else node.name
                    methods.add(name)
                    first = node.decorator_list[0] if node.decorator_list else node
                    symbols.setdefault(prefix + name, []).append(first.lineno)
            elif node.value is not None:
                suffixes = _assignment_suffixes(node.value, known)
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        known[target.id] = suffixes
                        if public(target.id):
                            methods.update(target.id + suffix for suffix in suffixes)
                            aliases.update(prefix + target.id + suffix for suffix in suffixes)
        return known, methods

    collect(ast.parse(text))
    for alias in aliases:
        if not symbols.get(alias):
            symbols[alias] = None
    if include_inherited:
        symbols = {name: lines for name, lines in symbols.items() if not name.startswith("_")}
    if not symbols:
        raise ValueError("no public Python operations found")
    return {name: sorted(lines) if lines else lines for name, lines in sorted(symbols.items())}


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
        origin = "source" if lines else "builtin_candidate"
        if lines is None:
            origin = "alias_candidate"
        elif isinstance(lines, _Inherited):
            origin = "inherited_candidate"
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
            "symbol": symbol, "lines": lines or [], "binding": binding,
            "origin": origin,
            "action": action, "status": status, "observed_via": sorted(via[symbol]),
        })
    return {"counts": counts, "operations": operations}
