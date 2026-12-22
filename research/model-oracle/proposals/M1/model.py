"""Plain Python reading of the documented behaviour of the pydash functions used in cases.py."""
import copy
import inspect
import re
import statistics
import unicodedata
from decimal import ROUND_CEILING, Decimal
from urllib.parse import urlencode

UNSET = object()


# --- helpers (not pydash functions) ---

def _call(func, *args):
    """Pass only as many positional arguments as func accepts."""
    params = inspect.signature(func).parameters.values()
    if any(p.kind is p.VAR_POSITIONAL for p in params):
        return func(*args)
    count = sum(p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) for p in params)
    return func(*args[:count])


def _pick(func, item):
    """Value of a property-name or callable iteratee for item."""
    return item[func] if isinstance(func, str) else item if func is None else func(item)


def _path(path):
    """'a.b[2].c' -> ['a', 'b', 2, 'c']"""
    if not isinstance(path, str):
        return list(path) if isinstance(path, list) else [path]
    return [int(i) if i else k for i, k in re.findall(r"\[(\d+)\]|([^.\[\]]+)", path)]


def _step(obj, key):
    """obj[key], or KeyError when it does not exist."""
    if isinstance(obj, dict) and key in obj:
        return obj[key]
    if isinstance(obj, list) and isinstance(key, int) and key < len(obj):
        return obj[key]
    raise KeyError(key)


# --- objects ---

def merge(obj, *sources):
    for source in sources:
        for key, value in copy.deepcopy(source).items():
            if isinstance(obj.get(key), dict) and isinstance(value, dict):
                merge(obj[key], value)
            else:
                obj[key] = value
    return obj


def merge_with(obj, *sources, **kwargs):
    *sources, customizer = [*sources, *kwargs.values()]
    for source in sources:
        for key, value in copy.deepcopy(source).items():
            custom = _call(customizer, obj.get(key), value, key, obj, source)
            if custom is not None:
                obj[key] = custom
            elif isinstance(obj.get(key), dict) and isinstance(value, dict):
                merge_with(obj[key], value, customizer)
            else:
                obj[key] = value
    return obj


def defaults_deep(obj, *sources):
    for source in sources:
        for key, value in copy.deepcopy(source).items():
            if key not in obj:
                obj[key] = value
            elif isinstance(obj[key], dict) and isinstance(value, dict):
                defaults_deep(obj[key], value)
    return obj


def set_(obj, path, value):
    keys, here = _path(path), obj
    for n, key in enumerate(keys):
        last = n == len(keys) - 1
        if isinstance(here, list):
            here.extend([None] * (key + 1 - len(here)))
        missing = here[key] is None if isinstance(here, list) else key not in here
        if last:
            here[key] = value
        elif missing:
            here[key] = [] if isinstance(keys[n + 1], int) else {}
        here = here[key]
    return obj


def get(obj, path, default=None):
    try:
        for key in _path(path):
            obj = _step(obj, key)
        return obj
    except KeyError:
        return default


def unset(obj, path):
    *parents, key = _path(path)
    try:
        for parent in parents:
            obj = _step(obj, parent)
        _step(obj, key)
    except KeyError:
        return False
    del obj[key]
    return True


def omit(obj, *properties):
    result = copy.deepcopy(obj)
    for path in properties:
        unset(result, path)
    return result


def rename_keys(obj, key_map):
    return {key_map.get(key, key): value for key, value in obj.items()}


def apply_catch(obj, func, exceptions, default=UNSET):
    try:
        return func(obj)
    except tuple(exceptions):
        return obj if default is UNSET else default


def transform(obj, iteratee=None, accumulator=None):
    accumulator = [] if accumulator is None else accumulator
    for key, value in enumerate(obj):
        if _call(iteratee, accumulator, value, key, obj) is False:
            break
    return accumulator


def to_boolean(obj, true_values=("true", "1"), false_values=("false", "0")):
    if not isinstance(obj, str):
        return bool(obj)
    if obj.lower() in [v.lower() for v in true_values]:
        return True
    if obj.lower() in [v.lower() for v in false_values]:
        return False
    return None


def parse_int(value, radix=None):
    try:
        return int(value, radix or (16 if "0x" in value.lower() else 10))
    except ValueError:
        return None


def to_number(obj, precision=0):
    return float(round(float(obj), precision))


# --- strings ---

def replace(text, pattern, repl, ignore_case=False, count=0, escape=True, from_start=False, from_end=False):
    if from_start or from_end:
        return (replace_start if from_start else replace_end)(text, pattern, repl, ignore_case, escape)
    pattern = re.escape(pattern) if escape else pattern
    return re.sub(pattern, repl, text, count=count, flags=re.I if ignore_case else 0)


def replace_start(text, pattern, repl, ignore_case=False, escape=True):
    pattern = re.escape(pattern) if escape else pattern
    found = re.match(pattern, text, re.I if ignore_case else 0)
    return repl + text[found.end():] if found else text


def replace_end(text, pattern, repl, ignore_case=False, escape=True):
    """Literal patterns only."""
    assert escape
    ends = text.lower().endswith(pattern.lower()) if ignore_case else text.endswith(pattern)
    return text[:len(text) - len(pattern)] + repl if ends else text


def number_format(number, scale=0, decimal_separator=".", order_separator=","):
    swap = {",": order_separator, ".": decimal_separator}
    return "".join(swap.get(c, c) for c in f"{number:,.{scale}f}")


def slugify(text, separator="-"):
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return separator.join(re.findall("[a-z0-9]+", plain.replace("'", "")))


def url(*paths, **params):
    first, *rest = paths
    path = "/".join([first.rstrip("/")] + [p.strip("/") for p in rest])
    return path + ("?" + urlencode(params, doseq=True) if params else "")


def camel_case(text):
    words = re.findall("[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+", text)
    joined = "".join(w.capitalize() for w in words)
    return joined[:1].lower() + joined[1:]


ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "`": "&#96;"}


def escape(text):
    return "".join(ENTITIES.get(c, c) for c in text)


def unescape(text):
    back = {entity: char for char, entity in ENTITIES.items()}
    return re.sub("|".join(back), lambda m: back[m.group()], text)


def ends_with(text, target, position=None):
    return text[:len(text) if position is None else position].endswith(target)


def chop_right(text, step):
    first = len(text) % step
    return ([text[:first]] if first else []) + [text[i:i + step] for i in range(first, len(text), step)]


def unquote(text, quote_char='"'):
    size = len(quote_char)
    if len(text) >= 2 * size and text.startswith(quote_char) and text.endswith(quote_char):
        return text[size:len(text) - size]
    return text


def truncate(text, length=30, omission="...", separator=None):
    """String separators only."""
    if len(text) <= length:
        return text
    kept = text[:length - len(omission)]
    if separator and separator in kept:
        kept = kept[:kept.rindex(separator)]
    return kept + omission


# --- numbers and predicates ---

def clamp(x, lower, upper=None):
    return min(x, lower) if upper is None else max(lower, min(x, upper))


def divide(dividend, divisor):
    return (1 if dividend is None else dividend) / (1 if divisor is None else divisor)


def median(collection, iteratee=None):
    return statistics.median([_pick(iteratee, item) for item in collection])


def ceil(x, precision=0):
    return float(Decimal(str(x)).quantize(Decimal(1).scaleb(-precision), ROUND_CEILING))


def in_range(value, start=0, end=None):
    return 0 <= value < start if end is None else start <= value < end


def is_match(obj, source):
    if isinstance(source, dict):
        return isinstance(obj, dict) and all(k in obj and is_match(obj[k], v) for k, v in source.items())
    return obj == source


# --- functions and utilities ---

def ary(func, n):
    return lambda *args, **kwargs: func(*args[:n], **kwargs)


def once(func):
    results = []

    def wrapper(*args, **kwargs):
        if not results:
            results.append(func(*args, **kwargs))
        return results[0]
    return wrapper


def curry(func, arity=None):
    arity = len(inspect.signature(func).parameters) if arity is None else arity

    def collect(done):
        def curried(*args):
            now = done + args
            return func(*now) if len(now) >= arity else collect(now)
        return curried
    return collect(())


def default_to_any(value, *default_values):
    return next((v for v in (value, *default_values) if v is not None), None)


def range_(*args):
    start, stop = (0, args[0]) if len(args) == 1 else args[:2]
    step = args[2] if len(args) == 3 else 1 if start <= stop else -1
    return list(range(start, stop, step))


def range_right(*args):
    return range_(*args)[::-1]


# --- arrays and collections ---

def drop_right_while(array, predicate=None):
    end = len(array)
    while end and _call(predicate, array[end - 1], end - 1, array):
        end -= 1
    return array[:end]


def find_last_index(array, predicate=None):
    hits = [i for i, value in enumerate(array) if _call(predicate, value, i, array)]
    return hits[-1] if hits else -1


def remove(array, predicate=None):
    before = list(array)
    flags = [bool(_call(predicate, value, i, before)) for i, value in enumerate(before)]
    array[:] = [value for value, flag in zip(before, flags) if not flag]
    return [value for value, flag in zip(before, flags) if flag]


def drop_right(array, n=1):
    return array[:max(len(array) - n, 0)]


def take_right(array, n=1):
    return array[max(len(array) - n, 0):]


def splice(array, start, count=None, *items):
    end = len(array) if count is None else start + count
    removed = array[start:end]
    array[start:end] = items
    return removed


def sorted_last_index_of(array, value):
    return len(array) - 1 - array[::-1].index(value) if value in array else -1


def last_index_of(array, value, from_index=None):
    end = len(array) if from_index is None else from_index + 1
    hits = [i for i, item in enumerate(array[:end]) if item == value]
    return hits[-1] if hits else -1


def slice_(array, start=0, end=None):
    return [array[start]] if end is None else array[start:end]


def duplicates(array, iteratee=None):
    found, keys = [], [_pick(iteratee, value) for value in array]
    for i, value in enumerate(array):
        if keys[i] in keys[:i] and value not in found:
            found.append(value)
    return found


def intersection(array, *others):
    return [value for value in array if all(value in other for other in others)]


def interleave(*arrays):
    longest = max(map(len, arrays))
    return [array[i] for i in range(longest) for array in arrays if i < len(array)]


def includes(collection, target, from_index=0):
    return target in collection[from_index:]


def order_by(collection, keys, orders=None, reverse=False):
    """Stable sorts from the least to the most significant key; ascending unless told otherwise."""
    result = list(collection)
    orders = list(orders or [])
    orders += [True] * (len(keys) - len(orders))
    for key, ascending in reversed(list(zip(keys, orders))):
        if key.startswith("-"):
            key, ascending = key[1:], False
        result.sort(key=lambda item: item[key], reverse=not ascending)
    return result[::-1] if reverse else result
