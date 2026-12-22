"""Classify the input of one step from the step itself and the document text just before it."""
import re
import tomllib

PART = r"""(?:"[^"\n]*"|'[^'\n]*'|[A-Za-z0-9_-]+)"""
KEY = PART + r"(?:[ \t]*\.[ \t]*" + PART + r")*"
HEADER = re.compile(r"^[ \t]*(\[\[?)[ \t]*(" + KEY + r")[ \t]*\]\]?")
LINE = re.compile(r"^[ \t]*(" + KEY + r")[ \t]*=[ \t]*(.*)$")


def parts(key):
    return tuple(p.strip("\"'") for p in re.findall(PART, key))


def scan(text):
    """Return headers [(path, is_aot, raw key)] and key lines [(path, dotted, value text, headers seen)]."""
    headers, keys, current = [], [], ()
    for line in text.split("\n"):
        m = HEADER.match(line)
        if m and not line.rstrip().endswith((",", "],")):
            current = parts(m.group(2))
            headers.append((current, m.group(1) == "[[", m.group(0)))
            continue
        m = LINE.match(line)
        if m:
            own = parts(m.group(1))
            keys.append((current + own, len(own) > 1, m.group(2), len(headers)))
    return headers, keys


def runs(headers, names):
    """Number of separate groups of headers at or below names."""
    count, inside = 0, False
    for path, _, _ in headers:
        now = path[:len(names)] == names
        if now and not inside:
            count += 1
        inside = now
    return count


def load(text):
    try:
        return tomllib.loads(text.replace("\r\n", "\n"))
    except Exception:
        return None


def walk(node, path):
    for part in path:
        node = node[part]
    return node


def kind_of(text, path):
    """Kind of the node at path as it is spelled in the document."""
    if not path:
        return "root"
    data = load(text)
    if data is None:
        return "unreadable"
    try:
        node = walk(data, path)
    except Exception:
        return "missing"
    headers, keys = scan(text)
    names = tuple(p for p in path if isinstance(p, str))
    if isinstance(node, bool):
        return "bool"
    if isinstance(node, (int, float, str)):
        return type(node).__name__
    inline = any(names[:len(k)] == k and value.startswith(("{", "[")) for k, _, value, _ in keys)
    if isinstance(node, list):
        return "array" if inline else "aot"
    if isinstance(node, dict):
        if inline:
            last = re.escape(str(path[-1]))
            for k, _, value, _ in keys:
                if names[:len(k)] == k and len(names) > len(k) and re.search(r"[{,]\s*" + last + r"\s*\.", value):
                    return "dotted_in_inline"
            return "inline"
        if not isinstance(path[-1], str):
            return "aot_element"
        if runs(headers, names) > 1 and not any(aot and p == names for p, aot, _ in headers):
            return "split_table"
        if any(p == names for p, _, _ in headers):
            return "table"
        if any(p[:len(names)] == names for p, _, _ in headers):
            return "super_table"
        return "dotted_table"
    return "datetime"


def value_kind(value):
    if isinstance(value, dict):
        kind = value.get("$")
        return "dict" if kind is None else str(kind)
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, list):
        return "dict_list" if value and all(isinstance(v, dict) for v in value) else "list"
    return type(value).__name__


def string_shape(value):
    if not (isinstance(value, dict) and value.get("$") == "string"):
        return "none"
    raw = value.get("raw", "")
    if not value.get("multiline"):
        return "single_line"
    if raw.startswith("\n"):
        return "multiline_leading_newline"
    if "\r" in raw.replace("\r\n", ""):
        return "multiline_bare_cr"
    return "multiline"


def index_shape(key, size):
    if isinstance(key, dict):
        a, b, _ = (list(key.get("slice", [])) + [None] * 3)[:3]
        return "slice_negative" if (a or 0) < 0 or (b or 0) < 0 else "slice"
    if isinstance(key, bool) or not isinstance(key, int):
        return "none"
    if size is None:
        return "int"
    if key < 0:
        return "negative"
    if key >= size:
        return "end"
    if key == size - 1:
        return "last"
    return "first" if key == 0 else "middle"


def array_comments(text, path):
    """How comments are placed in the array that starts on the line of the path's key."""
    names = tuple(p for p in path if isinstance(p, str))
    for k, _, value, _ in scan(text)[1]:
        if k == names and value.startswith("["):
            body = text[text.find(value):]
            if re.search(r"#[^\n]*\n\s*,", body):
                return "comma_after_comment"
            if re.search(r"[^\s,\[][ \t]*\n[ \t]*#[^\n]*\n\s*\]", body):
                return "own_line_after_uncommaed_item"
            if re.search(r",[ \t]*#[^\n]*\n[^\n#]*\]", body):
                return "beside_item_before_last"
            return "other" if "#" in body else "none"
    return "none"


def parse_facts(text):
    headers, keys = scan(text)
    out = {}
    out["header_close"] = "aot_missing_bracket" if re.search(r"^[ \t]*\[\[[^\]\n]*\](?!\])", text, re.M) else "complete"
    out["bare_key"] = "inner_tab" if re.search(r"^[\w-]+\t+[\w-]+[ \t]*=", text, re.M) else "ordinary"
    lone = text.replace("\r\n", "")
    out["cr"] = ("bare_in_array" if re.search(r"\[[^\]]*\r", lone) else "bare" if "\r" in lone
                 else "crlf" if "\r\n" in text else "none")
    if re.search(r"=\s*[+-]?0E", text):
        out["number"] = "zero_upper_exponent"
    elif re.search(r"=\s*[+-](infinity|INF|Inf|NaN|NAN)", text):
        out["number"] = "infinity_word"
    elif re.search(r"=\s*\d*[^\x00-\x7f\"'#\s]", text):
        out["number"] = "non_ascii_digit"
    else:
        out["number"] = "ordinary"
    if re.search(r"\\U0000[dD][89a-fA-F]", text):
        out["escape"] = "long_surrogate"
    elif re.search(r"\\u(?![0-9a-fA-F]{4})", text):
        out["escape"] = "short_not_hex"
    else:
        out["escape"] = "present" if "\\" in text else "none"
    if re.search(r"\d{4}-\d\d-\d\d[ ]+[,\]}]", text):
        out["date_ws"] = "space_before_delimiter"
    elif re.search(r"\d{4}-\d\d-\d\d[ ]+\t", text):
        out["date_ws"] = "space_tab"
    else:
        out["date_ws"] = "none"
    out["array_member"] = ("unfinished_inline_table" if re.search(r"\[\s*\{[^}\]]*\]", text) else "ordinary")
    out["inline_comment"] = "ends_with_comma" if re.search(r"\{[^}]*#[^\n]*,[ \t]*\n[^}#,]*\}", text) else "other"
    order = "none" if not headers else "sequential"
    seen = {}
    aots = {p for p, aot, _ in headers if aot}
    for i, (path, aot, _) in enumerate(headers):
        previous = headers[i - 1][0] if i else ()
        apart = i > 0 and previous[:1] != path[:1]
        if aot and path in seen and apart:
            order = "nested_aot_reopened" if len(path) > 1 else "aot_reopened"
        elif not aot and apart and any(path[:len(a)] == a and path != a for a in aots):
            order = "subtable_of_closed_aot"
        elif not aot and path in seen and path not in aots and not any(path[:len(a)] == a for a in aots):
            order = "same_table_twice"
        elif order == "sequential" and apart and any(p[:1] == path[:1] for p in seen):
            order = "split_table"
        seen[path] = True
    out["headers"] = order
    spelled = {}
    for path, aot, raw in headers:
        if aot:
            spelled.setdefault(path, set()).add(raw.strip())
    out["aot_spelling"] = "mixed" if any(len(v) > 1 for v in spelled.values()) else "same"
    counts = {}
    for path, _, _, group in keys:
        counts[(path, group)] = counts.get((path, group), 0) + 1
    double = [k for k, n in counts.items() if n > 1]
    out["duplicate_key"] = "none" if not double else "in_table" if any(g for _, g in double) else "in_root"
    return out


def target_facts(step, before):
    op, path = step["op"], step.get("path", [])
    key, out = step.get("key"), {}
    data = load(before)
    headers, keys = scan(before)
    names = tuple(p for p in path if isinstance(p, str))
    out["container"] = kind_of(before, path)
    out["eof_newline"] = "yes" if before.endswith("\n") or not before else "no"
    try:
        node = walk(data, path)
    except Exception:
        node = None
    size = len(node) if isinstance(node, (list, dict)) else None
    if "value" in step:
        out["value_kind"] = value_kind(step["value"])
        out["string_shape"] = string_shape(step["value"])
    if isinstance(node, list):
        where = step["index"] if "index" in step else key
        out["index"] = index_shape(where, size)
        out["array_comment"] = array_comments(before, path)
        if op == "delete" and isinstance(key, int):
            out["emptying"] = "yes" if size == 1 else "no"
    elif isinstance(key, list):
        out["key_shape"] = "dotted"
        out["head"] = kind_of(before, list(path) + key[:1])
    elif isinstance(key, str):
        out["key_shape"] = "single"
        there = isinstance(node, dict) and key in node
        out["key_state"] = "existing" if there else "absent"
        old = kind_of(before, list(path) + [key]) if there else "missing"
        out["old_kind"] = old
        full = names + (key,)
        if op in ("delete", "pop"):
            out["emptying"] = "yes" if there and size == 1 else "no"
            order = list(node) if isinstance(node, dict) else []
            if there and len(order) > 2:
                out["member"] = {0: "first", len(order) - 1: "last"}.get(order.index(key), "middle")
            else:
                out["member"] = "edge"
        tops = [p[:1] for p, _, _ in headers]
        before_it = tops.index(full[:1]) if full[:1] in tops else 0
        after_it = any(t != full[:1] for t in tops[before_it:])
        out["table_position"] = ("between_tables" if before_it and after_it else "after_table" if before_it else "first")
    elif "key" in step:
        out["key_shape"] = "null"
    if out["container"] == "root" and isinstance(key, str):
        dotted_after, passed = False, False
        for k, is_dotted, _, group in keys:
            if group:
                break
            if passed and is_dotted and k[0] != key:
                dotted_after = True
            passed = passed or k[0] == key
        out["root_dotted_after"] = "yes" if dotted_after else "no"
        out["last_line"] = "dotted" if keys and keys[-1][1] else "other"
    if out["container"] in ("dotted_table", "split_table", "table"):
        own = [i for i, (k, _, _, _) in enumerate(keys) if k[:len(names)] == names]
        out["plain_after"] = "yes" if own and any(keys[j][3] == keys[own[-1]][3] for j in range(own[-1] + 1, len(keys))) else "no"
    if out["container"] == "split_table":
        out["split_header"] = "own_header" if any(p == names for p, _, _ in headers) else "children_only"
        if isinstance(key, str):
            full = names + (key,)
            out["child_split"] = "yes" if runs(headers, full) > 1 else "no"
    if out["container"] == "table":
        spaced = re.search(r"^[ ]+\[[ ]*" + re.escape(names[-1]) + r"[ ]*\]", before, re.M)
        out["header_indent"] = "yes" if spaced else "no"
    if out["container"] in ("inline", "dotted_in_inline"):
        out["inline_size"] = "one" if size == 1 else "empty" if size == 0 else "many"
    if op in ("comment", "indent", "multiline"):
        arg = step.get("arg")
        out["arg_shape"] = "with_newline" if isinstance(arg, str) and "\n" in arg else "plain"
        out["parent"] = kind_of(before, list(path)[:-1])
    if op == "add_line":
        options = step.get("options") or {}
        out["line_comment"] = "yes" if options.get("comment") else "no"
        kinds = {value_kind(v) for v in step.get("values", [])}
        out["value_kind"] = kinds.pop() if len(kinds) == 1 else "mixed" if kinds else "empty"
    return out


def arith_facts(step, before):
    operand = step.get("operand")
    if isinstance(operand, str):
        form = "str_backslash" if "\\" in operand else "str"
    elif isinstance(operand, dict):
        form = "timedelta" if "timedelta" in operand else str(operand.get("$"))
    else:
        form = "none" if operand is None else type(operand).__name__
        if isinstance(operand, (int, float)) and operand < 0:
            form += "_negative"
    return {"base": kind_of(before, step.get("path", [])), "operator": str(step.get("operator")),
            "operand": form, "reflected": "yes" if step.get("reflected") else "no"}


def facts(step, before):
    try:
        op = step["op"]
        if op == "parse":
            return parse_facts(step["text"])
        if op == "new":
            return {"start": "empty"}
        if op == "arith":
            return arith_facts(step, before)
        if op in ("copy", "sorted_dump"):
            headers, _ = scan(before)
            tops = [p[:1] for p, _, _ in headers]
            split = any(runs(headers, t) > 1 for t in tops)
            out = {"has_inline": "yes" if re.search(r"=\s*\{", before) else "no",
                   "has_tables": "split" if split else "yes" if headers else "no"}
            first = before.lstrip(" \t\n")
            out["starts_with"] = "table" if first.startswith("[") else "key"
            if op == "copy":
                out["how"] = str(step.get("how"))
            return out
        return target_facts(step, before)
    except Exception as exc:
        return {"unclassified": type(exc).__name__}
