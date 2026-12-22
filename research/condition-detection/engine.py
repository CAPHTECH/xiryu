"""Apply one case to TOML Kit and to plain Python containers and list their disagreements.

The oracle uses only dict/list semantics and the standard library tomllib. It knows no later fix.
"""
import copy
import datetime as dt
import math
import operator
import pickle
import signal
import sys
import tomllib

import tomlkit
from tomlkit.exceptions import TOMLKitError
from tomlkit.items import AoT, Array, Item

KINDS = ("outcome", "error_type", "value", "view", "text", "reparse", "layout", "comment", "result")
if sys.version_info < (3, 15):
    raise SystemExit("tomllib reads TOML 1.1 only from Python 3.15")

OPS = ("parse new set delete pop setdefault update add append_key clear append insert extend remove_value "
       "reverse comment indent multiline add_line copy sorted_dump arith get").split()
BINARY = {"+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.truediv,
          "//": operator.floordiv, "%": operator.mod, "**": operator.pow, "&": operator.and_,
          "|": operator.or_, "^": operator.xor, "<<": operator.lshift, ">>": operator.rshift}
UNARY = {"neg": operator.neg, "abs": abs, "round": round, "invert": operator.invert}


class Present(Exception):
    """The plain model refuses an add of an existing key."""


class Hang(BaseException):
    pass


def alarm(*_):
    raise Hang


# ---- values: plain() and real() build the two sides separately, real() inside the checked call
class Malformed(BaseException):
    """The case does not fit this driver. Not a library result."""


def rfc(raw):
    return tomllib.loads("v = " + raw)["v"]


def dotted(key):
    return (tomlkit.key(key), key) if isinstance(key, list) else (key, [key])


def plain_put(target, parts, value):
    for part in parts[:-1]:
        target = target.setdefault(part, {})
        if not isinstance(target, dict):
            raise Present
    if parts[-1] in target:
        raise Present
    target[parts[-1]] = value


def tag(spec):
    kind = spec.get("$") if isinstance(spec, dict) else None
    known = "table inline aot array value string py comment nl".split()
    if kind is not None and kind not in known:
        raise Malformed(f"unknown value kind {kind}")
    return kind


def plain(spec):
    if isinstance(spec, list):
        return [plain(x) for x in spec]
    kind = tag(spec)
    if spec is None:
        raise ValueError("null is not a TOML value")
    if kind is None:
        return {k: plain(v) for k, v in spec.items()} if isinstance(spec, dict) else spec
    if kind in ("table", "inline"):
        out = {}
        for key, value in spec["items"]:
            if key is not None:
                plain_put(out, key if isinstance(key, list) else [key], plain(value))
        return out
    if kind == "aot":
        return [plain(x) for x in spec["items"]]
    if kind == "string":
        return spec["raw"]
    if kind in ("comment", "nl"):
        raise Malformed("comments and blank lines need add with a null key")
    return rfc(spec["raw"])


def real(spec):
    if isinstance(spec, list):
        return [real(x) for x in spec]
    kind = tag(spec)
    if kind is None:
        return {k: real(v) for k, v in spec.items()} if isinstance(spec, dict) else spec
    if kind in ("table", "inline"):
        out = tomlkit.table(spec.get("super")) if kind == "table" else tomlkit.inline_table()
        for key, value in spec["items"]:
            if key is None:
                out.add(real(value))
            else:
                out.add(dotted(key)[0], real(value))
        return out
    if kind == "aot":
        out = tomlkit.aot()
        for entry in spec["items"]:
            out.append(real(entry))
        return out
    if kind == "string":
        return tomlkit.string(spec["raw"], **{k: spec[k] for k in ("literal", "multiline") if k in spec})
    if kind == "py":  # a plain Python date, time, datetime or float given in TOML notation
        return rfc(spec["raw"])
    if kind == "comment":
        return tomlkit.comment(spec["text"])
    if kind == "nl":
        return tomlkit.nl()
    return (tomlkit.array if kind == "array" else tomlkit.value)(spec["raw"])


# ---- comparison
def same(a, b, crlf=True):
    """Typed structural equality on plain values. By default CRLF in strings is normalized as tomllib does."""
    if isinstance(a, dict) or isinstance(b, dict):
        return (isinstance(a, dict) and isinstance(b, dict) and set(a) == set(b)
                and all(same(a[k], b[k], crlf) for k in a))
    if isinstance(a, list) or isinstance(b, list):
        return (isinstance(a, list) and isinstance(b, list) and len(a) == len(b)
                and all(same(x, y, crlf) for x, y in zip(a, b)))
    if isinstance(a, str) and isinstance(b, str):
        return a == b or crlf and a.replace("\r\n", "\n") == b.replace("\r\n", "\n")
    if a is None or isinstance(a, dt.timedelta):
        return type(a) is type(b) and a == b
    for kind in (bool, int, float, dt.datetime, dt.date, dt.time):
        if isinstance(a, kind) or isinstance(b, kind):
            if not (isinstance(a, kind) and isinstance(b, kind)):
                return False
            if kind is float:
                return (math.isnan(a) and math.isnan(b)) or (a == b and math.copysign(1, a) == math.copysign(1, b))
            if kind in (dt.datetime, dt.time):
                return a == b and a.utcoffset() == b.utcoffset()
            return a == b
    return False


def view(node):
    """Read a container through its public mapping or sequence methods only."""
    if hasattr(node, "keys"):
        keys = list(node)
        if len(keys) != len(set(keys)) or len(keys) != len(node) or keys != list(node.keys()):
            raise ValueError("inconsistent keys")
        out = {}
        for key, value in node.items():
            if key not in node or node.get(key) is None:
                raise ValueError(f"unreachable key {key}")
            out[str(key)] = view(node[key])
            inner = node[key]
            if hasattr(value, "keys") or isinstance(value, list):  # shallow, the recursion covers the rest
                agree = hasattr(value, "keys") == hasattr(inner, "keys") and len(value) == len(inner)
                agree = agree and (not hasattr(value, "keys") or list(value) == list(inner))
            else:
                agree = same(plainify(value), out[str(key)])
            if not agree:
                raise ValueError(f"items() differs at {key}")
        if set(out) != set(map(str, keys)):
            raise ValueError("items() keys differ")
        return out
    if isinstance(node, list):
        items = list(node)
        if len(items) != len(node):
            raise ValueError("inconsistent length")
        return [view(node[i]) for i in range(len(items))]
    return node.unwrap() if isinstance(node, Item) else node


def comments(text):
    """Comment texts outside strings."""
    out, i, quote = [], 0, None
    while i < len(text):
        if quote:
            if quote[0] == '"' and text[i] == "\\":
                i += 2
                continue
            if text.startswith(quote, i):
                i += len(quote)
                while len(quote) == 3 and i < len(text) and text[i] == quote[0]:
                    i += 1
                quote = None
                continue
            i += 1
        elif text[i] in "\"'":
            quote = text[i] * 3 if text.startswith(text[i] * 3, i) else text[i]
            i += len(quote)
        elif text[i] == "#":
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            out.append(text[i:end].strip())
            i = end
        else:
            i += 1
    return out


def missing(before, after):
    rest = list(after)
    for entry in before:
        if entry not in rest:
            return True
        rest.remove(entry)
    return False


# ---- execution
def walk(node, path):
    for part in path:
        node = node[part]
    return node


def attempt(fn):
    try:
        return fn()
    except Exception:
        return None


def index(key):
    return slice(*key["slice"]) if isinstance(key, dict) else key


class Session:
    def __init__(self):
        self.doc, self.plain = tomlkit.document(), {}
        self.kept = None
        self.text = ""

    def mutate(self, step):
        """Return (action on tomlkit, action on the plain model, only adds data)."""
        op = step["op"]
        path = step.get("path", [])
        key = index(step["key"]) if "key" in step and not isinstance(step["key"], list) else step.get("key")
        doc, model = lambda: walk(self.doc, path), lambda: walk(self.plain, path)
        value = step.get("value")
        if op == "set":
            fresh = isinstance(key, str) and attempt(lambda: key not in model())
            return (lambda: operator.setitem(doc(), key, real(value)),
                    lambda: operator.setitem(model(), key, plain(value)), fresh)
        if op == "delete":
            return lambda: operator.delitem(doc(), key), lambda: operator.delitem(model(), key), False
        if op == "pop":
            args = ([key] if "key" in step else []) + ([step["default"]] if "default" in step else [])
            return lambda: doc().pop(*args), lambda: model().pop(*args), False
        if op == "get":
            def read(node):
                return node.get(key, step["default"]) if "default" in step else node[key]
            return lambda: read(doc()), lambda: read(model()), True
        if op == "setdefault":
            return lambda: doc().setdefault(key, real(value)), lambda: model().setdefault(key, plain(value)), True
        if op == "update":
            fresh = attempt(lambda: not set(plain(value)) & set(model()))
            return lambda: doc().update(real(value)), lambda: model().update(plain(value)), fresh
        if op in ("add", "append_key"):
            if step.get("key") is None:
                if tag(value) not in ("comment", "nl"):
                    raise Malformed("a null key needs a comment or blank line")
                return lambda: doc().add(real(value)), model, True
            method = "add" if op == "add" else "append"
            return (lambda: getattr(doc(), method)(dotted(step["key"])[0], real(value)),
                    lambda: plain_put(model(), dotted(step["key"])[1], plain(value)), True)
        if op == "clear":
            return lambda: doc().clear(), lambda: model().clear(), False
        if op in ("append", "extend"):
            return (lambda: getattr(doc(), op)(real(value)), lambda: getattr(model(), op)(plain(value)), True)
        if op == "insert":
            return (lambda: doc().insert(step["index"], real(value)),
                    lambda: model().insert(step["index"], plain(value)), True)
        if op == "remove_value":
            return lambda: doc().remove(plain(value)), lambda: model().remove(plain(value)), False
        if op == "reverse":
            return lambda: doc().reverse(), lambda: model().reverse(), True
        if op in ("comment", "indent", "multiline", "add_line"):
            target = attempt(doc)
            if target is not None and not hasattr(target, op):
                raise Malformed(f"the target has no {op}()")
            if op == "add_line":
                values = step["values"]
                return (lambda: doc().add_line(*map(real, values), **step.get("options", {})),
                        lambda: model().extend(map(plain, values)), True)
            return lambda: getattr(doc(), op)(step["arg"]), model, op != "comment"
        raise Malformed(f"unknown op {op}")

    def arith(self, step):
        def run(root):
            value = walk(root, step["path"])
            if step["operator"] in UNARY:
                return UNARY[step["operator"]](value)
            operand = step["operand"]
            if isinstance(operand, dict):
                operand = dt.timedelta(**operand["timedelta"]) if "timedelta" in operand else plain(operand)
            pair = (operand, value) if step.get("reflected") else (value, operand)
            return BINARY[step["operator"]](*pair)
        return lambda: run(self.doc), lambda: run(self.plain)

    def step(self, step):
        """Execute one step. Return the sorted disagreement kinds and a short explanation for each."""
        found = {}
        op = step["op"]
        before_text = self.text
        relaxed = False
        if op == "parse":
            source = step["text"]
            plain_do, real_do = lambda: tomllib.loads(source.replace("\r\n", "\n")), lambda: tomlkit.parse(source)
            adds = False
        elif op == "new":
            plain_do, real_do, adds = dict, tomlkit.document, False
        elif op == "copy":
            how = step["how"]
            fn = {"copy": copy.copy, "method": lambda d: d.copy(), "deepcopy": copy.deepcopy,
                  "pickle": lambda d: pickle.loads(pickle.dumps(d))}[how]
            real_do, plain_do, adds = lambda: fn(self.doc), lambda: self.plain, True
        elif op == "sorted_dump":
            real_do = lambda: tomllib.loads(tomlkit.dumps(self.doc, sort_keys=True).replace("\r\n", "\n"))
            plain_do, adds = lambda: self.plain, True
        elif op == "arith":
            (real_do, plain_do), adds = self.arith(step), True
        else:
            real_do, plain_do, adds = self.mutate(step)
            if op in ("append", "insert", "extend", "set"):
                try:  # an array of tables may refuse values that are not tables
                    items = step["value"] if op == "extend" else [step["value"]]
                    relaxed = (isinstance(walk(self.doc, step.get("path", [])), AoT)
                               and not all(isinstance(plain(x), dict) for x in items))
                except (KeyError, IndexError, TypeError, ValueError):
                    pass
        saved = copy.deepcopy(self.plain)
        plain_error = real_error = plain_result = real_result = None
        try:
            plain_result = plain_do()
        except Exception as exc:
            plain_error = exc
            self.plain = saved
        try:
            real_result = real_do()
        except Hang:
            raise
        except Exception as exc:
            real_error = exc
        if op == "parse" and real_error is None and plain_error is None or op == "new":
            self.plain, self.doc, self.kept = plain_result, real_result, None
        elif op == "copy" and real_error is None:
            self.kept = (self.doc, copy.deepcopy(self.plain), before_text) if step["how"] in ("deepcopy", "pickle") else None
            self.doc = real_result
        elif op == "parse":
            self.doc, self.plain = tomlkit.document(), {}

        if (plain_error is None) != (real_error is None):
            merged = isinstance(plain_error, Present) and real_error is None
            refused = relaxed and plain_error is None and isinstance(real_error, (TOMLKitError, ValueError, TypeError))
            if merged:  # adding to an existing table may merge. Accept only a lossless superset.
                now = self.doc.unwrap()
                target, parts = walk(now, step.get("path", [])), dotted(step["key"])[1]
                if contains(now, saved) and arrived(walk(target, parts), plain(step["value"])):
                    self.plain = now
                else:
                    found["outcome"] = "add over an existing key succeeded but lost data"
            elif refused:
                now = self.doc.unwrap()  # extend may stop part way, as list.extend does with a failing iterator
                self.plain = now if op == "extend" and contains(now, saved) else saved
            else:
                found["outcome"] = f"tomlkit {describe(real_error)}, plain {describe(plain_error)}"
                self.plain = saved
        elif real_error is not None:
            wanted = ((TOMLKitError, ValueError, KeyError) if isinstance(plain_error, Present) else
                      ValueError if isinstance(plain_error, ValueError) else type(plain_error))
            if not isinstance(real_error, wanted):
                found["error_type"] = f"tomlkit {describe(real_error)}, plain {describe(plain_error)}"
        elif real_error is None and op in ("get", "pop", "setdefault", "arith", "sorted_dump"):
            got = plainify(real_result)
            if not same(got, plain_result):
                found["result"] = f"{got!r} != {plain_result!r}"
            elif op == "arith" and isinstance(real_result, Item):
                try:
                    agree = same(rfc(real_result.as_string()), plain_result)
                except ValueError:
                    agree = False
                if not agree:
                    found["result"] = f"rendered as {real_result.as_string()!r}"
        partial = relaxed and op == "extend" and plain_error is None
        self.observe(found, before_text, real_error is not None and not partial, adds, step)
        return found

    def observe(self, found, before_text, failed, adds, step):
        def check(kind, fn):
            try:
                message = fn()
            except Exception as exc:
                message = describe(exc)
            if message and kind not in found:
                found[kind] = message

        def value():
            got = self.doc.unwrap()
            return None if same(got, self.plain) else f"unwrap() {got!r} != {self.plain!r}"

        def access():
            got = view(self.doc)
            return None if same(got, self.plain) else f"items {got!r} != {self.plain!r}"

        def text():
            self.text = self.doc.as_string()
            got = tomllib.loads(self.text.replace("\r\n", "\n"))
            return None if same(got, self.plain, crlf=False) else f"rendered {self.text!r} means {got!r}, expected {self.plain!r}"

        def reparse():
            got = tomlkit.parse(self.text).unwrap()
            return None if same(got, self.plain) else f"reparsed {got!r} != {self.plain!r}"

        def layout():
            if step["op"] == "parse":
                if not failed and self.text != step["text"]:
                    return f"{self.text!r} != {step['text']!r}"
            elif (failed or step["op"] in ("copy", "get", "sorted_dump", "arith")) and self.text != before_text:
                return f"text changed by a non-mutating or failed call: {before_text!r} -> {self.text!r}"
            if self.kept:
                doc, plain, old = self.kept
                if doc.as_string() != old or not same(doc.unwrap(), plain):
                    return "the original changed after editing its copy"

        def comment():
            if adds and step["op"] != "parse" and missing(comments(before_text), comments(self.text)):
                return f"comment lost: {before_text!r} -> {self.text!r}"
            if step["op"] == "comment" and not failed and not any(step["arg"].strip() in c for c in comments(self.text)):
                return f"requested comment absent: {self.text!r}"

        check("value", value)
        check("view", access)
        check("text", text)
        check("reparse", reparse)
        check("layout", layout)
        check("comment", comment)


def contains(new, old):
    if isinstance(old, dict):
        return isinstance(new, dict) and all(k in new and contains(new[k], v) for k, v in old.items())
    if isinstance(old, list):
        return isinstance(new, list) and len(new) >= len(old) and all(map(contains, new, old))
    return same(new, old)


def arrived(now, new):
    if isinstance(new, dict):
        return isinstance(now, dict) and all(k in now and arrived(now[k], v) for k, v in new.items())
    if isinstance(new, list):
        return isinstance(now, list) and all(any(arrived(x, v) for x in now) for v in new)
    return same(now, new)


def plainify(value):
    if isinstance(value, Item) or hasattr(value, "unwrap"):
        return value.unwrap()
    if isinstance(value, list):
        return [plainify(v) for v in value]
    return value


def describe(exc):
    if exc is None:
        return "succeeded"
    if isinstance(exc, Present):
        return "refused an existing key"
    return f"raised {type(exc).__name__}: {str(exc)[:160]}"


def guarded(session, step, seconds=2):
    signal.signal(signal.SIGALRM, alarm)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        return session.step(step)
    except Hang:
        return {"outcome": f"no result within {seconds} s"}
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def run_case(case):
    """Direct run without xiryu. Stop at the first disagreement as conformance does."""
    session = Session()
    for number, step in enumerate(case["steps"], 1):
        try:
            found = guarded(session, step)
        except (Malformed, Exception) as exc:  # the case itself does not fit this driver
            return dict(invalid=f"step {number}: {describe(exc)}")
        if found:
            return dict(step=number, kinds=sorted(found), detail=found)
    return dict(step=None, kinds=[])
