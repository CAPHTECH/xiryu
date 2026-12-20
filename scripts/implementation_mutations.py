"""Single-site edits on UTF-8 source bytes. No driver or model discovery."""
import ast
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys


def sha(data):
    return hashlib.sha256(data).hexdigest()


def python_sites(data, function):
    from source_review.python import body_nodes
    tree = ast.parse(data.decode())
    starts = [0] + [i+1 for i, x in enumerate(data) if x == 10]

    def start(node):
        return starts[node.lineno-1] + node.col_offset

    def end(node):
        return starts[node.end_lineno-1] + node.end_col_offset

    matches = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and n.name == function]
    if len(matches) != 1:
        raise ValueError("select one unambiguous Python function")
    for node in body_nodes(matches[0]):
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            left, right = node.left, node.comparators[0]
            gap = data[end(left):start(right)]
            op = gap.strip()
            if op in (b"<", b"<=", b">", b">="):
                pos = end(left) + gap.index(op)
                yield pos, pos+len(op), end(right), start(right)
        elif isinstance(node, ast.AugAssign) and isinstance(node.op, (ast.Add, ast.Sub)):
            if data[start(node.value):end(node.value)] == b"1":
                yield start(node.value), end(node.value), None, None
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            if type(node.value.value) is bool:
                yield start(node.value), end(node.value), None, None


def rust_sites(data, function):
    from source_review.trees import syntax_tree, walk
    stack = [syntax_tree(data.decode(), "rust")]
    matches = []
    while stack:
        n = stack.pop()
        if n.type == "function_item" and n.child_by_field_name("name").text.decode() == function:
            matches.append(n.child_by_field_name("body"))
        stack.extend(n.named_children)
    if len(matches) != 1:
        raise ValueError("select one unambiguous Rust function")
    for node in walk(matches[0]):
        if node.type not in ("binary_expression", "compound_assignment_expr"):
            continue
        right = node.child_by_field_name("right")
        for op in node.children:
            if op.type in ("<", "<=", ">", ">="):
                yield op.start_byte, op.end_byte, right.end_byte, right.start_byte
            elif op.type in ("+=", "-=") and right.text == b"1":
                yield right.start_byte, right.end_byte, None, None


def edits(data, suffix, function):
    sites = python_sites(data, function) if suffix == ".py" else rust_sites(data, function)
    for start, end, stop, rhs in sorted(sites):
        old = data[start:end]
        if rhs is None:
            yield start, end, {b"1": b"0", b"True": b"False", b"False": b"True"}[old]
        else:
            yield start, end, old[:1] if old.endswith(b"=") else old+b"="
            if old in (b"<", b">"):
                # Exercise a stricter integer threshold independently of inclusive comparison.
                shift = b" - 1)" if old == b"<" else b" + 1)"
                yield rhs, stop, b"(" + data[rhs:stop] + shift


def manifest(source, function, limit):
    data = source.read_bytes()
    rows = []
    for start, end, replacement in edits(data, source.suffix, function):
        if len(rows) == limit:
            return rows, True
        rows.append(dict(id=f"m{len(rows)+1}", line=data.count(b"\n", 0, start)+1,
                         offset=start, before=data[start:end].decode(), after=replacement.decode(),
                         sha256=sha(data[:start]+replacement+data[end:])))
    if not rows:
        raise ValueError("no supported mutation sites")
    return rows, False


def local_path(root, path):
    if path.is_absolute() or ".." in path.parts or not (root/path).is_file():
        raise ValueError(f"expected project-relative file: {path}")
    return root/path


def prepare(args, dest, edit=None):
    shutil.copytree(args.project, dest, ignore=shutil.ignore_patterns(
        ".git", ".venv", "__pycache__", "*.pyc", "target", "node_modules", ".pytest_cache"))
    src = local_path(dest, args.source)
    data = src.read_bytes()
    if sha(data) != args.original:
        raise ValueError("source changed during run")
    if edit:
        i = edit["offset"]
        data = data[:i] + edit["after"].encode() + data[i+len(edit["before"].encode()):]
        src.write_bytes(data)
        if sha(src.read_bytes()) != edit["sha256"]:
            raise ValueError("mutation was not applied")
    if src.suffix == ".py":
        compile(data.decode(), str(src), "exec")
        return [sys.executable, "-B", str(local_path(dest, args.driver or args.source))]
    target = dest/"target"
    subprocess.run(["cargo", "build", "--locked", "--offline", "--bin", args.bin,
                    "--target-dir", target], cwd=dest, check=True, timeout=args.build_timeout,
                   stdout=sys.stderr)
    exe = target/"debug"/(args.bin + (".exe" if sys.platform == "win32" else ""))
    if not exe.is_file():
        raise ValueError("missing built binary")
    return [str(exe)]


ENTRY = str(Path(__file__).with_name("verified_entry.py").resolve())


def instrument(argv, root, args, edit):
    if not getattr(args, "verify_target", False):
        return argv
    if args.source.suffix != ".py":
        # Direct Cargo binary, built into a fresh target directory by prepare().
        path = Path(argv[0])
        digest = sha(path.read_bytes())
        if edit and digest == args.executables[args.cmd][0]:
            raise ValueError("unchanged binary cannot establish mutation identity")
        import shlex
        args.executables[shlex.join(argv)] = (digest, path, root/args.source,
                                             edit["sha256"] if edit else args.original)
        return argv
    return [*argv[:2], ENTRY, str(root/args.source), edit["sha256"] if edit else args.original,
            str(root.parent/(root.name+".loaded")), *argv[2:]]


def checked(argv, call):
    if argv[2:3] != [ENTRY]:
        return call()
    src, expected, marker = Path(argv[3]), argv[4], Path(argv[5])
    marker.unlink(missing_ok=True)
    result = call()
    if not marker.is_file() or marker.read_text() != expected or sha(src.read_bytes()) != expected:
        raise ValueError("isolated target load not confirmed")
    result["loaded_sha256"] = expected
    return result
