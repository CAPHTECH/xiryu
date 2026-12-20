"""Tree-sitter adapters for TypeScript, Rust, Go, Kotlin and Swift."""
import re

from . import MUTATORS, Operation, Source

FUNCTIONS = {"function_declaration", "function_item", "method_definition", "method_declaration",
             "arrow_function", "function_expression"}
SCOPES = FUNCTIONS | {"closure_expression", "func_literal", "lambda_literal", "lambda_expression",
                      "class_declaration", "impl_item", "class_definition"}
ASSIGN = {"assignment", "assignment_expression", "assignment_statement", "augmented_assignment_expression",
          "compound_assignment_expr", "short_var_declaration", "variable_declarator", "let_declaration"}
MEMBER = {"selector_expression", "field_expression", "member_expression", "navigation_expression"}
CALLS = MUTATORS | {"push", "push_back", "sendMessage", "emit", "enqueue"}
PATH = re.compile(r"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*")


def text(node):
    return node.text.decode() if node is not None else ""


def simple(node):
    value = text(node)
    return value if PATH.fullmatch(value) else None


def children(node):
    return [c for c in node.named_children if "comment" not in c.type]


def walk(node):
    stack = [node]
    while stack:
        n = stack.pop()
        if n.type not in SCOPES and "comment" not in n.type:
            yield n
            stack.extend(reversed(children(n)))


def identifier(node):
    return node.child_by_field_name("name") or next(
        (c for c in children(node) if c.type in ("simple_identifier", "type_identifier")), None)


def declarations(root):
    stack = [(root, "")]
    while stack:
        node, owner = stack.pop()
        if node.type in FUNCTIONS:
            ident = identifier(node)
            if node.type in ("arrow_function", "function_expression"):
                if node.parent.type != "variable_declarator":
                    continue
                ident = identifier(node.parent)
            if node.type == "method_declaration":  # Go receiver
                receiver = node.child_by_field_name("receiver")
                owner = next((text(x) for x in walk(receiver) if x.type == "type_identifier"), "")
            body = node.child_by_field_name("body") or next(
                (c for c in children(node) if c.type == "function_body"), None)
            if ident and body:
                yield owner, text(ident), node, body
            continue
        if node.type == "impl_item":
            owner = text(node.child_by_field_name("type"))
        elif node.type in ("class_declaration", "class_definition"):
            owner = text(identifier(node))
        if node.type not in ("closure_expression", "func_literal", "lambda_literal", "lambda_expression"):
            stack.extend((c, owner) for c in reversed(children(node)))


def pairs(node):
    if node.type in ("pair", "keyed_element", "field_initializer"):
        yield children(node)[0], children(node)[-1]
    elif node.type == "dictionary_literal":  # Swift
        yield from zip(node.children_by_field_name("key"), node.children_by_field_name("value"))
    elif node.type == "infix_expression":  # Kotlin mapOf("key" to value)
        parts = children(node)
        if len(parts) == 3 and text(parts[1]) == "to":
            yield parts[0], parts[2]


def tail_expression(lang, fn, body):
    if fn.type == "arrow_function" and body.type != "statement_block":
        return body
    parts = children(body)
    if not parts:
        return None
    if lang == "rust" and fn.child_by_field_name("return_type"):
        tail = parts[-1]
        if tail.type not in ("expression_statement", "let_declaration", "return_expression"):
            return tail
    if lang == "kotlin" and body.children[0].type == "=":
        return parts[-1]
    if lang == "swift" and "->" in (c.type for c in fn.children):
        stmts = children(parts[-1])
        if len(stmts) == 1 and stmts[0].type != "control_transfer_statement":
            return stmts[0]


def collect(source, lang, owner, method, fn, body):
    prefix = owner + "." if owner else ""
    symbol = prefix + method
    if symbol in source.operations:
        raise ValueError(f"ambiguous operation {symbol}, use a source file with unique names")
    op = Operation(method, fn.start_point.row + 1, [], owner)
    source.operations[symbol] = op
    tail = tail_expression(lang, fn, body)
    for n in walk(body):
        line = n.start_point.row + 1
        if n == tail:
            op.signals.append(("return", simple(n), line))
        if n.type in ("return_statement", "return_expression", "jump_expression", "control_transfer_statement"):
            values = children(n)
            if n.children[0].type == "return" and values:
                op.signals.append(("return", simple(values[-1]), line))
        elif n.type == "call_expression":
            callee = simple(children(n)[0])
            if callee and "." in callee:
                target, member = callee.rsplit(".", 1)
                if member in CALLS:
                    op.signals.append(("call", target, line))
        elif n.type in ASSIGN:
            parts = children(n)
            left, right = parts[0], parts[-1]
            target = simple(left)
            if left.type in ("index_expression", "subscript_expression"):
                target = simple(children(left)[0])
            if target and n.type not in ("short_var_declaration", "variable_declarator", "let_declaration"):
                op.signals.append(("write", target, line))
            if method.lower() == "step" and target:
                if right.type == "expression_list" and len(children(right)) == 1:
                    right = children(right)[0]
                if right.type == "call_expression":
                    callee = simple(children(right)[0])
                    if callee:
                        called = prefix + callee.split(".")[-1]
                        source.assignments.setdefault(called, set()).add(target)
        elif n.type in ("update_expression", "inc_statement", "dec_statement"):
            if target := simple(children(n)[0]):
                op.signals.append(("write", target, line))
        if method.lower() == "snapshot":
            for key, expr in pairs(n):
                field = text(key).strip("\"'")
                if not PATH.fullmatch(field):
                    continue
                for x in walk(expr):
                    if x.type in MEMBER or x.type in ("identifier", "simple_identifier"):
                        if value := simple(x):
                            source.fields.setdefault((owner, value), set()).add(field)


def syntax_tree(content, language):
    try:
        from tree_sitter_language_pack import get_parser
        parser = get_parser(language)
    except (ImportError, LookupError, OSError, RuntimeError, ValueError) as e:
        raise ValueError("install scripts/source_review/requirements.txt to parse " + language) from e
    root = parser.parse(content.encode()).root_node
    if root.has_error:
        bad = root
        while child := next((n for n in bad.children if n.has_error), None):
            bad = child
        raise ValueError(f"{language} parse error near line {bad.start_point.row + 1}")
    return root


def parse(content, language):
    root = syntax_tree(content, language)
    source = Source()
    for owner, method, fn, body in declarations(root):
        collect(source, language, owner, method, fn, body)
    return source
