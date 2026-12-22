"""Classify the execution condition of one step from the step and the document text just before it.

Only the input situation is classified. Nothing here says whether a call should succeed or what it returns.
"""
import datetime as dt
import re
import tomllib

PART = r"(?:[A-Za-z0-9_-]+|\"[^\"\n]*\"|'[^'\n]*')"
KEYLINE = re.compile(r"^[ \t]*(" + PART + r"(?:[ \t]*\.[ \t]*" + PART + r")*)[ \t]*=[ \t]*(.*)$")
HEADER = re.compile(r"^([ \t]*)(\[\[?)([^\[\]\n]*)(\]*)")


def split_key(raw):
    found = re.findall(r"\"([^\"]*)\"|'([^']*)'|([^.\s\"']+)", raw)
    return tuple(a or b or c for a, b, c in found)


def scan(text):
    """Headers and key lines in order. Lines inside multi-line values may be misread; that is accepted."""
    headers, keys, section = [], [], ()
    for line in text.replace("\r\n", "\n").split("\n"):
        m = KEYLINE.match(line)
        if m:
            keys.append((section, split_key(m.group(1)), m.group(2)))
            continue
        m = HEADER.match(line)
        if m:
            section = split_key(m.group(3))
            headers.append({"indent": m.group(1), "aot": m.group(2) == "[[", "parts": section,
                            "raw": m.group(3), "close": m.group(4)})
    return headers, keys


def runs(flags):
    count, last = 0, False
    for flag in flags:
        if flag and not last:
            count += 1
        last = flag
    return count


def starts(parts, prefix):
    return parts[:len(prefix)] == prefix


def walk(data, path):
    node = data
    for part in path:
        node = node[part]
    return node


def scalar(node):
    if isinstance(node, bool):
        return "bool"
    if isinstance(node, int):
        return "int"
    if isinstance(node, float):
        return "float"
    if isinstance(node, str):
        return "string"
    if isinstance(node, dt.datetime):
        return "datetime"
    if isinstance(node, dt.date):
        return "date"
    if isinstance(node, dt.time):
        return "time"
    return "other"


def classify(text, data, path):
    """How the node at path is written in the document."""
    if data is None:
        return "unreadable-document"
    if not path:
        return "root"
    try:
        node = walk(data, path)
    except Exception:
        return "missing"
    names = tuple(p for p in path if isinstance(p, str))
    headers, keys = scan(text)
    if isinstance(node, list):
        return "aot" if any(h["aot"] and h["parts"] == names for h in headers) else "array"
    if not isinstance(node, dict):
        return scalar(node)
    for section, parts, _ in keys:
        full = section + parts
        if full == names:
            return "inline"
        if len(full) < len(names) and starts(names, full):
            return "inside-inline"
    exact = [i for i, h in enumerate(headers) if h["parts"] == names]
    longer = [i for i, h in enumerate(headers) if len(h["parts"]) > len(names) and starts(h["parts"], names)]
    if exact and headers[exact[0]]["aot"]:
        return "aot-element"
    if exact and longer and longer[0] < exact[0]:
        return "parent-after-child"
    if runs([starts(h["parts"], names) for h in headers]) > 1:
        return "out-of-order"
    if exact:
        return "table-indented" if headers[exact[0]]["indent"] else "table"
    for section, parts, _ in keys:
        full = section + parts
        if len(section) < len(names) < len(full) and starts(full, names):
            return "dotted-in-table" if section else "dotted"
    return "implicit" if longer else "other"


def value_kind(value):
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "dict-list" if value and all(isinstance(v, dict) and "$" not in v for v in value) else "list"
    if isinstance(value, dict):
        kind = value.get("$")
        if kind is None:
            return "dict"
        if kind == "string":
            raw = value.get("raw", "")
            if value.get("multiline"):
                if raw.startswith("\n"):
                    return "multiline-leading-newline"
                if "\r" in raw.replace("\r\n", ""):
                    return "multiline-bare-cr"
                return "multiline-string"
            return "string"
        return str(kind)
    return "other"


def key_shape(step):
    if "key" not in step:
        return "absent"
    key = step["key"]
    if isinstance(key, list):
        return "dotted" if len(key) > 1 else "dotted-single"
    if isinstance(key, dict):
        parts = key.get("slice", [])
        return "slice-negative" if any(isinstance(p, int) and p < 0 for p in parts) else "slice"
    if key is None:
        return "none"
    if isinstance(key, int):
        return "index"
    return "plain"


def place(index, size):
    if size == 1:
        return "only"
    if index <= 0:
        return "first"
    return "last" if index >= size - 1 else "middle"


def array_style(text, path):
    names = [p for p in path if isinstance(p, str)]
    if not names:
        return "none"
    m = re.search(r"(?m)^[ \t]*(?:[^\n=]*\.)?" + re.escape(names[-1]) + r"[ \t]*=[ \t]*\[", text)
    if not m:
        return "none"
    body = text[m.end():]
    if re.match(r"[^\]]*#[^\n]*\n\s*,", body):
        return "comment-before-comma"
    if re.match(r"[^\]]*[^,\s\]]\s*\n[ \t]*#[^\n]*\n\s*\]", body):
        return "comment-line-after-uncommaed-last"
    head = body.split("]", 1)[0]
    if "#" in head:
        return "commented"
    return "multi-line" if "\n" in head else "single-line"


def eof(text):
    if not text:
        return "empty"
    return "newline" if text.endswith("\n") else "no-newline"


def number_shape(text):
    best = "none"
    for m in re.finditer(r"=[ \t]*([+-]?[^\s#,\]\}\"'\[\{]+)", text):
        token = m.group(1)
        if not token.isascii():
            return "non-ascii-digit"
        if re.fullmatch(r"[+-][A-Za-z]+", token):
            best = "signed-word"
        elif best == "none" and token[0] in "+-0123456789":
            best = "plain"
    return best


def escape_shape(text):
    if re.search(r"\\U0000[dD][89a-fA-F]", text):
        return "long-surrogate"
    if re.search(r"\\u(?![0-9A-Fa-f]{4})", text):
        return "short-non-hex"
    if re.search(r"\\[ \t]*\r[^\n]", text):
        return "continuation-bare-cr"
    return "other" if "\\" in text else "none"


def header_order(headers):
    """Where repeated or related headers stand relative to each other."""
    names = [h["parts"] for h in headers]
    if any(h["aot"] and h["close"] != "]]" for h in headers):
        return "aot-unclosed"
    aots = {h["parts"] for h in headers if h["aot"]}
    for aot in sorted(aots):
        same = [h["parts"] == aot for h in headers if h["aot"] or h["parts"] == aot or not starts(h["parts"], aot)]
        if runs(same) > 1 and len(aot) > 1 and runs([starts(n, aot[:1]) for n in names]) > 1:
            return "dotted-aot-interrupted"
        if runs(same) > 1 and not any(len(h["parts"]) > len(aot) and starts(h["parts"], aot) for h in headers):
            return "aot-interrupted"
        if runs([starts(n, aot) for n in names]) > 1:
            return "aot-child-after-gap"
        if len({h["raw"] for h in headers if h["parts"] == aot}) > 1:
            return "aot-respelled"
        if any(len(n) > len(aot) + 1 and starts(n, aot) and n[len(aot)] == aot[-1] for n in names):
            return "aot-child-same-name"
    plain = [h["parts"] for h in headers if not h["aot"]]
    if len(set(plain)) < len(plain) and not aots:
        return "table-repeated"
    for name in plain:
        if runs([starts(n, name) for n in names]) > 1:
            return "table-child-after-gap"
    if any(len(n) > 1 and runs([starts(m, n[:1]) for m in names]) > 1 for n in names):
        return "implicit-interrupted"
    for a, b in zip(headers, headers[1:]):
        if a["indent"] and b["indent"] and len(a["parts"]) > 2 and a["parts"][:-1] == b["parts"][:-1]:
            return "indented-deep-siblings"
    return "in-order" if headers else "none"


def parse_facts(text):
    headers, keys = scan(text)
    out = {"headers": header_order(headers), "number": number_shape(text), "escape": escape_shape(text)}
    lone = re.search(r"\r(?!\n)", text)
    out["newline"] = "bare-cr" if lone else "crlf" if "\r\n" in text else "lf"
    out["bare_key"] = "inner-tab" if re.search(r"(?m)^[ \t]*[\w-]+\t+[\w-]+[ \t]*=", text) else "ordinary"
    if re.search(r"\[[^\]\n]*\{[^}\]\n]*\]", text):
        out["array_item"] = "inline-table-unclosed"
    elif re.search(r"=[ \t]*\[[^\]\n]*\{", text):
        out["array_item"] = "inline-table"
    else:
        out["array_item"] = "other"
    out["date_then"] = ("space-in-container" if re.search(r"\d{4}-\d\d-\d\d[ \t]+[,\]\}]", text) else
                        "other" if re.search(r"\d{4}-\d\d-\d\d", text) else "none")
    seen, repeated = set(), "no"
    if len({h["parts"] for h in headers}) == len(headers):
        for section, parts, _ in keys:
            if (section, parts) in seen:
                repeated = "in-table" if section else "at-root"
            seen.add((section, parts))
    out["repeated_key"] = repeated
    count = len(headers)
    out["header_count"] = "none" if not count else "few" if count < 50 else "many"
    return out


def edit_facts(step, text, data):
    path = step.get("path", [])
    out = {"container": classify(text, data, path), "key_shape": key_shape(step), "eof": eof(text)}
    out["holder"] = classify(text, data, path[:-1]) if path else "none"
    try:
        node = walk(data, path)
    except Exception:
        node = None
    key = step.get("key")
    state, position, target, following = "none", "none", "none", "none"
    if isinstance(node, dict) and isinstance(key, (str, list)):
        first = key[0] if isinstance(key, list) else key
        order = list(node)
        state = "existing" if first in node else "missing"
        if first in node:
            at = order.index(first)
            position = place(at, len(order))
            target = classify(text, data, list(path) + [first])
            if at + 1 < len(order):
                following = classify(text, data, list(path) + [order[at + 1]])
    elif isinstance(node, list):
        at = step.get("index", key)
        if isinstance(at, int) and not isinstance(at, bool):
            at = at + len(node) if at < 0 else at
            state = "existing" if 0 <= at < len(node) else "missing"
            position = place(at, len(node)) if state == "existing" else "end"
        out["array_style"] = array_style(text, path)
        out["size"] = "empty" if not node else "one" if len(node) == 1 else "several"
    if isinstance(node, dict):
        out["size"] = "empty" if not node else "one" if len(node) == 1 else "several"
    out.update(key_state=state, position=position, target=target, next=following)
    if "value" in step:
        out["value"] = value_kind(step["value"])
    if "arg" in step:
        arg = step["arg"]
        out["arg"] = ("multi-line" if "\n" in arg else "one-line") if isinstance(arg, str) else str(arg).lower()
    if "values" in step:
        options = step.get("options", {})
        out["value"] = "none" if not step["values"] else value_kind(step["values"][0])
        out["line_comment"] = "yes" if options.get("comment") else "no"
    return out


def whole_facts(step, text):
    """Conditions of calls that take or return the whole document."""
    counts = [body.count("=") for body in re.findall(r"\{([^{}]*)\}", text)]
    gaps = re.findall(r"(?m)^([^\n]*)\n[ \t]*\[", text)
    return {"how": str(step.get("how", "none")),
            "inline_tables": "none" if not counts else "multi-key" if max(counts) > 1 else "one-key",
            "header_gap": "none" if not gaps else "tight" if any(g.strip() for g in gaps) else "blank-line",
            "eof": eof(text)}


def arith_facts(step, text, data):
    path = step.get("path", [])
    operand = step.get("operand")
    if isinstance(operand, dict):
        kind = "timedelta" if "timedelta" in operand else value_kind(operand)
    elif isinstance(operand, str):
        kind = "string-with-backslash" if "\\" in operand else "string"
    elif operand is None:
        kind = "none"
    else:
        kind = scalar(operand)
    return {"target": classify(text, data, path), "operator": str(step.get("operator")), "operand": kind,
            "reflected": "yes" if step.get("reflected") else "no",
            "header_gap": whole_facts(step, text)["header_gap"]}


def facts(step, before):
    try:
        text = before if isinstance(before, str) else ""
        op = step.get("op")
        if op == "parse":
            return parse_facts(step.get("text", ""))
        if op == "new":
            return {"start": "empty-document"}
        if op in ("copy", "sorted_dump"):
            return whole_facts(step, text)
        try:
            data = tomllib.loads(text.replace("\r\n", "\n"))
        except Exception:
            data = None
        if op == "arith":
            return arith_facts(step, text, data)
        return edit_facts(step, text, data)
    except Exception as exc:
        return {"facts_error": type(exc).__name__}
