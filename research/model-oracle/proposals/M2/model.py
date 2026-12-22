"""Plain Python model of the documented behaviour of the pydash functions used in cases.py."""
import copy
import decimal
import inspect
import json
import math
import random
import re
from urllib.parse import urlencode

UNSET = object()


# --- helpers -----------------------------------------------------------------------------------------------
def _call(fn, *args):
    """Pass only as many positional arguments as `fn` accepts (docs/callbacks.rst)."""
    params = inspect.signature(fn).parameters.values()
    if any(p.kind is p.VAR_POSITIONAL for p in params):
        return fn(*args)
    return fn(*args[:sum(p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) for p in params)])


def _items(obj):
    return list(obj.items()) if isinstance(obj, dict) else list(enumerate(obj))


def _path(path):
    """'a.b[0]' -> ['a', 'b', 0]; lists are taken as they are."""
    if not isinstance(path, str):
        return list(path) if isinstance(path, (list, tuple)) else [path]
    return [int(t[1:-1]) if t.startswith("[") else t for t in re.findall(r"\[\d+\]|[^.\[\]]+", path)]


def _key(obj, key):
    """A numeric string addresses a list position."""
    return int(key) if isinstance(obj, list) and isinstance(key, str) and key.isdigit() else key


def _exists(obj, key):
    return key in obj if isinstance(obj, dict) else isinstance(obj, list) and isinstance(key, int) and key < len(obj)


# --- arrays ------------------------------------------------------------------------------------------------
def take_right(array, n=1):
    return array[max(len(array) - n, 0):]


def drop_right(array, n=1):
    return array[:max(len(array) - n, 0)]


def sorted_last_index_of(array, value):
    found = [i for i, x in enumerate(array) if x == value]
    return found[-1] if found and array == sorted(array) else -1


def difference_by(array, *others, iteratee=lambda x: x):
    excluded = [iteratee(x) for other in others for x in other]
    return [x for x in array if iteratee(x) not in excluded]


def flatten_depth(array, depth=1):
    if depth < 1:
        return list(array)
    out = []
    for x in array:
        out.extend(flatten_depth(x, depth - 1) if isinstance(x, list) else [x])
    return out


def slice_(array, start=0, end=None):
    if end is None:  # "Defaults to selecting the value at start index"
        return [array[start]]
    return array[start:end]


def last_index_of(array, value, from_index=None):
    last = len(array) - 1 if from_index is None else min(from_index, len(array) - 1)
    for i in range(last, -1, -1):
        if array[i] == value:
            return i
    return -1


def fill(array, value, start=0, end=None):
    for i in range(start, len(array) if end is None else min(end, len(array))):
        array[i] = value
    return array


def remove(array, predicate=None):
    flags = [bool(_call(predicate, x, i, array)) for i, x in enumerate(array)]
    removed = [x for x, f in zip(array, flags) if f]
    array[:] = [x for x, f in zip(array, flags) if not f]
    return removed


def pull_at(array, *indexes):
    wanted = [i for x in indexes for i in (x if isinstance(x, list) else [x])]
    array[:] = [x for i, x in enumerate(array) if i not in wanted]
    return array


def splice(array, start, count=None, *items):
    stop = len(array) if count is None else start + count
    removed = array[start:stop]
    array[start:stop] = items
    return removed


# --- collections -------------------------------------------------------------------------------------------
def sample_size(collection, n=None):
    return random.sample(collection, 1 if n is None else n)


def _reduce(items, iteratee, accumulator, collection):
    if accumulator is None:
        accumulator, items = items[0][1], items[1:]
    for key, value in items:
        accumulator = _call(iteratee, accumulator, value, key, collection)
    return accumulator


def reduce_(collection, iteratee=None, accumulator=None):
    return _reduce(_items(collection), iteratee, accumulator, collection)


def reduce_right(collection, iteratee=None, accumulator=None):
    return _reduce(_items(collection)[::-1], iteratee, accumulator, collection)


def find_last(collection, predicate=None):
    for key, value in reversed(_items(collection)):
        if _call(predicate, value, key, collection):
            return value
    return None


def some(collection, predicate=None):
    return any(_call(predicate, v, k, collection) if predicate else v for k, v in _items(collection))


def for_each_right(collection, iteratee):
    for key, value in reversed(_items(collection)):
        _call(iteratee, value, key, collection)
    return collection


def order_by(collection, keys, orders=None, reverse=False):
    out = list(collection)
    orders = list(orders or [])
    orders += [True] * (len(keys) - len(orders))  # "By default, keys will be sorted in ascending order"
    for key, ascending in reversed(list(zip(keys, orders))):
        out.sort(key=lambda item: item[key], reverse=not ascending)
    return out[::-1] if reverse else out


# --- objects -----------------------------------------------------------------------------------------------
def defaults_deep(obj, *sources):
    for source in sources:
        for key, value in source.items():
            if key not in obj:
                obj[key] = copy.deepcopy(value)
            elif isinstance(obj[key], dict) and isinstance(value, dict):
                defaults_deep(obj[key], value)
    return obj


def merge(obj, *sources):
    for source in sources:
        for key, value in source.items():
            if isinstance(obj.get(key), dict) and isinstance(value, dict):
                merge(obj[key], value)
            else:
                obj[key] = copy.deepcopy(value)
    return obj


def set_(obj, path, value):
    """Only for paths whose parents exist."""
    *parents, last = _path(path)
    at = obj
    for key in parents:
        at = at[_key(at, key)]
    at[_key(at, last)] = value
    return obj


def unset(obj, path):
    *parents, last = _path(path)
    at = obj
    for key in parents:
        key = _key(at, key)
        if not _exists(at, key):
            return False
        at = at[key]
    last = _key(at, last)
    if not _exists(at, last):
        return False
    at.pop(last)
    return True


def omit(obj, *properties):
    out = copy.deepcopy(obj)
    for prop in properties:
        for path in prop if isinstance(prop, list) else [prop]:
            unset(out, path)
    return out


def pick(obj, *properties):
    """Only for top-level keys."""
    wanted = [k for p in properties for k in (p if isinstance(p, list) else [p])]
    return {k: obj[k] for k in wanted if k in obj}


def clone_with(value, customizer=None):
    whole = _call(customizer, value, None, None)
    if whole is not None:
        return whole
    out = copy.copy(value)
    for key, item in _items(value):
        new = _call(customizer, item, key, value)
        out[key] = item if new is None else new
    return out


def rename_keys(obj, key_map):
    return {key_map.get(k, k): v for k, v in obj.items()}


def to_boolean(obj, true_values=("true", "1"), false_values=("false", "0")):
    if not isinstance(obj, str):
        return bool(obj)
    if obj.lower() in [v.lower() for v in true_values]:
        return True
    if obj.lower() in [v.lower() for v in false_values]:
        return False
    return None


def to_integer(obj):
    try:
        return int(decimal.Decimal(obj))
    except (ValueError, TypeError, OverflowError, decimal.InvalidOperation):
        return 0


def to_number(obj, precision=0):
    try:
        return float(round(float(obj), precision))
    except (ValueError, TypeError):
        return None


def parse_int(value, radix=None):
    text = str(value)
    if not radix:
        radix = 16 if text.lower().startswith("0x") else 10
    try:
        return int(text, radix)
    except ValueError:
        return None


# --- predicates and numbers --------------------------------------------------------------------------------
def is_match(obj, source):
    if isinstance(source, (dict, list)):
        if not isinstance(obj, type(source)):
            return False
        return all(_exists(obj, k) and is_match(obj[k], v) for k, v in _items(source))
    return obj == source


def in_range(value, start=0, end=None):
    if end is None:
        start, end = 0, start
    return start <= value < end


def is_nan(value):
    return not isinstance(value, (int, float, decimal.Decimal)) or math.isnan(value)


def is_json(value):
    if not isinstance(value, str):
        return False
    try:
        json.loads(value)
    except ValueError:
        return False
    return True


def clamp(x, lower, upper=None):
    if upper is None:
        return min(x, lower)
    return max(lower, min(x, upper))


def transpose(array):
    return [[row[i] for row in array] for i in range(len(array[0]))]


def ceil(x, precision=0):
    """Exact decimal rounding, so that a number which already has that precision is unchanged."""
    unit = decimal.Decimal(1).scaleb(-precision)
    return float(decimal.Decimal(repr(x)).quantize(unit, rounding=decimal.ROUND_CEILING))


# --- strings -----------------------------------------------------------------------------------------------
def replace_end(text, pattern, repl, ignore_case=False, escape=True):
    pattern = re.escape(pattern) if escape else pattern
    return re.sub(f"(?:{pattern})\\Z", repl, text, flags=re.I if ignore_case else 0)


def reg_exp_js_match(text, reg_exp):
    _, body, flags = re.fullmatch(r"(/)(.*)/([a-z]*)", reg_exp).groups()
    found = [m.group(0) for m in re.finditer(body, text, re.I if "i" in flags else 0)]
    return found if "g" in flags else found[:1]


def truncate(text, length=30, omission="...", separator=None):
    if len(text) <= length:
        return text
    kept = text[:length - len(omission)]
    if separator is not None:
        pattern = re.escape(separator) if isinstance(separator, str) else separator
        ends = [m.start() for m in re.finditer(pattern, kept)]
        kept = kept[:ends[-1]] if ends else kept
    return kept + omission


ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "`": "&#96;"}


def escape(text):
    return "".join(ENTITIES.get(c, c) for c in text)


def unescape(text):
    back = {v: k for k, v in ENTITIES.items()}
    return re.sub("|".join(back), lambda m: back[m.group(0)], text)


def ends_with(text, target, position=None):
    return text[:len(text) if position is None else position].endswith(target)


def substr_left(text, subtext):
    return text[:text.index(subtext)] if subtext in text else text


def substr_right_end(text, subtext):
    return text[text.rindex(subtext) + len(subtext):] if subtext in text else text


def unquote(text, quote_char='"'):
    n = len(quote_char)
    if len(text) >= 2 * n and text.startswith(quote_char) and text.endswith(quote_char):
        return text[n:len(text) - n]
    return text


def lower_first(text):
    return text[:1].lower() + text[1:]


def series_phrase(items, separator=", ", last_separator=" and ", serial=False):
    items = [str(x) for x in items]
    if len(items) < 2:
        return "".join(items)
    if serial and len(items) > 2:
        last_separator = separator.rstrip() + last_separator
    return separator.join(items[:-1]) + last_separator + items[-1]


def url(*paths, **params):
    """Only for a single path that may already have a query."""
    (path,) = paths
    return path + ("&" if "?" in path else "?") + urlencode(params) if params else path


# --- functions and utilities -------------------------------------------------------------------------------
def range_right(*args):
    return list(range(*args))[::-1]  # used only with start < stop and a positive step


def ary(func, n):
    return lambda *args, **kwargs: func(*(args if n is None else args[:n]), **kwargs)


def once(func):
    results = []

    def call(*args, **kwargs):
        if not results:
            results.append(func(*args, **kwargs))
        return results[0]
    return call
