"""Classify the call about to be made from the step and the rendered text before it. No results are judged."""
import datetime
import re
import tomllib

TOKEN = re.compile(r'"[^"\n]*"|\'[^\'\n]*\'|[A-Za-z0-9_-]+')
HEADER = re.compile(r'^[ \t]*(\[\[?)([^\[\]]*)\]\]?[ \t]*(#.*)?$')
PAIR = re.compile(r'^[ \t]*((?:[A-Za-z0-9_-]+|"[^"\n]*"|\'[^\'\n]*\')'
                  r'(?:[ \t]*\.[ \t]*(?:[A-Za-z0-9_-]+|"[^"\n]*"|\'[^\'\n]*\'))*)[ \t]*=[ \t]*(.*)$')

SYNTAX = [
    ("aot-header-single-close", r'(?m)^[ \t]*\[\[[^\[\]\n]*\][ \t]*$'),
    ("tab-inside-bare-key", r'(?m)^[A-Za-z0-9_-]+\t+[A-Za-z0-9_-]+[ \t]*='),
    ("bare-carriage-return", r'\r(?!\n)'),
    ("long-escape-surrogate", r'\\U0000[dD][89a-fA-F]'),
    ("short-escape-non-hex", r'\\u(?![0-9a-fA-F]{4})'),
    ("special-float-other-spelling", r'(?i)=[ ]*[+-]?infinity|=[ ]*[+-]?(?-i:INF|NAN|Inf|NaN)'),
    ("zero-uppercase-exponent", r'=[ ]*[+-]?0E'),
    ("non-ascii-digit", r'(?m)=[ ]*[0-9+-][^\n"\'#]*[^\x00-\x7f]'),
    ("inline-closed-by-bracket", r'\{[^{}\[\]\n]*\]'),
    ("date-then-space-in-collection", r'\d{4}-\d\d-\d\d +[,\]}]'),
    ("indented-deep-headers", r'(?m)^[ ]+\[[^\[\].\n]+\.[^\[\].\n]+\.'),
]


def keys(raw):
    out = []
    for token in TOKEN.findall(raw):
        out.append(token[1:-1] if token[0] in "\"'" else token)
    return tuple(out)


def clean(raw):
    raw = re.sub(r'"[^"\n]*"|\'[^\'\n]*\'', "0", raw)
    return re.sub(r"#[^\n]*", "", raw)


def unfinished(raw):
    if raw.count('"""') % 2 or raw.count("'''") % 2:
        return True
    body = clean(raw)
    return body.count("[") + body.count("{") > body.count("]") + body.count("}")


def scan(text):
    """List headers and key/value pairs in document order."""
    entries, header = [], ()
    lines = text.replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        found = HEADER.match(line)
        if found:
            header = keys(found.group(2))
            kind = "aot" if found.group(1) == "[[" else "table"
            entries.append({"kind": kind, "path": header, "header": header, "spelled": found.group(2), "raw": ""})
            continue
        found = PAIR.match(line)
        if found:
            raw = found.group(2)
            while unfinished(raw) and i < len(lines):
                raw += "\n" + lines[i]
                i += 1
            entries.append({"kind": "pair", "path": header + keys(found.group(1)), "header": header,
                            "spelled": found.group(1), "raw": raw})
    return entries


def under(path, prefix):
    return path[:len(prefix)] == prefix


def names(path):
    return tuple(part for part in path if isinstance(part, str))


def node_at(data, path):
    for part in path:
        data = data[part]
    return data


def scalar(node):
    for kind, name in ((bool, "bool"), (int, "int"), (float, "float"), (str, "string"),
                       (datetime.datetime, "datetime"), (datetime.date, "date"), (datetime.time, "time")):
        if isinstance(node, kind):
            return name
    return "other"


def kind_of(path, data, entries):
    if not path:
        return "root"
    try:
        node = node_at(data, path)
    except Exception:
        return "missing"
    full = names(path)
    if isinstance(node, list):
        return "aot" if any(e["kind"] == "aot" and e["path"] == full for e in entries) else "array"
    if not isinstance(node, dict):
        return scalar(node)
    for e in entries:
        if e["kind"] == "pair" and under(full, e["path"]) and e["raw"][:1] in ("{", "["):
            tail = full[len(e["path"]):]
            if (tail and isinstance(path[-1], str)
                    and re.search(r"[{,\s]" + re.escape(tail[-1]) + r"[ \t]*\.", e["raw"])):
                return "inline-dotted"
            return "inline"
    if isinstance(path[-1], int):
        return "aot-element"
    marks = [i for i, e in enumerate(entries) if under(e["path"], full)]
    explicit = [i for i in marks if entries[i]["kind"] == "table" and entries[i]["path"] == full]
    implicit = [i for i in marks if entries[i]["kind"] != "pair" and len(entries[i]["path"]) > len(full)]
    dotted = [i for i in marks if entries[i]["kind"] == "pair" and len(entries[i]["header"]) < len(full)]
    if marks and marks[-1] - marks[0] + 1 != len(marks):
        return "out-of-order"
    if explicit and implicit and implicit[0] < explicit[0]:
        return "parent-after-child"
    if dotted and implicit:
        return "out-of-order"
    return "table" if explicit else "dotted" if dotted else "super"


def neighbours(full, entries):
    marks = [i for i, e in enumerate(entries) if under(e["path"], full)]
    if not marks:
        return "none", "none"
    head = entries[:marks[0]]
    before = "header" if any(e["kind"] != "pair" for e in head) else "pair" if head else "start"
    rest = entries[marks[-1] + 1:]
    if not rest:
        after = "end"
    elif rest[0]["kind"] != "pair":
        after = "header"
    else:
        after = "dotted-pair" if len(rest[0]["path"]) - len(rest[0]["header"]) > 1 else "pair"
    return before, after


def value_kind(value):
    if value is None:
        return "null"
    if isinstance(value, (bool, int, float, str)):
        return scalar(value)
    if isinstance(value, list):
        if not value:
            return "empty-list"
        return "list-of-dicts" if all(isinstance(v, dict) and "$" not in v for v in value) else "list"
    if "$" not in value:
        if not value:
            return "empty-dict"
        return "nested-dict" if any(isinstance(v, dict) for v in value.values()) else "dict"
    if value["$"] == "string":
        if value.get("multiline"):
            if value["raw"].startswith("\n"):
                return "multiline-leading-newline"
            return "multiline-carriage-return" if "\r" in value["raw"] else "multiline-string"
        return "literal-string" if value.get("literal") else "basic-string"
    return "tagged-" + str(value["$"])


def key_facts(node, key):
    """(state, member position)"""
    if key is None:
        return "no-key", "none"
    if isinstance(key, list):
        head = isinstance(node, dict) and key[0] in node
        return ("dotted-existing-head" if head else "dotted-new-head"), "none"
    if isinstance(key, dict):
        start, stop = key["slice"][0], key["slice"][1]
        from_end = (start is not None and start < 0) or (stop is not None and stop <= 0)
        return ("slice-from-end" if from_end else "slice"), "none"
    if isinstance(node, dict):
        order = list(node)
        if key not in node:
            return "missing", "none"
        at = order.index(key)
    elif isinstance(node, list) and isinstance(key, int):
        order = node
        at = key + len(node) if key < 0 else key
        if not 0 <= at < len(node):
            return "out-of-range", "none"
    else:
        return "not-a-container", "none"
    where = "only" if len(order) == 1 else "first" if at == 0 else "last" if at == len(order) - 1 else "middle"
    return ("negative-index" if isinstance(key, int) and key < 0 else "existing"), where


def array_layout(full, entries):
    for e in entries:
        if e["kind"] == "pair" and e["path"] == full and e["raw"].startswith("["):
            raw = e["raw"]
            if re.search(r"\n[ \t]*,", raw):
                return "comma-on-next-line"
            if "#" in raw:
                if re.search(r"[^\s,#\[][ \t]*,?[ \t]*#[^\n]*\n\s*\]", raw):
                    return "comment-after-last-value"
                return "commented"
            return "multi-line" if "\n" in raw else "single-line"
    return "none"


def feature(text):
    for name, pattern in SYNTAX:
        if re.search(pattern, text):
            return name
    entries = scan(text)
    heads = [e for e in entries if e["kind"] != "pair"]
    arrays = [e for e in heads if e["kind"] == "aot"]
    for i, e in enumerate(heads):
        for j in range(i):
            old = heads[j]
            split = any(not under(h["path"], old["path"]) for h in heads[j + 1:i])
            if old["kind"] == "aot" and e["kind"] == "aot" and old["path"] == e["path"]:
                if split:
                    return "aot-split-by-other-table"
                if old["spelled"] != e["spelled"]:
                    return "aot-header-respelled"
            if old["kind"] == "aot" and old["path"] != e["path"] and under(e["path"], old["path"]) and split:
                return "child-of-earlier-aot"
    if not arrays:
        paths = [e["path"] for e in heads]
        if len(paths) != len(set(paths)):
            return "repeated-table-header"
        pairs = [e["path"] for e in entries if e["kind"] == "pair"]
        if len(pairs) != len(set(pairs)):
            return "repeated-key-in-table" if heads else "repeated-key-at-root"
    for e in heads:
        if kind_of(e["path"][:1], tomllib.loads(text.replace("\r\n", "\n")), entries) in (
                "out-of-order", "parent-after-child"):
            return "out-of-order-table"
    if any(e["kind"] == "pair" and len(e["path"]) - len(e["header"]) > 1 for e in entries):
        return "dotted-key"
    if any(e["raw"].startswith("{") for e in entries):
        return "inline-table"
    if any(e["raw"].startswith("[") and "#" in e["raw"] for e in entries):
        return "commented-array"
    return "aot" if arrays else "tables" if heads else "pairs"


def attempt(out, name, fn):
    try:
        out[name] = str(fn())
    except Exception:
        out[name] = "unknown"


def facts(step, before):
    out = {}
    try:
        op = step.get("op")
        if op == "parse":
            attempt(out, "feature", lambda: feature(step["text"]))
            return out
        try:
            data = tomllib.loads(before.replace("\r\n", "\n"))
        except Exception:
            data = {}
        try:
            entries = scan(before)
        except Exception:
            entries = []
        path = step.get("path", [])
        key = step.get("key")
        heads = [e for e in entries if e["kind"] != "pair"]
        out["ending"] = "empty" if not before else "newline" if before.endswith("\n") else "no-newline"
        out["headers"] = "none" if not heads else "one" if len(heads) == 1 else "many"
        out["inline"] = "yes" if any(e["raw"].startswith("{") for e in entries) else "no"
        last = entries[-1] if entries else None
        out["last_entry"] = ("none" if last is None else "header" if last["kind"] != "pair" else
                             "dotted-pair" if len(last["path"]) - len(last["header"]) > 1 else "pair")
        if "how" in step:
            out["how"] = str(step["how"])
        if "path" not in step:
            return out
        attempt(out, "container", lambda: kind_of(path, data, entries))
        attempt(out, "parent", lambda: kind_of(path[:-1], data, entries) if path else "none")
        attempt(out, "after_container", lambda: neighbours(names(path), entries)[1])
        attempt(out, "layout", lambda: array_layout(names(path), entries))
        attempt(out, "indented", lambda: "yes" if re.search(r"(?m)^[ ]+\[", before) else "no")

        def size():
            count = len(node_at(data, path))
            return "empty" if count == 0 else "one" if count == 1 else "many"
        attempt(out, "size", size)
        if "key" in step:
            attempt(out, "key_state", lambda: key_facts(node_at(data, path), key)[0])
            attempt(out, "member", lambda: key_facts(node_at(data, path), key)[1])
            if isinstance(key, (str, int)):
                target = list(path) + [key]
                attempt(out, "old_kind", lambda: kind_of(target, data, entries))
                attempt(out, "before_target", lambda: neighbours(names(target), entries)[0])
                attempt(out, "after_target", lambda: neighbours(names(target), entries)[1])
        if "value" in step:
            attempt(out, "value_kind", lambda: value_kind(step["value"]))
        if "values" in step:
            attempt(out, "value_kind", lambda: value_kind(step["values"][0]) if step["values"] else "nothing")
            options = step.get("options", {})
            out["comment_option"] = "yes" if options.get("comment") else "no"
        if "index" in step:
            attempt(out, "position", lambda: "end" if step["index"] >= len(node_at(data, path)) else
                    "negative" if step["index"] < 0 else "front" if step["index"] == 0 else "inside")
        if "arg" in step:
            out["arg"] = str(step["arg"]).lower() if isinstance(step["arg"], bool) else type(step["arg"]).__name__
        if op == "arith":
            out["operator"] = str(step.get("operator"))
            out["reflected"] = "yes" if step.get("reflected") else "no"
            operand = step.get("operand")
            if isinstance(operand, str):
                out["operand"] = "string-with-escape" if "\\" in operand or '"' in operand else "string"
            elif isinstance(operand, dict):
                out["operand"] = "timedelta" if "timedelta" in operand else "tagged"
            else:
                out["operand"] = "none" if operand is None else scalar(operand)
    except Exception:
        out["classified"] = "partly"
    return out
