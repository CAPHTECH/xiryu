from collections import defaultdict, namedtuple

import pydash


def test_c01():
    """Boundary indexes: negative start, zero counts, oversized counts."""
    assert pydash.slice_([1, 2, 3, 4], -1) == [4]
    assert pydash.drop_right([1, 2, 3], 0) == [1, 2, 3]
    assert pydash.take_right([1, 2, 3], 0) == []
    assert pydash.drop_right([1, 2, 3], 5) == []
    assert pydash.last_index_of([2, 1, 2], 2, from_index=0) == 0
    array = [1, 2, 3, 4]
    removed = pydash.splice(array, -2, 1, "x")
    assert (removed, array) == ([3], [1, 2, "x", 4])


def test_c02():
    """Right-to-left functions pass the element's real index to the callback."""
    assert pydash.find_last(["a", "b", "c"], lambda value, index: index == 0) == "a"
    assert pydash.drop_right_while([1, 2, 3, 4], lambda value, index: index >= 2) == [1, 2]
    assert pydash.take_right_while([1, 2, 3, 4], lambda value, index: index >= 2) == [3, 4]
    assert pydash.find_last_index(["a", "b", "c"], lambda value, index: index == 0) == 0
    seen = []
    pydash.for_each_right(["a", "b"], lambda value, index: seen.append((index, value)))
    assert seen == [(1, "b"), (0, "a")]
    assert pydash.find_last_key({"a": 1, "b": 1, "c": 2}, lambda value, key: value == 1) == "b"


def test_c03():
    """Predicates get (value, index|key, collection); dicts are tested by value."""
    assert pydash.some([5, 6], lambda value, index: index == 1) is True
    assert pydash.every([5, 6], lambda value, index, obj: obj[index] == value) is True
    assert pydash.every({"a": 0, "b": 1}) is False
    assert pydash.some({"a": 0, "b": 0}) is False
    assert pydash.partition([5, 6, 7], lambda value, index: index == 1) == [[6], [5, 7]]
    array = [1, 2, 1]
    removed = pydash.remove(array, lambda value, index: index == 0)
    assert (removed, array) == ([1], [2, 1])


def test_c04():
    """Start/end anchoring applies to the whole pattern and the true text end."""
    assert pydash.replace_end("abc", "a|c", "X", escape=False) == "abX"
    assert pydash.replace_start("abc", "a|c", "X", escape=False) == "Xbc"
    assert pydash.replace_end("ab\n", "b", "X") == "ab\n"
    assert pydash.replace("a.b.", ".", "X", from_end=True) == "a.bX"
    assert pydash.replace_start("a\na", "a", "X") == "X\na"
    assert pydash.replace_end("aBB", "b", "X", ignore_case=True) == "aBX"


def test_c05():
    """A number already at the requested precision stays unchanged; bounds may be zero."""
    assert pydash.ceil(1.1, 2) == 1.1
    assert pydash.floor(2.3, 2) == 2.3
    assert pydash.clamp(5, -5, 0) == 0
    assert pydash.round_(1234, -2) == 1200
    assert pydash.to_number("1234", -2) == 1200.0
    assert pydash.median([5, 1, 3]) == 3


def test_c06():
    """Predicates on special and unusual values."""
    assert pydash.is_nan(float("nan")) is True
    assert pydash.is_builtin([]) is False
    assert pydash.in_range(-3, -5, 0) is True
    assert pydash.is_even("a") is False
    assert pydash.is_json("") is False
    assert pydash.is_blank("a\n ") is False


def test_c07():
    """A missing key differs from a key that holds None; lookups have no side effects."""
    assert pydash.is_match({}, {"a": None}) is False
    counts = defaultdict(list)
    assert pydash.has(counts, "a") is False
    assert dict(counts) == {}
    point = namedtuple("Point", "x y")(1, 2)
    assert pydash.get(point, "x") == 1
    assert pydash.pick({"a": 1}, "a", "b") == {"a": 1}
    assert pydash.get({"a": None}, "a", "default") is None
    source = {"a": {"b": 1, "c": 2}}
    assert pydash.omit(source, "a.b") == {"a": {"c": 2}}
    assert source == {"a": {"b": 1, "c": 2}}


def test_c08():
    """String helpers with multi-character, special and negative arguments."""
    assert pydash.unquote("**abc**", "**") == "abc"
    assert pydash.replace("a/b", "/", "\\") == "a\\b"
    assert pydash.number_format(-123) == "-123"
    assert pydash.url("http://a.com/x?p=1", q=2) == "http://a.com/x?p=1&q=2"
    assert pydash.series_phrase(["a", "b"], serial=True) == "a and b"
    assert pydash.escape("`") == "&#96;"


def test_c09():
    """Sources stay untouched, deep clones share nothing, conversions follow their fallback."""
    first = {"a": {"b": 1}}
    assert pydash.defaults_deep({}, first, {"a": {"c": 2}}) == {"a": {"b": 1, "c": 2}}
    assert first == {"a": {"b": 1}}
    original = {"a": {1, 2}}
    cloned = pydash.clone_deep(original)
    assert cloned == original
    assert cloned["a"] is not original["a"]
    assert pydash.to_integer(float("inf")) == 0
    assert pydash.to_boolean("10") is None
    assert pydash.parse_int("0x1F") == 31
    obj = {"a": None}
    assert pydash.unset(obj, "a") is True
    assert obj == {}


def test_c10():
    """Uneven steps, empty input and omitted optional arguments."""
    assert list(pydash.range_right(0, 5, 2)) == [4, 2, 0]
    assert pydash.sorted_last_index_of([], 5) == -1
    assert pydash.union([1, 1, 2]) == [1, 2]
    assert pydash.difference_by([1, 2, 3], [2]) == [1, 3]
    assert pydash.default_to_any(None, None) is None
    assert pydash.over_args(lambda x, y: [x, y], lambda x: x * x)(5, 10) == [25, 10]
