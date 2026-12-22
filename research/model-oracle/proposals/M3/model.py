"""Plain model of the documented behaviour of the functions used in cases.py. Does not use the library."""
import copy
import inspect
import json
import math
import re
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal


# ---------------------------------------------------------------- helpers
def _call(func, *args):
    """Pass only as many positional arguments as the callback accepts (docs/callbacks.rst)."""
    count = 0
    for p in inspect.signature(func).parameters.values():
        if p.kind is p.VAR_POSITIONAL:
            return func(*args)
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD):
            count += 1
    return func(*args[:count])


def _callback(it):
    """Callback styles needed here: none (identity), callable, property path."""
    if it is None:
        return lambda value: value
    if callable(it):
        return it
    return lambda value: get(value, it)


def _path(path):
    """'a.b[0]' -> ['a', 'b', 0]; bracketed numbers are integers, a list is already a path."""
    if isinstance(path, list):
        return path
    if not isinstance(path, str):
        return [path]
    return [int(i) if i else key for i, key in re.findall(r"\[(\d+)\]|([^.\[\]]+)", path)]


def _child(obj, key):
    """(found, value) of one path level."""
    if isinstance(obj, dict):
        return (True, obj[key]) if key in obj else (False, None)
    if isinstance(obj, (list, tuple)) and str(key).isdigit() and int(key) < len(obj):
        return True, obj[int(key)]
    return False, None


# ---------------------------------------------------------------- arrays
def take_right(array, n=1):
    return array[max(len(array) - n, 0):]


def drop_right(array, n=1):
    return array[:max(len(array) - n, 0)]


def last_index_of(array, value, from_index=None):
    start = len(array) - 1 if from_index is None else min(from_index, len(array) - 1)
    for i in range(start, -1, -1):
        if array[i] == value:
            return i
    return -1


def sorted_last_index_of(array, value):
    return last_index_of(array, value) if array == sorted(array) else -1


def drop_right_while(array, predicate=None):
    end = len(array)
    while end and _call(_callback(predicate), array[end - 1], end - 1, array):
        end -= 1
    return array[:end]


def slice_(array, start=0, end=None):
    if end is None:  # "Defaults to selecting the value at start index"
        i = start + len(array) if start < 0 else start
        return array[i:i + 1]
    return array[start:end]


def find_last_index(array, predicate=None):
    for i in range(len(array) - 1, -1, -1):
        if _call(_callback(predicate), array[i], i, array):
            return i
    return -1


def remove(array, predicate=None):
    flags = [bool(_call(_callback(predicate), v, i, array)) for i, v in enumerate(array)]
    removed = [v for v, f in zip(array, flags) if f]
    array[:] = [v for v, f in zip(array, flags) if not f]
    return removed


def fill(array, value, start=0, end=None):
    for i in range(start, len(array) if end is None else min(end, len(array))):
        array[i] = value
    return array


def splice(array, start, count=None, *items):
    start = max(start + len(array), 0) if start < 0 else min(start, len(array))
    end = len(array) if count is None else start + count
    removed = array[start:end]
    array[start:end] = list(items)
    return removed


def pull_at(array, *indexes):
    flat = []
    for i in indexes:
        flat.extend(i if isinstance(i, list) else [i])
    gone = {i + len(array) if i < 0 else i for i in flat}
    array[:] = [v for i, v in enumerate(array) if i not in gone]
    return array  # the examples and "Returns" say: the modified array


# ---------------------------------------------------------------- collections
def partition(collection, predicate=None):
    yes, no = [], []
    for i, v in enumerate(collection):
        (yes if _call(_callback(predicate), v, i, collection) else no).append(v)
    return [yes, no]


def sample_size(collection, n=None):
    if n != 0:
        raise NotImplementedError("only the deterministic size 0 is modelled")
    return []


# ---------------------------------------------------------------- objects
def get(obj, path, default=None):
    for key in _path(path):
        found, obj = _child(obj, key)
        if not found:
            return default
    return obj


def set_(obj, path, value):
    keys, here = _path(path), obj
    for n, key in enumerate(keys):
        last = n == len(keys) - 1
        found, child = _child(here, key)
        if last:
            child = value
        elif not found:
            child = [] if isinstance(keys[n + 1], int) else {}
        if isinstance(here, list):
            while len(here) <= int(key):  # "pad the list of None"
                here.append(None)
            here[int(key)] = child
        else:
            here[key] = child
        here = child
    return obj


def omit(obj, *properties):
    result = copy.deepcopy(obj)
    for path in properties:
        *parents, last = _path(path)
        parent = get(result, parents)
        if isinstance(parent, dict):
            parent.pop(last, None)
    return result


def merge(obj, *sources):
    for source in sources:
        for key, value in copy.deepcopy(source).items():
            if isinstance(value, dict) and isinstance(obj.get(key), dict):
                merge(obj[key], value)
            else:
                obj[key] = value
    return obj


def map_values_deep(obj, iteratee=None, _keys=()):
    for key, value in list(obj.items() if isinstance(obj, dict) else enumerate(obj)):
        path = [*_keys, key]
        if isinstance(value, (dict, list)):
            map_values_deep(value, iteratee, path)
        else:
            obj[key] = _call(_callback(iteratee), value, path)
    return obj


def transform(obj, iteratee=None, accumulator=None):
    accumulator = [] if accumulator is None else accumulator
    for key, value in list(obj.items() if isinstance(obj, dict) else enumerate(obj)):
        if _call(iteratee, accumulator, value, key, obj) is False:
            break
    return accumulator


def parse_int(value, radix=None):
    text = str(value).strip()
    if not radix:
        radix = 16 if re.match(r"[+-]?0[xX]", text) else 10
    try:
        return int(text, radix)
    except ValueError:
        return None


def to_boolean(obj, true_values=("true", "1"), false_values=("false", "0")):
    if not isinstance(obj, str):
        return bool(obj)
    if obj.lower() in [v.lower() for v in true_values]:
        return True
    if obj.lower() in [v.lower() for v in false_values]:
        return False
    return None


def to_number(obj, precision=0):
    try:
        number = Decimal(str(obj))
    except ArithmeticError:
        return None
    return float(number.quantize(Decimal(1).scaleb(-precision), rounding=ROUND_HALF_UP))


def to_integer(obj):
    try:
        return int(float(obj))
    except (TypeError, ValueError, OverflowError):
        return 0


# ---------------------------------------------------------------- numerical
def clamp(x, lower, upper=None):
    if upper is None:
        return min(x, lower)
    return max(lower, min(x, upper))


def median(collection, iteratee=None):
    values = sorted(_call(_callback(iteratee), v, i, collection) for i, v in enumerate(collection))
    half = len(values) // 2
    return values[half] if len(values) % 2 else (values[half - 1] + values[half]) / 2


def ceil(x, precision=0):
    return float(Decimal(str(x)).quantize(Decimal(1).scaleb(-precision), rounding=ROUND_CEILING))


# ---------------------------------------------------------------- predicates
def in_range(value, start=0, end=None):
    if end is None:
        start, end = 0, start
    return start <= value < end


def is_negative(value):
    return isinstance(value, (int, float)) and value < 0


def is_empty(value):
    return True if value is None or isinstance(value, (int, float)) else len(value) == 0


def is_json(value):
    if not isinstance(value, str):
        return False
    try:
        json.loads(value)
        return True
    except ValueError:
        return False


def is_nan(value):
    return not isinstance(value, (int, float)) or math.isnan(value)


def is_match(obj, source):
    if isinstance(source, dict):
        return isinstance(obj, dict) and all(k in obj and is_match(obj[k], v) for k, v in source.items())
    return obj == source


def is_equal_with(value, other, customizer):
    answer = None if customizer is None else customizer(value, other)
    return value == other if answer is None else answer


# ---------------------------------------------------------------- strings
def ends_with(text, target, position=None):
    return (text if position is None else text[:position]).endswith(target)


def number_format(number, scale=0, decimal_separator=".", order_separator=","):
    digits = Decimal(str(abs(number))).quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
    whole, _, fraction = str(digits).partition(".")
    groups = []
    while whole:
        groups.insert(0, whole[-3:])
        whole = whole[:-3]
    return ("-" if number < 0 else "") + order_separator.join(groups) + (
        decimal_separator + fraction if fraction else "")


_BLANK = object()


def split(text, separator=_BLANK):
    if separator is _BLANK:
        return text.split()
    return text.split(separator) if separator else list(text)


_ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "`": "&#96;"}


def escape(text):
    return "".join(_ENTITIES.get(c, c) for c in text)


def unescape(text):
    back = {entity: char for char, entity in _ENTITIES.items()}
    return re.sub("|".join(back), lambda m: back[m.group()], text)


def _pattern(pattern, ignore_case, escape):
    return re.compile(re.escape(pattern) if escape else pattern, re.I if ignore_case else 0)


def replace_start(text, pattern, repl, ignore_case=False, escape=True):
    found = _pattern(pattern, ignore_case, escape).match(text)
    return repl + text[found.end():] if found else text


def replace_end(text, pattern, repl, ignore_case=False, escape=True):
    regex = _pattern(pattern, ignore_case, escape)
    for i in range(len(text) + 1):
        if regex.fullmatch(text, i):
            return text[:i] + repl
    return text


def series_phrase(items, separator=", ", last_separator=" and ", serial=False):
    items = [str(i) for i in items]
    if len(items) < 2:
        return "".join(items)
    if serial and len(items) > 2:
        last_separator = separator.rstrip() + last_separator
    return separator.join(items[:-1]) + last_separator + items[-1]


def lower_first(text):
    return text[:1].lower() + text[1:]


def substr_right(text, subtext):  # right of the first match
    i = text.find(subtext)
    return text if i < 0 else text[i + len(subtext):]


def substr_right_end(text, subtext):  # right of the last match
    i = text.rfind(subtext)
    return text if i < 0 else text[i + len(subtext):]


def substr_left_end(text, subtext):  # left of the last match
    i = text.rfind(subtext)
    return text if i < 0 else text[:i]


def truncate(text, length=30, omission="...", separator=None):
    if len(text) <= length:
        return text
    kept = text[:length - len(omission)]
    if separator is not None:
        regex = re.compile(re.escape(separator)) if isinstance(separator, str) else separator
        cuts = [m.start() for m in regex.finditer(kept)]
        if cuts:
            kept = kept[:cuts[-1]]
    return kept + omission


def url(*paths, **params):
    if len(paths) != 1 or not all(isinstance(v, int) for v in params.values()):
        raise NotImplementedError("only one path and integer parameters are modelled")
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return paths[0] + ("&" if "?" in paths[0] else "?") + query if query else paths[0]


# ---------------------------------------------------------------- utilities, functions
def range_(*args):
    start, stop = (0, args[0]) if len(args) == 1 else args[:2]
    step = args[2] if len(args) == 3 else (1 if start < stop else -1)
    return list(range(start, stop, step))


def range_right(*args):
    return range_(*args)[::-1]


def conforms_to(obj, source):
    return all(key in obj and bool(predicate(obj[key])) for key, predicate in source.items())


def over_args(func, *transforms):
    def wrapped(*args):
        return func(*[transforms[i](a) if i < len(transforms) else a for i, a in enumerate(args)])
    return wrapped


def iterated(func):
    def wrapped(initial, n):
        for _ in range(n):
            initial = func(initial)
        return initial
    return wrapped
