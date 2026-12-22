import re
from collections import defaultdict
from urllib.parse import parse_qs

import pydash


def test_c01():
    # Boundary counts and indexes: zero, negative and empty input.
    assert pydash.slice_([1, 2, 3, 4], -1) == [4]
    assert pydash.intersperse([], "x") == []
    assert pydash.drop_right([1, 2, 3], 0) == [1, 2, 3]
    assert pydash.take_right([1, 2, 3], 0) == []
    assert pydash.fill([1, 2, 3], 9, 0, 0) == [1, 2, 3]
    assert pydash.last_index_of([1, 2, 1], 1, from_index=0) == 0


def test_c02():
    # The index handed to a callback is the element's index in the original list.
    assert pydash.drop_right_while([5, 6, 7, 8], lambda value, index: index >= 2) == [5, 6]

    array = [1, 2, 1]
    assert pydash.remove(array, lambda value, index: index == 2) == [1]
    assert array == [1, 2]

    assert pydash.take_right_while([5, 6, 7, 8], lambda value, index: index >= 2) == [7, 8]
    assert pydash.find_last_index(["a", "b", "a"], lambda value, index: index < 2) == 1
    assert pydash.reduce_right(
        ["a", "b", "c"], lambda total, value, index: total + [(index, value)], []
    ) == [(2, "c"), (1, "b"), (0, "a")]
    # Without an accumulator the first element is the seed, so indexes 1 and 2 remain.
    assert pydash.reduce_([10, 20, 30], lambda total, value, index: total + index) == 13


def test_c03():
    # Values that already have the requested precision must not move.
    assert pydash.floor(0.29, 2) == 0.29
    assert pydash.ceil(2.2, 2) == 2.2
    assert pydash.clamp(10, -5, 0) == 0
    assert pydash.parse_int("0x1A") == 26
    assert pydash.max_([], default=None) is None
    assert pydash.to_integer("9007199254740993") == 9007199254740993


def test_c04():
    # Conversions: documented fallbacks and case-insensitive custom values.
    assert pydash.to_integer(float("inf")) == 0
    assert pydash.to_boolean("yes", true_values=("YES",)) is True
    assert pydash.to_boolean("axb", true_values=("a.b",)) is None
    assert pydash.to_number("1234.5678", -2) == 1200.0
    assert pydash.to_number(None) is None
    assert pydash.is_json(None) is False


def test_c05():
    # Paths: missing keys, None on the way, keys containing dots.
    counts = defaultdict(int)
    assert pydash.has(counts, "x") is False
    assert dict(counts) == {}

    assert pydash.set_({"a": None}, "a.b", 1) == {"a": {"b": 1}}
    assert pydash.get({"a.b": {"c": 1}}, ["a.b", "c"]) == 1
    assert pydash.omit({"a.b": 1, "c": 2}, "c") == {"a.b": 1}
    assert pydash.unset({"a": None}, "a.b") is False
    assert pydash.get({"a": None}, "a", "default") is None


def test_c06():
    # Copies are equal to and independent from their originals.
    assert pydash.clone_deep((1, [2])) == (1, [2])

    source = {"a": {"b": 1}}
    merged = pydash.merge({}, source, {"a": {"b": 2}})
    assert merged == {"a": {"b": 2}}
    assert source == {"a": {"b": 1}}

    nested = {"a": {"b": 1, "c": 2}}
    assert pydash.omit(nested, "a.b") == {"a": {"c": 2}}
    assert nested == {"a": {"b": 1, "c": 2}}

    assert pydash.merge({"a": 1}, {"a": None}) == {"a": None}
    assert pydash.rename_keys({"a": 1, "b": 2}, {"a": "b", "b": "a"}) == {"b": 1, "a": 2}
    assert pydash.defaults_deep({"a": 0}, {"a": {"b": 1}}) == {"a": 0}


def test_c07():
    # Regular expressions in the replace family, and quotes longer than one character.
    assert pydash.replace_start("cab", "a|b", "X", escape=False) == "cab"
    assert pydash.replace_end("abc", "a|c", "X", escape=False) == "abX"
    assert pydash.replace_end("foo", re.compile("o"), "X") == "foX"
    assert pydash.replace("AbA", re.compile("a", re.IGNORECASE), "x") == "xbx"
    assert pydash.reg_exp_js_match("a/b A/B", r"/a\/b/gi") == ["a/b", "A/B"]
    assert pydash.unquote("##a##", "##") == "a"


def test_c08():
    # escape("&lt;") is "&amp;lt;", so the inverse has to give "&lt;" back.
    assert pydash.unescape("&amp;lt;") == "&lt;"
    # "or all string if no match found"
    assert pydash.substr_left_end("abc", "x") == "abc"
    assert pydash.substr_right("abc", "x") == "abc"
    assert pydash.ends_with("abcdef", "abc", 3) is True
    assert pydash.truncate("hello world", 11) == "hello world"

    path, query = pydash.url("a", "b", q="x&y z").split("?")
    assert path == "a/b"
    assert parse_qs(query) == {"q": ["x&y z"]}


def test_c09():
    # An object without the property does not conform.
    assert pydash.conforms_to({"a": 1}, {"b": lambda n: n > 1}) is False

    no_args = pydash.ary(lambda *args: args, 0)
    assert no_args(1, 2) == ()

    double = pydash.iterated(lambda x: x * 2)
    assert double(3, 0) == 3

    assert pydash.nth([1, 2], 5) is None


def test_c10():
    assert list(pydash.range_right(0, 5, 2)) == [4, 2, 0]
    assert pydash.duplicates([1, 1, 1, 2]) == [1]
    assert pydash.interleave([1, 2, 3], [4]) == [1, 4, 2, 3]
    assert pydash.pull_at([1, 2, 3, 4], 2, 0) == [2, 4]
    assert pydash.reductions([1, 2, 3], lambda total, x: total + x, 10) == [11, 13, 16]
    assert pydash.includes([1, 2, 3, 4], 1, from_index=-2) is False
